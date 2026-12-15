"""Persistent job runner for a single-container Space deployment."""
from __future__ import annotations

import json
from io import BytesIO
from fractions import Fraction
import logging
import math
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.request
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from renderer.job_store import JobStore
from renderer.failure_policy import classify_failure, is_retryable
from renderer.export_presets import validate_export_preset_for_edit, validate_render_against_preset
from renderer.pipeline import PipelineError, _clean_audio, _face_focus_keyframes, _mix_background_music, _render_with_remotion, _trim_with_pause_cuts, analyze_and_extract, probe_media
from renderer.highlights import SCORE_DISCLAIMER, load_score_weights, normalized_weights, resolve_selection_config, validate_clip_config, validate_score_weights
from renderer.intelligence import AUDIENCES
from renderer.production import (
    callout_windows, compute_pause_cuts, remap_captions, remap_keyframes, remap_placements,
    suggest_broll_with_reasons, suggest_callout_text, validate_production_settings,
    zoom_segments_for_captions,
)
from renderer.render_config import ASPECT_DIMENSIONS, build_audio_filters, snap_fps, validate_broll_placements, validate_caption_settings, validate_transition_options
from renderer.security import is_allowed_brand_logo_url, is_allowed_supabase_storage_url
from renderer.ingestion import download_direct_mp4, download_social_video, ensure_supported_ingestion_source

_MAX_WORKERS = max(1, int(os.getenv("CLIPFORGE_MAX_WORKERS", "1")))
_MAX_ACTIVE_JOBS = _MAX_WORKERS * 3
_MAX_RENDER_CONCURRENCY = max(1, int(os.getenv("CLIPFORGE_MAX_RENDER_CONCURRENCY", str(_MAX_ACTIVE_JOBS)) or _MAX_ACTIVE_JOBS))
_MAX_DOWNLOAD_BYTES = int(os.getenv("CLIPFORGE_MAX_SOURCE_BYTES", str(500 * 1024 * 1024)))
_RETENTION_SECONDS = max(3600, int(os.getenv("CLIPFORGE_JOB_RETENTION_SECONDS", str(7 * 24 * 60 * 60))))
_CLEANUP_INTERVAL_SECONDS = max(300, int(os.getenv("CLIPFORGE_CLEANUP_INTERVAL_SECONDS", "3600")))
_MAX_SOURCE_DURATION_SECONDS = max(0.0, float(os.getenv("CLIPFORGE_MAX_SOURCE_DURATION_SECONDS", "0")))
_STALLED_JOB_SECONDS = max(300, int(os.getenv("CLIPFORGE_STALLED_JOB_SECONDS", "7200")))
_MAX_ATTEMPTS = 3
logger = logging.getLogger(__name__)
_WORKDIR = Path(os.getenv("CLIPFORGE_WORKDIR", "/tmp/clipforge")).resolve()
_WORKDIR.mkdir(parents=True, exist_ok=True)
_DB_PATH = Path(os.getenv("CLIPFORGE_DB_PATH", str(_WORKDIR / "clipforge.sqlite3")))


def _create_store() -> Any:
    """Select the job persistence adapter (Phase 17).

    CLIPFORGE_JOB_STORE=postgres selects PostgresJobStore (requires
    CLIPFORGE_POSTGRES_URL or DATABASE_URL); anything else keeps the
    SQLite JobStore so rollback is an env flip, never a code change.
    """
    kind = os.getenv("CLIPFORGE_JOB_STORE", "sqlite").strip().lower()
    if kind == "postgres":
        from renderer.job_store_pg import PostgresJobStore

        return PostgresJobStore()
    if kind not in ("sqlite", ""):
        raise RuntimeError(f"Unknown CLIPFORGE_JOB_STORE: {kind!r} (expected 'sqlite' or 'postgres')")
    return JobStore(_DB_PATH)


_STORE = _create_store()
# Source URLs are deliberately not stored in SQLite: signed URLs are bearer credentials.
_EXECUTOR = ThreadPoolExecutor(max_workers=_MAX_WORKERS, thread_name_prefix="clipforge")
_RENDER_LOCK = threading.RLock()
_EDIT_LOCK = threading.RLock()
_JOB_CREATE_LOCK = threading.RLock()
_JOB_ID_PATTERN = re.compile(r"^[a-f0-9]{32}$")


def _count_active_edit_renders(workdir: Path) -> int:
    active = 0
    for state_path in workdir.glob("*/edits/*/edit.json"):
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
            active += state.get("state") in {"QUEUED", "RUNNING"}
        except (OSError, ValueError):
            continue
    return active


def runtime_metrics() -> dict[str, Any]:
    disk = shutil.disk_usage(_WORKDIR)
    active_edits = _count_active_edit_renders(_WORKDIR)
    return {
        "job_store": os.getenv("CLIPFORGE_JOB_STORE", "sqlite").strip().lower() or "sqlite",
        "jobs_by_state": _STORE.counts_by_state(),
        "queue": {
            "active_jobs": _STORE.count_active(),
            "active_edit_renders": active_edits,
            "max_active_jobs": _MAX_ACTIVE_JOBS,
            "worker_count": _MAX_WORKERS,
        },
        "operations": _STORE.operational_stats(),
        "processing_limits": {
            "max_source_bytes": _MAX_DOWNLOAD_BYTES,
            "max_source_duration_seconds": _MAX_SOURCE_DURATION_SECONDS or None,
            "max_attempts": _MAX_ATTEMPTS,
            "max_render_concurrency": _MAX_RENDER_CONCURRENCY,
            "stalled_job_seconds": _STALLED_JOB_SECONDS,
        },
        "storage": {
            "total_bytes": disk.total,
            "used_bytes": disk.used,
            "free_bytes": disk.free,
            "retention_seconds": _RETENTION_SECONDS,
            "cleanup_interval_seconds": _CLEANUP_INTERVAL_SECONDS,
        },
        "timestamp": time.time(),
    }


def get_job(job_id: str) -> dict[str, Any] | None:
    return _STORE.get(job_id)


def job_artifact(job_id: str) -> Path | None:
    return _STORE.artifact(job_id)


_METADATA_TONES = ("informative", "entertaining", "motivational", "neutral")


def regenerate_clip_metadata(job_id: str, filename: str, *, preset_id: str | None = None,
                             tone: str | None = None, title_override: str | None = None,
                             description_override: str | None = None) -> dict[str, Any]:
    """Regenerate one clip's AI metadata from its stored manifest transcript.

    No video analysis is re-run. User overrides must pass the same fidelity
    validation as generated text (titles traceable to the transcript).
    """
    if not _JOB_ID_PATTERN.fullmatch(job_id or ""):
        raise ValueError("Invalid job ID")
    if not re.fullmatch(r"clip-[0-9]{2}\.mp4", filename or ""):
        raise ValueError("Invalid clip filename")
    if tone is not None and tone not in _METADATA_TONES:
        raise ValueError("Unsupported metadata tone")
    job_dir = (_WORKDIR / job_id).resolve()
    job_dir.relative_to(_WORKDIR)
    manifest_path = job_dir / "clipforge_manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError("Clip manifest is unavailable")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    clip = next((item for item in manifest.get("clips", []) if item.get("name") == filename), None)
    if clip is None:
        raise FileNotFoundError("Clip not found in manifest")
    from renderer.export_presets import list_export_presets
    from renderer.metadata_gen import validate_generated_metadata
    from renderer.orchestration import Orchestrator
    aspect_ratio = str((clip.get("render") or {}).get("aspect_ratio")
                       or (manifest.get("analysis") or {}).get("aspect_ratio") or "9:16")
    if preset_id is not None:
        preset = next((item for item in list_export_presets() if item.get("id") == preset_id), None)
        if preset is None:
            raise ValueError(f"Unknown export preset: {preset_id}")
        aspect_ratio = str(preset.get("aspect_ratio") or aspect_ratio)
    transcript = str(clip.get("transcript") or "")
    intel = clip.get("intelligence") or {}
    existing = clip.get("generated_metadata") or {}
    tone_name = tone or existing.get("tone") or clip.get("tone")
    orchestrator = Orchestrator(cache_dir=job_dir / "clips" / "ai-cache")
    metadata = orchestrator.generate_metadata(
        transcript,
        duration=float(clip.get("duration", 0) or 0),
        audience_scores=intel.get("audience_scores"),
        narrative_type=(intel.get("narrative") or {}).get("type") or existing.get("narrative_type"),
        tone=tone_name,
        aspect_ratio=aspect_ratio,
        content_id=f"{job_id}/{filename}",
    )
    metadata = dict(metadata)
    applied: list[str] = []
    for field_name, override in (("title", title_override), ("description", description_override)):
        if override is None:
            continue
        candidate = dict(metadata)
        candidate[field_name] = override
        validation = validate_generated_metadata(candidate, transcript)
        field_errors = [error for error in validation["errors"]
                        if error.startswith(field_name) or "not present in the transcript" in error]
        if field_errors:
            raise ValueError(f"Invalid {field_name} override: " + "; ".join(field_errors))
        metadata[field_name] = override
        applied.append(field_name)
    generation = dict(metadata.get("generation") or {})
    if applied:
        generation["user_overrides"] = applied
        metadata["generation"] = generation
    return {
        "job_id": job_id,
        "filename": filename,
        "metadata": metadata,
        "validation": validate_generated_metadata(metadata, transcript),
        "model_usage": orchestrator.ledger_summary(),
    }


