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
from renderer.pipeline import PipelineError, _clean_audio, _face_focus_keyframes, _render_with_remotion, analyze_and_extract, probe_media
from renderer.highlights import SCORE_DISCLAIMER, load_score_weights, normalized_weights, resolve_selection_config, validate_clip_config, validate_score_weights
from renderer.intelligence import AUDIENCES
from renderer.render_config import ASPECT_DIMENSIONS, build_audio_filters, snap_fps, validate_broll_placements, validate_caption_settings, validate_transition_options
from renderer.security import is_allowed_brand_logo_url, is_allowed_supabase_storage_url
from renderer.ingestion import download_direct_mp4, download_social_video, ensure_supported_ingestion_source

_MAX_WORKERS = max(1, int(os.getenv("CLIPFORGE_MAX_WORKERS", "1")))
_MAX_ACTIVE_JOBS = _MAX_WORKERS * 3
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
_STORE = JobStore(_DB_PATH)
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
               tone: str | None = None) -> str:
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
                    {"filename": f"asset-{index:02d}.mp4", "keywords": asset.get("keywords", [])}
                    for index, asset in enumerate(broll_assets or [], 1)
                ],
                "target_duration_seconds": target_duration_seconds,
                "min_clip_seconds": min_clip_seconds,
                "max_clip_seconds": max_clip_seconds,
                "max_clips": max_clips,
                "score_weights": score_weights,
                "audience": audience,
                "tone": tone,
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
             tone: str | None = None) -> None:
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
            max_clips=max_clips, audience=audience, tone=tone)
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
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{trim_start:.3f}",
             "-i", str(source), "-t", f"{duration:.3f}", "-map", "0:v:0", "-map", "0:a:0?",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
             "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(trimmed)],
            capture_output=True, text=True, timeout=900,
        )
        if proc.returncode or not trimmed.is_file() or trimmed.stat().st_size == 0:
            raise PipelineError("FFmpeg trim failed: " + (proc.stderr or proc.stdout)[-1200:])
        captions = []
        for item in settings.get("captions", []):
            start, end = float(item["start"]), float(item["end"])
            if end <= trim_start or start >= trim_end:
                continue
            captions.append({
                "start": round(max(0.0, start - trim_start), 3),
                "end": round(min(trim_end, end) - trim_start, 3),
                "text": str(item["text"]).strip(),
            })
        manifest_focus = []
        for item in clip.get("focus_keyframes", []):
            point_time = float(item.get("time", 0))
            if trim_start <= point_time <= trim_end:
                manifest_focus.append({**item, "time": round(point_time - trim_start, 3)})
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
                        loudness_target=loudness_target, noise_reduction=noise_reduction)
                    audio_cleanup_status = "applied"
                except PipelineError:
                    cleaned.unlink(missing_ok=True)
                    render_source = trimmed
                    audio_cleanup_status = "fallback_original"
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
            )
        finally:
            trimmed.unlink(missing_ok=True)
            cleaned.unlink(missing_ok=True)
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
        for temporary_name in ("trimmed-source.mp4", "cleaned-source.mp4"):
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
