---
title: ClipForge Studio Backend
emoji: 🎬
colorFrom: blue
colorTo: purple
sdk: docker
app_port: 7860
pinned: false
---

# ClipForge Studio Backend

Docker-based video processing API for the ClipForge frontend. This repository is the source of truth; it is not mirrored from the previously empty Hugging Face Space.

## Processing stack

- WhisperX — speech transcription and optional forced alignment.
- PySceneDetect — content-based scene boundary detection.
- Auto-Editor — exports its stable v1 cut list using audio activity detection; retained ranges contribute to candidate ranking.
- Remotion — renders each extracted clip in 9:16, 1:1 or 16:9 (at the snapped source frame rate) with WhisperX-derived animated word captions, optional fades and B-roll overlays. See `docs/phase2-audit.md`.
- FFmpeg / FFprobe — media validation, accurate clip extraction and encoding.

## Implemented

- Authenticated FastAPI endpoints matching the current frontend contract: `POST /clips`, `GET /status/{job_id}`, and `GET /download/{job_id}`.
- HTTPS Supabase signed-URL ingestion plus direct public HTTPS MP4 ingestion. Direct downloads use DNS/IP validation, pinned TLS connections, redirect revalidation, content-type and MP4 signature checks, streaming byte limits and a 15-minute download deadline.
- Social URL ingestion for YouTube, TikTok, Facebook and Instagram using yt-dlp without requiring users to connect an account, provide OAuth credentials or supply browser cookies. URL acceptance does not guarantee retrieval: platform-side sign-in, age, bot-verification, privacy, regional or rate-limit controls can block an otherwise public link. ClipForge reports those failures rather than bypassing access controls. Direct public HTTPS MP4 remains the most reliable URL-ingestion path.
- WhisperX transcript-driven candidate selection over sentence units (see `docs/phase1-audit.md`): boundary-snapped windows, explainable multi-factor heuristic scoring (hook, emotion cues, information value, narrative/standalone context, ending, speech density, scene/audio activity, duration fit, prompt relevance), intent-aware prompt discovery (funny/controversial/emotional/actionable-business plus literal topics), deterministic ranking with overlap and near-duplicate suppression, FFmpeg extraction and ZIP manifest packaging. Scores are heuristics only — not a virality or engagement prediction.
- Optional user-supplied B-roll: up to three MP4/MOV/MKV/WebM assets, 50 MB each and 100 MB combined. The frontend uploads assets to the authenticated user’s project storage; the backend accepts only signed Supabase Storage URLs, stages and probes each video, and inserts a muted overlay when a supplied keyword matches a transcript caption. Unmatched assets are not inserted. Placement is deterministic lexical matching, not semantic AI or an editable timeline.
- Configurable worker concurrency and queue admission limit.
- Editor source retention: each generated clip keeps its clean pre-caption source and face-focus metadata inside the parent job workspace; these files are excluded from the user ZIP.
- Versioned editor state and asynchronous Remotion exports: validated trim ranges, editable word-level captions, aspect ratio, caption style/position, fade settings and four accent-color brand templates (Classic, Creator, Clean, Neon).
- Per-clip edited MP4 rendering reuses the same Remotion composition and FFmpeg pipeline; the original generated clip remains unchanged.
- Phase 2 rendering settings on saved edits (all optional, backward-compatible): subject-aware reframing (`reframing_mode` auto/center/manual with a stable multi-face tracker — greedy matching, presence-weighted scoring, switch hysteresis relaxed during speech, deadband and slew-rate limits — that falls back to manifest keyframes, then centre crop), caption font scale and text/background colours with per-aspect-ratio safe-area offsets, configurable FFmpeg audio cleanup (loudness target −24…−9 LUFS, optional noise reduction; the original audio remains the fallback), fade validation against trim length, and explicit B-roll placements (`broll_placements` with asset index, trimmed-output start/end, source trim and volume; `null` keeps automatic placements, `[]` disables B-roll). Output frame rate is snapped to a standard rate (24/25/30/48/50/60) and every render is ffprobe-validated for dimensions, fps, duration and audio.
- Health and capability endpoints.
- SQLite-backed job metadata and automatic restart recovery when a complete source file was staged before interruption.
- Automatic workspace and database cleanup for completed/failed jobs after the retention window (default seven days); cleanup runs hourly. Creating or rendering an edit refreshes the parent job’s retention timestamp, and startup recovery only resumes edits that fit within the global worker admission limit.

Candidate scores are deterministic heuristics based on speech density, an opening-hook assessment, emotional/informational lexical cues, narrative completeness and standalone context, ending quality, PySceneDetect scene boundaries, Auto-Editor active-audio overlap, duration suitability, and optional prompt relevance. Factor weights are configurable (`score_weights` per job or `CLIPFORGE_SCORE_WEIGHTS_JSON`) and every clip carries `score_factors` (points summing to `score`), `score_factor_details`, `score_explanation`, and prompt-match explanations when a prompt was used. They are not a trained virality predictor, must not be marketed as such, and prompt intents are transparent lexical matching, not semantic understanding.

## Important deployment limitations