def retry_job(job_id: str) -> dict[str, Any]:
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise ValueError("Invalid job ID")
    job = _STORE.get(job_id)
    if not job:
        raise KeyError(f"Unknown job: {job_id}")
    if is_retryable(job.get("failure_category")) is False:
        raise ValueError("This job failed permanently and cannot be retried; resubmit a corrected source")
    job_dir = (_WORKDIR / job_id).resolve()
    job_dir.relative_to(_WORKDIR)
    source = job_dir / "source.media"
    if not source.is_file() or source.stat().st_size == 0:
        raise ValueError("A complete staged source is unavailable; resubmit the original URL")
    options_path = job_dir / "clipforge-options.json"
    if options_path.is_file():
        try:
            options = json.loads(options_path.read_text(encoding="utf-8"))
            if options.get("quota_managed") is True:
                raise ValueError("Quota-managed jobs must be resubmitted through ClipForge so usage can be reserved again")
            for asset in options.get("broll_assets", []):
                filename = asset.get("filename")
                if not isinstance(filename, str) or not re.fullmatch(r"asset-[0-9]{2}\.mp4", filename):
                    raise ValueError("Saved B-roll metadata is invalid; resubmit the job")
                staged = (job_dir / "broll" / filename).resolve()
                staged.relative_to(job_dir)
                if not staged.is_file() or staged.stat().st_size == 0:
                    raise ValueError("A B-roll asset was not fully staged; resubmit the job")
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError("Saved job options are unavailable; resubmit the job") from exc
    with _EDIT_LOCK:
        active_edits = _count_active_edit_renders(_WORKDIR)
        attempt = _STORE.retry_failed(job_id, max(0, _MAX_ACTIVE_JOBS - active_edits), max_attempts=_MAX_ATTEMPTS)
    try:
        _EXECUTOR.submit(_run_job, job_id, None, job_dir, True)
    except Exception as exc:
        _STORE.update(job_id, state="FAILED", failure_reason="Retry worker submission failed",
                      metrics={"progress": 100, "stage": "Retry worker unavailable"})
        raise RuntimeError("Studio retry worker is unavailable") from exc
    return {"job_id": job_id, "state": "PENDING", "attempt_count": attempt}


def create_job(url: str, workdir: Path, clip_prompt: str | None = None, aspect_ratio: str = "9:16",
               caption_style: str = "karaoke", caption_position: str = "bottom", audio_cleanup: bool = True,
               transition: str = "none", transition_duration: float = 0.5,
               max_source_duration_seconds: float | None = None,
               quota_managed: bool = False,
               broll_assets: list[dict[str, Any]] | None = None,
               client_job_id: str | None = None,
               target_duration_seconds: float | None = None,
               min_clip_seconds: float | None = None,
               max_clip_seconds: float | None = None,
               max_clips: int | None = None,
               score_weights: dict[str, float] | None = None,
               audience: str | None = None,
               tone: str | None = None,
               transcription_language: str | None = None,
               target_languages: list[str] | None = None) -> str:
    from renderer.localization import validate_target_languages, validate_transcription_language
    transcription_language = validate_transcription_language(transcription_language)
    target_languages = validate_target_languages(target_languages)
    validate_clip_config(min_clip_seconds, max_clip_seconds, target_duration_seconds, max_clips)
    if score_weights is not None:
        validate_score_weights(score_weights)
    if audience is not None and audience not in AUDIENCES:
        raise ValueError(f"Unsupported audience: {audience}")
    if tone is not None and tone not in _METADATA_TONES:
        raise ValueError(f"Unsupported tone: {tone}")
    if client_job_id is not None and not _JOB_ID_PATTERN.fullmatch(client_job_id):
        raise ValueError("Client job ID must be 32 lowercase hexadecimal characters")

    job_id = client_job_id or uuid.uuid4().hex
    job_dir = workdir / job_id

    # Serialize same-process retries so an HTTP retry with the same client ID
    # never creates a second workspace or submits a duplicate worker.
    with _JOB_CREATE_LOCK:
        existing = _STORE.get(job_id)
        if existing is not None:
            return job_id

        if job_dir.exists():
            shutil.rmtree(job_dir, ignore_errors=True)
        job_dir.mkdir(parents=True, exist_ok=False)
        try:
            options_tmp = job_dir / "clipforge-options.json.part"
            options_tmp.write_text(json.dumps({
                "clip_prompt": (clip_prompt or "").strip()[:500],
                "aspect_ratio": aspect_ratio,
                "caption_style": caption_style,
                "caption_position": caption_position,
                "audio_cleanup": bool(audio_cleanup),
                "transition": transition,
                "transition_duration": transition_duration,
                "max_source_duration_seconds": max_source_duration_seconds,
                "quota_managed": bool(quota_managed),
                "client_job_id": job_id if client_job_id else None,
                "broll_assets": [
                    {"filename": f"asset-{index:02d}.mp4", "keywords": asset.get("keywords", []),
                     "topics": asset.get("topics", []),
                     "source": str(asset.get("source") or "user-upload")[:80],
                     "license": (str(asset["license"])[:120] if isinstance(asset.get("license"), str) and asset.get("license").strip() else None)}
                    for index, asset in enumerate(broll_assets or [], 1)
                ],
                "target_duration_seconds": target_duration_seconds,
                "min_clip_seconds": min_clip_seconds,
                "max_clip_seconds": max_clip_seconds,
                "max_clips": max_clips,
                "score_weights": score_weights,
                "audience": audience,
                "tone": tone,
                "transcription_language": transcription_language,
                "target_languages": target_languages,
            }), encoding="utf-8")
            os.replace(options_tmp, job_dir / "clipforge-options.json")
            with _EDIT_LOCK:
                active_edits = _count_active_edit_renders(workdir)
                _STORE.create(job_id, f"/download/{job_id}", max(0, _MAX_ACTIVE_JOBS - active_edits))
        except Exception:
            shutil.rmtree(job_dir, ignore_errors=True)
            raise

        try:
            _EXECUTOR.submit(_run_job, job_id, url, job_dir, broll_assets=broll_assets or [],
                             max_source_duration_seconds=max_source_duration_seconds)
        except Exception as exc:
            _STORE.update(job_id, state="FAILED", failure_reason="Worker submission failed",
                          metrics={"progress": 100, "stage": "Worker unavailable"})
            raise RuntimeError("Studio worker is unavailable") from exc

    return job_id

def _set(job_id: str, **values: Any) -> None:
    _STORE.update(job_id, **values)


class _SupabaseRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not is_allowed_supabase_storage_url(newurl):
            raise PipelineError("Source URL redirected outside the allowed Supabase Storage endpoint")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download(url: str, target: Path, max_bytes: int = _MAX_DOWNLOAD_BYTES) -> None:
    if not is_allowed_supabase_storage_url(url):
        source_type = ensure_supported_ingestion_source(url)
        if source_type in {"youtube", "tiktok", "facebook", "instagram"}:
            download_social_video(url, target, max_bytes)
        else:
            download_direct_mp4(url, target, max_bytes)
        return
    request = urllib.request.Request(url, headers={"User-Agent": "ClipForge-Studio/0.2"})
    total = 0
    opener = urllib.request.build_opener(_SupabaseRedirectHandler())
    with opener.open(request, timeout=60) as response, target.open("wb") as output:
        content_length = response.headers.get("Content-Length")
        if content_length and int(content_length) > max_bytes:
            raise PipelineError("Source exceeds configured maximum source size")
        content_type = response.headers.get("Content-Type", "")
        if not (content_type.startswith("video/") or content_type.startswith("application/octet-stream")):
            raise PipelineError(f"Unsupported source content type: {content_type or 'unknown'}")
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise PipelineError("Source exceeds configured maximum source size")
            output.write(chunk)
    if total == 0:
        raise PipelineError("Downloaded source is empty")


