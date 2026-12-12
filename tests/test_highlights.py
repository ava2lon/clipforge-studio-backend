"""Phase 1 highlighting engine tests (deterministic, no media/WhisperX)."""
import random

import pytest

from renderer.highlights import (
    FACTOR_NAMES,
    parse_prompt,
    rank_candidates,
    validate_score_weights,
)
from renderer.pipeline import _candidate_score


def timeline(sentences, start=0.0, step=3.0, length=2.5):
    return [
        {"start": start + i * step, "end": start + i * step + length, "text": text}
        for i, text in enumerate(sentences)
    ]


STRONG = [
    "Stop scrolling and watch this shocking truth about how money grows?",
    "First you save a small amount because compound returns multiply every year.",
    "Then you reinvest the profit and avoid the mistake most beginners make.",
    "For example a tiny weekly deposit became thousands within five years.",
    "You must track every number and learn from each expensive failure.",
    "Finally the results surprised even the accountants who doubted the plan.",
    "That is why the point is simple and everyone can start today.",
    "So remember this lesson and build your own system step by step.",
]

BLAND = [
    "And then he talked about some weather today and stuff like that.",
    "It was kind of okay and the thing happened around then over there.",
    "So yeah that was basically it and then we went home after that.",
    "He said some words and nobody really listened to any of them.",
    "Then there was a pause and the room felt fairly ordinary overall.",
    "The topic drifted to lunch plans and other unrelated small things.",
    "And then he repeated the same point again without adding anything.",
    "So it ended somehow and that was the end of that bit.",
]


def _pairwise_trigram_jaccard_below_one(clips):
    # Selected clips must never be near-duplicates of each other.
    from renderer.highlights import _stem, _tokens

    sets = []
    for clip in clips:
        stems = [_stem(tok) for tok in _tokens(clip["transcript"])]
        sets.append({tuple(stems[i:i + 3]) for i in range(max(0, len(stems) - 2))} or {tuple(stems)})
    for i in range(len(sets)):
        for j in range(i + 1, len(sets)):
            union = sets[i] | sets[j]
            if union:
                assert len(sets[i] & sets[j]) / len(union) < 0.85


def test_strong_hook_and_conclusion_outrank_bland_filler():
    strong = rank_candidates(timeline(STRONG), [], 30.0)
    bland = rank_candidates(timeline(BLAND), [], 30.0)
    assert strong and bland
    assert strong[0]["score"] > bland[0]["score"]
    assert strong[0]["score_factor_details"]["hook_strength"]["normalized"] > \
        bland[0]["score_factor_details"]["hook_strength"]["normalized"]


def test_ending_detection_rewards_conclusions_and_penalises_dangling_ends():
    conclusion = _candidate_score(
        "Here is the full explanation with context and enough detail to stand alone. "
        "That is why the lesson matters most.", 0.0, 20.0, [], [], set())
    dangling = _candidate_score(
        "And then he started to say something about the thing because", 0.0, 20.0, [], [], set())
    assert conclusion[1]["ending_strength"] > dangling[1]["ending_strength"]


def test_score_is_normalised_explainable_and_sums_to_factors():
    clips = rank_candidates(timeline(STRONG), [3.0], 30.0)
    assert clips
    clip = clips[0]
    assert 0 <= clip["score"] <= 100
    assert clip["score"] == clip["virality_score"]
    assert set(clip["score_factors"]) == set(FACTOR_NAMES)
    assert clip["score"] == pytest.approx(sum(clip["score_factors"].values()), abs=0.11)
    for detail in clip["score_factor_details"].values():
        assert 0.0 <= detail["normalized"] <= 1.0
    assert sum(d["weight"] for d in clip["score_factor_details"].values()) == pytest.approx(100.0, abs=0.01)
    assert "not a prediction" in clip["score_explanation"]


def test_configurable_weights_change_contributions():
    only_hook = {name: 0.0 for name in FACTOR_NAMES}
    only_hook["hook_strength"] = 100.0
    clips = rank_candidates(timeline(STRONG), [], 30.0, weights=only_hook)
    assert clips
    clip = clips[0]
    assert clip["score"] == pytest.approx(clip["score_factors"]["hook_strength"], abs=0.11)
    assert clip["score_factor_details"]["hook_strength"]["weight"] == pytest.approx(100.0)


def test_invalid_score_weights_are_rejected():
    with pytest.raises(ValueError, match="Unknown score factor"):
        validate_score_weights({"virality_magic": 5.0})
    with pytest.raises(ValueError):
        validate_score_weights({"hook_strength": -1.0})
    with pytest.raises(ValueError):
        validate_score_weights({name: 0.0 for name in FACTOR_NAMES})


