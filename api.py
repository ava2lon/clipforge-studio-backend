from __future__ import annotations

import hmac
import time
from contextlib import asynccontextmanager
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field, HttpUrl, model_validator

from renderer.capabilities import collect_capabilities
from renderer.jobs import (
    clip_edit_artifact, create_clip_edit, create_job, generate_visual, generated_visual_file,
    get_clip_edit, list_clip_edits, list_generated_visuals,
    get_job, job_artifact, regenerate_clip_metadata, render_clip_edit, retry_job, runtime_metrics,
    suggest_production,
)
from renderer.ingestion import SourceAccessRequired, ensure_supported_ingestion_source
from renderer.highlights import validate_clip_config, validate_score_weights
from renderer.intelligence import AUDIENCES
from renderer.orchestration import Orchestrator
from renderer.render_config import validate_broll_placements
from renderer.export_presets import list_export_presets, validate_export_preset_for_edit
from renderer.feedback import DEFAULT_MAX_ADJUSTMENT, DEFAULT_MIN_POSTS_PER_PLATFORM, FeedbackConfig, evaluate_feedback
from renderer.production import list_editing_presets, validate_editing_preset
from renderer.agent import (
    AgentError, approve_workflow, cancel_workflow, create_workflow, delete_memory,
    get_memory, get_workflow, list_workflow_templates, list_workflows, pause_workflow,
    regenerate_workflow_clip_metadata, resume_interrupted_workflows, resume_workflow,
    start_workflow, strategy_recommendations, update_memory, analytics_review,
)
from renderer.security import is_allowed_brand_logo_url, is_allowed_supabase_storage_url
from renderer import predictive as _predictive
from renderer.predictive import PredictiveError
from renderer.developer_platform import developer_capabilities
from renderer.billing import billing_capabilities
from renderer.marketplace import marketplace_capabilities
from renderer.localization import (
    TtsUnavailable, localization_capabilities, normalize_language_code,
    synthesize_speech, validate_target_languages, validate_transcription_language,
)
from renderer.orchestration import TranslationUnavailable
from renderer.observability import (
    RateLimiter, build_ops_status, enterprise_capabilities, log_event,
    sanitise_correlation_id, set_correlation_id, uptime_seconds, validate_runtime_env,
)

APP_VERSION = "0.2.0"
_JOB_ID_PATTERN = re.compile(r"^[a-f0-9]{32}$")
WORKDIR = Path(os.getenv("CLIPFORGE_WORKDIR", "/tmp/clipforge")).resolve()
WORKDIR.mkdir(parents=True, exist_ok=True)
@asynccontextmanager
async def _lifespan(_app: FastAPI):
    for problem in validate_runtime_env():
        log_event("config_warning", detail=problem)
    yield


app = FastAPI(title="ClipForge Studio Backend", version=APP_VERSION, lifespan=_lifespan)


_JOB_SUBMIT_LIMITER = RateLimiter(int(os.getenv("CLIPFORGE_JOB_SUBMIT_RATE_PER_MINUTE", "60") or 60))
_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


@app.middleware("http")
async def _observability_middleware(request: Request, call_next):
    correlation_id = sanitise_correlation_id(request.headers.get("X-Correlation-ID"))
    set_correlation_id(correlation_id)
    started = time.perf_counter()
    if request.method == "POST" and request.url.path in {"/clips", "/agent/workflows"}:
        client_key = request.client.host if request.client else "unknown"
        if not _JOB_SUBMIT_LIMITER.allow(client_key):
            log_event("rate_limited", method=request.method, path=request.url.path)
            return JSONResponse(
                {"detail": "Submission rate limit exceeded; retry shortly."},
                status_code=429,
                headers={**_SECURITY_HEADERS, "X-Correlation-ID": correlation_id, "Retry-After": "60"},
            )
    response = await call_next(request)
    elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
    for key, value in _SECURITY_HEADERS.items():
        response.headers.setdefault(key, value)
    response.headers["X-Correlation-ID"] = correlation_id
    log_event(
        "http_request",
        method=request.method,
        path=request.url.path,
        status=response.status_code,
        duration_ms=elapsed_ms,
    )
    return response



class BrollAssetRequest(BaseModel):
    url: HttpUrl
    keywords: list[str] = Field(default_factory=list, min_length=1, max_length=8)
    topics: list[str] = Field(default_factory=list, max_length=8, description="Optional topics this asset illustrates")
    source: str | None = Field(default=None, max_length=80, description="Asset source label, e.g. user-upload or external")
    license: str | None = Field(default=None, max_length=120, description="Licence/note for external assets; required for external sources")


class ClipRequest(BaseModel):
    media: HttpUrl = Field(..., description="HTTPS Supabase Storage signed URL or public direct MP4 URL")
    clip_prompt: str | None = Field(default=None, max_length=500, description="Optional natural-language topic or moment to find in the source video")
    aspect_ratio: Literal["9:16", "1:1", "16:9"] = Field(default="9:16", description="Rendered output aspect ratio")
    caption_style: Literal["karaoke", "bold", "minimal"] = Field(default="karaoke", description="Caption visual style")
    caption_position: Literal["top", "center", "bottom"] = Field(default="bottom", description="Caption vertical position")
    audio_cleanup: bool = Field(default=True, description="Apply FFmpeg voice cleanup and loudness normalization")
    transition: Literal["none", "fade"] = Field(default="none", description="Fade video and audio at clip boundaries")
    transition_duration: float = Field(default=0.5, ge=0.0, le=1.5, description="Fade duration in seconds; maximum 1.5")
    max_source_duration_seconds: float | None = Field(default=None, gt=0, description="Server-enforced maximum source duration reserved by ClipForge billing")
    client_job_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$", description="Stable ClipForge job ID used to make submission retries idempotent")
    quota_managed: bool = Field(default=False, description="Marks jobs whose retry and billing lifecycle is controlled by ClipForge")
    broll_assets: list[BrollAssetRequest] = Field(default_factory=list, max_length=3)
    # Phase 1 additive selection controls; omitted values keep prior behaviour.
    target_duration_seconds: float | None = Field(default=None, gt=0, le=600, description="Optional preferred clip duration in seconds")
    min_clip_seconds: float | None = Field(default=None, gt=0, le=600, description="Optional minimum clip duration in seconds")
    max_clip_seconds: float | None = Field(default=None, gt=0, le=600, description="Optional maximum clip duration in seconds")
    max_clips: int | None = Field(default=None, ge=1, le=20, description="Optional maximum number of clips to return")
    score_weights: dict[str, float] | None = Field(default=None, description="Optional partial scoring weights by factor name; unknown factors are rejected")
    # Phase 6 additive audience/tone context; omitted values keep legacy behaviour.
    audience: Literal["entrepreneurs", "business_professionals", "students", "creators", "technology", "entertainment"] | None = Field(default=None, description="Optional target audience used only to adjust clip selection order; the Phase 1 score is unchanged")
    tone: Literal["informative", "entertaining", "motivational", "neutral"] | None = Field(default=None, description="Optional tone for generated clip metadata")
    # Phase 15 additive localization controls; omitted values keep legacy behaviour.
    transcription_language: str | None = Field(default=None, max_length=40, description="Optional source language code (e.g. en, es, ar) or 'auto' for WhisperX detection")
    target_languages: list[str] = Field(default_factory=list, max_length=3, description="Optional target languages for pre-generated localized captions (maximum 3)")

    @model_validator(mode="after")
    def _validate_selection(self) -> "ClipRequest":
        validate_clip_config(self.min_clip_seconds, self.max_clip_seconds,
                             self.target_duration_seconds, self.max_clips)
        if self.score_weights is not None:
            validate_score_weights(self.score_weights)
        self.transcription_language = validate_transcription_language(self.transcription_language)
        self.target_languages = validate_target_languages(self.target_languages)
        return self