def _run_job(job_id: str, url: str | None, job_dir: Path, resume_staged: bool = False,
             clip_prompt: str | None = None, aspect_ratio: str | None = None,
             caption_style: str | None = None, caption_position: str | None = None,
             audio_cleanup: bool | None = None, transition: str | None = None,
             transition_duration: float | None = None,
             broll_assets: list[dict[str, Any]] | None = None,
             max_source_duration_seconds: float | None = None,
             target_duration_seconds: float | None = None,
             min_clip_seconds: float | None = None,
             max_clip_seconds: float | None = None,
             max_clips: int | None = None,
             score_weights: dict[str, Any] | None = None,
             audience: str | None = None,
             tone: str | None = None,
             transcription_language: str | None = None,
             target_languages: list[str] | None = None) -> None:
    source_duration_seconds: float | None = None
    try:
        source = job_dir / "source.media"
        if resume_staged:
            _set(job_id, state="RUNNING", metrics={"progress": 8, "stage": "Resuming staged source"})
            if not source.is_file() or source.stat().st_size == 0:
                raise PipelineError("Staged source is missing; resubmit this job")
        else:
            _set(job_id, state="RUNNING", metrics={"progress": 3, "stage": "Downloading source"})
            if not url:
                raise PipelineError("Source URL is unavailable; resubmit this job")
            partial = job_dir / "source.media.part"
            _download(url, partial)
            os.replace(partial, source)
        if transcription_language is None and target_languages is None:
            # Phase 15 options may need recovery from the options file even
            # when every legacy field was supplied directly.
            try:
                _opt = json.loads((job_dir / "clipforge-options.json").read_text(encoding="utf-8"))
                if isinstance(_opt, dict):
                    transcription_language = _opt.get("transcription_language")
                    target_languages = _opt.get("target_languages") or []
            except (OSError, ValueError):
                pass
        if clip_prompt is None or aspect_ratio is None or caption_style is None or caption_position is None or audio_cleanup is None or transition is None or transition_duration is None or broll_assets is None or max_source_duration_seconds is None or target_duration_seconds is None or min_clip_seconds is None or max_clip_seconds is None or max_clips is None or score_weights is None or audience is None or tone is None:
            options_path = job_dir / "clipforge-options.json"
            if options_path.is_file():
                try:
                    options = json.loads(options_path.read_text(encoding="utf-8"))
                    if clip_prompt is None:
                        clip_prompt = str(options.get("clip_prompt") or "") or None
                    if aspect_ratio is None:
                        aspect_ratio = str(options.get("aspect_ratio") or "9:16")
                    if caption_style is None:
                        caption_style = str(options.get("caption_style") or "karaoke")
                    if caption_position is None:
                        caption_position = str(options.get("caption_position") or "bottom")
                    if audio_cleanup is None:
                        audio_cleanup = bool(options.get("audio_cleanup", True))
                    if transition is None:
                        transition = str(options.get("transition") or "none")
                    if transition_duration is None:
                        transition_duration = float(options.get("transition_duration", 0.5))
                    if max_source_duration_seconds is None:
                        saved_max_duration = options.get("max_source_duration_seconds")
                        max_source_duration_seconds = float(saved_max_duration) if saved_max_duration is not None else None
                    if broll_assets is None:
                        broll_assets = options.get("broll_assets") or []
                    # Missing keys (option files written before Phase 1) default to None.
                    if target_duration_seconds is None:
                        saved_target = options.get("target_duration_seconds")
                        target_duration_seconds = float(saved_target) if saved_target is not None else None
                    if min_clip_seconds is None:
                        saved_min = options.get("min_clip_seconds")
                        min_clip_seconds = float(saved_min) if saved_min is not None else None
                    if max_clip_seconds is None:
                        saved_max_clip = options.get("max_clip_seconds")
                        max_clip_seconds = float(saved_max_clip) if saved_max_clip is not None else None
                    if max_clips is None:
                        saved_max_clips = options.get("max_clips")
                        max_clips = int(saved_max_clips) if saved_max_clips is not None else None
                    if score_weights is None:
                        saved_weights = options.get("score_weights")
                        score_weights = saved_weights if isinstance(saved_weights, dict) else None
                    if audience is None:
                        saved_audience = options.get("audience")
                        audience = saved_audience if saved_audience in AUDIENCES else None
                    if tone is None:
                        saved_tone = options.get("tone")
                        tone = saved_tone if saved_tone in _METADATA_TONES else None
                    if transcription_language is None:
                        transcription_language = options.get("transcription_language")
                    if target_languages is None:
                        target_languages = options.get("target_languages") or []
                except (OSError, ValueError, TypeError):
                    clip_prompt = None
                    target_duration_seconds = min_clip_seconds = max_clip_seconds = None
                    max_clips = None
                    score_weights = None
                    audience = None
                    tone = None
        aspect_ratio = aspect_ratio or "9:16"
        caption_style = caption_style or "karaoke"
        caption_position = caption_position or "bottom"
        audio_cleanup = True if audio_cleanup is None else bool(audio_cleanup)
        transition = transition or "none"
        transition_duration = 0.5 if transition_duration is None else float(transition_duration)
        try:
            validate_clip_config(min_clip_seconds, max_clip_seconds, target_duration_seconds, max_clips)
            if score_weights is not None:
                validate_score_weights(score_weights)
            if audience is not None and audience not in AUDIENCES:
                raise ValueError(f"Unsupported audience: {audience}")
            if tone is not None and tone not in _METADATA_TONES:
                raise ValueError(f"Unsupported tone: {tone}")
            from renderer.localization import validate_target_languages as _vtl, validate_transcription_language as _vtl2
            transcription_language = _vtl2(transcription_language)
            target_languages = _vtl(target_languages)
        except ValueError as exc:
            raise PipelineError(str(exc)) from exc
        broll_assets = broll_assets or []
        staged_broll: list[dict[str, Any]] = []
        if broll_assets:
            broll_dir = job_dir / "broll"
            broll_dir.mkdir(parents=True, exist_ok=True)
            total_broll_bytes = 0
            for asset_index, asset in enumerate(broll_assets[:3], 1):
                target = broll_dir / f"asset-{asset_index:02d}.mp4"
                if not target.is_file() or target.stat().st_size == 0:
                    asset_url = asset.get("url")
                    if not asset_url:
                        raise PipelineError("A B-roll file was not fully staged before worker recovery; resubmit this job")
                    partial = target.with_suffix(".part")
                    _download(str(asset_url), partial, 50_000_000)
                    if partial.stat().st_size > 50_000_000:
                        partial.unlink(missing_ok=True)
                        raise PipelineError("Each B-roll asset must be 50MB or smaller")
                    os.replace(partial, target)
                total_broll_bytes += target.stat().st_size
                if total_broll_bytes > 100_000_000:
                    raise PipelineError("Combined B-roll assets must be 100MB or smaller")
                asset_media = probe_media(target)
                if not any(stream.get("codec_type") == "video" for stream in asset_media.get("streams", [])):
                    raise PipelineError("B-roll assets must contain a video stream")
                staged_broll.append({"path": str(target), "keywords": asset.get("keywords", []),
                                     "topics": asset.get("topics", []),
                                     "source": asset.get("source") or "user-upload",
                                     "license": asset.get("license"),
                                     "duration": float(asset_media.get("format", {}).get("duration", 0))})
        media = probe_media(source)
        probed_duration_seconds = float(media.get("format", {}).get("duration", 0))
        if not math.isfinite(probed_duration_seconds) or probed_duration_seconds <= 0:
            raise PipelineError("Source media has no valid finite positive duration")
        source_duration_seconds = probed_duration_seconds
        if max_source_duration_seconds is not None:
            if not math.isfinite(max_source_duration_seconds) or max_source_duration_seconds <= 0:
                raise PipelineError("Reserved source-duration ceiling is invalid")
            if source_duration_seconds > max_source_duration_seconds:
                raise PipelineError("Source duration exceeds the remaining plan allocation; upgrade your plan or use a shorter source")
        if _MAX_SOURCE_DURATION_SECONDS > 0 and source_duration_seconds > _MAX_SOURCE_DURATION_SECONDS:
            raise PipelineError("Source duration exceeds the configured maximum source duration")
        _set(job_id, metrics={"progress": 12, "stage": "Validating media", "source_duration_seconds": source_duration_seconds})
        clips_dir = job_dir / "clips"
        import shutil
        shutil.rmtree(clips_dir, ignore_errors=True)
        clips_dir.mkdir(parents=True, exist_ok=True)
        results = analyze_and_extract(source, clips_dir, media, progress=lambda p, s: _set(
            job_id, metrics={"progress": p, "stage": s, "source_duration_seconds": source_duration_seconds}
        ), clip_prompt=clip_prompt, aspect_ratio=aspect_ratio,
            caption_style=caption_style, caption_position=caption_position, audio_cleanup=audio_cleanup,
            transition=transition, transition_duration=transition_duration,
            broll_assets=staged_broll, score_weights=score_weights,
            target_duration_seconds=target_duration_seconds,
            min_clip_seconds=min_clip_seconds, max_clip_seconds=max_clip_seconds,
            max_clips=max_clips, audience=audience, tone=tone,
            transcription_language=transcription_language, target_languages=target_languages)
        if not results:
            raise PipelineError("No suitable speech-led clips were found in this source")
        _set(job_id, metrics={"progress": 92, "stage": "Packaging clips"})
        archive = job_dir / "clips.zip"
        ai_intelligence: dict[str, Any] = {}
        ai_analysis_path = clips_dir / "ai-analysis.json"
        if ai_analysis_path.is_file():
            try:
                loaded_ai = json.loads(ai_analysis_path.read_text(encoding="utf-8"))
                if isinstance(loaded_ai, dict):
                    ai_intelligence = loaded_ai
            except (OSError, ValueError):
                ai_intelligence = {}
        manifest = {
            "job_id": job_id,
            "source_duration_seconds": source_duration_seconds,
            "clips": [{k: v for k, v in item.items() if k != "path"} for item in results],
            "analysis": {"transcription": "WhisperX", "scene_detection": "PySceneDetect",
                         "auto_editor_silence_analysis": all(
                             x["silence_analysis"] == "Auto-Editor" for x in results
                         ), "selection": "explainable 0-100 heuristic score: speech density, hook strength, emotional intensity, information value, context completeness, standalone context, ending strength, scene alignment, audio activity, duration suitability, and optional prompt relevance",
                         "clip_prompt": clip_prompt or None, "aspect_ratio": aspect_ratio,
                         "scoring": {"disclaimer": SCORE_DISCLAIMER,
                                     "weights": normalized_weights(load_score_weights(score_weights)),
                                     "clip_config": {**{k: getattr(resolve_selection_config(source_duration_seconds, min_clip_seconds, max_clip_seconds, target_duration_seconds, max_clips), k) for k in ("min_seconds", "max_seconds", "target_seconds", "max_clips")}}},
                         "source_language": ((ai_intelligence.get("source_language")) if isinstance(ai_intelligence, dict) else None),
                         "transcription_language": transcription_language,
                         "target_languages": list(target_languages or []),
                         "caption_style": caption_style, "caption_position": caption_position,
                         "audio_cleanup": "FFmpeg high-pass/low-pass filtering, spectral denoise and loudness normalization" if audio_cleanup else "disabled",
                         "rendering": "Remotion captions and FFmpeg encoding",
                         "intelligence": ai_intelligence},
        }
        manifest_json = json.dumps(manifest, indent=2)
        (job_dir / "clipforge_manifest.json").write_text(manifest_json, encoding="utf-8")
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            for item in results:
                bundle.write(item["path"], arcname=Path(item["path"]).name)
            bundle.writestr("clipforge_manifest.json", manifest_json)
        if not archive.is_file() or archive.stat().st_size == 0:
            raise PipelineError("Generated clip archive is empty or missing")
        _STORE.update(job_id, artifact_path=archive, state="COMPLETED",
                      metrics={"progress": 100, "stage": "Clips ready", "source_duration_seconds": source_duration_seconds})
        logger.info("job_completed job_id=%s clips=%s source_duration_seconds=%s",
                    job_id, len(results), source_duration_seconds)
    except Exception as exc:
        logger.error("job_failed job_id=%s category=%s error=%s",
                     job_id, classify_failure(str(exc)), str(exc)[:200])
        _set(job_id, state="FAILED", failure_reason=str(exc)[:1000],
             metrics={"progress": 100, "stage": "Processing failed", **({"source_duration_seconds": source_duration_seconds} if source_duration_seconds is not None else {})})