def test_timestamps_clamped_and_malformed_segments_skipped():
    segments = timeline(STRONG) + [
        None,
        "not-a-dict",
        {"start": "nan", "end": 999.0, "text": "broken clock"},
        {"start": 100.0, "end": 50.0, "text": "reversed segment"},
        {"start": 5.0, "end": 7.0, "text": "   "},
        {"start": 25.0, "end": 999.0, "text": "Extra tail sentence beyond the source duration here now."},
    ]
    clips = rank_candidates(segments, [], 30.0)
    assert clips
    for clip in clips:
        assert 0.0 <= clip["start"] < clip["end"] <= 30.0
        assert clip["duration"] == pytest.approx(clip["end"] - clip["start"], abs=0.011)


def test_short_video_below_default_minimum_still_yields_clips():
    segments = [{"start": 0.0, "end": 11.0,
                 "text": " ".join(STRONG)}]
    clips = rank_candidates(segments, [], 12.0)
    assert clips
    assert all(clip["end"] <= 12.0 for clip in clips)


def test_clip_does_not_span_long_silence_gap():
    first = timeline(STRONG, start=0.0)
    second = timeline(BLAND, start=200.0)
    clips = rank_candidates(first + second, [], 220.0)
    assert clips
    for clip in clips:
        assert not ("shocking truth" in clip["transcript"] and "weather today" in clip["transcript"])


def test_prompt_intents_parse_without_literal_trigger_words():
    query = parse_prompt("Find the funniest moments")
    assert query.intents == ["funny"]
    assert query.literal_terms == {}
    query = parse_prompt("Find moments about jazz piano")
    assert set(query.literal_terms.values()) == {"jazz", "piano"}


def _prompt_clips(sentences, prompt):
    return rank_candidates(timeline(sentences), [], 40.0, prompt=prompt)


def test_prompt_discovery_funny_without_literal_funny_word():
    sentences = [
        "The chef slipped on a banana peel and everyone started laughing loudly.",
        "Ha ha, he wore the colander as a helmet while telling another joke.",
        "The audience giggled because the punchline landed completely flat.",
        "Everyone was grinning and smiling through the whole silly routine.",
        "Then the comedian told one more joke and the crowd laughed again.",
        "It was a hilarious bit about a runaway shopping trolley story.",
        "The silly story ended with the whole room laughing together loudly.",
        "Finally he bowed while everyone kept giggling and clapping along.",
    ]
    clips = _prompt_clips(sentences, "Find the funniest moments")
    assert clips
    assert all(clip["prompt_intents"] == ["funny"] for clip in clips)
    assert all(clip["prompt_explanation"] for clip in clips)


def test_prompt_discovery_controversial_and_emotional_and_business():
    controversial = [
        "That policy is wrong and completely ridiculous, critics hate it loudly.",
        "I disagree strongly because the idea is unfair and absurd to many.",
        "People argue heatedly that the statement is nonsense and outrageous.",
        "The debate turned angry when someone called the plan stupid and unfair.",
        "Supporters hate being told their favourite idea is wrong every day.",
        "It is a controversial topic where nobody agrees on anything at all.",
        "Critics call it ridiculous nonsense and the argument keeps raging on.",
        "That is why this wrongheaded idea sparks such an angry debate here.",
    ]
    clips = _prompt_clips(controversial, "Find the most controversial statements")
    assert clips and all("controversial" in clip["prompt_intents"] for clip in clips)
    neutral = [text.replace("wrong", "plain").replace("ridiculous", "ordinary").replace("hate", "note")
               .replace("disagree", "mention").replace("unfair", "even").replace("argue", "mention")
               .replace("angry", "quiet").replace("stupid", "plain").replace("controversial", "familiar")
               .replace("nonsense", "detail").replace("debate", "chat").replace("absurd", "odd")
               .replace("argument", "point").replace("heatedly", "calmly").replace("outrageous", "unusual")
               .replace("agrees", "connects") for text in controversial]
    assert _prompt_clips(neutral, "Find the most controversial statements") == []

    emotional = [
        "She cried quietly while telling a sad story about losing her home.",
        "Tears filled his eyes remembering the brother he missed every day.",
        "The heartfelt letter made everyone in the room feel deeply sorry.",
        "He was heartbroken and lonely after the painful goodbye that winter.",
        "Her voice broke as she described the grief she carried alone.",
        "Nobody spoke while she sobbed and wiped away her tears slowly.",
        "The moving story about love and loss left the audience speechless.",
        "Finally she smiled through tears and thanked everyone for listening.",
    ]
    clips = _prompt_clips(emotional, "Find emotional stories")
    assert clips and all("emotional" in clip["prompt_intents"] for clip in clips)

    business = [
        "First track your money weekly and record every sale in a simple sheet.",
        "Try this step by step strategy to grow revenue and profit steadily.",
        "Avoid the mistake of pricing without understanding customer demand first.",
        "Build a business plan, learn from customers, and sell with confidence daily.",
        "Save ten percent of income, invest wisely, and watch the budget grow.",
        "Here is advice on marketing: focus on one customer problem and solve it.",
        "Use these tips to grow sales, increase profit, and build a strong brand.",
        "Finally remember: start small, track numbers, and learn every single week.",
    ]
    clips = _prompt_clips(business, "Find actionable business advice")
    assert clips and all("actionable_business" in clip["prompt_intents"] for clip in clips)


