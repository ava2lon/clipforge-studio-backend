# Phase 6 audit — advanced AI intelligence

Baseline: both repos on `main` after Phases 1–5 merged (backend `0f55a41`,
frontend `e54be5e`). No open PRs.

## Existing AI architecture (reuse)

- **Transcription** (`pipeline._transcribe`): WhisperX load + forced alignment
  → word timestamps. Speaker fields are preserved *if present*, but no
  diarization pipeline is ever run, so in practice segments have no speakers.
- **Scenes**: PySceneDetect `ContentDetector` → boundary timestamps only.
- **Speech activity**: Auto-Editor ranges → active/silence ratios.
- **Highlight engine** (`highlights.rank_candidates`): sentence-unit windows,
  11 explainable factors (weights env/`score_weights`-configurable), prompt
  matching via literal stems + 4 lexical intents (controversial, funny,
  emotional, actionable_business), deterministic ranking, overlap +
  near-duplicate (trigram Jaccard ≥ 0.85) suppression. Candidate dicts already
  carry `transcript`, word `captions`, `speaker_labels`, `speaker_change_count`.
- **Prompt discovery** is keyword/stem-based with intent lexicons — no
  semantic expansion beyond the 4 intents.
- **Visual analysis** beyond scenes exists only in the Phase 2 render path
  (cv2 face tracking for reframing); nothing feeds the manifest.
- **Scoring consumers**: frontend clip library + Studio show score/factors/
  prompt explanations (Phases 1–3); Phase 5 feedback overlay (`/feedback/evaluate`)
  is separate; export presets (`renderer/export_presets.py`) validate renders.
- **Model abstraction**: none. No LLM/vision provider code, no caching, no
  cost/latency accounting. Job options persist in `clipforge-options.json`;
  manifest is written per job and is the natural regeneration source.

## Gaps vs Phase 6 requirements

G1. No multimodal timeline: speech/speaker/scene/silence/visual signals are
consumed piecemeal inside scoring, never materialised as timestamped
intelligence metadata.
G2. No speaker diarization (gated WhisperX diarization absent entirely).
G3. Visual intelligence stops at scene boundaries; no face-presence or
visual-activity signal in the manifest (and no identity — by design below).
G4. Storytelling is implicit in 11 factors; no narrative-type classification
or explicit completeness issues list.
G5. No confidence/missing-signal reporting: absent scenes default to 0.5
silently; absent speakers are invisible.
G6. Prompt discovery has no semantic expansion (synonyms), no educational /
hook / revelation / Q&A intents, and no visual-metadata search.
G7. No audience concept anywhere in ranking or metadata.
G8. No generated clip metadata (titles/hooks/descriptions/hashtags) and no
regeneration path short of reprocessing.
G9. No model orchestration: no provider abstraction, fallback, structured
validation, caching, or cost/latency tracking.

## Plan (additive; Phase 1 score byte-identical by default)

- `renderer/intelligence.py`: builds the multimodal timeline from the units
  `rank_candidates` already constructs; per-window storytelling classification
  (hook, question, advice, story, revelation, humour, controversy,
  educational, conclusion), narrative-completeness score + issue list,
  confidence + missing-signal inventory, topic extraction, audience affinity
  for the six supported audiences, platform suitability when aspect known.
  All deterministic lexicon/signal heuristics over *existing* signals — no
  new model calls, no fabricated observations.
- `highlights.rank_candidates`: optional `audience`/`tone`/`aspect_ratio`
  params; audience adjustment affects sort order only (score field unchanged,
  adjustment reported separately, default off = legacy behaviour). Extended
  prompt intents + deterministic synonym expansion with labelled explanations.
- Pipeline: optional bounded visual sampling (cv2 face presence + frame-diff
  activity, env-tunable, `CLIPFORGE_VISUAL_SAMPLE_FRAMES`; failures degrade
  to "missing signal", never invented values); optional gated WhisperX
  diarization (`CLIPFORGE_WHISPER_DIARIZE=1` + `HF_TOKEN`, best-effort).
  Visual/intelligence fields attach to candidates by timestamp.
- `renderer/orchestration.py`: provider-independent task router.
  Local deterministic provider always available; OpenAI-compatible HTTP
  provider when `CLIPFORGE_AI_API_KEY` set (per-task model env, timeout,
  bounded retry on 429/5xx, structured-output validation, fallback to local).
  Content+config-hash cache (memory + optional disk dir) prevents re-analysis
  of unchanged clips; per-call ledger records latency, tokens when returned,
  cost only when pricing env is configured (else null — never invented).
- `renderer/metadata_gen.py`: extractive generated metadata (titles from the
  hook sentence, hook, description, hashtags from topics, summary, suggested
  audience, per-preset platform copy) with fidelity validation — generated
  titles/hooks must be traceable to transcript tokens; LLM output that fails
  validation falls back to extractive. Tone variants are deterministic.
- API: `ClipRequest.audience/tone` additive; options persisted/restored;
  `POST /metadata/regenerate` regenerates from the stored manifest without
  re-running analysis (validated user overrides supported).
- Frontend: manifest types + clip library display (narrative badge, topics,
  confidence, suggested title/hook, audience scores), audience/tone selects in
  upload creation, regenerate-metadata action via Studio proxy with editable
  title/description overrides.
- Tests: backend unit/integration for timeline alignment, narrative
  completeness, scoring compatibility, audience determinism, discovery
  intents, metadata fidelity, provider fallback/caching/timeouts, regenerate
  endpoint; frontend pure-module spec + typecheck/build.

Explicit non-goals: no visual person identification (face *presence* only;
"find person X" returns an unsupported-visual-claim notice), no emotion
certainty claims (lexical cues labelled as such), no virality guarantees,
no new GPU dependency, no external calls in local/test paths.