def _edit_state_path(job_dir: Path, edit_id: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{32}", edit_id):
        raise ValueError("Invalid edit ID")
    path = (job_dir / "edits" / edit_id / "edit.json").resolve()
    path.relative_to(job_dir.resolve())
    return path


def _write_edit_state(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".json.part")
    partial.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(partial, path)


class _RejectRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _stage_brand_logo(signed_url: str, output: Path) -> None:
    """Fetch, decode and re-encode a short-lived private raster logo; never persist its signed URL."""
    if not is_allowed_brand_logo_url(signed_url):
        raise ValueError("Brand logo URL is not an allowed private Storage signed URL")
    request = urllib.request.Request(
        signed_url,
        headers={"Accept": "image/png,image/jpeg,image/webp", "User-Agent": "ClipForge-Studio/1.0"},
    )
    try:
        opener = urllib.request.build_opener(_RejectRedirects())
        with opener.open(request, timeout=20) as response:
            if response.getcode() != 200:
                raise ValueError("Private Brand Kit logo retrieval failed")
            content_type = response.headers.get_content_type()
            if content_type not in {"image/png", "image/jpeg", "image/webp"}:
                raise ValueError("Brand logo must be PNG, JPEG, or WebP")
            declared_length = response.headers.get("Content-Length")
            if declared_length and int(declared_length) > 5 * 1024 * 1024:
                raise ValueError("Brand logo exceeds the 5 MB limit")
            payload = response.read(5 * 1024 * 1024 + 1)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("Could not retrieve the private Brand Kit logo") from exc
    if not payload or len(payload) > 5 * 1024 * 1024:
        raise ValueError("Brand logo must be between 1 byte and 5 MB")

    try:
        from PIL import Image

        with Image.open(BytesIO(payload)) as image:
            if image.format not in {"PNG", "JPEG", "WEBP"}:
                raise ValueError("Brand logo must be PNG, JPEG, or WebP")
            width, height = image.size
            if width < 1 or height < 1 or width > 4096 or height > 4096 or width * height > 16_777_216:
                raise ValueError("Brand logo dimensions must not exceed 4096 × 4096 pixels")
            image.load()
            sanitized = image.convert("RGBA")
            output.parent.mkdir(parents=True, exist_ok=True)
            sanitized.save(output, format="PNG", optimize=True)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("Brand logo image could not be decoded safely") from exc


_MUSIC_SUFFIXES = {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac",
                   ".wav": "audio/wav", ".ogg": "audio/ogg"}
_MAX_MUSIC_BYTES = 25 * 1024 * 1024


def _stage_music(signed_url: str, output: Path) -> Path:
    """Fetch a short-lived private audio URL into the edit dir; never persist the URL."""
    if not is_allowed_supabase_storage_url(signed_url):
        raise ValueError("Background music URL is not an allowed private Storage signed URL")
    parsed_suffix = Path(urllib.request.urlparse(signed_url).path).suffix.lower()
    if parsed_suffix not in _MUSIC_SUFFIXES:
        raise ValueError("Background music must be MP3, M4A, AAC, WAV, or OGG")
    request = urllib.request.Request(
        signed_url, headers={"Accept": "audio/*,application/octet-stream", "User-Agent": "ClipForge-Studio/1.0"})
    try:
        opener = urllib.request.build_opener(_RejectRedirects())
        with opener.open(request, timeout=30) as response:
            if response.getcode() != 200:
                raise ValueError("Background music retrieval failed")
            declared = response.headers.get("Content-Length")
            if declared and int(declared) > _MAX_MUSIC_BYTES:
                raise ValueError("Background music exceeds the 25 MB limit")
            payload = response.read(_MAX_MUSIC_BYTES + 1)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("Could not retrieve the background music file") from exc
    if not payload or len(payload) > _MAX_MUSIC_BYTES:
        raise ValueError("Background music must be between 1 byte and 25 MB")
    output.parent.mkdir(parents=True, exist_ok=True)
    staged = output.with_suffix(parsed_suffix)
    staged.write_bytes(payload)
    try:
        media = probe_media(staged)
    except Exception as exc:
        staged.unlink(missing_ok=True)
        raise ValueError("Background music file could not be validated as media") from exc
    if not any(stream.get("codec_type") == "audio" for stream in media.get("streams", [])):
        staged.unlink(missing_ok=True)
        raise ValueError("Background music file has no audio stream")
    return staged


def _sanitize_generated_image(data: bytes) -> bytes:
    """Decode provider image bytes and re-encode as PNG; reject anything else."""
    if not data or len(data) > 10 * 1024 * 1024:
        raise ValueError("Generated image is empty or exceeds 10 MB")
    try:
        from PIL import Image
        with Image.open(BytesIO(data)) as image:
            if image.format not in {"PNG", "JPEG", "WEBP"}:
                raise ValueError("Generated image must be PNG, JPEG, or WebP")
            width, height = image.size
            if width < 1 or height < 1 or width > 4096 or height > 4096 or width * height > 16_777_216:
                raise ValueError("Generated image dimensions are out of range")
            image.load()
            buffer = BytesIO()
            image.convert("RGB").save(buffer, format="PNG", optimize=True)
            return buffer.getvalue()
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("Generated image could not be decoded safely") from exc


def _generated_dir(job_dir: Path) -> Path:
    directory = job_dir / "generated"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _generated_visual_records(job_id: str, job_dir: Path) -> list[dict[str, Any]]:
    directory = job_dir / "generated"
    if not directory.is_dir():
        return []
    records: list[dict[str, Any]] = []
    for sidecar in sorted(directory.glob("visual-*.json")):
        try:
            record = json.loads(sidecar.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and isinstance(record.get("visual_index"), int):
            records.append(record)
    return sorted(records, key=lambda r: r["visual_index"])


def _generated_visual_file(job_id: str, job_dir: Path, visual_index: int) -> Path:
    for suffix in (".png", ".jpg", ".jpeg", ".webp"):
        candidate = (job_dir / "generated" / f"visual-{visual_index:02d}{suffix}").resolve()
        candidate.relative_to(job_dir.resolve())
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("Generated visual is unavailable")


def _load_manifest_clip(job_id: str, filename: str, workdir: Path) -> tuple[Path, dict[str, Any], dict[str, Any]]:
    if not re.fullmatch(r"[a-f0-9]{32}", job_id or "") or not re.fullmatch(r"clip-[0-9]{2}\.mp4", filename or ""):
        raise ValueError("Invalid clip reference")
    job_dir = (workdir / job_id).resolve()
    job_dir.relative_to(Path(workdir).resolve())
    manifest_path = job_dir / "clipforge_manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError("Clip manifest is unavailable")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    clip = next((item for item in manifest.get("clips", []) if item.get("name") == filename), None)
    if clip is None:
        raise FileNotFoundError("Clip is not part of this job")
    return job_dir, manifest, clip


def suggest_production(job_id: str, filename: str) -> dict[str, Any]:
    """Contextual B-roll + pause-cut suggestions for a completed clip."""
    job_dir, manifest, clip = _load_manifest_clip(job_id, filename, _WORKDIR)
    assets: list[dict[str, Any]] = []
    options_path = job_dir / "clipforge-options.json"
    if options_path.is_file():
        try:
            options = json.loads(options_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            options = {}
        for index, asset in enumerate(options.get("broll_assets", [])):
            asset_path = job_dir / "broll" / str(asset.get("filename") or f"asset-{index + 1:02d}.mp4")
            assets.append({
                "asset_index": index,
                "keywords": asset.get("keywords", []),
                "topics": asset.get("topics", []),
                "source": asset.get("source") or "user-upload",
                "license": asset.get("license"),
                "duration": _broll_asset_duration(asset_path) or 0.0,
            })
    captions = clip.get("captions") or []
    topics = ((clip.get("intelligence") or {}).get("topics") or [])
    result = suggest_broll_with_reasons(
        captions, assets, topics=topics, duration=float(clip.get("duration", 0) or 0))
    pause_cuts = compute_pause_cuts(captions, 0.0, float(clip.get("duration", 0) or 0))
    return {
        "job_id": job_id,
        "filename": filename,
        "topics": topics,
        "suggestions": result["suggestions"],
        "skipped": result["skipped"],
        "pause_cuts": pause_cuts,
        "pause_seconds_removable": round(sum(c["removed_seconds"] for c in pause_cuts), 3),
        "callout_text_suggestion": suggest_callout_text(
            clip.get("intelligence"), clip.get("generated_metadata")),
    }


def generate_visual(job_id: str, filename: str, *, prompt: str | None = None,
                    moment_seconds: float | None = None, style: str | None = None) -> dict[str, Any]:
    """Generate one supporting visual for a clip moment (env-gated provider)."""
    from renderer.orchestration import Orchestrator
    job_dir, _manifest, clip = _load_manifest_clip(job_id, filename, _WORKDIR)
    orchestrator = Orchestrator(cache_dir=job_dir / "clips" / "ai-cache")
    if not orchestrator.image_configured:
        raise RuntimeError("AI image generation is not configured on this deployment")
    try:
        max_per_job = max(0, int(os.getenv("CLIPFORGE_GENERATED_VISUALS_MAX_PER_JOB", "3")))
    except ValueError:
        max_per_job = 3
    records = _generated_visual_records(job_id, job_dir)
    if len(records) >= max_per_job:
        raise ValueError(f"Generated visual limit reached for this job ({max_per_job} per job)")
    captions = clip.get("captions") or []
    moment = float(moment_seconds) if moment_seconds is not None else 0.0
    context = ""
    for caption in captions:
        if float(caption.get("start", 0)) <= moment < float(caption.get("end", 0)):
            context = str(caption.get("text", ""))
            break
    if not context and captions:
        context = str(captions[0].get("text", ""))
    if not context:
        context = str(clip.get("transcript") or "")[:300]
    style_text = " ".join(str(style).split())[:120] if style else ""
    user_prompt = " ".join(str(prompt).split())[:1000] if prompt else ""
    full_prompt = user_prompt or f"Supporting visual for a video moment discussing: {context[:300]}"
    if style_text:
        full_prompt = f"{full_prompt} Style: {style_text}"
    image_bytes, meta = orchestrator.generate_image(full_prompt)
    sanitized = _sanitize_generated_image(image_bytes)
    visual_index = (max((r["visual_index"] for r in records), default=-1) + 1)
    directory = _generated_dir(job_dir)
    target = directory / f"visual-{visual_index:02d}.png"
    target.write_bytes(sanitized)
    record = {
        "visual_index": visual_index,
        "filename": target.name,
        "job_id": job_id,
        "clip_name": filename,
        "moment_seconds": round(moment, 3),
        "prompt": full_prompt,
        "style": style_text or None,
        "context_excerpt": " ".join(context.split())[:300],
        "provider": meta.get("provider"),
        "model": meta.get("model"),
        "cost_usd": meta.get("cost_usd"),
        "source": "ai-generated",
        "license": "AI-generated via the configured provider; verify provider terms before commercial use",
        "created_at": time.time(),
    }
    (directory / f"visual-{visual_index:02d}.json").write_text(
        json.dumps(record, indent=2), encoding="utf-8")
    return {"visual_index": visual_index, "filename": target.name, "metadata": record,
            "model_usage": orchestrator.ledger_summary()}


def list_generated_visuals(job_id: str) -> list[dict[str, Any]]:
    if not re.fullmatch(r"[a-f0-9]{32}", job_id or ""):
        raise ValueError("Invalid job ID")
    job_dir = (_WORKDIR / job_id).resolve()
    job_dir.relative_to(_WORKDIR)
    return _generated_visual_records(job_id, job_dir)


def generated_visual_file(job_id: str, visual_index: int) -> Path:
    if not re.fullmatch(r"[a-f0-9]{32}", job_id or "") or not isinstance(visual_index, int) or visual_index < 0:
        raise ValueError("Invalid generated visual reference")
    job_dir = (_WORKDIR / job_id).resolve()
    job_dir.relative_to(_WORKDIR)
    return _generated_visual_file(job_id, job_dir, visual_index)


def _broll_asset_duration(path: Path) -> float | None:
    """Probed B-roll asset duration, or None when probing is unavailable."""
    try:
        media = probe_media(path)
    except Exception:
        return None
    duration = float(media.get("format", {}).get("duration", 0) or 0)
    return duration if duration > 0 else None


def create_clip_edit(job_id: str, filename: str, workdir: Path, settings: dict[str, Any]) -> dict[str, Any]:
    if not re.fullmatch(r"[a-f0-9]{32}", job_id) or not re.fullmatch(r"clip-[0-9]{2}\.mp4", filename):
        raise ValueError("Invalid clip reference")
    job = get_job(job_id)
    if not job or job.get("state") != "COMPLETED":
        raise ValueError("A completed Studio job is required")
    job_dir = (workdir / job_id).resolve()
    job_dir.relative_to(workdir.resolve())
    manifest_path = job_dir / "clipforge_manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError("Clip manifest is unavailable")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    clip = next((item for item in manifest.get("clips", []) if item.get("name") == filename), None)
    if not clip:
        raise FileNotFoundError("Clip is not part of this job")
    source_relative = clip.get("editor_source")
    if not isinstance(source_relative, str) or not source_relative:
        raise ValueError("This clip does not have an editable source. Reprocess the original job.")
    source = (job_dir / "clips" / source_relative).resolve()
    source.relative_to(job_dir.resolve())
    if not source.is_file():
        raise FileNotFoundError("Editable source media has expired. Reprocess the original job.")
    duration = float(clip.get("duration", 0))
    trim_start = float(settings["trim_start"])
    trim_end = float(settings["trim_end"])
    if duration <= 0 or trim_start < 0 or trim_end <= trim_start or trim_end > duration:
        raise ValueError("Trim range must be inside the source clip and at least 0.25 seconds long")
    if trim_end - trim_start < 0.25:
        raise ValueError("Edited clips must be at least 0.25 seconds long")
    captions = settings.get("captions", [])
    if len(captions) > 300:
        raise ValueError("A maximum of 300 caption words is allowed")
    for caption in captions:
        start, end = float(caption["start"]), float(caption["end"])
        if not str(caption.get("text", "")).strip():
            raise ValueError("Caption text cannot be blank")
        if start < 0 or end <= start or end > duration:
            raise ValueError("Caption timestamps must fall within the original clip")
    settings["captions"] = sorted(captions, key=lambda item: (float(item["start"]), float(item["end"])))
    # Phase 7 production settings (preset fills defaults before the legacy
    # caption/transition/audio validations below read those fields).
    validate_production_settings(settings, trim_end - trim_start)
    music_url = settings.pop("music_url", None)
    if music_url is not None and (not isinstance(music_url, str) or not is_allowed_supabase_storage_url(music_url)):
        raise ValueError("Background music must use a short-lived signed URL from private ClipForge storage")
    settings["music_filename"] = None
    if settings.get("remove_pauses"):
        cuts = compute_pause_cuts(settings["captions"], trim_start, trim_end)
        removed = sum(float(c.get("removed_seconds", 0)) for c in cuts)
        if removed >= (trim_end - trim_start) - 0.25:
            raise ValueError("Pause removal would leave less than 0.25 seconds of clip content")
        settings["pause_cuts"] = cuts
    else:
        settings.setdefault("pause_cuts", [])
    if settings.get("generated_placements") is not None:
        placements_in = settings["generated_placements"]
        if not isinstance(placements_in, list) or len(placements_in) > 8:
            raise ValueError("generated_placements must be a list of at most 8 items")
        normalized: list[dict[str, Any]] = []
        for item in placements_in:
            if not isinstance(item, dict):
                raise ValueError("Each generated placement must be an object")
            vindex = item.get("visual_index")
            if isinstance(vindex, bool) or not isinstance(vindex, int) or vindex < 0:
                raise ValueError("Generated placement visual_index must be a non-negative integer")
            try:
                _generated_visual_file(job_id, job_dir, vindex)
            except FileNotFoundError:
                raise ValueError(f"Generated visual {vindex} is not available for this job") from None
            pstart, pend = item.get("start"), item.get("end")
            if isinstance(pstart, bool) or isinstance(pend, bool) or not isinstance(pstart, (int, float)) or not isinstance(pend, (int, float)):
                raise ValueError("Generated placement start/end must be numbers")
            pstart_f, pend_f = float(pstart), float(pend)
            if pstart_f < 0 or pend_f <= pstart_f or pend_f > (trim_end - trim_start) + 1e-6:
                raise ValueError("Generated placement must fall inside the trimmed clip")
            normalized.append({"visual_index": vindex, "start": round(pstart_f, 3), "end": round(pend_f, 3)})
        normalized.sort(key=lambda x: x["start"])
        for prev, cur in zip(normalized, normalized[1:]):
            if cur["start"] < prev["end"]:
                raise ValueError("Generated placements must not overlap")
        settings["generated_placements"] = normalized
    logo_url = settings.pop("brand_logo_url", None)
    if logo_url is not None and (not isinstance(logo_url, str) or not is_allowed_brand_logo_url(logo_url)):
        raise ValueError("Brand logo must use a short-lived signed URL from the private ClipForge brand-assets bucket")
    settings["brand_logo_filename"] = "brand-logo.png" if logo_url else None
    settings.setdefault("brand_primary_color", "#080b12")
    settings.setdefault("brand_accent_color", "#FDE047")
    settings.setdefault("brand_font_family", "Arial")
    for key in ("brand_primary_color", "brand_accent_color"):
        if not isinstance(settings[key], str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", settings[key]):
            raise ValueError(f"{key} must be a six-digit HEX color")
    if settings["brand_font_family"] not in {"Arial", "Inter", "Georgia", "Verdana", "Impact"}:
        raise ValueError("Unsupported brand font family")
    validate_export_preset_for_edit(settings.get("export_preset"), settings.get("aspect_ratio", "9:16"))
    settings["export_preset"] = settings.get("export_preset") or None
    # Phase 2 render settings: additive and validated; omitted values keep
    # the pre-Phase-2 behaviour (auto reframing with manifest fallback,
    # template captions, legacy audio handling, manifest B-roll).
    reframing_mode = settings.get("reframing_mode") or "auto"
    if reframing_mode not in {"auto", "center", "manual"}:
        raise ValueError("reframing_mode must be auto, center, or manual")
    settings["reframing_mode"] = reframing_mode
    for key in ("reframing_focus_x", "reframing_focus_y"):
        value = settings.get(key)
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0.0 <= float(value) <= 1.0:
                raise ValueError(f"{key} must be between 0 and 1")
            settings[key] = float(value)
    if reframing_mode == "manual" and (
            settings.get("reframing_focus_x") is None or settings.get("reframing_focus_y") is None):
        raise ValueError("Manual reframing requires reframing_focus_x and reframing_focus_y")
    font_scale, caption_text_color, caption_background_color = validate_caption_settings(
        settings.get("caption_font_scale"), settings.get("caption_text_color"),
        settings.get("caption_background_color"))
    settings["caption_font_scale"] = font_scale
    if caption_text_color is not None:
        settings["caption_text_color"] = caption_text_color
    if caption_background_color is not None:
        settings["caption_background_color"] = caption_background_color
    audio_cleanup_setting = settings.get("audio_cleanup")
    if audio_cleanup_setting is not None and not isinstance(audio_cleanup_setting, bool):
        raise ValueError("audio_cleanup must be true, false, or null")
    loudness_target = settings.get("audio_loudness_target")
    if loudness_target is None:
        loudness_target = -16.0
    build_audio_filters(loudness_target, True)  # validates the loudness range
    settings["audio_loudness_target"] = float(loudness_target)
    noise_reduction = settings.get("audio_noise_reduction")
    if noise_reduction is None:
        noise_reduction = True
    if not isinstance(noise_reduction, bool):
        raise ValueError("audio_noise_reduction must be true or false")
    settings["audio_noise_reduction"] = noise_reduction
    settings["transition_duration"] = validate_transition_options(
        settings.get("transition", "none"), settings.get("transition_duration", 0.5),
        trim_end - trim_start)
    if settings.get("broll_placements") is not None:
        asset_durations: dict[int, float | None] = {}
        for item in settings["broll_placements"]:
            if not isinstance(item, dict):
                raise ValueError("Each B-roll placement must be an object")
            asset_index = item.get("asset_index")
            if isinstance(asset_index, bool) or not isinstance(asset_index, int) or asset_index < 0:
                raise ValueError("B-roll asset_index must be a non-negative integer")
            asset_path = (job_dir / "broll" / f"asset-{asset_index + 1:02d}.mp4").resolve()
            asset_path.relative_to(job_dir.resolve())
            if not asset_path.is_file():
                raise ValueError(f"B-roll asset {asset_index + 1} is not available for this job")
            asset_durations[asset_index] = _broll_asset_duration(asset_path)
        settings["broll_placements"] = validate_broll_placements(
            settings["broll_placements"], trim_end - trim_start, asset_durations)
    edits_root = job_dir / "edits"
    if edits_root.exists() and sum(1 for item in edits_root.iterdir() if item.is_dir()) >= 20:
        raise ValueError("This job has reached its 20 saved edit versions limit")
    edit_id = uuid.uuid4().hex
    if logo_url:
        try:
            _stage_brand_logo(logo_url, edits_root / edit_id / "brand-logo.png")
        except Exception:
            shutil.rmtree(edits_root / edit_id, ignore_errors=True)
            raise
    if music_url:
        try:
            staged_music = _stage_music(music_url, edits_root / edit_id / "music")
            settings["music_filename"] = staged_music.name
        except Exception:
            shutil.rmtree(edits_root / edit_id, ignore_errors=True)
            raise
    state = {
        "edit_id": edit_id,
        "job_id": job_id,
        "clip_name": filename,
        "state": "SAVED",
        "failure_reason": None,
        "created_at": time.time(),
        "updated_at": time.time(),
        "settings": settings,
    }
    _write_edit_state(_edit_state_path(job_dir, edit_id), state)
    _STORE.touch(job_id)
    return state


def get_clip_edit(job_id: str, edit_id: str, workdir: Path) -> dict[str, Any] | None:
    job_dir = (workdir / job_id).resolve()
    try:
        job_dir.relative_to(workdir.resolve())
        path = _edit_state_path(job_dir, edit_id)
    except (ValueError, OSError):
        return None
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def list_clip_edits(job_id: str, workdir: Path) -> list[dict[str, Any]]:
    job_dir = (workdir / job_id).resolve()
    job_dir.relative_to(workdir.resolve())
    edits_root = job_dir / "edits"
    if not edits_root.is_dir():
        return []
    edits = []
    for path in edits_root.glob("*/edit.json"):
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            edits.append(state)
        except (OSError, ValueError):
            continue
    return sorted(edits, key=lambda item: float(item.get("created_at", 0)), reverse=True)


def render_clip_edit(job_id: str, edit_id: str, workdir: Path) -> dict[str, Any]:
    job_dir = (workdir / job_id).resolve()
    job_dir.relative_to(workdir.resolve())
    with _EDIT_LOCK:
        state = get_clip_edit(job_id, edit_id, workdir)
        if not state:
            raise FileNotFoundError("Saved edit not found")
        if state.get("state") in {"QUEUED", "RUNNING"}:
            return state
        active_edits = 0
        for saved_path in (job_dir / "edits").glob("*/edit.json"):
            try:
                saved_state = json.loads(saved_path.read_text(encoding="utf-8"))
                active_edits += saved_state.get("state") in {"QUEUED", "RUNNING"}
            except (OSError, ValueError):
                continue
        if active_edits >= 3:
            raise RuntimeError("This job already has three edits queued or rendering")
        global_active_edits = _count_active_edit_renders(workdir)
        if global_active_edits >= _MAX_RENDER_CONCURRENCY:
            raise RuntimeError("Studio render concurrency limit reached; retry when a render finishes")
        if _STORE.count_active() + global_active_edits >= _MAX_ACTIVE_JOBS:
            raise RuntimeError("Studio render queue is full; retry when another job finishes")
        state["state"] = "QUEUED"
        state["failure_reason"] = None
        state["updated_at"] = time.time()
        _write_edit_state(_edit_state_path(job_dir, edit_id), state)
        _STORE.touch(job_id)
        try:
            _EXECUTOR.submit(_run_clip_edit, job_id, edit_id, job_dir)
        except Exception as exc:
            state["state"] = "FAILED"
            state["failure_reason"] = "Edit render worker is unavailable"
            state["updated_at"] = time.time()
            _write_edit_state(_edit_state_path(job_dir, edit_id), state)
            raise RuntimeError("Edit render worker is unavailable") from exc
        return state


def _apply_dubbed_audio(rendered: Path, captions: list[dict[str, Any]], duration: float,
                        language: str, voice: str | None, ffmpeg: str, work_dir: Path) -> str:
    """Phase 15: mux stock-voice TTS per caption segment over the render.

    Raises on any failure so the caller can record ``unavailable`` and keep
    the original audio. At most 40 segments are synthesized.
    """
    from renderer.localization import synthesize_speech

    dub_dir = work_dir / "dubbing"
    dub_dir.mkdir(parents=True, exist_ok=True)
    segment_paths: list[Path] = []
    try:
        usable = [c for c in captions if str(c.get("text") or "").strip()][:40]
        if not usable:
            raise PipelineError("No captions available for dubbing")
        for index, caption in enumerate(usable, 1):
            audio = synthesize_speech(str(caption["text"]), language, voice)
            seg_path = dub_dir / f"seg-{index:02d}.mp3"
            seg_path.write_bytes(audio)
            segment_paths.append(seg_path)
        filters: list[str] = []
        labels: list[str] = []
        for index, caption in enumerate(usable, 1):
            delay_ms = int(max(0.0, float(caption.get("start", 0.0))) * 1000)
            label = f"d{index}"
            filters.append(f"[{index}:a]adelay={delay_ms}|{delay_ms},apad,atrim=0:{duration:.3f}[{label}]")
            labels.append(f"[{label}]")
        mix = "".join(labels) + f"amix=inputs={len(usable)}:duration=first:normalize=0[aout]"
        command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(rendered)]
        for seg_path in segment_paths:
            command += ["-i", str(seg_path)]
        command += ["-filter_complex", ";".join(filters + [mix]),
                    "-map", "0:v:0", "-map", "[aout]", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
                    "-t", f"{duration:.3f}", "-movflags", "+faststart", str(work_dir / "dubbed.mp4")]
        proc = subprocess.run(command, capture_output=True, text=True, timeout=900)
        dubbed = work_dir / "dubbed.mp4"
        if proc.returncode or not dubbed.is_file() or dubbed.stat().st_size == 0:
            raise PipelineError("Dubbed audio mux failed: " + (proc.stderr or proc.stdout)[-800:])
        os.replace(dubbed, rendered)
        return "applied"
    finally:
        for seg_path in segment_paths:
            seg_path.unlink(missing_ok=True)
        try:
            dub_dir.rmdir()
        except OSError:
            pass


def _run_clip_edit(job_id: str, edit_id: str, job_dir: Path) -> None:
    state_path = _edit_state_path(job_dir, edit_id)
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["state"] = "RUNNING"
        state["updated_at"] = time.time()
        _write_edit_state(state_path, state)
        manifest = json.loads((job_dir / "clipforge_manifest.json").read_text(encoding="utf-8"))
        clip = next(item for item in manifest.get("clips", []) if item.get("name") == state["clip_name"])
        settings = state["settings"]
        trim_start = float(settings["trim_start"])
        trim_end = float(settings["trim_end"])
        duration = trim_end - trim_start
        source = (job_dir / "clips" / clip["editor_source"]).resolve()
        source.relative_to(job_dir.resolve())
        if not source.is_file():
            raise PipelineError("Editable source media has expired; reprocess the original job")
        # Phase 2: probe the editable source for dimensions/fps; fall back to
        # the manifest values when probing is unavailable.
        source_width = int(clip.get("source_width", 0))
        source_height = int(clip.get("source_height", 0))
        source_fps = 30.0
        try:
            probed = probe_media(source)
            video_stream = next(
                (stream for stream in probed.get("streams", []) if stream.get("codec_type") == "video"),
                None)
            if video_stream is not None:
                source_width = int(video_stream.get("width") or source_width)
                source_height = int(video_stream.get("height") or source_height)
                fps_raw = video_stream.get("avg_frame_rate") or video_stream.get("r_frame_rate")
                if fps_raw:
                    source_fps = float(Fraction(fps_raw))
        except Exception:
            pass
        output_fps = snap_fps(source_fps)
        edit_dir = state_path.parent
        trimmed = edit_dir / "trimmed-source.mp4"
        output = edit_dir / "rendered.mp4"
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise PipelineError("FFmpeg is not installed")
        pause_cuts = list(settings.get("pause_cuts") or [])
        pause_removed = 0.0
        trimmed_ok = False
        if pause_cuts:
            try:
                _trim_with_pause_cuts(source, trimmed, trim_start, trim_end, pause_cuts)
                pause_removed = round(sum(float(c.get("removed_seconds", float(c["end"]) - float(c["start"]))) for c in pause_cuts), 3)
                trimmed_ok = trimmed.is_file() and trimmed.stat().st_size > 0
            except PipelineError:
                trimmed.unlink(missing_ok=True)
                pause_cuts = []
        if not trimmed_ok:
            pause_cuts = []
            pause_removed = 0.0
            proc = subprocess.run(
                [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{trim_start:.3f}",
                 "-i", str(source), "-t", f"{duration:.3f}", "-map", "0:v:0", "-map", "0:a:0?",
                 "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                 "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(trimmed)],
                capture_output=True, text=True, timeout=900,
            )
            if proc.returncode or not trimmed.is_file() or trimmed.stat().st_size == 0:
                raise PipelineError("FFmpeg trim failed: " + (proc.stderr or proc.stdout)[-1200:])
        duration = round(max(0.25, duration - pause_removed), 3)
        in_window = []
        for item in settings.get("captions", []):
            cstart, cend = float(item["start"]), float(item["end"])
            if cend <= trim_start or cstart >= trim_end:
                continue
            in_window.append({"start": max(trim_start, cstart), "end": min(trim_end, cend),
                              "text": str(item["text"]).strip()})
        captions = remap_captions(in_window, pause_cuts, trim_start)
        manifest_focus_original = [
            item for item in clip.get("focus_keyframes", [])
            if trim_start <= float(item.get("time", 0)) <= trim_end]
        manifest_focus = remap_keyframes(manifest_focus_original, pause_cuts, trim_start)
        reframing_mode = settings.get("reframing_mode") or "auto"
        if reframing_mode == "center":
            focus = []
        elif reframing_mode == "manual":
            if settings.get("reframing_focus_x") is None or settings.get("reframing_focus_y") is None:
                raise PipelineError("Manual reframing requires focus coordinates")
            focus = [{
                "time": 0.0,
                "x": float(settings["reframing_focus_x"]),
                "y": float(settings["reframing_focus_y"]),
            }]
        else:
            speech_ranges = [(item["start"], item["end"]) for item in captions]
            focus = _face_focus_keyframes(trimmed, duration, speech_ranges=speech_ranges)
            if not focus:
                focus = manifest_focus
        placements = []
        if settings.get("broll_placements") is not None:
            # Explicit placements are in trimmed-output coordinates and were
            # validated at create time against the staged assets.
            for item in settings["broll_placements"]:
                asset_index = int(item["asset_index"])
                asset_path = (job_dir / "broll" / f"asset-{asset_index + 1:02d}.mp4").resolve()
                asset_path.relative_to(job_dir.resolve())
                if not asset_path.is_file():
                    raise PipelineError(f"B-roll asset {asset_index + 1} is unavailable")
                placements.append({
                    "path": str(asset_path),
                    "start": float(item["start"]),
                    "duration": float(item["end"]) - float(item["start"]),
                    "source_start": float(item.get("source_start", 0.0)),
                    "volume": 0.0 if item.get("muted", True) else float(item.get("volume", 0.0)),
                })
        else:
            for item in clip.get("broll_placements", []):
                original_start = float(item.get("start", 0))
                original_end = original_start + float(item.get("duration", 0))
                overlap_start = max(trim_start, original_start)
                overlap_end = min(trim_end, original_end)
                if overlap_end - overlap_start < 0.25:
                    continue
                asset_index = int(item.get("asset_index", -1))
                asset_path = (job_dir / "broll" / f"asset-{asset_index + 1:02d}.mp4").resolve()
                asset_path.relative_to(job_dir.resolve())
                if asset_path.is_file():
                    placements.append({
                        "path": str(asset_path),
                        "start": overlap_start - trim_start,
                        "duration": overlap_end - overlap_start,
                        "source_start": float(item.get("source_start", 0.0) or 0.0),
                        "volume": float(item.get("volume", 0.0) or 0.0),
                    })
        generated_count = 0
        for item in settings.get("generated_placements") or []:
            try:
                visual_path = _generated_visual_file(job_id, job_dir, int(item["visual_index"]))
            except (FileNotFoundError, KeyError, TypeError, ValueError) as exc:
                raise PipelineError("Generated visual is unavailable") from exc
            placements.append({
                "path": str(visual_path),
                "start": float(item["start"]),
                "duration": float(item["end"]) - float(item["start"]),
                "source_start": 0.0,
                "volume": 0.0,
                "media_type": "image",
            })
            generated_count += 1
        if pause_cuts:
            placements = remap_placements(placements, pause_cuts, trim_start)
        zoom_intensity = float(settings.get("zoom_intensity") or 0.0)
        zoom_segments = zoom_segments_for_captions(captions, zoom_intensity) if zoom_intensity > 0 else []
        callouts: list[dict[str, Any]] = []
        if settings.get("callouts_enabled"):
            callout_text = settings.get("callout_text") or suggest_callout_text(
                clip.get("intelligence"), clip.get("generated_metadata"))
            callouts = callout_windows(callout_text, duration)
        intro_card = None
        if settings.get("brand_intro_text") and float(settings.get("brand_intro_seconds_resolved") or 0) > 0:
            intro_card = {"text": str(settings["brand_intro_text"]),
                          "durationSeconds": float(settings["brand_intro_seconds_resolved"])}
        outro_card = None
        if settings.get("brand_outro_text") and float(settings.get("brand_outro_seconds_resolved") or 0) > 0:
            outro_card = {"text": str(settings["brand_outro_text"]),
                          "durationSeconds": float(settings["brand_outro_seconds_resolved"])}
        render_source = trimmed
        cleaned = edit_dir / "cleaned-source.mp4"
        audio_cleanup_status = "disabled"
        try:
            audio_setting = settings.get("audio_cleanup")
            if audio_setting is None:
                do_audio_cleanup = clip.get("audio_cleanup") == "applied"
            else:
                do_audio_cleanup = bool(audio_setting)
            if do_audio_cleanup:
                loudness = settings.get("audio_loudness_target")
                loudness_target = -16.0 if loudness is None else float(loudness)
                noise_setting = settings.get("audio_noise_reduction")
                noise_reduction = True if noise_setting is None else bool(noise_setting)
                try:
                    render_source = _clean_audio(
                        trimmed, cleaned,
                        loudness_target=loudness_target, noise_reduction=noise_reduction,
                        **({"clarity": True} if settings.get("audio_clarity") else {}))
                    audio_cleanup_status = "applied"
                except PipelineError:
                    cleaned.unlink(missing_ok=True)
                    render_source = trimmed
                    audio_cleanup_status = "fallback_original"
            music_status = "none"
            music_mixed = edit_dir / "music-mixed.mp4"
            if settings.get("music_filename"):
                music_path = (edit_dir / str(settings["music_filename"])).resolve()
                music_path.relative_to(edit_dir.resolve())
                if music_path.is_file():
                    try:
                        render_source = _mix_background_music(
                            render_source, music_mixed, music_path, duration=duration,
                            music_volume=float(settings.get("music_volume", 0.25)),
                            ducking=bool(settings.get("music_ducking", True)),
                            fade_in=float(settings.get("music_fade_in_seconds", 0.5)),
                            fade_out=float(settings.get("music_fade_out_seconds", 0.5)))
                        music_status = "applied"
                    except PipelineError:
                        music_mixed.unlink(missing_ok=True)
                        music_status = "fallback_no_music"
                else:
                    music_status = "fallback_no_music"
            _render_with_remotion(
                render_source, output, duration, captions,
                settings["aspect_ratio"], focus,
                source_width, source_height,
                settings["caption_style"], settings["caption_position"],
                settings["transition"], float(settings["transition_duration"]),
                placements, settings["brand_template"],
                settings["brand_primary_color"], settings["brand_accent_color"], settings["brand_font_family"],
                (edit_dir / "brand-logo.png") if settings.get("brand_logo_filename") == "brand-logo.png" else None,
                output_fps,
                float(settings.get("caption_font_scale") or 1.0),
                settings.get("caption_text_color"),
                settings.get("caption_background_color"),
                True,
                **({"zoom_segments": zoom_segments} if zoom_segments else {}),
                **({"callouts": callouts} if callouts else {}),
                **({"intro_card": intro_card} if intro_card else {}),
                **({"outro_card": outro_card} if outro_card else {}),
            )
        finally:
            trimmed.unlink(missing_ok=True)
            cleaned.unlink(missing_ok=True)
            (edit_dir / "music-mixed.mp4").unlink(missing_ok=True)
        # Phase 15: optional dubbed audio (stock TTS voices only). Any
        # failure keeps the original rendered audio and is recorded.
        dubbing_status = "none"
        if settings.get("dubbing_enabled"):
            try:
                dubbing_status = _apply_dubbed_audio(
                    output, captions, duration,
                    str(settings.get("dubbing_language") or settings.get("subtitle_language") or "en"),
                    settings.get("dubbing_voice"), ffmpeg, edit_dir)
            except Exception as exc:
                dubbing_status = f"unavailable: {str(exc)[:200]}"
                (edit_dir / "dubbed.mp4").unlink(missing_ok=True)
        expected_width, expected_height = ASPECT_DIMENSIONS.get(
            settings.get("aspect_ratio", "9:16"), (1080, 1920))
        state["render"] = {
            "width": expected_width,
            "height": expected_height,
            "fps": output_fps,
            "duration_seconds": round(duration, 3),
            "file_size_bytes": output.stat().st_size if output.is_file() else None,
            "aspect_ratio": settings.get("aspect_ratio", "9:16"),
            "audio_cleanup": audio_cleanup_status,
            "reframing_mode": reframing_mode,
            "editing_preset": settings.get("editing_preset"),
            "pause_seconds_removed": pause_removed,
            "zoom_segments": len(zoom_segments),
            "callouts": len(callouts),
            "music": music_status,
            "generated_placements": generated_count,
            "dubbing": dubbing_status,
            "subtitle_language": settings.get("subtitle_language"),
        }
        preset_id = settings.get("export_preset")
        if preset_id:
            metadata: dict[str, Any] = {
                "width": expected_width,
                "height": expected_height,
                "fps": output_fps,
                "duration_seconds": duration,
                "file_bytes": output.stat().st_size if output.is_file() else None,
            }
            try:
                probed = probe_media(output)
                video = next((s for s in probed.get("streams", []) if s.get("codec_type") == "video"), {})
                if video.get("bit_rate"):
                    metadata["video_bitrate_mbps"] = float(video["bit_rate"]) / 1_000_000
            except Exception:
                pass
            state["export_preset_result"] = validate_render_against_preset(preset_id, metadata)
        state["state"] = "COMPLETED"
        state["failure_reason"] = None
        state["output_filename"] = "rendered.mp4"
        state["updated_at"] = time.time()
        _write_edit_state(state_path, state)
        _STORE.touch(job_id)
    except Exception as exc:
        for temporary_name in ("trimmed-source.mp4", "cleaned-source.mp4", "music-mixed.mp4"):
            (state_path.parent / temporary_name).unlink(missing_ok=True)
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["state"] = "FAILED"
            state["failure_reason"] = str(exc)[:1000]
            state["updated_at"] = time.time()
            _write_edit_state(state_path, state)
            _STORE.touch(job_id)
        except Exception:
            logger.exception("Could not persist failed edit state for job_id=%s edit_id=%s", job_id, edit_id)
        logger.exception("Clip edit render failed job_id=%s edit_id=%s", job_id, edit_id)


def clip_edit_artifact(job_id: str, edit_id: str, workdir: Path) -> Path | None:
    state = get_clip_edit(job_id, edit_id, workdir)
    if not state or state.get("state") != "COMPLETED":
        return None
    path = (_edit_state_path((workdir / job_id).resolve(), edit_id).parent / "rendered.mp4").resolve()
    try:
        path.relative_to((workdir / job_id).resolve())
    except ValueError:
        return None
    return path if path.is_file() else None


def _resume_interrupted_jobs() -> None:
    for job_id in _STORE.recover_interrupted(_WORKDIR):
        job_dir = _WORKDIR / job_id
        try:
            _EXECUTOR.submit(_run_job, job_id, None, job_dir, True)
        except Exception as exc:
            _STORE.update(
                job_id,
                state="FAILED",
                failure_reason=("Automatic recovery could not start: " + str(exc))[:1000],
                metrics={"progress": 100, "stage": "Recovery worker unavailable"},
            )


def _resume_interrupted_edits() -> None:
    """Resume queued edit renders without exceeding the global worker admission limit."""
    available_slots = max(0, _MAX_ACTIVE_JOBS - _STORE.count_active())
    for job_dir in _WORKDIR.iterdir():
        if not job_dir.is_dir() or not re.fullmatch(r"[a-f0-9]{32}", job_dir.name):
            continue
        parent = get_job(job_dir.name)
        if not parent or parent.get("state") != "COMPLETED":
            continue
        for state_path in (job_dir / "edits").glob("*/edit.json"):
            try:
                state = json.loads(state_path.read_text(encoding="utf-8"))
                if state.get("state") not in {"QUEUED", "RUNNING"}:
                    continue
                if available_slots <= 0:
                    raise PipelineError("Render was not resumed because the worker queue is full; retry this export")
                manifest = json.loads((job_dir / "clipforge_manifest.json").read_text(encoding="utf-8"))
                clip = next((item for item in manifest.get("clips", [])
                             if item.get("name") == state.get("clip_name")), None)
                if not clip or not clip.get("editor_source"):
                    raise PipelineError("Saved edit source is unavailable after restart")
                source = (job_dir / "clips" / clip["editor_source"]).resolve()
                source.relative_to(job_dir.resolve())
                if not source.is_file():
                    raise PipelineError("Saved edit source is unavailable after restart")
                state["state"] = "QUEUED"
                state["updated_at"] = time.time()
                _write_edit_state(state_path, state)
                _STORE.touch(job_dir.name)
                _EXECUTOR.submit(_run_clip_edit, job_dir.name, state["edit_id"], job_dir)
                available_slots -= 1
            except Exception as exc:
                try:
                    state = json.loads(state_path.read_text(encoding="utf-8"))
                    state["state"] = "FAILED"
                    state["failure_reason"] = ("Automatic edit recovery failed: " + str(exc))[:1000]
                    state["updated_at"] = time.time()
                    _write_edit_state(state_path, state)
                    _STORE.touch(job_dir.name)
                except Exception:
                    logger.exception("Could not persist failed edit recovery state_path=%s", state_path)
                logger.warning("Could not resume editor render state_path=%s error=%s", state_path, exc)


def _sweep_orphan_workspaces() -> int:
    """Remove job directories with no DB row (crash during creation) past retention."""
    removed = 0
    cutoff = time.time() - _RETENTION_SECONDS
    try:
        entries = list(_WORKDIR.iterdir())
    except OSError:
        return 0
    for entry in entries:
        if not entry.is_dir() or not _JOB_ID_PATTERN.fullmatch(entry.name):
            continue
        if _STORE.get(entry.name) is not None:
            continue
        try:
            if entry.stat().st_mtime > cutoff:
                continue
            shutil.rmtree(entry, ignore_errors=True)
            if not entry.exists():
                removed += 1
        except OSError:
            continue
    return removed


def _cleanup_expired_jobs() -> None:
    while True:
        try:
            stalled = _STORE.fail_stalled(_STALLED_JOB_SECONDS)
            if stalled:
                logger.warning("Marked %s stalled ClipForge job(s) FAILED for manual retry", stalled)
            orphans = _sweep_orphan_workspaces()
            if orphans:
                logger.info("Removed %s orphaned ClipForge workspace(s)", orphans)
            removed = _STORE.cleanup_expired(_WORKDIR, _RETENTION_SECONDS)
            if removed:
                logger.info("Expired %s ClipForge job(s) after retention window", removed)
        except Exception:
            logger.exception("ClipForge job retention cleanup failed")
        time.sleep(_CLEANUP_INTERVAL_SECONDS)


_resume_interrupted_jobs()
_resume_interrupted_edits()
threading.Thread(target=_cleanup_expired_jobs, name="clipforge-retention", daemon=True).start()