def test_prompt_topic_terms_are_reported():
    sentences = [
        "The jazz piano solo drifted over the quiet room like warm smoke slowly.",
        "Her piano fingers danced through a jazz chord as the crowd listened.",
        "A mellow jazz tune on piano filled the small club all evening long.",
        "He nodded along to the jazz piano improvisation with his eyes closed.",
    ] + STRONG
    clips = rank_candidates(timeline(sentences), [], 60.0, prompt="jazz piano")
    assert clips
    assert all(("jazz" in clip["transcript"].lower() and "piano" in clip["transcript"].lower()) for clip in clips)
    assert all(set(clip["prompt_terms_matched"]) & {"jazz", "piano"} for clip in clips)


def test_overlapping_and_near_duplicate_clips_suppressed():
    sentences = STRONG + BLAND + STRONG
    clips = rank_candidates(timeline(sentences), [], 80.0)
    assert clips
    for left, right in zip(clips, clips[1:]):
        assert left["end"] <= right["start"]
    _pairwise_trigram_jaccard_below_one(clips)


def test_ranking_is_deterministic_regardless_of_input_order():
    segments = timeline(STRONG + BLAND)
    shuffled = list(segments)
    random.Random(1234).shuffle(shuffled)
    first = rank_candidates(segments, [3.0, 40.0], 60.0)
    second = rank_candidates(shuffled, [40.0, 3.0], 60.0)
    third = rank_candidates(segments, [3.0, 40.0], 60.0)
    key = lambda clips: [(c["start"], c["end"], c["score"], c["transcript"]) for c in clips]
    assert key(first) == key(second) == key(third)


def test_speaker_changes_are_reported_when_present():
    segments = []
    speakers = ["SPEAKER_00", "SPEAKER_01"]
    for i, text in enumerate(STRONG):
        segments.append({"start": i * 3.0, "end": i * 3.0 + 2.5, "text": text,
                         "speaker": speakers[i % 2]})
    clips = rank_candidates(segments, [], 30.0)
    assert clips
    assert clips[0]["speaker_change_count"] >= 1
    assert set(clips[0]["speaker_labels"]) == {"SPEAKER_00", "SPEAKER_01"}


def test_target_duration_and_clip_count_configuration():
    segments = timeline(STRONG + BLAND + STRONG)
    clips = rank_candidates(segments, [], 90.0, target_seconds=25.0,
                            min_seconds=15.0, max_seconds=35.0, max_clips=2)
    assert 1 <= len(clips) <= 2
    assert all(15.0 <= clip["duration"] <= 35.0 for clip in clips)


# --- API schema compatibility -------------------------------------------------

def _api_client(monkeypatch):
    from fastapi.testclient import TestClient

    import api

    monkeypatch.setenv("AVA2LON_STUDIO_API_KEY", "test-secret")
    captured = {}

    def fake_create_job(url, workdir, *args):
        captured["args"] = args
        return "a" * 32

    monkeypatch.setattr(api, "create_job", fake_create_job)
    return TestClient(api.app), captured


def test_api_legacy_payload_without_new_fields_still_accepted(monkeypatch):
    client, captured = _api_client(monkeypatch)
    response = client.post("/clips", headers={"X-API-Key": "test-secret"},
                           json={"media": "https://cdn.example.net/video.mp4"})
    assert response.status_code == 202
    # New optional selection arguments are appended after client_job_id.
    assert captured["args"][-5:] == (None, None, None, None, None)


def test_api_accepts_and_forwards_new_selection_fields(monkeypatch):
    client, captured = _api_client(monkeypatch)
    response = client.post("/clips", headers={"X-API-Key": "test-secret"}, json={
        "media": "https://cdn.example.net/video.mp4",
        "clip_prompt": "funny moments",
        "target_duration_seconds": 30.0,
        "min_clip_seconds": 15.0,
        "max_clip_seconds": 45.0,
        "max_clips": 3,
        "score_weights": {"hook_strength": 20.0},
    })
    assert response.status_code == 202, response.text
    assert captured["args"][-5:] == (30.0, 15.0, 45.0, 3, {"hook_strength": 20.0})


def test_api_rejects_invalid_selection_fields(monkeypatch):
    client, _captured = _api_client(monkeypatch)
    headers = {"X-API-Key": "test-secret"}
    media = "https://cdn.example.net/video.mp4"
    for payload in (
        {"media": media, "min_clip_seconds": 50.0, "max_clip_seconds": 20.0},
        {"media": media, "target_duration_seconds": 90.0, "max_clip_seconds": 60.0},
        {"media": media, "max_clips": 0},
        {"media": media, "score_weights": {"unknown_factor": 1.0}},
        {"media": media, "score_weights": {"hook_strength": -1.0}},
    ):
        response = client.post("/clips", headers=headers, json=payload)
        assert response.status_code == 422, (payload, response.text)