class CaptionEdit(BaseModel):
    start: float = Field(..., ge=0)
    end: float = Field(..., gt=0)
    text: str = Field(..., min_length=1, max_length=300)


class BrollPlacementEdit(BaseModel):
    asset_index: int = Field(..., ge=0, le=999, description="Index of a B-roll asset staged for this job (asset-01.mp4 is index 0)")
    start: float = Field(..., ge=0, description="Placement start in seconds, in trimmed-output coordinates")
    end: float = Field(..., gt=0, description="Placement end in seconds, in trimmed-output coordinates")
    source_start: float = Field(default=0.0, ge=0, description="Start offset inside the B-roll asset, in seconds")
    muted: bool = Field(default=True, description="True silences the B-roll audio")
    volume: float = Field(default=0.0, ge=0, le=1, description="B-roll volume when not muted")

    @model_validator(mode="after")
    def _validate_range(self) -> "BrollPlacementEdit":
        if self.end <= self.start:
            raise ValueError("B-roll placement end must be after its start")
        return self


class GeneratedPlacementEdit(BaseModel):
    visual_index: int = Field(..., ge=0, le=999, description="Index of an AI-generated visual staged for this job")
    start: float = Field(..., ge=0, description="Placement start in trimmed-output seconds")
    end: float = Field(..., gt=0, description="Placement end in trimmed-output seconds")

    @model_validator(mode="after")
    def _validate_range(self) -> "GeneratedPlacementEdit":
        if self.end <= self.start:
            raise ValueError("Generated placement end must be after its start")
        return self


