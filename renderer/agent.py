"""Phase 8 autonomous content agent: deterministic workflow orchestration.

The agent coordinates existing services as tools (job ingestion/analysis,
metadata regeneration, clip edits/rendering, feedback-based strategy). It
never re-implements those pipelines, never calls publishing providers, and
never treats transcript/prompt text as instructions: matching is
deterministic token-stem comparison over data fields only.

State is persisted atomically per workflow under
``<workdir>/agent-workflows/<workflow_id>/workflow.json`` and checkpointed
after every step and clip, so execution resumes after worker restarts.
Publish actions stop at *preparation*: a payload is recorded for the
Phase 5 frontend publishing queue, which owns provider submission.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from renderer import jobs as _jobs
from renderer.export_presets import list_export_presets, validate_export_preset_for_edit
from renderer.feedback import evaluate_feedback
from renderer.production import EDITING_PRESETS
from renderer import predictive as _predictive

APPROVAL_POLICIES = {"manual", "pre_render", "pre_publish", "auto_publish_explicit"}
PROVIDERS = {"tiktok", "youtube", "instagram", "facebook"}
ASPECTS = {"9:16", "1:1", "16:9"}
CAPTION_STYLES = {"karaoke", "bold", "minimal"}
CAPTION_POSITIONS = {"top", "center", "bottom"}
BRAND_TEMPLATES = {"classic", "creator", "clean", "neon"}
FONTS = {"Arial", "Inter", "Georgia", "Verdana", "Impact"}
AUDIENCES = {"entrepreneurs", "business_professionals", "students", "creators", "technology", "entertainment"}
TONES = {"informative", "entertaining", "motivational", "neutral"}
MEMORY_KEYS = {
    "brand_template", "brand_primary_color", "brand_accent_color", "brand_font_family",
    "editing_preset", "export_preset", "aspect_ratio", "caption_style", "caption_position",
    "audience", "tone", "approval_policy", "target_count", "publish_provider",
    "publish_preset_id", "publish_timezone", "content_goals", "preferred_topics",
    "transcription_language", "target_languages", "dubbing",
}
_USER_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_WORKER_RE = re.compile(r"^[a-f0-9]{32}$")
_FILENAME_RE = re.compile(r"^clip-[0-9]{2}\.mp4$")

_LOCK = threading.RLock()
_ACTIVE: set[str] = set()


def _poll_seconds() -> float:
    try:
        return max(0.01, float(os.getenv("CLIPFORGE_AGENT_POLL_SECONDS", "5")))
    except ValueError:
        return 5.0


def _step_timeout_seconds() -> float:
    try:
        return max(5.0, float(os.getenv("CLIPFORGE_AGENT_STEP_TIMEOUT_SECONDS", "3600")))
    except ValueError:
        return 3600.0


def _max_attempts() -> int:
    try:
        return min(3, max(1, int(os.getenv("CLIPFORGE_AGENT_MAX_ATTEMPTS", "2"))))
    except ValueError:
        return 2


def _max_active_per_user() -> int:
    try:
        return max(1, int(os.getenv("CLIPFORGE_AGENT_MAX_ACTIVE_PER_USER", "3")))
    except ValueError:
        return 3


_MAX_WORKERS = max(1, int(os.getenv("CLIPFORGE_AGENT_WORKERS", "1")))
_EXECUTOR = ThreadPoolExecutor(max_workers=_MAX_WORKERS, thread_name_prefix="clipforge-agent")


class AgentError(ValueError):
    """Permanent validation/configuration error (never retried blindly)."""


class RetryableAgentError(RuntimeError):
    """Transient failure eligible for bounded retry."""


# --------------------------------------------------------------------------
# Store helpers
# --------------------------------------------------------------------------

def _validate_owner(owner: Any) -> str:
    if not isinstance(owner, str) or not _USER_RE.fullmatch(owner):
        raise AgentError("owner_user_id must be a Supabase user UUID")
    return owner


def _workflow_dir(workdir: Path, workflow_id: str) -> Path:
    if not _WORKER_RE.fullmatch(workflow_id or ""):
        raise AgentError("Invalid workflow ID")
    directory = (Path(workdir) / "agent-workflows" / workflow_id).resolve()
    directory.relative_to(Path(workdir).resolve())
    return directory


def _state_path(workdir: Path, workflow_id: str) -> Path:
    return _workflow_dir(workdir, workflow_id) / "workflow.json"


def _save(workdir: Path, workflow: dict[str, Any]) -> None:
    path = _state_path(workdir, workflow["workflow_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.part")
    workflow["updated_at"] = time.time()
    tmp.write_text(json.dumps(workflow, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _load(workdir: Path, workflow_id: str, owner: str) -> dict[str, Any]:
    path = _state_path(workdir, workflow_id)
    if not path.is_file():
        raise FileNotFoundError("Workflow not found")
    workflow = json.loads(path.read_text(encoding="utf-8"))
    if workflow.get("owner_user_id") != owner:
        raise PermissionError("Workflow belongs to another user")
    return workflow


def _history(workflow: dict[str, Any], event: str, detail: str = "") -> None:
    workflow.setdefault("history", []).append(
        {"ts": time.time(), "event": event, "detail": detail[:500]})


def _memory_path(workdir: Path, owner: str) -> Path:
    directory = (Path(workdir) / "agent-memory").resolve()
    directory.relative_to(Path(workdir).resolve())
    return directory / f"{_validate_owner(owner)}.json"


def _load_memory(workdir: Path, owner: str) -> dict[str, Any]:
    path = _memory_path(workdir, owner)
    if not path.is_file():
        return {"owner_user_id": owner, "preferences": {}, "updated_at": None}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    prefs = data.get("preferences") if isinstance(data, dict) else None
    return {"owner_user_id": owner,
            "preferences": prefs if isinstance(prefs, dict) else {},
            "updated_at": data.get("updated_at") if isinstance(data, dict) else None}


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------

def _opt_str(value: Any, field: str, *, max_len: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise AgentError(f"{field} must be a string")
    text = value.strip()
    if len(text) > max_len:
        raise AgentError(f"{field} must be at most {max_len} characters")
    return text or None


def _opt_enum(value: Any, field: str, allowed: set[str], default: Any = None) -> Any:
    if value is None:
        return default
    if value not in allowed:
        raise AgentError(f"{field} must be one of {sorted(allowed)}")
    return value


def validate_workflow_config(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise AgentError("config must be an object")
    source = raw.get("source")
    if not isinstance(source, dict) or source.get("type") not in {"existing_job", "media_url"}:
        raise AgentError("config.source.type must be existing_job or media_url")
    normalized_source: dict[str, Any] = {"type": source["type"]}
    if source["type"] == "existing_job":
        worker = source.get("worker_job_id")
        if not isinstance(worker, str) or not _WORKER_RE.fullmatch(worker):
            raise AgentError("config.source.worker_job_id must be a 32-hex worker job ID")
        normalized_source["worker_job_id"] = worker
        supabase_job = _opt_str(source.get("supabase_job_id"), "config.source.supabase_job_id", max_len=36)
        if supabase_job is not None and not _USER_RE.fullmatch(supabase_job):
            raise AgentError("config.source.supabase_job_id must be a UUID")
        normalized_source["supabase_job_id"] = supabase_job
    else:
        media = _opt_str(source.get("url"), "config.source.url", max_len=2048)
        if not media or not media.startswith("https://"):
            raise AgentError("config.source.url must be an HTTPS URL")
        normalized_source["url"] = media

    target_count = raw.get("target_count", 3)
    if isinstance(target_count, bool) or not isinstance(target_count, int) or not 1 <= target_count <= 10:
        raise AgentError("config.target_count must be an integer between 1 and 10")
    budget_raw = raw.get("budget") if isinstance(raw.get("budget"), dict) else {}

    def _budget(key: str, default: int) -> int:
        value = budget_raw.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 10:
            raise AgentError(f"config.budget.{key} must be an integer between 0 and 10")
        return value

    publish_raw = raw.get("publish") if isinstance(raw.get("publish"), dict) else None
    publish = None
    if publish_raw is not None:
        publish = {
            "provider": _opt_enum(publish_raw.get("provider"), "config.publish.provider", PROVIDERS),
            "preset_id": _opt_str(publish_raw.get("preset_id"), "config.publish.preset_id", max_len=40),
            "scheduled_at": _opt_str(publish_raw.get("scheduled_at"), "config.publish.scheduled_at", max_len=40),
            "timezone": _opt_str(publish_raw.get("timezone"), "config.publish.timezone", max_len=40) or "UTC",
        }
        if not publish["provider"]:
            raise AgentError("config.publish.provider is required when publish is set")
        if publish["preset_id"]:
            try:
                validate_export_preset_for_edit(publish["preset_id"], None)
            except ValueError as exc:
                raise AgentError(str(exc)) from exc

    editing_preset = _opt_str(raw.get("editing_preset"), "config.editing_preset", max_len=40)
    if editing_preset is not None and editing_preset not in EDITING_PRESETS:
        raise AgentError(f"config.editing_preset must be one of {sorted(EDITING_PRESETS)} or null")
    export_preset = _opt_str(raw.get("export_preset"), "config.export_preset", max_len=40)
    workspace_id = _opt_str(raw.get("workspace_id"), "config.workspace_id", max_len=36)
    if workspace_id is not None and not _USER_RE.fullmatch(workspace_id):
        raise AgentError("config.workspace_id must be a UUID")
    aspect = _opt_enum(raw.get("aspect_ratio"), "config.aspect_ratio", ASPECTS, "9:16")
    if export_preset:
        try:
            validate_export_preset_for_edit(export_preset, aspect)
        except ValueError as exc:
            raise AgentError(str(exc)) from exc
    brand_raw = raw.get("brand") if isinstance(raw.get("brand"), dict) else {}
    brand = {
        "template": _opt_enum(brand_raw.get("template"), "config.brand.template", BRAND_TEMPLATES, "classic"),
        "primary_color": _opt_str(brand_raw.get("primary_color"), "config.brand.primary_color", max_len=7) or "#080b12",
        "accent_color": _opt_str(brand_raw.get("accent_color"), "config.brand.accent_color", max_len=7) or "#FDE047",
        "font_family": _opt_enum(brand_raw.get("font_family"), "config.brand.font_family", FONTS, "Arial"),
    }
    for key in ("primary_color", "accent_color"):
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", brand[key]):
            raise AgentError(f"config.brand.{key} must be a six-digit HEX color")
    for key in ("generate_metadata", "render", "prepare_publish"):
        if key in raw and not isinstance(raw[key], bool):
            raise AgentError(f"config.{key} must be true or false")
    if "use_optimization_profile" in raw and not isinstance(raw["use_optimization_profile"], bool):
        raise AgentError("config.use_optimization_profile must be true or false")
    if "publish_authorized" in raw and not isinstance(raw["publish_authorized"], bool):
        raise AgentError("config.publish_authorized must be true or false")
    if "dubbing" in raw and not isinstance(raw["dubbing"], bool):
        raise AgentError("config.dubbing must be true or false")
    from renderer.localization import validate_target_languages as _phase15_targets, validate_transcription_language as _phase15_lang
    try:
        transcription_language = _phase15_lang(raw.get("transcription_language"))
        target_languages = _phase15_targets(raw.get("target_languages"))
    except ValueError as exc:
        raise AgentError(str(exc)) from exc
    return {
        "source": normalized_source,
        "prompt": _opt_str(raw.get("prompt"), "config.prompt", max_len=500),
        "target_count": target_count,
        "audience": _opt_enum(raw.get("audience"), "config.audience", AUDIENCES),
        "tone": _opt_enum(raw.get("tone"), "config.tone", TONES),
        "editing_preset": editing_preset,
        "export_preset": export_preset,
        "workspace_id": workspace_id,
        "aspect_ratio": aspect,
        "caption_style": _opt_enum(raw.get("caption_style"), "config.caption_style", CAPTION_STYLES),
        "caption_position": _opt_enum(raw.get("caption_position"), "config.caption_position", CAPTION_POSITIONS),
        "brand": brand,
        "approval_policy": _opt_enum(raw.get("approval_policy"), "config.approval_policy",
                                     APPROVAL_POLICIES, "manual"),
        "publish_authorized": bool(raw.get("publish_authorized", False)),
        "generate_metadata": bool(raw.get("generate_metadata", True)),
        "render": bool(raw.get("render", True)),
        "prepare_publish": bool(raw.get("prepare_publish", publish is not None)),
        "use_optimization_profile": bool(raw.get("use_optimization_profile", False)),
        "transcription_language": transcription_language,
        "target_languages": target_languages,
        "dubbing": bool(raw.get("dubbing", False)),
        "publish": publish,
        "budget": {
            "max_metadata_calls": _budget("max_metadata_calls", target_count),
            "max_renders": _budget("max_renders", target_count),
        },
    }


def validate_memory_preferences(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise AgentError("preferences must be an object")
    unknown = set(raw) - MEMORY_KEYS
    if unknown:
        raise AgentError(f"Unsupported preference keys: {sorted(unknown)}")
    prefs: dict[str, Any] = {}
    for key, value in raw.items():
        if value is None:
            continue
        if key in ("brand_primary_color", "brand_accent_color"):
            if not isinstance(value, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", value):
                raise AgentError(f"{key} must be a six-digit HEX color")
            prefs[key] = value
        elif key == "brand_template":
            prefs[key] = _opt_enum(value, key, BRAND_TEMPLATES)
        elif key == "brand_font_family":
            prefs[key] = _opt_enum(value, key, FONTS)
        elif key == "editing_preset":
            preset = _opt_str(value, key, max_len=40)
            if preset is not None and preset not in EDITING_PRESETS:
                raise AgentError(f"{key} must be one of {sorted(EDITING_PRESETS)} or null")
            prefs[key] = preset
        elif key == "export_preset":
            prefs[key] = _opt_str(value, key, max_len=40)
            if prefs[key]:
                try:
                    validate_export_preset_for_edit(prefs[key], None)
                except ValueError as exc:
                    raise AgentError(str(exc)) from exc
        elif key == "aspect_ratio":
            prefs[key] = _opt_enum(value, key, ASPECTS)
        elif key == "caption_style":
            prefs[key] = _opt_enum(value, key, CAPTION_STYLES)
        elif key == "caption_position":
            prefs[key] = _opt_enum(value, key, CAPTION_POSITIONS)
        elif key == "audience":
            prefs[key] = _opt_enum(value, key, AUDIENCES)
        elif key == "tone":
            prefs[key] = _opt_enum(value, key, TONES)
        elif key == "approval_policy":
            prefs[key] = _opt_enum(value, key, APPROVAL_POLICIES)
        elif key == "publish_provider":
            prefs[key] = _opt_enum(value, key, PROVIDERS)
        elif key == "publish_preset_id":
            prefs[key] = _opt_str(value, key, max_len=40)
        elif key == "target_count":
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 10:
                raise AgentError("target_count must be an integer between 1 and 10")
            prefs[key] = value
        elif key == "transcription_language":
            from renderer.localization import validate_transcription_language as _phase15_lang2
            try:
                prefs[key] = _phase15_lang2(value)
            except ValueError as exc:
                raise AgentError(str(exc)) from exc
        elif key == "target_languages":
            from renderer.localization import validate_target_languages as _phase15_targets2
            try:
                prefs[key] = _phase15_targets2(value)
            except ValueError as exc:
                raise AgentError(str(exc)) from exc
        elif key == "dubbing":
            if not isinstance(value, bool):
                raise AgentError("dubbing must be true or false")
            prefs[key] = value
        else:  # free-text preference fields
            text = _opt_str(value, key, max_len=500)
            if text is not None:
                prefs[key] = text
    return prefs


# --------------------------------------------------------------------------
# Workflow lifecycle
# --------------------------------------------------------------------------

def _build_steps(config: dict[str, Any]) -> list[dict[str, Any]]:
    policy = config["approval_policy"]
    specs: list[tuple[str, str]] = [
        ("ingest_analyze", "tool_ingest_analyze"),
        ("select_clips", "tool_select_clips"),
    ]
    if config["generate_metadata"]:
        specs.append(("generate_metadata", "tool_generate_metadata"))
    specs.append(("create_edits", "tool_create_edits"))
    if policy in {"manual", "pre_render"}:
        specs.append(("approve_clips", "gate_clips"))
    if config["render"]:
        specs.append(("render_clips", "tool_render_clips"))
    if config["render"] and config["prepare_publish"] and config["publish"] and policy in {"manual", "pre_publish"}:
        specs.append(("approve_publish", "gate_publish"))
    if config["prepare_publish"] and config["publish"]:
        specs.append(("prepare_publish", "tool_prepare_publish"))
    specs.append(("finalize", "tool_finalize"))
    return [{"id": name, "tool": tool, "status": "pending", "attempts": 0,
             "idempotency_key": f"{name}", "detail": None, "error": None,
             "started_at": None, "finished_at": None} for name, tool in specs]


def create_workflow(owner: str, name: Any, config_raw: Any, workdir: Path) -> dict[str, Any]:
    owner = _validate_owner(owner)
    clean_name = _opt_str(name, "name", max_len=120)
    if not clean_name:
        raise AgentError("name is required")
    config = validate_workflow_config(config_raw)
    workflow_id = uuid.uuid4().hex
    now = time.time()
    workflow: dict[str, Any] = {
        "workflow_id": workflow_id,
        "owner_user_id": owner,
        "name": clean_name,
        "template": "clip_batch",
        "state": "CREATED",
        "stage": "created",
        "config": config,
        "steps": _build_steps(config),
        "clips": [],
        "worker_job_id": config["source"].get("worker_job_id"),
        "usage": {"metadata_calls": 0, "renders_submitted": 0},
        "pause_requested": False,
        "cancel_requested": False,
        "failure_reason": None,
        "history": [],
        "created_at": now,
        "updated_at": now,
    }
    _history(workflow, "created", f"policy={config['approval_policy']}")
    with _LOCK:
        _save(workdir, workflow)
    return workflow


def list_workflows(owner: str, workdir: Path) -> list[dict[str, Any]]:
    owner = _validate_owner(owner)
    root = Path(workdir) / "agent-workflows"
    workflows = []
    if root.is_dir():
        for path in sorted(root.glob("*/workflow.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and data.get("owner_user_id") == owner:
                workflows.append(data)
    return sorted(workflows, key=lambda w: float(w.get("created_at", 0)), reverse=True)


def get_workflow(owner: str, workflow_id: str, workdir: Path) -> dict[str, Any]:
    return _load(workdir, workflow_id, _validate_owner(owner))


def _check_active_limit(owner: str, workdir: Path) -> None:
    active = [w for w in list_workflows(owner, workdir)
              if w.get("state") in {"RUNNING", "PAUSED", "APPROVAL_PENDING"}]
    if len(active) >= _max_active_per_user():
        raise AgentError("Per-user active agent workflow limit reached")


def start_workflow(owner: str, workflow_id: str, workdir: Path) -> dict[str, Any]:
    owner = _validate_owner(owner)
    with _LOCK:
        workflow = _load(workdir, workflow_id, owner)
        if workflow["state"] == "RUNNING":
            return workflow  # idempotent: never submit twice
        if workflow["state"] in {"COMPLETED", "CANCELLED"}:
            raise AgentError(f"Workflow is {workflow['state']} and cannot be started")
        if workflow["state"] == "APPROVAL_PENDING":
            raise AgentError("Workflow is awaiting approval; use the approve action")
        if workflow["state"] == "CREATED":
            _check_active_limit(owner, workdir)
        workflow["state"] = "RUNNING"
        workflow["pause_requested"] = False
        workflow["failure_reason"] = None
        _history(workflow, "started")
        _save(workdir, workflow)
        _submit(workflow_id, workdir)
        return workflow


def pause_workflow(owner: str, workflow_id: str, workdir: Path) -> dict[str, Any]:
    workflow = _load(workdir, workflow_id, _validate_owner(owner))
    if workflow["state"] != "RUNNING":
        raise AgentError("Only a RUNNING workflow can be paused")
    workflow["pause_requested"] = True
    _history(workflow, "pause_requested")
    _save(workdir, workflow)
    return workflow


def resume_workflow(owner: str, workflow_id: str, workdir: Path) -> dict[str, Any]:
    owner = _validate_owner(owner)
    with _LOCK:
        workflow = _load(workdir, workflow_id, owner)
        if workflow["state"] == "RUNNING":
            return workflow
        if workflow["state"] not in {"PAUSED"}:
            raise AgentError("Only a PAUSED workflow can be resumed; use approve when APPROVAL_PENDING")
        workflow["state"] = "RUNNING"
        workflow["pause_requested"] = False
        _history(workflow, "resumed")
        _save(workdir, workflow)
        _submit(workflow_id, workdir)
        return workflow


def cancel_workflow(owner: str, workflow_id: str, workdir: Path) -> dict[str, Any]:
    with _LOCK:
        workflow = _load(workdir, workflow_id, _validate_owner(owner))
        if workflow["state"] in {"COMPLETED", "CANCELLED"}:
            return workflow
        workflow["cancel_requested"] = True
        if workflow["state"] != "RUNNING":
            workflow["state"] = "CANCELLED"
            workflow["stage"] = "cancelled"
        _history(workflow, "cancel_requested")
        _save(workdir, workflow)
        return workflow


def approve_workflow(owner: str, workflow_id: str, workdir: Path, *,
                     approved: list[str] | None, rejected: list[str] | None) -> dict[str, Any]:
    owner = _validate_owner(owner)
    for label, names in (("approved", approved), ("rejected", rejected)):
        if names is not None and (not isinstance(names, list)
                                  or any(not isinstance(n, str) or not _FILENAME_RE.fullmatch(n) for n in names)):
            raise AgentError(f"{label} must be a list of clip filenames")
    with _LOCK:
        workflow = _load(workdir, workflow_id, owner)
        if workflow["state"] != "APPROVAL_PENDING":
            raise AgentError("Workflow is not awaiting approval")
        gate = next((s for s in workflow["steps"] if s["status"] == "awaiting_approval"), None)
        if gate is None:
            raise AgentError("No approval gate is pending")
        known = {c["filename"] for c in workflow["clips"]}
        for names in (approved or [], rejected or []):
            unknown = [n for n in names if n not in known]
            if unknown:
                raise AgentError(f"Unknown clip(s) for this workflow: {unknown}")
        if gate["tool"] == "gate_clips":
            for clip in workflow["clips"]:
                if clip["filename"] in (rejected or []):
                    clip["status"] = "rejected"
                elif clip["filename"] in (approved or []):
                    clip["status"] = "approved"
                elif approved:
                    clip["status"] = "rejected"  # explicit approval list is exhaustive
            if not any(c["status"] in {"approved", "rendered"} for c in workflow["clips"]):
                gate["status"] = "skipped"
                gate["detail"] = "All clips rejected at approval gate"
                workflow["state"] = "COMPLETED"
                workflow["stage"] = "completed_no_approved_clips"
                _history(workflow, "approval_rejected_all")
                _save(workdir, workflow)
                return workflow
        else:  # publish gate: approval authorizes preparation for these clips
            for clip in workflow["clips"]:
                if clip["filename"] in (rejected or []):
                    clip["status"] = "rendered_no_publish"
                elif clip["filename"] in (approved or []):
                    clip["publish_approved"] = True
                elif approved:
                    clip["publish_approved"] = False
        gate["status"] = "completed"
        gate["detail"] = f"Approved {len(approved or [])}, rejected {len(rejected or [])}"
        workflow["state"] = "RUNNING"
        _history(workflow, "approved", gate["detail"])
        _save(workdir, workflow)
        _submit(workflow_id, workdir)
        return workflow


def _submit(workflow_id: str, workdir: Path) -> None:
    with _LOCK:
        if workflow_id in _ACTIVE:
            return
        _ACTIVE.add(workflow_id)
    try:
        _EXECUTOR.submit(_run_guarded, workflow_id, Path(workdir))
    except Exception:
        with _LOCK:
            _ACTIVE.discard(workflow_id)
        raise


def _run_guarded(workflow_id: str, workdir: Path) -> None:
    try:
        _run_workflow(workflow_id, workdir)
    except Exception as exc:  # engine-level guard: never lose the workflow
        try:
            path = _state_path(workdir, workflow_id)
            workflow = json.loads(path.read_text(encoding="utf-8"))
            workflow["state"] = "FAILED"
            workflow["failure_reason"] = f"Agent engine error: {exc}"[:1000]
            _history(workflow, "engine_failed", workflow["failure_reason"])
            _save(workdir, workflow)
        except Exception:
            pass
    finally:
        with _LOCK:
            _ACTIVE.discard(workflow_id)


# --------------------------------------------------------------------------
# Tools (each idempotent; wrapped by the engine with retry/checkpoint)
# --------------------------------------------------------------------------

def _manifest(workdir: Path, worker_job_id: str) -> dict[str, Any]:
    path = Path(workdir) / worker_job_id / "clipforge_manifest.json"
    if not path.is_file():
        raise RetryableAgentError("Clip manifest is unavailable")
    return json.loads(path.read_text(encoding="utf-8"))


def _poll_job(workdir: Path, worker_job_id: str) -> None:
    deadline = time.time() + _step_timeout_seconds()
    while True:
        job = _jobs.get_job(worker_job_id)
        if job is None:
            raise RetryableAgentError("Source job not found in worker store")
        state = str(job.get("state", "")).upper()
        if state == "COMPLETED":
            return
        if state == "FAILED":
            raise RetryableAgentError(f"Source job failed: {job.get('failure_reason') or 'unknown'}")
        if time.time() >= deadline:
            raise RetryableAgentError("Timed out waiting for source job analysis")
        time.sleep(_poll_seconds())


def tool_ingest_analyze(workflow: dict[str, Any], workdir: Path) -> str:
    config = workflow["config"]
    source = config["source"]
    if source["type"] == "existing_job":
        worker_id = source["worker_job_id"]
        _poll_job(workdir, worker_id)
        workflow["worker_job_id"] = worker_id
        return f"Using completed job {worker_id}"
    client_id = uuid.uuid5(uuid.NAMESPACE_URL, f"clipforge-agent:{workflow['workflow_id']}").hex
    worker_id = _jobs.create_job(
        source["url"], Path(workdir), clip_prompt=config.get("prompt"),
        aspect_ratio=config["aspect_ratio"], audience=config.get("audience"),
        tone=config.get("tone"), client_job_id=client_id, quota_managed=True,
        transcription_language=config.get("transcription_language"),
        target_languages=config.get("target_languages") or [])
    workflow["worker_job_id"] = worker_id
    _poll_job(workdir, worker_id)
    return f"Analyzed media URL into job {worker_id}"


def _prompt_terms(prompt: str | None) -> set[str]:
    if not prompt:
        return set()
    try:
        from renderer.highlights import _stem, _tokens
        return {_stem(t) for t in _tokens(prompt)}
    except Exception:
        return {t.lower() for t in re.findall(r"[a-z0-9]+", prompt.lower()) if len(t) >= 3}


def tool_select_clips(workflow: dict[str, Any], workdir: Path) -> str:
    manifest = _manifest(workdir, workflow["worker_job_id"])
    clips = [c for c in manifest.get("clips", []) if isinstance(c.get("name"), str)
             and _FILENAME_RE.fullmatch(c["name"]) and float(c.get("duration") or 0) > 0]
    if not clips:
        raise AgentError("Source job manifest contains no usable clips")
    terms = _prompt_terms(workflow["config"].get("prompt"))
    try:
        from renderer.highlights import _stem, _tokens

        def _matches(clip: dict[str, Any]) -> bool:
            if not terms:
                return True
            text = " ".join([str(clip.get("transcript") or ""),
                             " ".join(str(c.get("text", "")) for c in clip.get("captions") or []),
                             str((clip.get("generated_metadata") or {}).get("title") or "")])
            return bool(terms & {_stem(t) for t in _tokens(text)})
    except Exception:
        def _matches(clip: dict[str, Any]) -> bool:
            return True
    matched = [c for c in clips if _matches(c)]
    pool = matched if matched else clips
    # Approved optimization profile (Phase 9): only when this workflow
    # explicitly enables it, and only an *active* (human-applied) version.
    # Adjustments are bounded ordering boosts recorded in history; the
    # stored Phase 1 score is never modified.
    profile_note = ""
    if workflow["config"].get("use_optimization_profile"):
        try:
            profile = _predictive.get_active_profile(workdir, workflow["owner_user_id"])
        except Exception:
            profile = None
        if profile:
            adjustments = profile.get("adjustments") or {}
            topic_boosts = adjustments.get("topic_boosts") or {}
            preferred_buckets = set(adjustments.get("preferred_duration_buckets") or [])

            def _adjustment(clip: dict[str, Any]) -> float:
                boost = 0.0
                topics = [str(t).lower() for t in ((clip.get("intelligence") or {}).get("topics") or [])]
                for topic in topics:
                    boost += float(topic_boosts.get(topic, 0) or 0) * 10.0
                bucket = _predictive.duration_bucket(float(clip.get("duration") or 0) or None)
                if bucket in preferred_buckets:
                    boost += 1.0
                return min(5.0, boost)

            pool.sort(key=lambda c: (-(float(c.get("score") or 0) + _adjustment(c)), c["name"]))
            profile_note = f" with approved optimization profile v{profile.get('version')} ordering"
            _history(workflow, "optimization_profile_applied", profile_note.strip())
        else:
            profile_note = " (optimization profile requested but none active)"
            pool.sort(key=lambda c: (-float(c.get("score") or 0), c["name"]))
    else:
        pool.sort(key=lambda c: (-float(c.get("score") or 0), c["name"]))
    selected = pool[: workflow["config"]["target_count"]]
    workflow["clips"] = [{
        "filename": c["name"],
        "score": float(c.get("score") or 0),
        "status": "selected",
        "metadata_status": "pending",
        "edit_id": None,
        "render_status": "pending",
        "publish_payload": None,
        "publish_approved": False,
    } for c in selected]
    note = "prompt-matched" if terms and matched else "top-scored"
    return f"Selected {len(selected)} {note}{profile_note} clip(s): {', '.join(c['filename'] for c in workflow['clips'])}"


def tool_generate_metadata(workflow: dict[str, Any], workdir: Path) -> str:
    config = workflow["config"]
    budget = config["budget"]["max_metadata_calls"]
    done = failed = 0
    for clip in workflow["clips"]:
        if clip["status"] == "rejected" or clip.get("metadata_status") == "completed":
            continue
        if workflow["usage"]["metadata_calls"] >= budget:
            clip["metadata_status"] = "skipped_budget"
            continue
        workflow["usage"]["metadata_calls"] += 1
        try:
            result = _jobs.regenerate_clip_metadata(
                workflow["worker_job_id"], clip["filename"],
                preset_id=config.get("export_preset"), tone=config.get("tone"))
        except ValueError:
            clip["metadata_status"] = "failed"
            failed += 1
            continue
        metadata = result.get("metadata") or {}
        clip["metadata"] = {
            "title": metadata.get("title"),
            "description": metadata.get("description"),
            "hashtags": metadata.get("hashtags") or [],
            "hook": metadata.get("hook"),
        }
        clip["metadata_status"] = "completed"
        if isinstance(result.get("model_usage"), dict):
            workflow["usage"]["last_model_usage"] = result["model_usage"]
        done += 1
    if done == 0 and any(c.get("metadata_status") == "failed" for c in workflow["clips"]):
        raise RetryableAgentError("Metadata generation failed for all selected clips")
    return f"Metadata generated for {done} clip(s); {failed} failed"


def _edit_settings(workflow: dict[str, Any], manifest: dict[str, Any], clip: dict[str, Any]) -> dict[str, Any]:
    config = workflow["config"]
    preset_name = config.get("editing_preset")
    preset = EDITING_PRESETS.get(preset_name, {}) if preset_name else {}
    aspect = config["aspect_ratio"]
    if config.get("export_preset"):
        aspect = validate_export_preset_for_edit(config["export_preset"], aspect)["aspect_ratio"]
    # Phase 15: when target languages were requested at ingest, prefer the
    # first localized caption track for the edit settings.
    subtitle_language = None
    localized_track = None
    targets = config.get("target_languages") or []
    if targets and isinstance(clip.get("localized"), dict):
        for _lang in targets:
            _track = clip["localized"].get(_lang)
            if isinstance(_track, dict) and isinstance(_track.get("captions"), list):
                subtitle_language = _lang
                localized_track = _track["captions"]
                break
    captions = []
    for item in (localized_track if localized_track is not None else clip.get("captions") or []):
        try:
            start, end, text = float(item["start"]), float(item["end"]), str(item.get("text", "")).strip()
        except (KeyError, TypeError, ValueError):
            continue
        if text and end > start:
            captions.append({"start": round(start, 3), "end": round(end, 3), "text": text[:300]})
    brand = config["brand"]
    settings: dict[str, Any] = {
        "trim_start": 0.0,
        "trim_end": float(clip.get("duration") or 0),
        "captions": captions,
        "aspect_ratio": aspect,
        "caption_style": config.get("caption_style") or preset.get("caption_style")
        or ((manifest.get("analysis") or {}).get("caption_style") or "karaoke"),
        "caption_position": config.get("caption_position") or preset.get("caption_position")
        or ((manifest.get("analysis") or {}).get("caption_position") or "bottom"),
        "transition": preset.get("transition", "none"),
        "transition_duration": preset.get("transition_duration", 0.5),
        "brand_template": brand["template"],
        "brand_primary_color": brand["primary_color"],
        "brand_accent_color": brand["accent_color"],
        "brand_font_family": brand["font_family"],
    }
    if preset_name:
        settings["editing_preset"] = preset_name
    if config.get("export_preset"):
        settings["export_preset"] = config["export_preset"]
    if subtitle_language:
        settings["subtitle_language"] = subtitle_language
    if config.get("dubbing"):
        settings["dubbing_enabled"] = True
        if subtitle_language:
            settings["dubbing_language"] = subtitle_language
    return settings


def tool_create_edits(workflow: dict[str, Any], workdir: Path) -> str:
    manifest = _manifest(workdir, workflow["worker_job_id"])
    by_name = {c.get("name"): c for c in manifest.get("clips", [])}
    created = 0
    for clip in workflow["clips"]:
        if clip["status"] == "rejected" or clip.get("edit_id"):
            continue
        source_clip = by_name.get(clip["filename"])
        if source_clip is None:
            raise RetryableAgentError(f"Clip {clip['filename']} disappeared from manifest")
        state = _jobs.create_clip_edit(workflow["worker_job_id"], clip["filename"], Path(workdir),
                                       _edit_settings(workflow, manifest, source_clip))
        clip["edit_id"] = state["edit_id"]
        created += 1
    return f"Created {created} saved edit(s) ({sum(1 for c in workflow['clips'] if c.get('edit_id'))} total)"


def tool_render_clips(workflow: dict[str, Any], workdir: Path) -> str:
    budget = workflow["config"]["budget"]["max_renders"]
    rendered = 0
    for clip in workflow["clips"]:
        if clip["status"] == "rejected" or not clip.get("edit_id"):
            continue
        if clip.get("render_status") == "completed":
            rendered += 1
            continue
        if workflow["usage"]["renders_submitted"] >= budget and clip.get("render_status") != "submitted":
            clip["render_status"] = "skipped_budget"
            continue
        if clip.get("render_status") != "submitted":
            _jobs.render_clip_edit(workflow["worker_job_id"], clip["edit_id"], Path(workdir))
            workflow["usage"]["renders_submitted"] += 1
            clip["render_status"] = "submitted"
            _save(workdir, workflow)
        deadline = time.time() + _step_timeout_seconds()
        while True:
            state = _jobs.get_clip_edit(workflow["worker_job_id"], clip["edit_id"], Path(workdir))
            if state is None:
                raise RetryableAgentError("Saved edit disappeared during render")
            status = str(state.get("state", "")).upper()
            if status == "COMPLETED":
                clip["render_status"] = "completed"
                if clip["status"] in {"selected", "approved"}:
                    clip["status"] = "rendered"
                rendered += 1
                break
            if status == "FAILED":
                clip["render_status"] = "failed"
                clip["render_failure"] = str(state.get("failure_reason") or "render failed")[:500]
                break
            if time.time() >= deadline:
                raise RetryableAgentError(f"Render timed out for {clip['filename']}")
            time.sleep(_poll_seconds())
    return f"Rendered {rendered} clip(s)"


def tool_prepare_publish(workflow: dict[str, Any], workdir: Path) -> str:
    config = workflow["config"]
    publish = config.get("publish") or {}
    policy = config["approval_policy"]
    prepared = 0
    for clip in workflow["clips"]:
        if clip.get("render_status") != "completed" or clip.get("publish_payload"):
            continue
        if clip["status"] == "rejected":
            continue
        authorized = bool(clip.get("publish_approved")) or (
            policy == "auto_publish_explicit" and config.get("publish_authorized"))
        if not authorized:
            clip["publish_status"] = "not_authorized"
            continue
        metadata = clip.get("metadata") or {}
        hashtags = [str(h).lstrip("#") for h in (metadata.get("hashtags") or [])][:30]
        caption_bits = [metadata.get("description") or metadata.get("title") or ""]
        caption = caption_bits[0].strip()
        clip["publish_payload"] = {
            "provider": publish.get("provider"),
            "preset_id": publish.get("preset_id") or config.get("export_preset"),
            "caption": caption[:2200],
            "hashtags": hashtags,
            "scheduled_at": publish.get("scheduled_at"),
            "timezone": publish.get("timezone") or "UTC",
            "worker_job_id": workflow["worker_job_id"],
            "supabase_job_id": config["source"].get("supabase_job_id"),
            "clip_filename": clip["filename"],
            "edit_id": clip.get("edit_id"),
            "idempotency_key": f"agent:{workflow['workflow_id']}:{clip['filename']}",
            "status": "prepared_not_published",
        }
        clip["publish_status"] = "prepared_not_published"
        prepared += 1
    return f"Prepared {prepared} publication(s) for the Phase 5 publishing queue (none submitted to providers)"


def tool_finalize(workflow: dict[str, Any], workdir: Path) -> str:
    return "Workflow finalized"


_TOOLS: dict[str, Callable[[dict[str, Any], Path], str]] = {
    "tool_ingest_analyze": tool_ingest_analyze,
    "tool_select_clips": tool_select_clips,
    "tool_generate_metadata": tool_generate_metadata,
    "tool_create_edits": tool_create_edits,
    "tool_render_clips": tool_render_clips,
    "tool_prepare_publish": tool_prepare_publish,
    "tool_finalize": tool_finalize,
}


def _boundary(workflow: dict[str, Any], workdir: Path) -> str:
    """Returns 'run' | 'paused' | 'cancelled' after applying control flags."""
    if workflow.get("cancel_requested"):
        workflow["state"] = "CANCELLED"
        workflow["stage"] = "cancelled"
        _history(workflow, "cancelled")
        _save(workdir, workflow)
        return "cancelled"
    if workflow.get("pause_requested"):
        workflow["state"] = "PAUSED"
        workflow["stage"] = "paused"
        _history(workflow, "paused")
        _save(workdir, workflow)
        return "paused"
    return "run"


def _run_workflow(workflow_id: str, workdir: Path) -> None:
    path_workdir = Path(workdir)
    workflow = json.loads(_state_path(path_workdir, workflow_id).read_text(encoding="utf-8"))
    max_attempts = _max_attempts()
    while True:
        if _boundary(workflow, path_workdir) != "run":
            return
        step = next((s for s in workflow["steps"] if s["status"] in {"pending", "running"}), None)
        if step is None:
            failed = [s for s in workflow["steps"] if s["status"] == "failed"]
            workflow["state"] = "FAILED" if failed else "COMPLETED"
            workflow["stage"] = "failed" if failed else "completed"
            if failed and not workflow.get("failure_reason"):
                workflow["failure_reason"] = f"Step {failed[0]['id']} failed: {failed[0].get('error')}"
            _history(workflow, "completed" if not failed else "failed", workflow["stage"])
            _save(path_workdir, workflow)
            return
        if step["tool"].startswith("gate_"):
            step["status"] = "awaiting_approval"
            step["started_at"] = time.time()
            workflow["state"] = "APPROVAL_PENDING"
            workflow["stage"] = step["id"]
            _history(workflow, "approval_pending", step["id"])
            _save(path_workdir, workflow)
            return
        step["status"] = "running"
        step["attempts"] += 1
        step["started_at"] = time.time()
        workflow["stage"] = step["id"]
        _save(path_workdir, workflow)
        try:
            detail = _TOOLS[step["tool"]](workflow, path_workdir)
            step["status"] = "completed"
            step["detail"] = detail[:1000]
            step["error"] = None
            _history(workflow, "step_completed", f"{step['id']}: {detail}")
        except AgentError as exc:  # permanent: no blind retry
            step["status"] = "failed"
            step["error"] = str(exc)[:1000]
            _history(workflow, "step_failed_permanent", f"{step['id']}: {exc}")
        except Exception as exc:
            step["error"] = str(exc)[:1000]
            if step["attempts"] < max_attempts:
                step["status"] = "pending"
                _history(workflow, "step_retry", f"{step['id']} attempt {step['attempts']}: {exc}")
                _save(path_workdir, workflow)
                time.sleep(min(30.0, (2 ** step["attempts"])) * max(_poll_seconds(), 0.05))
                continue
            step["status"] = "failed"
            _history(workflow, "step_failed", f"{step['id']}: {exc}")
        step["finished_at"] = time.time()
        _save(path_workdir, workflow)


def resume_interrupted_workflows() -> int:
    resumed = 0
    root = _jobs._WORKDIR / "agent-workflows"
    if not root.is_dir():
        return 0
    for path in root.glob("*/workflow.json"):
        try:
            workflow = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if workflow.get("state") == "RUNNING":
            # A step interrupted mid-flight returns to pending for safe retry;
            # tools are idempotent per clip/step.
            for step in workflow.get("steps", []):
                if step.get("status") == "running":
                    step["status"] = "pending"
            try:
                _save(_jobs._WORKDIR, workflow)
                _submit(workflow["workflow_id"], _jobs._WORKDIR)
                resumed += 1
            except Exception:
                continue
    return resumed


# --------------------------------------------------------------------------
# Memory + strategy
# --------------------------------------------------------------------------

def get_memory(owner: str, workdir: Path) -> dict[str, Any]:
    return _load_memory(workdir, _validate_owner(owner))


def update_memory(owner: str, preferences_raw: Any, workdir: Path) -> dict[str, Any]:
    owner = _validate_owner(owner)
    updates = validate_memory_preferences(preferences_raw)
    current = _load_memory(workdir, owner)["preferences"]
    merged = {**current, **updates}
    path = _memory_path(workdir, owner)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.part")
    payload = {"owner_user_id": owner, "preferences": merged, "updated_at": time.time()}
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return payload


def delete_memory(owner: str, workdir: Path) -> dict[str, Any]:
    owner = _validate_owner(owner)
    path = _memory_path(workdir, owner)
    path.unlink(missing_ok=True)
    return {"owner_user_id": owner, "preferences": {}, "updated_at": None, "deleted": True}


def regenerate_workflow_clip_metadata(owner: str, workflow_id: str, filename: str,
                                      workdir: Path) -> dict[str, Any]:
    owner = _validate_owner(owner)
    if not _FILENAME_RE.fullmatch(filename or ""):
        raise AgentError("Invalid clip filename")
    with _LOCK:
        workflow = _load(workdir, workflow_id, owner)
        clip = next((c for c in workflow["clips"] if c["filename"] == filename), None)
        if clip is None:
            raise FileNotFoundError("Clip is not part of this workflow")
        if workflow["usage"]["metadata_calls"] >= workflow["config"]["budget"]["max_metadata_calls"]:
            raise AgentError("Metadata budget for this workflow is exhausted")
        workflow["usage"]["metadata_calls"] += 1
        result = _jobs.regenerate_clip_metadata(
            workflow["worker_job_id"], filename,
            preset_id=workflow["config"].get("export_preset"), tone=workflow["config"].get("tone"))
        metadata = result.get("metadata") or {}
        clip["metadata"] = {"title": metadata.get("title"), "description": metadata.get("description"),
                            "hashtags": metadata.get("hashtags") or [], "hook": metadata.get("hook")}
        clip["metadata_status"] = "completed"
        _history(workflow, "metadata_regenerated", filename)
        _save(workdir, workflow)
        return workflow


def strategy_recommendations(owner: str, worker_job_id: str, workdir: Path,
                             records: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Recommendations from project data; measured feedback kept separate."""
    _validate_owner(owner)
    if not _WORKER_RE.fullmatch(worker_job_id or ""):
        raise AgentError("worker_job_id must be a 32-hex worker job ID")
    manifest = _manifest(Path(workdir), worker_job_id)
    clips = manifest.get("clips") or []
    recommendations: list[dict[str, str]] = []
    ranked = sorted(clips, key=lambda c: -float(c.get("score") or 0))
    if ranked:
        top = ranked[0]
        recommendations.append({
            "kind": "clip_priority",
            "recommendation": f"Prioritize '{top.get('name')}' (score {float(top.get('score') or 0):.1f}) for the next edit cycle.",
            "basis": "Manifest explainable scores from the completed analysis (measured model output, not audience results).",
        })
    topics: list[str] = []
    for clip in ranked:
        for topic in ((clip.get("intelligence") or {}).get("topics") or []):
            if topic not in topics:
                topics.append(str(topic))
    if topics:
        recommendations.append({
            "kind": "content_opportunities",
            "recommendation": f"Develop follow-up content around: {', '.join(topics[:5])}.",
            "basis": "Topics detected by the Phase 6 intelligence layer in this project's clips.",
        })
    if ranked:
        recommendations.append({
            "kind": "publishing_frequency",
            "recommendation": f"This source yielded {len(ranked)} scored clip(s); stagger releases of the top clips rather than publishing all at once.",
            "basis": "Clip count from the completed manifest. No posting-time or frequency performance data is available in the worker.",
        })
    feedback = evaluate_feedback(records or [])
    return {
        "worker_job_id": worker_job_id,
        "recommendations": recommendations,
        "measured_feedback": feedback,
        "note": "Recommendations are planning suggestions derived from project data; measured_feedback contains only verified records supplied by the caller, with immature/incomplete records counted as skipped, never as zero.",
    }


