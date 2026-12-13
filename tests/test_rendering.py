"""Phase 2 editing/rendering tests: pure config logic, subject tracking,
edit validation/forwarding, output validation, and a gated real render."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

os.environ.setdefault("CLIPFORGE_WORKDIR", str(Path.home() / "tmp" / "clipforge-test-work"))

import pytest

from renderer import jobs, pipeline
from renderer.render_config import (
    aspect_dimensions,
    build_audio_filters,
    caption_bottom_offset,
    crop_position_percent,
    snap_fps,
    track_subject_keyframes,
    validate_broll_placements,
    validate_caption_settings,
    validate_transition_options,
)


# ---------------------------------------------------------------------------
# Pure render configuration
# ---------------------------------------------------------------------------

def test_aspect_dimensions_and_caption_safe_offsets():
    assert aspect_dimensions("9:16") == (1080, 1920)
    assert aspect_dimensions("1:1") == (1080, 1080)
    assert aspect_dimensions("16:9") == (1920, 1080)
    assert caption_bottom_offset("9:16") == 0.15
    assert caption_bottom_offset("1:1") == 0.10
    assert caption_bottom_offset("16:9") == 0.08
    with pytest.raises(ValueError):
        aspect_dimensions("4:3")


def test_snap_fps_standardises_common_rates():
    assert snap_fps(29.97) == 30.0
    assert snap_fps(23.976) == 24.0
    assert snap_fps(25) == 25.0
    assert snap_fps(60) == 60.0
    assert snap_fps(15) == 15.0
    assert snap_fps(120) == 60.0
    assert snap_fps(7) == 12.0
    assert snap_fps(0) == 30.0
    assert snap_fps(None) == 30.0
    assert snap_fps("abc") == 30.0


def test_crop_position_percent_matches_cover_math():
    # 16:9 source into 9:16 output pans horizontally.
    assert crop_position_percent(0.5, 0.5, 1280, 720, 1080, 1920) == (50.0, 50.0)
    assert crop_position_percent(0.0, 0.5, 1280, 720, 1080, 1920)[0] == 0.0
    assert crop_position_percent(1.0, 0.5, 1280, 720, 1080, 1920)[0] == 100.0
    # 9:16 source into 16:9 output pans vertically.
    assert crop_position_percent(0.5, 0.0, 720, 1280, 1920, 1080)[1] == 0.0
    assert crop_position_percent(0.5, 1.0, 720, 1280, 1920, 1080)[1] == 100.0
    assert crop_position_percent(0.5, 0.5, 720, 1280, 1920, 1080) == (50.0, 50.0)
    # Unknown source dimensions fall back to centre; matching aspects stay centred.
    assert crop_position_percent(0.2, 0.8, 0, 0, 1080, 1920) == (50.0, 50.0)
    assert crop_position_percent(0.2, 0.8, 1920, 1080, 1920, 1080) == (50.0, 50.0)


def test_caption_settings_validation():
    assert validate_caption_settings() == (1.0, None, None)
    assert validate_caption_settings(1.3, "#FFEE00", "transparent") == (1.3, "#FFEE00", "transparent")
    assert validate_caption_settings(1.0, None, "#112233") == (1.0, None, "#112233")
    with pytest.raises(ValueError):
        validate_caption_settings(2.0)
    with pytest.raises(ValueError):
        validate_caption_settings(True)
    with pytest.raises(ValueError):
        validate_caption_settings(1.0, "red")
    with pytest.raises(ValueError):
        validate_caption_settings(1.0, "transparent")
    with pytest.raises(ValueError):
        validate_caption_settings(1.0, None, "#12345")


def test_build_audio_filters_defaults_match_legacy_chain():
    assert build_audio_filters() == (
        "aresample=48000,highpass=f=80,lowpass=f=12000,"
        "afftdn=nr=10:nf=-25:tn=1,loudnorm=I=-16:TP=-1.5:LRA=11")
    custom = build_audio_filters(-14.0, noise_reduction=False)
    assert "afftdn" not in custom
    assert "loudnorm=I=-14" in custom
    with pytest.raises(ValueError):
        build_audio_filters(-30.0)
    with pytest.raises(ValueError):
        build_audio_filters(True)


def test_transition_validation_against_clip_duration():
    assert validate_transition_options("fade", 1.0, 4.0) == 1.0
    assert validate_transition_options("none", 1.0, 4.0) == 0.0
    assert validate_transition_options("fade", 0.5) == 0.5
    with pytest.raises(ValueError, match="half"):
        validate_transition_options("fade", 1.01, 2.0)
    with pytest.raises(ValueError):
        validate_transition_options("slide", 0.5, 10.0)
    with pytest.raises(ValueError):
        validate_transition_options("fade", 1.6, 10.0)


def test_broll_placement_validation_rules():
    assert validate_broll_placements(None, 9.0) is None
    assert validate_broll_placements([], 9.0) == []
    normalized = validate_broll_placements(
        [{"asset_index": 1, "start": 2.0, "end": 4.0, "source_start": 0.5,
          "muted": False, "volume": 0.4},
         {"asset_index": 0, "start": 0.0, "end": 1.0}],
        9.0, {0: 10.0, 1: 10.0})
    assert normalized[0] == {"asset_index": 0, "start": 0.0, "end": 1.0,
                             "source_start": 0.0, "muted": True, "volume": 0.0}
    assert normalized[1]["volume"] == 0.4
    with pytest.raises(ValueError, match="overlap"):
        validate_broll_placements(
            [{"asset_index": 0, "start": 0.0, "end": 3.0},
             {"asset_index": 1, "start": 2.0, "end": 4.0}], 9.0)
    with pytest.raises(ValueError, match="trimmed clip"):
        validate_broll_placements([{"asset_index": 0, "start": 8.0, "end": 10.0}], 9.0)
    with pytest.raises(ValueError, match="source asset duration"):
        validate_broll_placements(
            [{"asset_index": 0, "start": 0.0, "end": 3.0, "source_start": 0.5}], 9.0, {0: 2.0})
    with pytest.raises(ValueError):
        validate_broll_placements([{"asset_index": True, "start": 0.0, "end": 1.0}], 9.0)
    with pytest.raises(ValueError):
        validate_broll_placements(
            [{"asset_index": 0, "start": 0.0, "end": 1.0, "muted": False, "volume": 1.5}], 9.0)


# ---------------------------------------------------------------------------
# Active-subject tracking (pure)
# ---------------------------------------------------------------------------

def _samples(entries):
    return [(float(t), list(detections)) for t, detections in entries]


def test_tracker_stationary_face_emits_single_stable_keyframe():
    samples = _samples([(t * 0.5, [(0.5, 0.5, 0.2)]) for t in range(10)])
    first = track_subject_keyframes(samples)
    assert track_subject_keyframes(samples) == first  # deterministic
    assert first == [{"time": 0.0, "x": 0.5, "y": 0.5}]


def test_tracker_deadband_suppresses_jitter():
    samples = _samples([
        (t * 0.5, [(0.5 + (0.01 if t % 2 else -0.01), 0.5, 0.2)]) for t in range(10)
    ])
    keyframes = track_subject_keyframes(samples)
    assert len(keyframes) == 1


def test_tracker_no_faces_returns_empty_for_centre_fallback():
    assert track_subject_keyframes(_samples([(0.0, []), (0.5, []), (1.0, [])])) == []
    assert track_subject_keyframes([]) == []


def test_tracker_hysteresis_requires_sustained_challenger():
    entries = [(t * 0.5, [(0.3, 0.5, 0.20)]) for t in range(4)]
    entries += [(2.0 + t * 0.5, [(0.3, 0.5, 0.20), (0.7, 0.5, 0.30)]) for t in range(9)]
    keyframes = track_subject_keyframes(_samples(entries))
    assert keyframes[0]["x"] == 0.3
    assert keyframes[-1]["x"] > 0.65  # sustained larger challenger eventually wins

    entries = [(t * 0.5, [(0.3, 0.5, 0.20)]) for t in range(4)]
    entries += [(2.0, [(0.3, 0.5, 0.20), (0.7, 0.5, 0.30)]),
                (2.5, [(0.3, 0.5, 0.20), (0.7, 0.5, 0.30)])]
    entries += [(3.0 + t * 0.5, [(0.3, 0.5, 0.20)]) for t in range(4)]
    keyframes = track_subject_keyframes(_samples(entries))
    assert all(frame["x"] == 0.3 for frame in keyframes)  # brief challenger never wins


def test_tracker_speech_activity_relaxes_switch_barrier():
    entries = [(t * 0.5, [(0.3, 0.5, 0.20), (0.7, 0.5, 0.18)]) for t in range(17)]
    silent = track_subject_keyframes(_samples(entries))
    assert all(frame["x"] == 0.3 for frame in silent)
    spoken = track_subject_keyframes(_samples(entries), speech_ranges=[(3.0, 8.5)])
    assert spoken[-1]["x"] > 0.6


def test_tracker_slew_rate_limits_crop_movement():
    entries = [(t * 0.5, [(0.3, 0.5, 0.20)]) for t in range(3)]
    entries += [(1.5 + t * 0.5, [(0.9, 0.5, 0.40)]) for t in range(10)]
    keyframes = track_subject_keyframes(_samples(entries))
    assert keyframes[-1]["x"] > 0.85
    for previous, current in zip(keyframes, keyframes[1:]):
        dt = current["time"] - previous["time"]
        step = abs(current["x"] - previous["x"])
        assert step <= 0.35 * dt + 0.001


# ---------------------------------------------------------------------------
# Pipeline helpers
# ---------------------------------------------------------------------------

def test_clean_audio_custom_loudness_and_noise_toggle(monkeypatch, tmp_path):
    source = tmp_path / "raw.mp4"
    output = tmp_path / "clean.mp4"
    source.write_bytes(b"source")
    captured = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        Path(command[-1]).write_bytes(b"cleaned")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(pipeline.shutil, "which", lambda _: "/usr/bin/ffmpeg")
    monkeypatch.setattr(pipeline.subprocess, "run", fake_run)
    pipeline._clean_audio(source, output, loudness_target=-14.0, noise_reduction=False)
    filters = captured["command"][captured["command"].index("-af") + 1]
    assert "loudnorm=I=-14" in filters
    assert "afftdn" not in filters


def _probe_media(width=1080, height=1920, fps="30/1", duration="9.98", audio=True):
    streams = [{"codec_type": "video", "width": width, "height": height,
                "avg_frame_rate": fps, "codec_name": "h264"}]
    if audio:
        streams.append({"codec_type": "audio", "codec_name": "aac"})
    return {"streams": streams, "format": {"duration": duration}}


def test_validate_rendered_output_accepts_matching_media(monkeypatch, tmp_path):
    output = tmp_path / "rendered.mp4"
    output.write_bytes(b"video")
    monkeypatch.setattr(pipeline, "probe_media", lambda path: _probe_media())
    metadata = pipeline._validate_rendered_output(output, 1080, 1920, 10.0, 30.0, True)
    assert metadata["width"] == 1080 and metadata["height"] == 1920
    assert metadata["fps"] == 30.0 and metadata["has_audio"] is True
    assert metadata["file_size_bytes"] == 5


def test_validate_rendered_output_rejects_mismatches(monkeypatch, tmp_path):
    output = tmp_path / "rendered.mp4"
    output.write_bytes(b"video")
    monkeypatch.setattr(pipeline, "probe_media", lambda path: _probe_media(width=1920, height=1080))
    with pytest.raises(pipeline.PipelineError, match="failed validation"):
        pipeline._validate_rendered_output(output, 1080, 1920, 10.0, 30.0, True)

    monkeypatch.setattr(pipeline, "probe_media", lambda path: _probe_media(audio=False))
    with pytest.raises(pipeline.PipelineError, match="audio"):
        pipeline._validate_rendered_output(output, 1080, 1920, 10.0, 30.0, True)

    monkeypatch.setattr(pipeline, "probe_media", lambda path: _probe_media(duration="5.0"))
    with pytest.raises(pipeline.PipelineError, match="duration"):
        pipeline._validate_rendered_output(output, 1080, 1920, 10.0, 30.0, True)

    monkeypatch.setattr(pipeline, "probe_media", lambda path: _probe_media(fps="24/1"))
    with pytest.raises(pipeline.PipelineError, match="fps"):
        pipeline._validate_rendered_output(output, 1080, 1920, 10.0, 30.0, True)


def test_validate_rendered_output_skips_when_probe_unavailable(monkeypatch, tmp_path):
    output = tmp_path / "rendered.mp4"
    output.write_bytes(b"video")

    def unavailable(path):
        raise pipeline.PipelineError("FFprobe is required but was not found")

    monkeypatch.setattr(pipeline, "probe_media", unavailable)
    assert pipeline._validate_rendered_output(output, 1080, 1920, 10.0, 30.0, True) is None


# ---------------------------------------------------------------------------
# Edit creation validation (jobs fixture mirrors tests/test_editor.py)
# ---------------------------------------------------------------------------

def _fixture_job(tmp_path, monkeypatch, manifest_audio_cleanup=None):
    job_id = "b" * 32
    job_dir = tmp_path / job_id
    source = job_dir / "clips" / "editor-source" / "clip-01.mp4"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"editable-source")
    manifest = {
        "job_id": job_id,
        "clips": [{
            "name": "clip-01.mp4",
            "duration": 12.0,
            "editor_source": "editor-source/clip-01.mp4",
            "captions": [{"start": 0.5, "end": 1.0, "text": "Original"}],
            "source_width": 1280,
            "source_height": 720,
            "focus_keyframes": [{"time": 1.0, "x": 0.5, "y": 0.4}],
            "broll_placements": [],
        }],
    }
    if manifest_audio_cleanup is not None:
        manifest["clips"][0]["audio_cleanup"] = manifest_audio_cleanup
    (job_dir / "clipforge_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(
        jobs, "get_job",
        lambda value: {"state": "COMPLETED"} if value == job_id else None)

    class FakeStore:
        def touch(self, value):
            assert value == job_id

    monkeypatch.setattr(jobs, "_STORE", FakeStore())
    return job_id, job_dir


def _settings(**overrides):
    settings = {
        "trim_start": 1.0,
        "trim_end": 10.0,
        "captions": [{"start": 2.0, "end": 2.5, "text": "word"}],
        "aspect_ratio": "9:16",
        "caption_style": "karaoke",
        "caption_position": "bottom",
        "transition": "fade",
        "transition_duration": 0.5,
        "brand_template": "creator",
    }
    settings.update(overrides)
    return settings


def test_create_clip_edit_defaults_phase2_settings(tmp_path, monkeypatch):
    job_id, _ = _fixture_job(tmp_path, monkeypatch)
    state = jobs.create_clip_edit(job_id, "clip-01.mp4", tmp_path, _settings())
    saved = state["settings"]
    assert saved["reframing_mode"] == "auto"
    assert saved["caption_font_scale"] == 1.0
    assert saved["audio_loudness_target"] == -16.0
    assert saved["audio_noise_reduction"] is True


def test_create_clip_edit_manual_reframing_requires_focus(tmp_path, monkeypatch):
    job_id, _ = _fixture_job(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="Manual reframing requires"):
        jobs.create_clip_edit(
            job_id, "clip-01.mp4", tmp_path, _settings(reframing_mode="manual"))
    state = jobs.create_clip_edit(
        job_id, "clip-01.mp4", tmp_path,
        _settings(reframing_mode="manual", reframing_focus_x=0.25, reframing_focus_y=0.75))
    assert state["settings"]["reframing_focus_x"] == 0.25
    with pytest.raises(ValueError, match="between 0 and 1"):
        jobs.create_clip_edit(
            job_id, "clip-01.mp4", tmp_path,
            _settings(reframing_mode="manual", reframing_focus_x=1.5, reframing_focus_y=0.5))


def test_create_clip_edit_caption_and_audio_validation(tmp_path, monkeypatch):
    job_id, _ = _fixture_job(tmp_path, monkeypatch)
    with pytest.raises(ValueError):
        jobs.create_clip_edit(
            job_id, "clip-01.mp4", tmp_path, _settings(caption_text_color="#GGGGGG"))
    with pytest.raises(ValueError):
        jobs.create_clip_edit(
            job_id, "clip-01.mp4", tmp_path, _settings(caption_font_scale=2.0))
    with pytest.raises(ValueError):
        jobs.create_clip_edit(
            job_id, "clip-01.mp4", tmp_path, _settings(audio_loudness_target=-30.0))
    with pytest.raises(ValueError):
        jobs.create_clip_edit(
            job_id, "clip-01.mp4", tmp_path, _settings(audio_cleanup="yes"))
    state = jobs.create_clip_edit(
        job_id, "clip-01.mp4", tmp_path,
        _settings(caption_background_color="transparent", audio_loudness_target=-14.0))
    assert state["settings"]["caption_background_color"] == "transparent"
    assert state["settings"]["audio_loudness_target"] == -14.0


def test_create_clip_edit_transition_must_fit_trim(tmp_path, monkeypatch):
    job_id, _ = _fixture_job(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="half"):
        jobs.create_clip_edit(
            job_id, "clip-01.mp4", tmp_path,
            _settings(trim_start=1.0, trim_end=3.0, transition_duration=1.5))


def test_create_clip_edit_broll_requires_staged_asset_and_fits_source(tmp_path, monkeypatch):
    job_id, job_dir = _fixture_job(tmp_path, monkeypatch)
    placement = [{"asset_index": 0, "start": 1.0, "end": 3.0}]
    with pytest.raises(ValueError, match="not available"):
        jobs.create_clip_edit(
            job_id, "clip-01.mp4", tmp_path, _settings(broll_placements=placement))

    asset = job_dir / "broll" / "asset-01.mp4"
    asset.parent.mkdir()
    asset.write_bytes(b"broll")
    monkeypatch.setattr(
        jobs, "probe_media",
        lambda path: {"streams": [], "format": {"duration": 2.0}})
    with pytest.raises(ValueError, match="source asset duration"):
        jobs.create_clip_edit(
            job_id, "clip-01.mp4", tmp_path,
            _settings(broll_placements=[
                {"asset_index": 0, "start": 1.0, "end": 3.0, "source_start": 0.5}]))
    state = jobs.create_clip_edit(
        job_id, "clip-01.mp4", tmp_path,
        _settings(broll_placements=[
            {"asset_index": 0, "start": 1.0, "end": 3.0, "muted": False, "volume": 0.3}]))
    assert state["settings"]["broll_placements"] == [
        {"asset_index": 0, "start": 1.0, "end": 3.0, "source_start": 0.0,
         "muted": False, "volume": 0.3}]


# ---------------------------------------------------------------------------
# Edit render forwarding (_run_clip_edit with faked FFmpeg/Remotion)
# ---------------------------------------------------------------------------

def _run_edit_harness(tmp_path, monkeypatch, settings, *, stage_broll=False,
                      manifest_audio_cleanup=None):
    job_id, job_dir = _fixture_job(
        tmp_path, monkeypatch, manifest_audio_cleanup=manifest_audio_cleanup)
    if stage_broll:
        asset = job_dir / "broll" / "asset-01.mp4"
        asset.parent.mkdir(parents=True, exist_ok=True)
        asset.write_bytes(b"broll-media")
    state = jobs.create_clip_edit(job_id, "clip-01.mp4", tmp_path, settings)
    captured = {}
    monkeypatch.setattr(
        jobs.shutil, "which",
        lambda name: "/usr/bin/ffmpeg" if name == "ffmpeg" else None)
    monkeypatch.setattr(jobs, "probe_media", lambda path: {
        "streams": [
            {"codec_type": "video", "width": 1280, "height": 720, "avg_frame_rate": "30/1"},
            {"codec_type": "audio", "codec_name": "aac"},
        ],
        "format": {"duration": 12.0},
    })

    def fake_ffmpeg(command, **kwargs):
        Path(command[-1]).write_bytes(b"trimmed-media")
        return subprocess.CompletedProcess(command, 0, "", "")

    def fake_render(source, output, duration, captions, *args):
        captured["duration"] = duration
        captured["captions"] = captions
        captured["args"] = args
        captured["source"] = Path(source)
        Path(output).write_bytes(b"rendered-mp4")
        return Path(output)

    monkeypatch.setattr(jobs.subprocess, "run", fake_ffmpeg)
    monkeypatch.setattr(jobs, "_render_with_remotion", fake_render)
    jobs._run_clip_edit(job_id, state["edit_id"], job_dir)
    final = jobs.get_clip_edit(job_id, state["edit_id"], tmp_path)
    return job_id, job_dir, captured, final


def test_run_clip_edit_center_reframing_uses_empty_focus(tmp_path, monkeypatch):
    _, _, captured, final = _run_edit_harness(
        tmp_path, monkeypatch, _settings(reframing_mode="center"))
    assert final["state"] == "COMPLETED"
    assert captured["args"][1] == []
    assert final["render"]["width"] == 1080 and final["render"]["height"] == 1920
    assert final["render"]["fps"] == 30.0
    assert final["render"]["reframing_mode"] == "center"


def test_run_clip_edit_manual_reframing_forwards_single_keyframe(tmp_path, monkeypatch):
    _, _, captured, _ = _run_edit_harness(
        tmp_path, monkeypatch,
        _settings(reframing_mode="manual", reframing_focus_x=0.25, reframing_focus_y=0.75))
    assert captured["args"][1] == [{"time": 0.0, "x": 0.25, "y": 0.75}]


def test_run_clip_edit_auto_reframing_tracks_then_falls_back(tmp_path, monkeypatch):
    job_id, job_dir = _fixture_job(tmp_path, monkeypatch)
    state = jobs.create_clip_edit(job_id, "clip-01.mp4", tmp_path, _settings())
    captured = {}
    monkeypatch.setattr(jobs.shutil, "which", lambda name: "/usr/bin/ffmpeg")
    monkeypatch.setattr(jobs, "probe_media", lambda path: {
        "streams": [{"codec_type": "video", "width": 1280, "height": 720,
                     "avg_frame_rate": "30/1"}],
        "format": {"duration": 12.0}})

    def fake_ffmpeg(command, **kwargs):
        Path(command[-1]).write_bytes(b"trimmed-media")
        return subprocess.CompletedProcess(command, 0, "", "")

    def fake_render(source, output, duration, captions, *args):
        captured.setdefault("focuses", []).append(args[1])
        Path(output).write_bytes(b"rendered-mp4")
        return Path(output)

    monkeypatch.setattr(jobs.subprocess, "run", fake_ffmpeg)
    monkeypatch.setattr(jobs, "_render_with_remotion", fake_render)
    monkeypatch.setattr(
        jobs, "_face_focus_keyframes",
        lambda source, duration, speech_ranges=None: [{"time": 0.0, "x": 0.3, "y": 0.4}])
    jobs._run_clip_edit(job_id, state["edit_id"], job_dir)
    assert captured["focuses"][-1] == [{"time": 0.0, "x": 0.3, "y": 0.4}]

    monkeypatch.setattr(
        jobs, "_face_focus_keyframes",
        lambda source, duration, speech_ranges=None: [])
    jobs._run_clip_edit(job_id, state["edit_id"], job_dir)
    # No faces tracked: stable fallback to the manifest keyframes shifted by trim.
    assert captured["focuses"][-1] == [{"time": 0.0, "x": 0.5, "y": 0.4}]


def test_run_clip_edit_audio_cleanup_explicit_override(tmp_path, monkeypatch):
    calls = []

    def fake_clean(source, output, **kwargs):
        calls.append(kwargs)
        Path(output).write_bytes(b"cleaned")
        return Path(output)

    monkeypatch.setattr(jobs, "_clean_audio", fake_clean)
    _, _, _, final = _run_edit_harness(
        tmp_path, monkeypatch, _settings(audio_cleanup=False),
        manifest_audio_cleanup="applied")
    assert calls == []
    assert final["render"]["audio_cleanup"] == "disabled"

    _, _, _, final = _run_edit_harness(
        tmp_path, monkeypatch,
        _settings(audio_cleanup=True, audio_loudness_target=-14.0,
                  audio_noise_reduction=False),
        manifest_audio_cleanup="applied")
    assert calls == [{"loudness_target": -14.0, "noise_reduction": False}]
    assert final["render"]["audio_cleanup"] == "applied"


def test_run_clip_edit_explicit_broll_forwarded(tmp_path, monkeypatch):
    _, job_dir, captured, _ = _run_edit_harness(
        tmp_path, monkeypatch,
        _settings(broll_placements=[
            {"asset_index": 0, "start": 1.0, "end": 3.0, "source_start": 0.5,
             "muted": False, "volume": 0.4}]),
        stage_broll=True)
    asset = job_dir / "broll" / "asset-01.mp4"
    assert captured["args"][8] == [{
        "path": str(asset.resolve()),
        "start": 1.0,
        "duration": 2.0,
        "source_start": 0.5,
        "volume": 0.4,
    }]


def test_run_clip_edit_explicit_broll_disabled_with_empty_list(tmp_path, monkeypatch):
    _, _, captured, _ = _run_edit_harness(
        tmp_path, monkeypatch, _settings(broll_placements=[]))
    assert captured["args"][8] == []


# ---------------------------------------------------------------------------
# API schema compatibility
# ---------------------------------------------------------------------------

def test_clip_edit_request_phase2_schema():
    from pydantic import ValidationError

    from api import ClipEditRequest

    base = {"trim_start": 1.0, "trim_end": 10.0}
    request = ClipEditRequest(**base)
    assert request.reframing_mode == "auto"
    assert request.broll_placements is None
    assert request.audio_cleanup is None

    with pytest.raises(ValidationError):
        ClipEditRequest(**base, reframing_mode="manual")
    with pytest.raises(ValidationError):
        ClipEditRequest(trim_start=1.0, trim_end=3.0, transition="fade",
                        transition_duration=1.5)
    with pytest.raises(ValidationError):
        ClipEditRequest(**base, caption_text_color="blue")
    with pytest.raises(ValidationError):
        ClipEditRequest(**base, broll_placements=[
            {"asset_index": 0, "start": 0.0, "end": 3.0},
            {"asset_index": 1, "start": 2.0, "end": 4.0},
        ])
    valid = ClipEditRequest(
        **base, reframing_mode="manual", reframing_focus_x=0.25, reframing_focus_y=0.75,
        caption_font_scale=1.2, caption_background_color="transparent",
        audio_cleanup=True, audio_loudness_target=-14.0,
        broll_placements=[{"asset_index": 0, "start": 1.0, "end": 3.0,
                           "source_start": 0.5, "muted": False, "volume": 0.4}])
    assert valid.broll_placements[0].volume == 0.4


# ---------------------------------------------------------------------------
# Gated end-to-end render (real FFmpeg + Remotion; skipped by default)
# ---------------------------------------------------------------------------

_BACKEND_ROOT = Path(__file__).resolve().parents[1]
_REMOTION_BIN = _BACKEND_ROOT / "remotion" / "node_modules" / ".bin" / "remotion"


@pytest.mark.skipif(
    os.getenv("CLIPFORGE_E2E_RENDER") != "1",
    reason="requires CLIPFORGE_E2E_RENDER=1, ffmpeg/ffprobe and installed Remotion deps",
)
def test_e2e_render_all_aspect_ratios(tmp_path):
    missing = [name for name, present in (
        ("ffmpeg", shutil.which("ffmpeg")),
        ("ffprobe", shutil.which("ffprobe")),
        ("remotion CLI", _REMOTION_BIN.is_file()),
    ) if not present]
    if missing:
        pytest.fail("CLIPFORGE_E2E_RENDER=1 but missing prerequisites: " + ", ".join(missing))
    source = tmp_path / "source.mp4"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "color=c=blue:s=640x360:d=3:r=30",
         "-f", "lavfi", "-i", "sine=frequency=440:d=3",
         "-shortest", "-c:v", "libx264", "-c:a", "aac", str(source)],
        check=True, timeout=300)
    for aspect, (width, height) in aspect_dimensions_map().items():
        output = tmp_path / f"out-{aspect.replace(':', '-')}.mp4"
        pipeline._render_with_remotion(
            source, output, 3.0,
            [{"start": 0.2, "end": 0.6, "text": "Hello"}],
            aspect, [], 640, 360, output_fps=30.0, expect_audio=True)
        metadata = pipeline._validate_rendered_output(output, width, height, 3.0, 30.0, True)
        assert metadata is not None
        assert (metadata["width"], metadata["height"]) == (width, height)
        assert metadata["has_audio"] is True


def aspect_dimensions_map():
    return {"9:16": (1080, 1920), "1:1": (1080, 1080), "16:9": (1920, 1080)}