class ClipEditRequest(BaseModel):
    trim_start: float = Field(..., ge=0)
    trim_end: float = Field(..., gt=0)
    captions: list[CaptionEdit] = Field(default_factory=list, max_length=300)
    aspect_ratio: Literal["9:16", "1:1", "16:9"] = "9:16"
    caption_style: Literal["karaoke", "bold", "minimal"] = "karaoke"
    caption_position: Literal["top", "center", "bottom"] = "bottom"
    transition: Literal["none", "fade"] = "none"
    transition_duration: float = Field(default=0.5, ge=0.0, le=1.5)
    brand_template: Literal["classic", "creator", "clean", "neon"] = "classic"
    brand_primary_color: str = Field(default="#080b12", pattern=r"^#[0-9a-fA-F]{6}$")
    brand_accent_color: str = Field(default="#FDE047", pattern=r"^#[0-9a-fA-F]{6}$")
    brand_font_family: Literal["Arial", "Inter", "Georgia", "Verdana", "Impact"] = "Arial"
    brand_logo_url: HttpUrl | None = Field(default=None, description="Short-lived signed URL for an owner-scoped private Brand Kit raster logo")
    # Phase 2 additive render settings; omitted values preserve prior behaviour.
    reframing_mode: Literal["auto", "center", "manual"] = Field(
        default="auto", description="auto tracks the active subject, center uses a centered crop, manual uses reframing_focus_x/y")
    reframing_focus_x: float | None = Field(default=None, ge=0, le=1, description="Manual reframing focus, normalized 0-1; required when reframing_mode is manual")
    reframing_focus_y: float | None = Field(default=None, ge=0, le=1, description="Manual reframing focus, normalized 0-1; required when reframing_mode is manual")
    caption_font_scale: float = Field(default=1.0, ge=0.7, le=1.6, description="Caption font size multiplier")
    caption_text_color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$", description="Caption inactive-word color; null keeps the template palette")
    caption_background_color: str | None = Field(default=None, pattern=r"^(#[0-9a-fA-F]{6}|transparent)$", description="Caption background color or transparent; null keeps the style default")
    audio_cleanup: bool | None = Field(default=None, description="True/false forces FFmpeg cleanup on/off; null preserves the legacy per-clip behaviour")
    audio_loudness_target: float = Field(default=-16.0, ge=-24, le=-9, description="Loudness target in LUFS for audio cleanup")
    audio_noise_reduction: bool = Field(default=True, description="Apply FFmpeg noise reduction during audio cleanup")
    broll_placements: list[BrollPlacementEdit] | None = Field(
        default=None, max_length=8,
        description="Explicit B-roll placements in trimmed-output coordinates; null uses automatic manifest placements, [] disables B-roll")
    export_preset: str | None = Field(
        default=None, max_length=40,
        description="Optional Phase 5 export preset ID (see /capabilities); its aspect ratio must match aspect_ratio")
    # Phase 7 production settings; omitted values preserve legacy behaviour.
    editing_preset: str | None = Field(default=None, max_length=40, description="Optional editing preset ID (see /capabilities editing_presets); fills default-valued settings only")
    zoom_intensity: float = Field(default=0.0, ge=0.0, le=1.0, description="Emphasis-zoom strength 0-1")
    callouts_enabled: bool = Field(default=False, description="Show a lower-third callout")
    callout_text: str | None = Field(default=None, max_length=80, description="Callout text; null uses a generated/topic suggestion")
    brand_intro_text: str | None = Field(default=None, max_length=60, description="Branded intro card text")
    brand_outro_text: str | None = Field(default=None, max_length=60, description="Branded outro card text")
    brand_intro_seconds: float | None = Field(default=None, ge=0.0, le=3.0, description="Intro card duration; null uses 1.2s when intro text is set")
    brand_outro_seconds: float | None = Field(default=None, ge=0.0, le=3.0, description="Outro card duration; null uses 1.5s when outro text is set")
    remove_pauses: bool = Field(default=False, description="Remove detected long pauses (max 30% of the clip) at render time")
    audio_clarity: bool = Field(default=False, description="Add voice-presence EQ during audio cleanup")
    music_url: HttpUrl | None = Field(default=None, description="Short-lived signed URL for optional background music; staged server-side, never persisted")
    music_volume: float = Field(default=0.25, ge=0.0, le=1.0, description="Background music volume")
    music_ducking: bool = Field(default=True, description="Duck music under speech via sidechain compression")
    music_fade_in_seconds: float = Field(default=0.5, ge=0.0, le=3.0, description="Music fade-in seconds")
    music_fade_out_seconds: float = Field(default=0.5, ge=0.0, le=3.0, description="Music fade-out seconds")
    # Phase 15 localization settings; omitted values preserve legacy behaviour.
    subtitle_language: str | None = Field(default=None, max_length=40, description="Language code of the active subtitle track (e.g. es, ar); stored with the edit")
    dubbing_enabled: bool = Field(default=False, description="Render dubbed audio from stock TTS voices for the dubbing language; falls back to original audio when unavailable")
    dubbing_voice: str | None = Field(default=None, max_length=80, description="Optional registry stock voice for the dubbing language")
    dubbing_language: str | None = Field(default=None, max_length=40, description="Language code for dubbed audio; defaults to subtitle_language")
    generated_placements: list[GeneratedPlacementEdit] | None = Field(
        default=None, max_length=8,
        description="AI-generated visual placements in trimmed-output coordinates")

    @model_validator(mode="after")
    def _validate_phase2_settings(self) -> "ClipEditRequest":
        if self.trim_end <= self.trim_start:
            raise ValueError("trim_end must be after trim_start")
        validate_export_preset_for_edit(self.export_preset, self.aspect_ratio)
        if self.reframing_mode == "manual" and (
                self.reframing_focus_x is None or self.reframing_focus_y is None):
            raise ValueError("Manual reframing requires reframing_focus_x and reframing_focus_y")
        trim_duration = self.trim_end - self.trim_start
        if self.transition == "fade" and self.transition_duration > trim_duration / 2:
            raise ValueError("Transition duration must not exceed half the trimmed clip duration")
        if self.broll_placements is not None:
            validate_broll_placements(
                [placement.model_dump() for placement in self.broll_placements],
                trim_duration, None)
        validate_editing_preset(self.editing_preset)
        intro_dur = self.brand_intro_seconds if self.brand_intro_seconds is not None else (1.2 if self.brand_intro_text else 0.0)
        outro_dur = self.brand_outro_seconds if self.brand_outro_seconds is not None else (1.5 if self.brand_outro_text else 0.0)
        if (intro_dur or outro_dur) and intro_dur + outro_dur >= max(0.25, trim_duration - 1.0):
            raise ValueError("Intro/outro cards must leave at least 1 second of clip content")
        if self.generated_placements:
            ordered = sorted(self.generated_placements, key=lambda item: item.start)
            for placement in ordered:
                if placement.end > trim_duration:
                    raise ValueError("Generated placement must fall inside the trimmed clip")
            for prev, cur in zip(ordered, ordered[1:]):
                if cur.start < prev.end:
                    raise ValueError("Generated placements must not overlap")
        if self.subtitle_language is not None:
            self.subtitle_language = validate_transcription_language(self.subtitle_language)
        if self.dubbing_language is not None:
            self.dubbing_language = validate_transcription_language(self.dubbing_language)
        if self.dubbing_enabled and not (self.dubbing_language or self.subtitle_language):
            raise ValueError("Dubbing requires dubbing_language or subtitle_language")
        if self.dubbing_voice is not None:
            from renderer.localization import resolve_tts_voice
            resolve_tts_voice(self.dubbing_language or self.subtitle_language or "en", self.dubbing_voice)
        return self


class TranslateRequest(BaseModel):
    texts: list[str] = Field(..., min_length=1, max_length=200, description="Texts to translate (each at most 2000 characters)")
    source_language: str = Field(..., max_length=40, description="Source language code/name; 'auto' is treated as unknown and sent to the provider as-is")
    target_language: str = Field(..., max_length=40, description="Target language code/name")
    glossary: dict[str, str] | None = Field(default=None, description="Optional brand terminology mapping applied exactly (at most 100 entries)")

    @model_validator(mode="after")
    def _validate_translate(self) -> "TranslateRequest":
        if any(len(item) > 2000 for item in self.texts):
            raise ValueError("Each text must be at most 2000 characters")
        if self.glossary is not None and len(self.glossary) > 100:
            raise ValueError("glossary supports at most 100 entries")
        target = normalize_language_code(self.target_language)
        if target is None:
            raise ValueError(f"Unsupported target language: {self.target_language!r}")
        self.target_language = target
        if self.source_language.strip().lower() != "auto":
            source = normalize_language_code(self.source_language)
            if source is None:
                raise ValueError(f"Unsupported source language: {self.source_language!r}")
            self.source_language = source
        return self


class TtsRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=1000, description="Text to synthesize (at most 1000 characters)")
    language: str = Field(..., max_length=40, description="Language code for the stock voice")
    voice: str | None = Field(default=None, max_length=80, description="Optional registry stock voice for the language")

    @model_validator(mode="after")
    def _validate_tts(self) -> "TtsRequest":
        code = normalize_language_code(self.language)
        if code is None:
            raise ValueError(f"Unsupported TTS language: {self.language!r}")
        self.language = code
        if self.voice is not None:
            from renderer.localization import resolve_tts_voice
            self.voice = resolve_tts_voice(self.language, self.voice)
        return self


