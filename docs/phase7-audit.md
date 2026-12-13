# Phase 7 audit — professional AI video production

Baseline: both repos on `main` after Phases 1-6 merged (backend `d9d2000`,
frontend `33ccf44`).

## Existing (reuse)
- Render: Remotion `Composition.tsx` (captions karaoke/bold/minimal, fade,
  B-roll video overlays, brand logo/colors/fonts/templates classic/creator/
  clean/neon) driven by `pipeline._render_with_remotion` props; FFmpeg trim +
  `_clean_audio` (highpass/lowpass/afftdn/loudnorm) in jobs/pipeline.
- Reframing: cv2 Haar frontal faces -> `render_config.track_subject_keyframes`
  (multi-track, hysteresis, deadband, slew clamp) -> Remotion `focusAt`;
  centre fallback. Speech ranges passed to tracker are caption ranges.
- B-roll: user-uploaded assets staged at job creation (max 3, Supabase signed
  URLs), keyword-token intersection placement (`pipeline._broll_placements`,
  first match, <=4s), explicit placements validated in
  `render_config.validate_broll_placements`; editor can only disable/keep
  automatic placements (no suggestion/replace/remove UI).
- Brand Kit: logo staged server-side from private bucket (signed URL resolved
  in frontend proxy), template/colors/font in edit settings. No intro/outro,
  lower thirds, or callouts.
- Audio: cleanup + loudness only; no clarity EQ, music, ducking, or fades.
- Auto-Editor ranges drive initial clip selection only; edit renders have no
  pause removal. No dynamic zoom, emphasis beyond karaoke pop, editing
  presets, or AI-generated visuals anywhere.
- Orchestration (Phase 6): text provider abstraction with ledger/cache;
  no image task. Generated-metadata endpoint is the template for
  manifest-derived regeneration endpoints.

## Gaps -> Phase 7 plan (additive; legacy settings render identically)
- `renderer/production.py` (pure): editing presets (podcast/interview/
  educational/documentary/business/entertainment/fast-paced) with documented
  apply semantics (preset fills defaults, explicit non-defaults win);
  contextual B-roll suggestions (stem/topic matching over captions +
  intelligence topics, scene-boundary snapping, licence/source gate for
  external assets, explanations, non-overlap); pause-cut computation +
  caption/placement/keyframe remapping + FFmpeg trim/concat filter builder;
  emphasis zoom windows; callouts.
- `render_config`: clarity EQ (off = legacy chain byte-identical), music
  mix/ducking filter builder (sidechaincompress when ducking).
- Pipeline: profile-face cascade union in focus detection, diarized speaker
  ranges for tracking, suggestion-based B-roll with topics/scenes, music mix
  with original-audio fallback, image overlays in Remotion props.
- Jobs/API: production settings on `ClipEditRequest` (preset, zoom, callouts,
  intro/outro text, remove-pauses, clarity, music URL/volume/ducking/fades,
  generated placements) with pause-cut computation and validation at save;
  `POST /production/suggest`, `POST /generated-visual`,
  `GET /generated-visuals/{job}`, `GET /generated-visual/{job}/{index}`;
  image provider in orchestration gated by env, per-job cap, Pillow-validated,
  sidecar metadata (prompt/provider/model/source/licence note).
- Remotion: zoom scale windows, lower-third callouts, branded intro/outro
  cards, image B-roll overlays. All props optional -> legacy renders unchanged.
- Frontend: preset picker (mirrored pure definitions), production controls,
  B-roll suggestion apply/remove, generated-visual generate/place/remove,
  music URL/volume/ducking, clarity, pause-removal toggle, intro/outro text.
  Every control maps to a validated backend field; generation button is
  disabled with an explanation when the deployment has no image provider.
