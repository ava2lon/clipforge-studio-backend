# ClipForge Phase 2 audit (AI editing and rendering)

Written before Phase 2 code changes; stacked on the Phase 1 branch
(Phase 1 PRs are open and not yet merged). Scope: Phase 2 only — no
Phase 3, no frontend editor rebuild.

## Existing implementation (reused)

- FFmpeg: `extract_clip` (accurate seek), `_clean_audio` (highpass/
  lowpass, `afftdn`, `loudnorm I=-16 TP=-1.5`), trim in
  `jobs._run_clip_edit`. Auto-Editor supplies silence ranges in Phase 1
  scoring only; it is not used for edit rendering.
- Remotion (`remotion/src/Composition.tsx`): one `ClipForge`
  composition. `calculateMetadata` maps 9:16/1:1/16:9 to
  1080x1920 / 1080x1080 / 1920x1080 at fixed 30 fps. Video is
  `objectFit: cover` with `objectPosition` derived from focus
  keyframes (no distortion). Captions group words (max 4, gap/punct
  breaks), karaoke/bold/minimal styles, top/center/bottom, pop on the
  active word. Fade transition modulates opacity+volume. B-roll is a
  muted full-frame `Sequence` overlay. Brand template/colors/font/logo
  props already exist and are validated in `jobs.create_clip_edit`.
- Focus: `_face_focus_keyframes` samples <=600 frames, Haar frontal
  faces, tracks only the *largest* face, smoothed (radius 2). Edit
  renders reuse the manifest keyframes filtered to the trim.
- Captions: WhisperX word timings when aligned (else segment-level),
  editable in the existing editor; `ClipEditRequest` + 
  `create_clip_edit` validate trim/captions (<=300 words, in-range),
  fonts (allowlist), hex colours. `_run_clip_edit` shifts/clamps
  captions into the trimmed timeline.
- B-roll: initial generation places user assets by keyword match
  (start = caption-0.35s, <=4s, non-overlapping, muted). Edit renders
  reuse manifest placements overlapped with the trim.
- Architecture: `_render_with_remotion` renders via shared
  `remotion/public/clip.mp4` + props file under a global lock
  (serialisation is a known constraint, kept in Phase 2). Jobs/edits
  persist `edit.json` per version; artifacts stay in the private job
  workspace; `GET /edit/.../download` serves them. Auth/quota/RLS
  ownership behaviour is in the frontend/job layers and unchanged.

## Gaps against Phase 2 requirements

1. Reframing picks the largest face with no identity tracking:
   alternating speakers make the crop jump; the silent larger face can
   win over the actual speaker; no deadband/hysteresis/slew limiting.
   No manual-focus or force-center option in edit settings.
2. Output fps is hard-coded 30 (source fps ignored); no post-render
   validation of dimensions/duration/streams/fps anywhere.
3. Captions: font family exists (brand setting) but no size scale and
   no independent text/background colours; caption offsets are fixed
   for all aspect ratios (no per-aspect safe areas); overlapping or
   degenerate caption words are not rejected at creation time.
4. Audio: cleanup is a fixed chain with no per-edit toggle, loudness
   target, or noise-reduction choice (edit inherits the clip flag).
5. Transitions: fade exists, but `transition_duration` is not checked
   against the trimmed duration (Remotion silently clamps to half the
   clip, so a setting can claim a fade that never fully happens).
6. B-roll in edits is implicit (manifest placements only): no explicit
   start/end/source-trim/mute/volume placement API, no validation that
   the referenced asset duration covers the placement.
7. No render metadata (dimensions/fps/duration/audio-cleanup/reframing)
   is recorded on edit state or clip results.

## No new dependencies

OpenCV (already via `scenedetect[opencv]`) for face detection,
FFmpeg filters already in use (`loudnorm`, `afftdn`), Remotion
existing props mechanism. New work is one pure module
`renderer/render_config.py` (aspect/fps maths, caption/audio/transition
validators, audio filter builder, B-roll placement validation,
subject-tracking pure logic), pipeline sampling that feeds it,
additive `ClipEditRequest` fields, composition prop extensions, and
post-render ffprobe validation. All new edit fields are optional with
defaults reproducing current behaviour; old saved `edit.json` files
without the new keys still render.

## Plan

- `render_config.py`: aspect dimensions, fps snapping, crop-position
  maths (mirrors the composition), caption/audio/transition/B-roll
  validation, `build_audio_filters`, multi-face tracking with
  speech-gated primary-subject selection, hysteresis, deadband and
  slew-rate limiting, centre fallback.
- Pipeline: `_clean_audio(..., loudness_target, noise_reduction)`;
  `_face_focus_keyframes(..., speech_ranges)` uses the tracker
  (largest-face behaviour only as the no-speech-ranges fallback
  inside the tracker scoring); output fps from the source stream is
  passed to Remotion; rendered outputs are ffprobe-validated and
  summarised into additive `render` metadata.
- Jobs/API: additive edit settings `reframing_mode`
  (auto|center|manual) + `reframing_focus_x/y`, `caption_font_scale`,
  `caption_text_color`, `caption_background_color`, `audio_cleanup`
  (null = legacy), `audio_loudness_target`,
  `audio_noise_reduction`, explicit `broll_placements`
  (asset_index/start/end/source_start/muted/volume, validated against
  staged assets; empty list disables inherited placements).
- Remotion: props for fps, caption scale/colours, per-aspect caption
  safe-area offsets, B-roll `startFrom`+volume.
- Frontend: types only (optional payload fields); no new controls, no
  editor rebuild.
- Tests: pure tracking/crop/fps/filter/validation units, edit-config
  rejection cases, `_run_clip_edit` forwarding (reframing modes, audio
  toggle, explicit B-roll), post-render validation, existing suites as
  regression. A real Remotion e2e render per aspect is gated on the
  Remotion binary + `CLIPFORGE_E2E_RENDER=1` (unsupported on
  Termux/Android locally; CI already bundles the composition).