def analytics_review(owner: str, workdir: Path, worker_job_id: str | None = None,
                     records: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Phase 9 agent report: verified facts, predictions, and recommendations
    kept in separate sections. Applying any proposed profile still requires
    the explicit profile endpoints (human approval); this never mutates
    scoring weights, schedules, or publications."""
    owner = _validate_owner(owner)
    workdir = Path(workdir)
    intelligence = _predictive.content_intelligence(workdir, owner)
    facts: dict[str, Any] = {
        "records_stored": intelligence["totals"]["records_stored"],
        "usable_records": intelligence["totals"]["usable_records"],
        "by_platform": intelligence["by_platform"],
        "by_topic": intelligence["by_topic"],
        "by_duration_bucket": intelligence["by_duration_bucket"],
        "fatigue_signals": intelligence["fatigue_signals"],
        "findings": intelligence["findings"],
        "limitations": intelligence["limitations"],
    }
    predictions: list[dict[str, Any]] = []
    for platform in sorted(intelligence["by_platform"]):
        predictions.append(_predictive.predict(
            workdir, owner, {"platform": platform, "duration_seconds": 30}))
    recommendations: list[dict[str, str]] = []
    best = intelligence["publishing"]["best_windows_local"]
    if best:
        hours = ", ".join(str(w["hour_local"]) for w in best)
        recommendations.append({
            "kind": "publishing_windows",
            "recommendation": f"Historical medians favor local publish hours {hours} (see evidence counts in facts).",
            "basis": "Median engagement rate per publish hour from synced verified records; small samples are labelled in limitations.",
        })
    frequency = intelligence["publishing"]["frequency"]
    if frequency.get("posts_per_week") is not None:
        recommendations.append({
            "kind": "posting_frequency",
            "recommendation": f"Your measured cadence is about {frequency['posts_per_week']} post(s)/week over {frequency['span_days']} days; treat changes as experiments, not certainties.",
            "basis": "Count of synced published records across the observed span.",
        })
    profile_proposal = None
    try:
        candidate = _predictive.propose_profile(workdir, owner)
        profile_proposal = {
            "version": candidate["version"],
            "status": candidate["status"],
            "adjustments": candidate["adjustments"],
            "note": "Draft only. It takes effect only after explicit application (and only for workflows that enable it).",
        }
    except _predictive.PredictiveError as exc:
        profile_proposal = {"status": "unavailable", "note": str(exc)}
    report: dict[str, Any] = {
        "kind": "agent_analytics_review",
        "owner_user_id": owner,
        "facts": facts,
        "predictions": predictions,
        "recommendations": recommendations,
        "proposed_optimization_profile": profile_proposal,
        "note": "Facts are measured provider values. Predictions are baseline estimates with confidence. "
                "Recommendations are suggestions from observed associations, not causal guarantees.",
    }
    if worker_job_id:
        report["project_strategy"] = strategy_recommendations(owner, worker_job_id, workdir, records=records or [])
    return report


def list_workflow_templates() -> list[dict[str, Any]]:
    return [
        {"id": "clip_batch_manual", "label": "Clip batch — manual approval",
         "config": {"approval_policy": "manual", "generate_metadata": True, "render": True}},
        {"id": "clip_batch_pre_render", "label": "Clip batch — approve before render",
         "config": {"approval_policy": "pre_render", "generate_metadata": True, "render": True}},
        {"id": "clip_batch_pre_publish", "label": "Clip batch — approve before publishing prep",
         "config": {"approval_policy": "pre_publish", "generate_metadata": True, "render": True}},
        {"id": "metadata_refresh", "label": "Metadata refresh only",
         "config": {"approval_policy": "pre_publish", "generate_metadata": True, "render": False}},
    ]
