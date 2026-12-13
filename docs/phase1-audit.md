# ClipForge Phase 1 audit (AI Clipping Engine)

Status: written before Phase 1 code changes. Scope: Phase 1 only.

## Repositories inspected

- Frontend `ava2lon/clipforge` (Next.js): clip library
  `src/features/clips/clip-grid.tsx`, manifest adapter
  `src/features/editor/adapters/clip-edit-adapter.ts`, editor types
  `src/features/editor/types.ts`, Studio service
  `src/services/ava2lon-studio.ts`, upload workflow
  `src/features/upload/upload-workflow.tsx`, job route
  `src/app/api/studio/jobs/route.ts`.
- Backend `ava2lon/clipforge-studio-backend` (FastAPI): `api.py`,
  `renderer/pipeline.py`, `renderer/jobs.py`, `renderer/ingestion.py`,
  `renderer/capabilities.py`, existing tests.

Stack preserved: WhisperX (`m-bain/whisperX`), PySceneDetect
(`Breakthrough/PySceneDetect`), Auto-Editor (`WyattBlue/auto-editor`),
Remotion (`remotion-dev/remotion`), FFmpeg/FFprobe. No replacement.

## Existing backend pipeline (reusable, kept)

`analyze_and_extract`: probe -> PySceneDetect `_scene_times` ->
Auto-Editor `_auto_editor_ranges` (silence ranges) -> WhisperX
`_transcribe` (optional forced alignment; word timings kept when
available) -> `_rank_candidates` -> FFmpeg extraction -> optional audio
cleanup -> Remotion render with captions/face-focus/B-roll ->
`jobs.py` manifest + ZIP. Auth (`X-API-Key`), Supabase signed-URL and
direct/social ingestion limits, quota-managed fields
(`max_source_duration_seconds`, `quota_managed`, `client_job_id`),
SQLite job store, retry/resume from `clipforge-options.json`, and
retention cleanup are unchanged in Phase 1.

Existing manifest clip contract (must stay): `name`, `start`, `end`,
`duration`, `score`, `virality_score` (equal), `transcript`,
`captions[]`, `score_factors`, `score_reasons`, `prompt_match`,
`active_ratio`, editor-source/render metadata. Analysis block:
`transcription`, `scene_detection`, `silence_analysis`, `selection`,
`clip_prompt`, aspect/caption settings.

## Weaknesses found in current highlight detection (`_rank_candidates`/`_candidate_score`)

1. Boundaries: start is blindly `segment.start - 1.0s` and end
   `segment.end + 0.8s`, which can bleed into the previous/next sentence.
   No sentence-boundary snapping; a clip can start/end mid-sentence.
2. Hook/context are shallow: hook patterns searched anywhere in the
   window (not the opening), "weak open" only penalises a few leading
   words, context is basically token count >= 12. No standalone-context,
   narrative-arc, climax/conclusion, or speaker-change signals.
   `_transcribe` also drops any speaker label.
3. No emotion, information/entertainment value, or duration-suitability
   factors. Scene factor only checks a scene within 2s of the start and
   scores 0 when scene detection returned nothing. Silence is only the
   Auto-Editor active ratio; long internal transcript gaps are ignored.
4. Prompt discovery is literal-token only: intent prompts such as
   "funny moments" or "controversial statements" match nothing because
   those words rarely occur in transcripts, so such jobs return no
   candidates and fail. No explanations for *why* a clip matched.
5. Ranking: greedy non-overlap only; near-duplicate repeated text with
   no temporal overlap is not suppressed. Tie-breaking is
   `(score, start, end)` but scoring is not fully input-order stable
   for malformed/duplicate segments.
6. Robustness: short sources shorter than `CLIP_MIN_SECONDS` (default
   20s) yield no candidates. Malformed segments (non-finite times,
   `end <= start`, empty text) are only partially filtered; nothing
   renormalises/clamps units to `[0, duration]` before scoring.
7. Config: only env `CLIP_MIN_SECONDS/CLIP_MAX_SECONDS/CLIP_MAX_COUNT`.
   No per-job target duration/clip count, no configurable scoring
   weights, despite the frontend already collecting a prompt.
8. Frontend: factor labels cover only the 7 legacy factors and the grid
   shows `slice(0, 6)`; factor values are contributions in points but
   rendered with `%`. `prompt_match`/prompt explanations are not parsed
   by the clip library, editor adapter, or Studio service types, so
   prompt relevance cannot be displayed. The upload prompt placeholder
   examples ("funny moments about dogs") already promise intent search
   that the backend cannot honour.

## Plan (implemented in this phase, additive/backward-compatible)

- New pure, typed module `renderer/highlights.py`: segment
  normalisation (malformed/short/silence handling), sentence units from
  WhisperX words, boundary snapping to sentence/word edges, explainable
  multi-factor scoring with configurable weights, intent-aware prompt
  discovery (transparent lexicons, no trained model, no fabricated
  engagement metrics), deterministic ranking with overlap +
  near-duplicate (token Jaccard) suppression. `pipeline.py` keeps
  WhisperX/scene/Auto-Editor/FFmpeg/Remotion stages and delegates
  candidate generation to it.
- `POST /clips` gains optional `target_duration_seconds`, `min_clip_seconds`,
  `max_clip_seconds`, `max_clips`, `score_weights` (all optional;
  omitted = current behaviour/env defaults). Scores stay 0-100 with
  legacy fields preserved; `score_factors` gains new contributing
  factors (points, still summing to `score`), plus additive
  `score_factor_details`, `score_explanation`, `prompt_terms_matched`,
  `prompt_intents`, `prompt_explanation`. Manifest `analysis` gains
  `scoring` (weights + "not a virality prediction" disclaimer) and
  `clip_config`. Option persistence/resume extended compatibly (old
  option files without the new keys still load).
- Frontend: parse/display only fields the backend actually returns
  (factors incl. new labels, prompt relevance/explanations), keep
  legacy manifests working, thread optional target duration/clip count
  through upload -> job route -> Studio service. No new editor (Phase 2+).
- Tests: scoring, boundaries, prompt intents, dedup/determinism,
  API-schema compatibility additions in `tests/test_highlights.py`;
  legacy factor-set assertion updated to the extended set.