class ProbeRequest(BaseModel):
    media_path: str = Field(..., description="Path staged inside the server job workspace")


class MetadataRegenerateRequest(BaseModel):
    job_id: str = Field(..., pattern=r"^[a-f0-9]{32}$", description="Worker job ID (32 lowercase hex)")
    filename: str = Field(..., pattern=r"^clip-[0-9]{2}\.mp4$", description="Clip filename from the job manifest")
    preset_id: str | None = Field(default=None, max_length=40, description="Optional Phase 5 export preset ID to tailor platform copy")
    tone: Literal["informative", "entertaining", "motivational", "neutral"] | None = Field(default=None, description="Optional metadata tone")
    title_override: str | None = Field(default=None, max_length=100, description="User-edited title; must trace to the clip transcript")
    description_override: str | None = Field(default=None, max_length=600, description="User-edited description")


class ProductionSuggestRequest(BaseModel):
    job_id: str = Field(..., pattern=r"^[a-f0-9]{32}$", description="Worker job ID (32 lowercase hex)")
    filename: str = Field(..., pattern=r"^clip-[0-9]{2}\.mp4$", description="Clip filename from the job manifest")


class GeneratedVisualRequest(BaseModel):
    job_id: str = Field(..., pattern=r"^[a-f0-9]{32}$", description="Worker job ID (32 lowercase hex)")
    filename: str = Field(..., pattern=r"^clip-[0-9]{2}\.mp4$", description="Clip filename from the job manifest")
    prompt: str | None = Field(default=None, max_length=1000, description="Optional visual prompt; defaults to contextual caption text")
    moment_seconds: float | None = Field(default=None, ge=0, description="Clip-relative moment to illustrate")
    style: str | None = Field(default=None, max_length=120, description="Optional visual style note")


class PerformanceRecordRequest(BaseModel):
    clip_key: str = Field(..., min_length=1, max_length=200)
    platform: str = Field(..., min_length=1, max_length=40)
    views: float | None = Field(default=None, ge=0)
    likes: float | None = Field(default=None, ge=0)
    comments: float | None = Field(default=None, ge=0)
    shares: float | None = Field(default=None, ge=0)
    audience_size: float | None = Field(default=None, ge=0, description="Audience/follower count at retrieval time, when the provider returns it")
    post_age_days: float | None = Field(default=None, ge=0)


class FeedbackEvaluateRequest(BaseModel):
    records: list[PerformanceRecordRequest] = Field(default_factory=list, max_length=5000)


_UUID = r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"


class AgentWorkflowCreateRequest(BaseModel):
    owner_user_id: str = Field(..., pattern=_UUID, description="Authenticated Supabase user UUID, supplied by the trusted frontend proxy")
    name: str = Field(..., min_length=1, max_length=120)
    config: dict[str, Any] = Field(..., description="Validated agent workflow configuration (source, prompt, target_count, approval_policy, budgets, optional publish preparation)")


class AgentOwnerRequest(BaseModel):
    owner_user_id: str = Field(..., pattern=_UUID)


class AgentApproveRequest(BaseModel):
    owner_user_id: str = Field(..., pattern=_UUID)
    approved: list[str] | None = Field(default=None, max_length=50)
    rejected: list[str] | None = Field(default=None, max_length=50)


class AgentRegenerateRequest(BaseModel):
    owner_user_id: str = Field(..., pattern=_UUID)
    filename: str = Field(..., pattern=r"^clip-[0-9]{2}\.mp4$")


class AgentMemoryUpdateRequest(BaseModel):
    owner_user_id: str = Field(..., pattern=_UUID)
    preferences: dict[str, Any] = Field(default_factory=dict)


class AgentStrategyRequest(BaseModel):
    owner_user_id: str = Field(..., pattern=_UUID)
    worker_job_id: str = Field(..., pattern=r"^[a-f0-9]{32}$")
    records: list[PerformanceRecordRequest] = Field(default_factory=list, max_length=5000)


class AnalyticsBatchRequest(BaseModel):
    owner_user_id: str = Field(..., pattern=_UUID)
    records: list[dict[str, Any]] = Field(..., min_length=1, max_length=500)


class AnalyticsPredictRequest(BaseModel):
    owner_user_id: str = Field(..., pattern=_UUID)
    platform: str = Field(..., max_length=20)
    duration_seconds: float | None = Field(default=None, ge=0)
    topics: list[str] = Field(default_factory=list, max_length=20)
    publish_hour_local: int | None = Field(default=None, ge=0, le=23)
    editing_preset: str | None = Field(default=None, max_length=40)
    expected_views: float | None = Field(default=None, ge=0)


class AnalyticsOwnerRequest(BaseModel):
    owner_user_id: str = Field(..., pattern=_UUID)


class ExperimentCreateRequest(BaseModel):
    owner_user_id: str = Field(..., pattern=_UUID)
    name: str = Field(..., min_length=1, max_length=120)
    hypothesis: str = Field(..., min_length=1, max_length=500)
    metric: str = Field(..., max_length=40)
    platform: str = Field(..., max_length=20)
    variants: list[str] = Field(..., min_length=2, max_length=2)
    min_sample_per_variant: int = Field(default=30, ge=5, le=10000)
    window_id: str | None = Field(default=None, max_length=120)


class ObservationRequest(BaseModel):
    owner_user_id: str = Field(..., pattern=_UUID)
    variant: str = Field(..., max_length=40)
    value: float
    observation_id: str | None = Field(default=None, max_length=120)
    platform: str | None = Field(default=None, max_length=20)
    window_id: str | None = Field(default=None, max_length=120)
    source: str | None = Field(default=None, max_length=120)


class AnalyticsReviewRequest(BaseModel):
    owner_user_id: str = Field(..., pattern=_UUID)
    worker_job_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    records: list[PerformanceRecordRequest] = Field(default_factory=list, max_length=5000)