- Job metadata and artifact references are stored in SQLite at `CLIPFORGE_DB_PATH` (default `/data/clipforge.sqlite3`). Mount persistent Hugging Face Space storage at `/data` to retain completed jobs and ZIP files across container rebuilds. On restart, jobs with a fully staged source file are automatically requeued from that local file; jobs interrupted during download are marked failed and must be resubmitted. Signed source URLs are intentionally not stored. This remains a single-container design; multiple replicas are not supported.
- Completed and failed job records, source files, generated clips, retained editor-source media, saved edit versions and edited MP4 exports are removed after the parent job retention period. Editor state is currently persisted in the same job workspace, not yet in a separate durable user-owned editor-project table. Set `CLIPFORGE_JOB_RETENTION_SECONDS` to change it (minimum one hour); set `CLIPFORGE_CLEANUP_INTERVAL_SECONDS` to change the cleanup polling interval (minimum five minutes).
- The job pipeline invokes WhisperX, PySceneDetect, Auto-Editor, Remotion and FFmpeg. Auto-Editor silence intervals and Remotion caption overlays are integrated, but require an end-to-end test against real source media and the target Space hardware.
- Face-aware reframing uses sampled Haar frontal-face detection with multi-face tracking and falls back to center crop when detection is unavailable. It is not true active-speaker localization: WhisperX diarization identifies who speaks, not where they sit on screen, so speech activity only relaxes the subject-switch barrier. Profile/occluded/small faces Haar misses will not be tracked. B-roll has automatic keyword placement plus validated explicit placements, but there is no stock-footage search or timeline UI yet, and no transitions between separate clips. CPU-only Remotion renders are serialized per worker (`--concurrency=2` inside one render); frame-rate snapping never upconverts beyond 60 fps.
- Protect the service with a strong `AVA2LON_STUDIO_API_KEY`. Do not expose it publicly without authentication, rate limiting, durable job storage and operational monitoring.

## Configuration

- `AVA2LON_STUDIO_API_KEY` — required API key, sent by the frontend as `X-API-Key`.
- `CLIPFORGE_WORKDIR` — job workspace; defaults to `/data`.
- `CLIPFORGE_DB_PATH` — SQLite metadata database; defaults to `/data/clipforge.sqlite3`.
- `CLIPFORGE_MAX_WORKERS` — concurrent jobs; defaults to `1`.
- `CLIPFORGE_MAX_SOURCE_BYTES` — maximum downloaded source; defaults to 500 MiB.
- Direct MP4 ingestion has a fixed 3-redirect maximum, 12-second connection timeout, 30-second read timeout and 15-minute total download deadline.
- `CLIPFORGE_JOB_RETENTION_SECONDS` — terminal-job workspace/database retention; defaults to seven days, minimum one hour.
- `CLIPFORGE_CLEANUP_INTERVAL_SECONDS` — cleanup polling interval; defaults to one hour, minimum five minutes.
- `WHISPER_MODEL` — WhisperX model; defaults to `small`.
- `WHISPER_DEVICE`, `WHISPER_COMPUTE_TYPE`, `WHISPER_BATCH_SIZE` — inference tuning.
- `CLIP_MIN_SECONDS`, `CLIP_MAX_SECONDS`, `CLIP_MAX_COUNT` — default clip selection limits (overridable per job).
- `CLIPFORGE_SCORE_WEIGHTS_JSON` — optional JSON object of scoring weights by factor name (unknown/invalid entries fall back to defaults; invalid explicit per-job weights are rejected).
- Per-job `POST /clips` fields `target_duration_seconds`, `min_clip_seconds`, `max_clip_seconds`, `max_clips`, `score_weights` are all optional and backward-compatible.

## Run

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export AVA2LON_STUDIO_API_KEY='replace-with-a-long-random-secret'
uvicorn api:app --host 0.0.0.0 --port 7860
```

## API contract

- `GET /health`, `GET /healthz` — liveness.
- `GET /capabilities` — installed runtime tools.
- `GET /metrics` — API-key-protected aggregate job states, active job/edit render counts, worker/queue limits, workspace disk capacity and retention configuration. It does not expose source URLs, job IDs, user data or filesystem paths.
- `POST /clips` — JSON body accepts a Supabase signed URL, direct public HTTPS MP4 URL, or recognized YouTube, TikTok, Facebook and Instagram URL. Optional `broll_assets` is an array of up to three objects: `{"url":"<signed Supabase Storage URL>","keywords":["office","team"]}`. B-roll URLs must use the signed-object endpoint on a Supabase project host; each asset is limited to 50 MB, combined assets to 100 MB, and each item accepts 1–8 keywords (40 characters maximum). Returns `job_id` and `source_type`. Social extraction is attempted without user OAuth or cookies, but platform restrictions can prevent retrieval; no login, CAPTCHA, anti-bot or DRM bypass is performed.
- `GET /status/{job_id}` — returns `PENDING`, `RUNNING`, `COMPLETED`, or `FAILED`.
- `POST /retry/{job_id}` — retry a failed job up to three total attempts when the source and all configured B-roll assets are already staged locally. Retry admission is atomic and obeys the global queue limit; unavailable staged inputs require resubmission.
- `GET /download/{job_id}` — ZIP artifact after completion.
- `GET /manifest/{job_id}` — completed-job manifest including editor-source references and per-clip rendering metadata.
- `GET /clip/{job_id}/{filename}` — individual generated MP4.
- `POST /edit/{job_id}/{filename}` — save a versioned edit. Body includes `trim_start`, `trim_end`, word-level `captions`, `aspect_ratio`, `caption_style`, `caption_position`, `transition`, `transition_duration` and `brand_template`, plus optional Phase 2 settings: `reframing_mode` (`auto`/`center`/`manual`), `reframing_focus_x`/`reframing_focus_y` (required for manual), `caption_font_scale`, `caption_text_color`, `caption_background_color`, `audio_cleanup` (true/false/null), `audio_loudness_target`, `audio_noise_reduction`, and `broll_placements`. Completed edits report additive `render` metadata (width/height/fps/duration/audio-cleanup/reframing mode).
- `POST /edit/{job_id}/{edit_id}/render` — queue the edited MP4 render.
- `GET /edit/{job_id}/{edit_id}` — saved edit/render status.
- `GET /edit/{job_id}/{edit_id}/download` — edited MP4 after completion.

All job and edit endpoints require `X-API-Key`.