def _authorize(x_api_key: str | None) -> None:
    expected = os.getenv("AVA2LON_STUDIO_API_KEY", "")
    if not expected:
        raise HTTPException(status_code=503, detail="Studio API key is not configured")
    if not x_api_key or not hmac.compare_digest(x_api_key, expected):
        raise HTTPException(status_code=401, detail="Unauthorized")


def _validate_job_id(job_id: str) -> None:
    if not _JOB_ID_PATTERN.fullmatch(job_id):
        raise HTTPException(status_code=400, detail="Invalid job ID")


def _inside_workdir(candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(WORKDIR)
        return True
    except ValueError:
        return False


def _probe(path: Path) -> dict[str, Any]:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise RuntimeError("ffprobe is not installed")
    result = subprocess.run(
        [ffprobe, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
        capture_output=True, text=True, timeout=45, check=False,
    )
    if result.returncode:
        raise ValueError(result.stderr[-2000:] or "ffprobe could not read this media")
    import json
    return json.loads(result.stdout)


@app.get("/")
def root() -> dict[str, str]:
    return {"name": "ClipForge Studio Backend", "version": APP_VERSION, "status": "running"}


@app.get("/health")
@app.get("/healthz")
def health() -> dict[str, Any]:
    return {"status": "ok", "version": APP_VERSION, "uptime_seconds": uptime_seconds()}


@app.get("/capabilities")
def capabilities() -> dict[str, Any]:
    body = collect_capabilities()
    body["export_presets"] = list_export_presets()
    body["editing_presets"] = list_editing_presets()
    body["ai"] = Orchestrator().providers_status()
    body["audiences"] = list(AUDIENCES)
    body["agent_templates"] = list_workflow_templates()
    body["enterprise"] = enterprise_capabilities()
    body["developer_platform"] = developer_capabilities()
    body["billing"] = billing_capabilities()
    body["marketplace"] = marketplace_capabilities()
    body["localization"] = localization_capabilities()
    body["predictive_analytics"] = {
        "model": "baseline_platform_distribution_v1",
        "platforms": sorted(_predictive.PLATFORMS),
        "metric_definitions": _predictive.METRIC_DEFINITIONS,
        "canonical_metrics": _predictive.CANONICAL_METRICS,
        "minimum_samples_default": _predictive.DEFAULT_MIN_SAMPLES,
        "experiments": "Welch two-sample t-test (normal approximation), minimum-sample gated",
        "optimization_profiles": "draft until explicitly applied; versioned with rollback",
    }
    return body


@app.get("/ops/status")
def ops_status(x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    return build_ops_status(runtime_metrics())


def _agent_error(exc: Exception) -> HTTPException:
    if isinstance(exc, FileNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, PermissionError):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, (AgentError, PredictiveError)):
        return HTTPException(status_code=422, detail=str(exc))
    return HTTPException(status_code=500, detail="Agent operation failed")


@app.get("/agent/templates")
def agent_templates(x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    return {"templates": list_workflow_templates()}


@app.post("/agent/workflows", status_code=201)
def agent_create_workflow(request: AgentWorkflowCreateRequest,
                          x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    """Create a content-agent workflow. Ownership is enforced by the
    authenticated frontend proxy, which supplies owner_user_id server-side."""
    _authorize(x_api_key)
    try:
        return create_workflow(request.owner_user_id, request.name, request.config, WORKDIR)
    except (AgentError, PermissionError, FileNotFoundError) as exc:
        raise _agent_error(exc) from exc


@app.get("/agent/workflows")
def agent_list_workflows(owner_user_id: str, x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    try:
        return {"workflows": list_workflows(owner_user_id, WORKDIR)}
    except AgentError as exc:
        raise _agent_error(exc) from exc


@app.get("/agent/workflows/{workflow_id}")
def agent_get_workflow(workflow_id: str, owner_user_id: str,
                       x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    if not _JOB_ID_PATTERN.fullmatch(workflow_id):
        raise HTTPException(status_code=400, detail="Invalid workflow ID")
    try:
        return get_workflow(owner_user_id, workflow_id, WORKDIR)
    except (AgentError, PermissionError, FileNotFoundError) as exc:
        raise _agent_error(exc) from exc


@app.post("/agent/workflows/{workflow_id}/start")
def agent_start_workflow(workflow_id: str, request: AgentOwnerRequest,
                         x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    if not _JOB_ID_PATTERN.fullmatch(workflow_id):
        raise HTTPException(status_code=400, detail="Invalid workflow ID")
    try:
        return start_workflow(request.owner_user_id, workflow_id, WORKDIR)
    except (AgentError, PermissionError, FileNotFoundError) as exc:
        raise _agent_error(exc) from exc


@app.post("/agent/workflows/{workflow_id}/pause")
def agent_pause_workflow(workflow_id: str, request: AgentOwnerRequest,
                         x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    try:
        return pause_workflow(request.owner_user_id, workflow_id, WORKDIR)
    except (AgentError, PermissionError, FileNotFoundError) as exc:
        raise _agent_error(exc) from exc


@app.post("/agent/workflows/{workflow_id}/resume")
def agent_resume_workflow(workflow_id: str, request: AgentOwnerRequest,
                          x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    try:
        return resume_workflow(request.owner_user_id, workflow_id, WORKDIR)
    except (AgentError, PermissionError, FileNotFoundError) as exc:
        raise _agent_error(exc) from exc


@app.post("/agent/workflows/{workflow_id}/cancel")
def agent_cancel_workflow(workflow_id: str, request: AgentOwnerRequest,
                          x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    try:
        return cancel_workflow(request.owner_user_id, workflow_id, WORKDIR)
    except (AgentError, PermissionError, FileNotFoundError) as exc:
        raise _agent_error(exc) from exc


@app.post("/agent/workflows/{workflow_id}/approve")
def agent_approve_workflow(workflow_id: str, request: AgentApproveRequest,
                           x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    try:
        return approve_workflow(request.owner_user_id, workflow_id, WORKDIR,
                                approved=request.approved, rejected=request.rejected)
    except (AgentError, PermissionError, FileNotFoundError) as exc:
        raise _agent_error(exc) from exc


@app.post("/agent/workflows/{workflow_id}/regenerate-clip")
def agent_regenerate_clip(workflow_id: str, request: AgentRegenerateRequest,
                          x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    try:
        return regenerate_workflow_clip_metadata(request.owner_user_id, workflow_id, request.filename, WORKDIR)
    except (AgentError, PermissionError, FileNotFoundError) as exc:
        raise _agent_error(exc) from exc


@app.get("/agent/memory/{owner_user_id}")
def agent_get_memory(owner_user_id: str, x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    try:
        return get_memory(owner_user_id, WORKDIR)
    except AgentError as exc:
        raise _agent_error(exc) from exc


@app.put("/agent/memory/{owner_user_id}")
def agent_update_memory(owner_user_id: str, request: AgentMemoryUpdateRequest,
                        x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    if request.owner_user_id != owner_user_id:
        raise HTTPException(status_code=422, detail="owner_user_id must match the memory owner")
    try:
        return update_memory(owner_user_id, request.preferences, WORKDIR)
    except AgentError as exc:
        raise _agent_error(exc) from exc


@app.delete("/agent/memory/{owner_user_id}")
def agent_delete_memory(owner_user_id: str, x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    try:
        return delete_memory(owner_user_id, WORKDIR)
    except AgentError as exc:
        raise _agent_error(exc) from exc


@app.post("/agent/strategy")
def agent_strategy(request: AgentStrategyRequest,
                   x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    try:
        return strategy_recommendations(
            request.owner_user_id, request.worker_job_id, WORKDIR,
            records=[record.model_dump() for record in request.records])
    except (AgentError, FileNotFoundError) as exc:
        raise _agent_error(exc) from exc


# ---------------------------------------------------------------------------
# Phase 9: predictive analytics, experiments, optimization profiles
# ---------------------------------------------------------------------------

def _analytics_call(fn):
    try:
        return fn()
    except (PredictiveError, FileNotFoundError, PermissionError) as exc:
        raise _agent_error(exc) from exc


@app.post("/agent/analytics/records", status_code=201)
def agent_ingest_analytics_records(request: AnalyticsBatchRequest,
                                   x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    return _analytics_call(lambda: _predictive.ingest_records(WORKDIR, request.owner_user_id, request.records))


@app.get("/agent/analytics/records")
def agent_list_analytics_records(owner_user_id: str, platform: str | None = None,
                                 limit: int = 100, offset: int = 0,
                                 x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    return _analytics_call(lambda: _predictive.list_records(WORKDIR, owner_user_id, platform, limit, offset))


@app.post("/agent/analytics/predict")
def agent_analytics_predict(request: AnalyticsPredictRequest,
                            x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    features = request.model_dump(exclude={"owner_user_id"})
    return _analytics_call(lambda: _predictive.predict(WORKDIR, request.owner_user_id, features))


@app.post("/agent/analytics/insights")
def agent_analytics_insights(request: AnalyticsOwnerRequest,
                             x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    return _analytics_call(lambda: _predictive.content_intelligence(WORKDIR, request.owner_user_id))


@app.post("/agent/analytics/experiments", status_code=201)
def agent_create_experiment(request: ExperimentCreateRequest,
                            x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    return _analytics_call(lambda: _predictive.create_experiment(
        WORKDIR, request.owner_user_id, request.model_dump(exclude={"owner_user_id"})))


@app.get("/agent/analytics/experiments/{experiment_id}")
def agent_get_experiment(experiment_id: str, owner_user_id: str,
                         x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    if not _JOB_ID_PATTERN.fullmatch(experiment_id):
        raise HTTPException(status_code=400, detail="Invalid experiment ID")
    return _analytics_call(lambda: _predictive.get_experiment(WORKDIR, owner_user_id, experiment_id))


@app.post("/agent/analytics/experiments/{experiment_id}/observations", status_code=201)
def agent_add_observation(experiment_id: str, request: ObservationRequest,
                          x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    if not _JOB_ID_PATTERN.fullmatch(experiment_id):
        raise HTTPException(status_code=400, detail="Invalid experiment ID")
    return _analytics_call(lambda: _predictive.add_observation(
        WORKDIR, request.owner_user_id, experiment_id, request.model_dump(exclude={"owner_user_id"})))


@app.post("/agent/analytics/experiments/{experiment_id}/evaluate")
def agent_evaluate_experiment(experiment_id: str, request: AnalyticsOwnerRequest,
                              x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    if not _JOB_ID_PATTERN.fullmatch(experiment_id):
        raise HTTPException(status_code=400, detail="Invalid experiment ID")
    return _analytics_call(lambda: _predictive.evaluate_experiment(WORKDIR, request.owner_user_id, experiment_id))


@app.get("/agent/analytics/profiles")
def agent_list_profiles(owner_user_id: str,
                        x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    return _analytics_call(lambda: _predictive.list_profiles(WORKDIR, owner_user_id))


@app.post("/agent/analytics/profiles/propose", status_code=201)
def agent_propose_profile(request: AnalyticsOwnerRequest,
                          x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    return _analytics_call(lambda: _predictive.propose_profile(WORKDIR, request.owner_user_id))


@app.post("/agent/analytics/profiles/{version}/apply")
def agent_apply_profile(version: int, request: AnalyticsOwnerRequest,
                        x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    return _analytics_call(lambda: _predictive.apply_profile(WORKDIR, request.owner_user_id, version))


@app.post("/agent/analytics/profiles/rollback")
def agent_rollback_profile(request: AnalyticsOwnerRequest,
                           x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    return _analytics_call(lambda: _predictive.rollback_profile(WORKDIR, request.owner_user_id))


@app.post("/agent/analytics-review")
def agent_analytics_review(request: AnalyticsReviewRequest,
                           x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    return _analytics_call(lambda: analytics_review(
        request.owner_user_id, WORKDIR, worker_job_id=request.worker_job_id,
        records=[record.model_dump() for record in request.records]))


@app.post("/feedback/evaluate")
def feedback_evaluate(request: FeedbackEvaluateRequest, x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    """Evaluate verified performance records into bounded ranking adjustments.

    Additive overlay on the Phase 1 AI score; never mutates scoring weights.
    Configuration: CLIPFORGE_FEEDBACK_MIN_POSTS, CLIPFORGE_FEEDBACK_MAX_ADJUSTMENT.
    """
    _authorize(x_api_key)
    try:
        config = FeedbackConfig(
            min_posts_per_platform=max(1, int(os.getenv("CLIPFORGE_FEEDBACK_MIN_POSTS", str(DEFAULT_MIN_POSTS_PER_PLATFORM)))),
            max_adjustment=float(os.getenv("CLIPFORGE_FEEDBACK_MAX_ADJUSTMENT", str(DEFAULT_MAX_ADJUSTMENT))),
        )
    except ValueError as exc:
        raise HTTPException(status_code=503, detail="Feedback configuration is invalid") from exc
    records = [
        {key: value for key, value in record.model_dump().items() if value is not None}
        for record in request.records
    ]
    return evaluate_feedback(records, config)


@app.get("/metrics")
def metrics(x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    try:
        return runtime_metrics()
    except OSError as exc:
        raise HTTPException(status_code=503, detail="Runtime storage metrics are unavailable") from exc


@app.post("/clips", status_code=202)
def submit_clip(request: ClipRequest, x_api_key: str | None = Header(default=None)) -> dict[str, str]:
    _authorize(x_api_key)
    url = str(request.media)
    for asset in request.broll_assets:
        asset_url = str(asset.url)
        if not is_allowed_supabase_storage_url(asset_url):
            raise HTTPException(status_code=400, detail="B-roll assets must use signed Supabase Storage URLs.")
        if any(not keyword.strip() or len(keyword.strip()) > 40 for keyword in asset.keywords):
            raise HTTPException(status_code=422, detail="Each B-roll keyword must contain 1 to 40 characters.")
    try:
        source_type = ensure_supported_ingestion_source(url)
    except SourceAccessRequired as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        # Phase 6 fields are forwarded only when supplied, so legacy call
        # shapes (and test doubles) see exactly the pre-Phase-6 arguments.
        audience_kwargs: dict[str, Any] = {}
        if request.audience is not None:
            audience_kwargs["audience"] = request.audience
        if request.tone is not None:
            audience_kwargs["tone"] = request.tone
        if request.transcription_language is not None:
            audience_kwargs["transcription_language"] = request.transcription_language
        if request.target_languages:
            audience_kwargs["target_languages"] = request.target_languages
        broll_payload: list[dict[str, Any]] = []
        for asset in request.broll_assets:
            entry: dict[str, Any] = {"url": str(asset.url), "keywords": [keyword.strip() for keyword in asset.keywords]}
            if asset.topics:
                entry["topics"] = [topic.strip() for topic in asset.topics if topic.strip()]
            if asset.source:
                entry["source"] = asset.source.strip()
            if asset.license:
                entry["license"] = asset.license.strip()
            broll_payload.append(entry)
        job_id = create_job(url, WORKDIR, request.clip_prompt, request.aspect_ratio, request.caption_style, request.caption_position, request.audio_cleanup, request.transition, request.transition_duration, request.max_source_duration_seconds, request.quota_managed,
                              broll_payload,
                              request.client_job_id, request.target_duration_seconds,
                              request.min_clip_seconds, request.max_clip_seconds,
                              request.max_clips, request.score_weights,
                              **audience_kwargs)
    except RuntimeError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    return {"job_id": job_id, "source_type": source_type, "status_url": f"/status/{job_id}", "download_url": f"/download/{job_id}"}


@app.get("/localization/capabilities")
def localization_route_capabilities(x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    return localization_capabilities()


@app.post("/localization/translate")
def localization_translate(request: TranslateRequest,
                           x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    """Context-aware translation via the configured LLM provider (503 when unavailable)."""
    _authorize(x_api_key)
    if request.source_language == request.target_language:
        return {"translations": list(request.texts), "source_language": request.source_language,
                "target_language": request.target_language, "provider": "same-language",
                "model": None, "cached": False, "same_language": True}
    orchestrator = Orchestrator()
    try:
        result = orchestrator.translate_texts(
            request.texts, source_language=request.source_language,
            target_language=request.target_language, glossary=request.glossary)
    except TranslationUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"translations": result["translations"], "source_language": request.source_language,
            "target_language": request.target_language, "provider": result["provider"],
            "model": result["model"], "cached": result["cached"], "same_language": False}


@app.post("/localization/tts")
def localization_tts(request: TtsRequest,
                     x_api_key: str | None = Header(default=None)) -> Response:
    """Stock-voice speech synthesis (503 when edge_tts is unavailable)."""
    _authorize(x_api_key)
    try:
        audio = synthesize_speech(request.text, request.language, request.voice)
    except TtsUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return Response(content=audio, media_type="audio/mpeg", headers={"Cache-Control": "no-store"})


@app.post("/metadata/regenerate")
def regenerate_metadata(request: MetadataRegenerateRequest,
                        x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    """Regenerate one clip's generated metadata from the stored manifest.

    Runs no video analysis; ownership/quota are enforced by the ClipForge
    frontend proxy before this worker endpoint is called with the server key.
    """
    _authorize(x_api_key)
    try:
        return regenerate_clip_metadata(
            request.job_id, request.filename, preset_id=request.preset_id,
            tone=request.tone, title_override=request.title_override,
            description_override=request.description_override)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/production/suggest")
def production_suggest(request: ProductionSuggestRequest,
                       x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    """Contextual B-roll suggestions and pause cuts for one clip (no rendering)."""
    _authorize(x_api_key)
    try:
        return suggest_production(request.job_id, request.filename)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/generated-visual", status_code=201)
def create_generated_visual(request: GeneratedVisualRequest,
                            x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    """Generate one AI supporting visual for a clip moment (env-gated provider)."""
    _authorize(x_api_key)
    try:
        return generate_visual(
            request.job_id, request.filename, prompt=request.prompt,
            moment_seconds=request.moment_seconds, style=request.style)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/generated-visuals/{job_id}")
def get_generated_visuals(job_id: str, x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    _validate_job_id(job_id)
    try:
        return {"job_id": job_id, "visuals": list_generated_visuals(job_id)}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/generated-visual/{job_id}/{visual_index}")
def download_generated_visual(job_id: str, visual_index: int,
                              x_api_key: str | None = Header(default=None)):
    _authorize(x_api_key)
    _validate_job_id(job_id)
    if visual_index < 0 or visual_index > 999:
        raise HTTPException(status_code=400, detail="Invalid generated visual index")
    try:
        path = generated_visual_file(job_id, visual_index)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return FileResponse(path, media_type="image/png", filename=path.name,
                        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


@app.post("/retry/{job_id}", status_code=202)
def retry_failed_job(job_id: str, x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    _validate_job_id(job_id)
    try:
        return retry_job(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc


@app.get("/status/{job_id}")
def status(job_id: str, x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    _validate_job_id(job_id)
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


@app.get("/download/{job_id}")
def download(job_id: str, x_api_key: str | None = Header(default=None)):
    _authorize(x_api_key)
    _validate_job_id(job_id)
    artifact = job_artifact(job_id)
    if not artifact or not artifact.is_file() or artifact.stat().st_size == 0:
        raise HTTPException(status_code=409, detail="Job artifact is not ready")
    from fastapi.responses import FileResponse
    return FileResponse(artifact, media_type="application/zip", filename=f"clipforge-{job_id}.zip")


@app.get("/manifest/{job_id}")
def manifest(job_id: str, x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    _validate_job_id(job_id)
    job = get_job(job_id)
    if not job or job.get("state") != "COMPLETED":
        raise HTTPException(status_code=409, detail="Completed job manifest is not available")
    manifest_path = (WORKDIR / job_id / "clipforge_manifest.json").resolve()
    if not _inside_workdir(manifest_path) or not manifest_path.is_file():
        raise HTTPException(status_code=404, detail="Job manifest is unavailable")
    import json
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=500, detail="Job manifest could not be read") from exc
    return payload


@app.get("/clip/{job_id}/{filename}")
def clip_file(job_id: str, filename: str, x_api_key: str | None = Header(default=None)):
    _authorize(x_api_key)
    _validate_job_id(job_id)
    if not re.fullmatch(r"clip-[0-9]{2}\.mp4", filename):
        raise HTTPException(status_code=400, detail="Invalid clip filename")
    job = get_job(job_id)
    if not job or job.get("state") != "COMPLETED":
        raise HTTPException(status_code=409, detail="Completed clip is not available")
    clip_path = (WORKDIR / job_id / "clips" / filename).resolve()
    if not _inside_workdir(clip_path) or not clip_path.is_file():
        raise HTTPException(status_code=404, detail="Clip asset not found")
    return FileResponse(clip_path, media_type="video/mp4", filename=filename,
                        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


@app.get("/edits/{job_id}")
def saved_clip_edits(job_id: str, x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    _validate_job_id(job_id)
    job = get_job(job_id)
    if not job or job.get("state") != "COMPLETED":
        raise HTTPException(status_code=409, detail="Completed Studio job is required")
    return {"job_id": job_id, "edits": list_clip_edits(job_id, WORKDIR)}


@app.post("/edit/{job_id}/{filename}", status_code=201)
def save_clip_edit(job_id: str, filename: str, request: ClipEditRequest,
                   x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    _validate_job_id(job_id)
    settings = request.model_dump()
    if request.brand_logo_url is not None:
        logo_url = str(request.brand_logo_url)
        if not is_allowed_brand_logo_url(logo_url):
            raise HTTPException(status_code=400, detail="Brand logo must be a short-lived signed URL from the private ClipForge brand-assets bucket.")
        settings["brand_logo_url"] = logo_url
    else:
        settings.pop("brand_logo_url", None)
    if request.music_url is not None:
        music_url = str(request.music_url)
        if not is_allowed_supabase_storage_url(music_url):
            raise HTTPException(status_code=400, detail="Background music must be a short-lived signed URL from private ClipForge storage.")
        settings["music_url"] = music_url
    else:
        settings.pop("music_url", None)
    try:
        state = create_clip_edit(job_id, filename, WORKDIR, settings)
        safe_settings = {key: value for key, value in state.get("settings", {}).items() if key not in {"brand_logo_url", "music_url"}}
        return {key: value for key, value in state.items() if key != "settings"} | {"settings": safe_settings}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc


@app.post("/edit/{job_id}/{edit_id}/render", status_code=202)
def start_clip_edit_render(job_id: str, edit_id: str,
                           x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    _validate_job_id(job_id)
    if not re.fullmatch(r"[a-f0-9]{32}", edit_id):
        raise HTTPException(status_code=400, detail="Invalid edit ID")
    try:
        state = render_clip_edit(job_id, edit_id, WORKDIR)
        return {key: value for key, value in state.items() if key != "settings"}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc


@app.get("/edit/{job_id}/{edit_id}")
def clip_edit_status(job_id: str, edit_id: str,
                     x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    _validate_job_id(job_id)
    if not re.fullmatch(r"[a-f0-9]{32}", edit_id):
        raise HTTPException(status_code=400, detail="Invalid edit ID")
    state = get_clip_edit(job_id, edit_id, WORKDIR)
    if not state:
        raise HTTPException(status_code=404, detail="Saved edit not found")
    return {key: value for key, value in state.items() if key != "settings"}


@app.get("/edit/{job_id}/{edit_id}/download")
def download_clip_edit(job_id: str, edit_id: str,
                       x_api_key: str | None = Header(default=None)):
    _authorize(x_api_key)
    _validate_job_id(job_id)
    if not re.fullmatch(r"[a-f0-9]{32}", edit_id):
        raise HTTPException(status_code=400, detail="Invalid edit ID")
    artifact = clip_edit_artifact(job_id, edit_id, WORKDIR)
    if not artifact or artifact.stat().st_size == 0:
        raise HTTPException(status_code=409, detail="Edited export is not ready")
    return FileResponse(artifact, media_type="video/mp4", filename=f"clipforge-{job_id}-{edit_id[:8]}.mp4",
                        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


@app.post("/media/probe")
def media_probe(request: ProbeRequest, x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_api_key)
    path = Path(request.media_path)
    if not _inside_workdir(path) or not path.is_file():
        raise HTTPException(status_code=400, detail="media_path must reference an existing file inside CLIPFORGE_WORKDIR")
    try:
        return {"media": _probe(path)}
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# Resume agent workflows interrupted by a worker restart (idempotent tools
# make re-execution safe; RUNNING steps return to pending in the agent).
try:
    resume_interrupted_workflows()
except Exception:
    pass
