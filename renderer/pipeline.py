"""Speech-led clip selection and accurate FFmpeg extraction."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path
from fractions import Fraction
from typing import Any, Callable

class PipelineError(RuntimeError):
    pass


_REMOTION_LOCK = threading.Lock()


def probe_media(media_path: str | Path) -> dict[str, Any]:
    path = Path(media_path).resolve()
    if not path.is_file():
        raise PipelineError(f"Input media does not exist: {path}")
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise PipelineError("FFprobe is required but was not found")
    proc = subprocess.run(
        [ffprobe, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
        capture_output=True, text=True, timeout=45,
    )
    if proc.returncode:
        raise PipelineError(proc.stderr[-2000:] or "Media probe failed")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise PipelineError("FFprobe returned invalid JSON") from exc


def extract_clip(source: str | Path, output: str | Path, start: float, end: float) -> Path:
    src, dst = Path(source).resolve(), Path(output).resolve()
    if not src.is_file():
        raise PipelineError("Source media does not exist")
    if start < 0 or end <= start:
        raise PipelineError("Clip boundaries must satisfy 0 <= start < end")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise PipelineError("FFmpeg is required but was not found")
    dst.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{start:.3f}",
         "-i", str(src), "-t", f"{end-start:.3f}", "-map", "0:v:0?", "-map", "0:a:0?",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
         "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(dst)],
        capture_output=True, text=True, timeout=1800,
    )
    if proc.returncode or not dst.is_file() or dst.stat().st_size == 0:
        dst.unlink(missing_ok=True)
        raise PipelineError(proc.stderr[-3000:] or "FFmpeg extraction failed")
    return dst


def _clean_audio(source: Path, output: Path, loudness_target: float = -16.0,
                 noise_reduction: bool = True, clarity: bool = False) -> Path:
    """Denoise, remove low/high rumble and normalize speech loudness."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise PipelineError("FFmpeg is required for audio cleanup")
    source_path, output_path = Path(source).resolve(), Path(output).resolve()
    if not source_path.is_file():
        raise PipelineError("Audio cleanup source does not exist")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = output_path.with_name(output_path.stem + ".part.mp4")
    temporary.unlink(missing_ok=True)
    from renderer.render_config import build_audio_filters

    try:
        filters = build_audio_filters(loudness_target, noise_reduction, clarity)
    except ValueError as exc:
        raise PipelineError(str(exc)) from exc
    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
             "-i", str(source_path), "-map", "0:v:0", "-map", "0:a:0",
             "-c:v", "copy", "-af", filters, "-c:a", "aac", "-b:a", "160k",
             "-ar", "48000", "-map_metadata", "0", "-movflags", "+faststart",
             str(temporary)],
            capture_output=True, text=True, timeout=900, check=False,
        )
        if proc.returncode or not temporary.is_file() or temporary.stat().st_size == 0:
            detail = (proc.stderr or "FFmpeg produced no cleaned audio output")[-1200:]
            raise PipelineError("Audio cleanup failed: " + detail)
        os.replace(temporary, output_path)
        return output_path
    except subprocess.TimeoutExpired as exc:
        raise PipelineError("Audio cleanup exceeded its 15-minute processing limit") from exc
    except OSError as exc:
        raise PipelineError("Audio cleanup could not start") from exc
    finally:
        temporary.unlink(missing_ok=True)


def _mix_background_music(source: Path, output: Path, music_path: Path, *,
                          duration: float, music_volume: float = 0.25,
                          ducking: bool = True, fade_in: float = 0.5,
                          fade_out: float = 0.5) -> Path:
    """Mix looped background music under speech (optional sidechain ducking).

    The original-audio file is preserved by the caller as fallback; any
    failure here raises PipelineError and the caller renders without music.
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise PipelineError("FFmpeg is required for music mixing")
    source_path, output_path = Path(source).resolve(), Path(output).resolve()
    if not source_path.is_file() or not Path(music_path).is_file():
        raise PipelineError("Music mixing inputs do not exist")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = output_path.with_name(output_path.stem + ".part.mp4")
    temporary.unlink(missing_ok=True)
    from renderer.render_config import build_music_mix_filter
    try:
        filters = build_music_mix_filter(duration=duration, music_volume=music_volume,
                                         ducking=ducking, fade_in=fade_in, fade_out=fade_out)
    except ValueError as exc:
        raise PipelineError(str(exc)) from exc
    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
             "-i", str(source_path), "-i", str(Path(music_path).resolve()),
             "-filter_complex", filters, "-map", "[vout]", "-map", "[aout]",
             "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
             "-map_metadata", "0", "-movflags", "+faststart", str(temporary)],
            capture_output=True, text=True, timeout=900, check=False,
        )
        if proc.returncode or not temporary.is_file() or temporary.stat().st_size == 0:
            detail = (proc.stderr or "FFmpeg produced no music-mixed output")[-1200:]
            raise PipelineError("Music mixing failed: " + detail)
        os.replace(temporary, output_path)
        return output_path
    except subprocess.TimeoutExpired as exc:
        raise PipelineError("Music mixing exceeded its 15-minute processing limit") from exc
    except OSError as exc:
        raise PipelineError("Music mixing could not start") from exc
    finally:
        temporary.unlink(missing_ok=True)


def _trim_with_pause_cuts(source: Path, output: Path, trim_start: float, trim_end: float,
                          cuts: list[dict[str, Any]]) -> Path:
    """Trim [trim_start, trim_end] while removing pause cuts (FFmpeg concat)."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise PipelineError("FFmpeg is required for pause-cut trimming")
    from renderer.production import build_pause_cut_filter
    filters = build_pause_cut_filter(trim_start, trim_end, cuts)
    if filters is None:
        raise PipelineError("Pause cuts do not remove any content")
    source_path, output_path = Path(source).resolve(), Path(output).resolve()
    if not source_path.is_file():
        raise PipelineError("Pause-cut source does not exist")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = output_path.with_name(output_path.stem + ".part.mp4")
    temporary.unlink(missing_ok=True)
    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
             "-i", str(source_path), "-filter_complex", filters,
             "-map", "[vout]", "-map", "[aout]",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
             "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(temporary)],
            capture_output=True, text=True, timeout=900, check=False,
        )
        if proc.returncode or not temporary.is_file() or temporary.stat().st_size == 0:
            detail = (proc.stderr or "FFmpeg produced no pause-cut output")[-1200:]
            raise PipelineError("Pause-cut trim failed: " + detail)
        os.replace(temporary, output_path)
        return output_path
    except subprocess.TimeoutExpired as exc:
        raise PipelineError("Pause-cut trim exceeded its 15-minute processing limit") from exc
    except OSError as exc:
        raise PipelineError("Pause-cut trim could not start") from exc
    finally:
        temporary.unlink(missing_ok=True)


def _speaker_ranges(segments: list[dict[str, Any]], start: float, end: float) -> list[tuple[float, float]]:
    """Clip-relative ranges where a diarized speaker is present.

    Voice identity is never mapped to a screen position; these ranges only
    tell the tracker *that* speech is active (the existing speech-range
    contract), using diarization when available instead of caption timing.
    """
    ranges: list[tuple[float, float]] = []
    for seg in segments or []:
        if not seg.get("speaker"):
            continue
        lo = max(float(start), float(seg.get("start", 0))) - float(start)
        hi = min(float(end), float(seg.get("end", 0))) - float(start)
        if hi > lo:
            ranges.append((round(lo, 3), round(hi, 3)))
    return ranges


def _transcribe(source: Path, language: str | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    try:
        import whisperx
        import torch
    except Exception as exc:
        raise PipelineError(f"WhisperX dependencies could not be imported: {exc}") from exc
    device = os.getenv("WHISPER_DEVICE", "cuda" if torch.cuda.is_available() else "cpu")
    compute_type = os.getenv("WHISPER_COMPUTE_TYPE", "float16" if device == "cuda" else "int8")
    model = whisperx.load_model(os.getenv("WHISPER_MODEL", "small"), device, compute_type=compute_type)
    audio = whisperx.load_audio(str(source))
    transcribe_kwargs: dict[str, Any] = {"batch_size": int(os.getenv("WHISPER_BATCH_SIZE", "4"))}
    if language:
        transcribe_kwargs["language"] = language
    result = model.transcribe(audio, **transcribe_kwargs)
    segments = result.get("segments", [])
    detected_language = result.get("language")
    language = detected_language
    alignment_status = "not_attempted"
    if segments and language:
        try:
            align_model, metadata = whisperx.load_align_model(language_code=language, device=device)
            aligned = whisperx.align(segments, align_model, metadata, audio, device,
                                     return_char_alignments=False)
            segments = aligned.get("segments", segments)
            alignment_status = "applied"
        except Exception:
            # Segment timestamps remain usable when forced alignment is unavailable.
            alignment_status = "unavailable"
    # Optional gated diarization (Phase 6): only when explicitly enabled and
    # a Hugging Face token is configured. Best-effort: any failure leaves
    # segments unchanged and speaker signals are reported as missing.
    if segments and os.getenv("CLIPFORGE_WHISPER_DIARIZE", "").strip().lower() in ("1", "true", "yes") and os.getenv("HF_TOKEN"):
        try:
            from whisperx.diarize import DiarizePipeline, assign_word_speakers
            diarizer = DiarizePipeline(use_auth_token=os.getenv("HF_TOKEN"), device=device)
            diarize_segments = diarizer(audio)
            result = assign_word_speakers(diarize_segments, {"segments": segments})
            segments = result.get("segments", segments)
        except Exception:
            pass
    normalized = []
    for segment in segments:
        start, end = float(segment.get("start", 0)), float(segment.get("end", 0))
        text = str(segment.get("text", "")).strip()
        if end > start and text:
            word_items = []
            for word in segment.get("words", []):
                if word.get("start") is not None and word.get("end") is not None and word.get("word"):
                    word_item = {"start": float(word["start"]), "end": float(word["end"]),
                                 "text": str(word["word"]).strip()}
                    if word.get("speaker") is not None:
                        word_item["speaker"] = str(word["speaker"])
                    word_items.append(word_item)
            normalized_segment = {"start": start, "end": end, "text": text, "words": word_items}
            if segment.get("speaker") is not None:
                normalized_segment["speaker"] = str(segment["speaker"])
            confidence = segment.get("score", segment.get("avg_logprob"))
            if isinstance(confidence, (int, float)):
                normalized_segment["confidence"] = float(confidence)
            normalized.append(normalized_segment)
    diarization_enabled = os.getenv("CLIPFORGE_WHISPER_DIARIZE", "").strip().lower() in ("1", "true", "yes")
    metadata = {
        "detected_language": detected_language,
        "requested_language": transcribe_kwargs.get("language"),
        "alignment": alignment_status,
        "diarization": "attempted" if diarization_enabled and os.getenv("HF_TOKEN") else "unavailable",
    }
    return normalized, metadata


def _scene_times(source: Path) -> list[float]:
    try:
        from scenedetect import ContentDetector, detect
        scenes = detect(str(source), ContentDetector(threshold=27.0, min_scene_len=15))
        return [float(start.get_seconds()) for start, _ in scenes[1:]]
    except Exception:
        return []


def _visual_sample_limit() -> int:
    try:
        value = int(os.getenv("CLIPFORGE_VISUAL_SAMPLE_FRAMES", "60"))
    except ValueError:
        value = 60
    return max(10, min(180, value))


def _visual_samples(source: Path, duration: float) -> list[dict[str, Any]]:
    """Bounded cv2 sampling: face presence + frame-diff activity per sample.

    Presence only — no person identification. Any failure (cv2 missing,
    unreadable media, detector unavailable) returns [] so the visual
    signal is reported as missing rather than invented.
    """
    if duration <= 0:
        return []
    try:
        import cv2
    except Exception:
        return []
    limit = _visual_sample_limit()
    samples: list[dict[str, Any]] = []
    cap = None
    try:
        cascade = None
        try:
            cascade = cv2.CascadeClassifier(
                cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
            if cascade is not None and cascade.empty():
                cascade = None
        except Exception:
            cascade = None
        cap = cv2.VideoCapture(str(source))
        if not cap.isOpened():
            return []
        prev_gray = None
        for index in range(limit):
            t = duration * (index + 0.5) / limit
            cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000.0)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            face_present = False
            if cascade is not None:
                faces = cascade.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=5, minSize=(30, 30))
                face_present = len(faces) > 0
            activity = 0.0
            if prev_gray is not None and prev_gray.shape == gray.shape:
                activity = float(cv2.mean(cv2.absdiff(gray, prev_gray))[0]) / 255.0
            prev_gray = gray
            samples.append({"t": round(float(t), 3), "face_present": bool(face_present),
                            "activity": round(max(0.0, min(1.0, activity)), 4)})
    except Exception:
        return samples
    finally:
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass
    return samples


def _parse_auto_editor_timeline(data: dict[str, Any]) -> list[tuple[float, float]]:
    """Read Auto-Editor's stable v1 chunks; also accept v3 for newer CLI builds."""
    if data.get("chunks") is not None:
        fps = float(Fraction(data.get("timebase", "30/1")))
        if fps <= 0:
            return []
        ranges = []
        for chunk in data["chunks"]:
            if len(chunk) < 3:
                continue
            start, end, speed = float(chunk[0]), float(chunk[1]), float(chunk[2])
            # v1 speed 0/99999 represents a cut; other speeds are retained media.
            if end > start and speed not in (0.0, 99999.0):
                ranges.append((start / fps, end / fps))
        return sorted(ranges)

    fps = float(Fraction(data.get("timebase", "30/1")))
    if fps <= 0:
        return []
    layers = data.get("v") or data.get("a") or []
    ranges = []
    for layer in layers:
        for clip in layer:
            start = float(clip.get("offset", 0)) / fps
            end = start + float(clip.get("dur", 0)) / fps
            if end > start:
                ranges.append((start, end))
    return sorted(ranges)


def _auto_editor_ranges(source: Path, output_dir: Path) -> list[tuple[float, float]]:
    """Run Auto-Editor's audio activity analysis and parse its stable v1 cut list."""
    binary = shutil.which("auto-editor")
    if not binary:
        return []
    timeline = output_dir / "auto-editor-analysis.v1"
    try:
        proc = subprocess.run(
            [binary, str(source), "--edit", "audio:threshold=0.04,stream=all",
             "--export", "v1", "-o", str(timeline)],
            capture_output=True, text=True, timeout=900,
        )
        if proc.returncode != 0 or not timeline.is_file():
            return []
        data = json.loads(timeline.read_text(encoding="utf-8"))
        return _parse_auto_editor_timeline(data)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return []
    finally:
        timeline.unlink(missing_ok=True)

def _active_ratio(start: float, end: float, ranges: list[tuple[float, float]]) -> float:
    if not ranges or end <= start:
        return 0.5
    active = sum(max(0.0, min(end, right) - max(start, left)) for left, right in ranges)
    return min(1.0, active / (end - start))


def _validate_transition_options(transition: str, duration: float) -> float:
    from renderer.render_config import validate_transition_options

    try:
        return validate_transition_options(transition, duration)
    except ValueError as exc:
        raise PipelineError(str(exc)) from exc


def _aspect_dimensions(aspect_ratio: str) -> tuple[int, int]:
    from renderer.render_config import aspect_dimensions

    try:
        return aspect_dimensions(aspect_ratio)
    except ValueError as exc:
        raise PipelineError(str(exc)) from exc



def _smooth_focus_keyframes(points: list[dict[str, float]], radius: int = 2) -> list[dict[str, float]]:
    """Smooth normalized face-center coordinates without changing timestamps."""
    if not points:
        return []
    ordered = sorted(points, key=lambda item: item["time"])
    smoothed = []
    for index, point in enumerate(ordered):
        neighbors = ordered[max(0, index-radius):index+radius+1]
        smoothed.append({
            "time": round(float(point["time"]), 3),
            "x": round(sum(float(p["x"]) for p in neighbors) / len(neighbors), 4),
            "y": round(sum(float(p["y"]) for p in neighbors) / len(neighbors), 4),
        })
    return smoothed


def _face_focus_keyframes(source: Path, duration: float, sample_limit: int = 600,
                          speech_ranges: list[tuple[float, float]] | None = None) -> list[dict[str, float]]:
    """Sample frames, track faces and follow the active subject.

    All frontal faces are matched across samples by the pure tracker in
    renderer.render_config (hysteresis + deadband + slew clamp), rather than
    always following the single largest face.  Returns [] when no face is
    detected, which the renderer treats as the centered-crop fallback.
    """
    if duration <= 0:
        return []
    try:
        import cv2
        from renderer.render_config import track_subject_keyframes

        capture = cv2.VideoCapture(str(source))
        if not capture.isOpened():
            capture.release()
            return []
        try:
            cascade_path = str(Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml")
            detector = cv2.CascadeClassifier(cascade_path)
            if detector.empty():
                return []
            # Phase 7: profile cascade as a secondary detector so subjects
            # turned away from camera still track; frontal detections win
            # when both fire at nearly the same centre.
            profile_detector = None
            try:
                profile_path = str(Path(cv2.data.haarcascades) / "haarcascade_profileface.xml")
                candidate = cv2.CascadeClassifier(profile_path)
                if not candidate.empty():
                    profile_detector = candidate
            except Exception:
                profile_detector = None
            interval = max(1.0, duration / max(1, sample_limit - 1))
            samples: list[tuple[float, list[tuple[float, float, float]]]] = []
            sample_time = 0.0
            while sample_time < duration and len(samples) < sample_limit:
                capture.set(cv2.CAP_PROP_POS_MSEC, sample_time * 1000.0)
                ok, frame = capture.read()
                detections: list[tuple[float, float, float]] = []
                if ok and frame is not None and frame.size:
                    height, width = frame.shape[:2]
                    if width > 640:
                        scale = 640.0 / width
                        frame = cv2.resize(frame, (640, max(1, int(height * scale))))
                    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                    faces = detector.detectMultiScale(
                        gray, scaleFactor=1.1, minNeighbors=5, minSize=(24, 24)
                    )
                    frame_height, frame_width = gray.shape[:2]
                    for x, y, face_width, face_height in faces:
                        detections.append((
                            min(1.0, max(0.0, (float(x) + float(face_width) / 2) / frame_width)),
                            min(1.0, max(0.0, (float(y) + float(face_height) / 2) / frame_height)),
                            (float(face_width) * float(face_height)) / max(1.0, frame_width * frame_height),
                        ))
                    if profile_detector is not None:
                        for x, y, face_width, face_height in profile_detector.detectMultiScale(
                                gray, scaleFactor=1.1, minNeighbors=5, minSize=(24, 24)):
                            cx = min(1.0, max(0.0, (float(x) + float(face_width) / 2) / frame_width))
                            cy = min(1.0, max(0.0, (float(y) + float(face_height) / 2) / frame_height))
                            if any(abs(cx - dx) < 0.08 and abs(cy - dy) < 0.08 for dx, dy, _a in detections):
                                continue
                            detections.append((
                                cx, cy,
                                (float(face_width) * float(face_height)) / max(1.0, frame_width * frame_height),
                            ))
                samples.append((sample_time, detections))
                sample_time += interval
            return _smooth_focus_keyframes(track_subject_keyframes(samples, speech_ranges))
        finally:
            capture.release()
    except Exception:
        # Face tracking is an enhancement; render remains available with a centered crop.
        return []


def _validate_rendered_output(path: Path, expected_width: int, expected_height: int,
                              expected_duration: float, expected_fps: float = 30.0,
                              expect_audio: bool | None = None) -> dict[str, Any] | None:
    """Probe a rendered file and verify dimensions, fps, duration and audio.

    Returns render metadata, or None when ffprobe is unavailable (validation
    is skipped rather than failing an otherwise good render).  Raises
    PipelineError when the output exists but does not match expectations.
    """
    try:
        media = probe_media(path)
    except Exception:
        return None
    streams = media.get("streams", [])
    video = next((stream for stream in streams if stream.get("codec_type") == "video"), None)
    if video is None:
        raise PipelineError("Rendered output failed validation: no video stream")
    width, height = int(video.get("width", 0)), int(video.get("height", 0))
    if (width, height) != (expected_width, expected_height):
        raise PipelineError(
            f"Rendered output failed validation: expected {expected_width}x{expected_height}, "
            f"got {width}x{height}")
    output_fps = None
    for key in ("avg_frame_rate", "r_frame_rate"):
        raw = video.get(key)
        if raw:
            try:
                output_fps = float(Fraction(raw))
                break
            except Exception:
                continue
    if output_fps and expected_fps and abs(output_fps - expected_fps) > max(0.6, expected_fps * 0.02):
        raise PipelineError(
            f"Rendered output failed validation: expected fps {expected_fps}, got {output_fps}")
    duration = float(media.get("format", {}).get("duration", 0) or 0)
    tolerance = max(0.6, 2.0 / max(1.0, float(expected_fps or 30.0)))
    if duration <= 0 or abs(duration - expected_duration) > tolerance:
        raise PipelineError(
            f"Rendered output failed validation: expected duration {expected_duration}, got {duration}")
    audio_stream = next((stream for stream in streams if stream.get("codec_type") == "audio"), None)
    if expect_audio is True and audio_stream is None:
        raise PipelineError("Rendered output failed validation: audio stream is missing")
    return {
        "width": width,
        "height": height,
        "fps": round(output_fps, 3) if output_fps else float(expected_fps or 30.0),
        "duration_seconds": round(duration, 3),
        "file_size_bytes": Path(path).stat().st_size,
        "video_codec": video.get("codec_name"),
        "audio_codec": audio_stream.get("codec_name") if audio_stream else None,
        "has_audio": audio_stream is not None,
    }

def _render_with_remotion(source: Path, output: Path, duration: float,
                          captions: list[dict[str, Any]], aspect_ratio: str = "9:16",
                          focus_keyframes: list[dict[str, float]] | None = None,
                          source_width: int = 0, source_height: int = 0,
                          caption_style: str = "karaoke", caption_position: str = "bottom",
                          transition: str = "none", transition_duration: float = 0.5,
                          broll_placements: list[dict[str, Any]] | None = None,
                          brand_template: str = "classic",
                          brand_primary_color: str = "#080b12",
                          brand_accent_color: str = "#FDE047",
                          brand_font_family: str = "Arial",
                          brand_logo: Path | None = None,
                          output_fps: float | None = None,
                          caption_font_scale: float = 1.0,
                          caption_text_color: str | None = None,
                          caption_background_color: str | None = None,
                          expect_audio: bool | None = None,
                          zoom_segments: list[dict[str, Any]] | None = None,
                          callouts: list[dict[str, Any]] | None = None,
                          intro_card: dict[str, Any] | None = None,
                          outro_card: dict[str, Any] | None = None) -> Path:
    # Remotion's public/clip.mp4, props file and output path are shared by all workers.
    with _REMOTION_LOCK:
        project = Path(__file__).resolve().parents[1] / "remotion"
        package = project / "node_modules" / ".bin" / "remotion"
        if not package.is_file():
            raise PipelineError("Remotion dependencies are not installed in the container")
        from renderer.render_config import snap_fps

        expected_width, expected_height = _aspect_dimensions(aspect_ratio)
        snapped_fps = snap_fps(output_fps) if output_fps is not None else 30.0
        public_dir = project / "public"
        public_dir.mkdir(parents=True, exist_ok=True)
        public_media = public_dir / "clip.mp4"
        props_path = project / "clipforge-props.json"
        render_dir = project / "out"
        render_dir.mkdir(parents=True, exist_ok=True)
        rendered = render_dir / "clipforge.mp4"
        broll_dir = public_dir / "broll"
        copied_broll: list[Path] = []
        public_logo = public_dir / "brand-logo.png"
        logo_copied = False
        try:
            shutil.copy2(source, public_media)
            if brand_logo is not None:
                if not brand_logo.is_file():
                    raise PipelineError("Saved Brand Kit logo asset is unavailable")
                shutil.copy2(brand_logo, public_logo)
                logo_copied = True
            broll_props = []
            for overlay_index, overlay in enumerate(broll_placements or []):
                asset_path = Path(overlay["path"])
                if not asset_path.is_file():
                    continue
                broll_dir.mkdir(parents=True, exist_ok=True)
                suffix = asset_path.suffix.lower() if asset_path.suffix.lower() in {".mp4", ".mov", ".png", ".jpg", ".jpeg", ".webp"} else ".mp4"
                public_asset = broll_dir / f"asset-{overlay_index}{suffix}"
                shutil.copy2(asset_path, public_asset)
                copied_broll.append(public_asset)
                broll_props.append({
                    "src": f"broll/{public_asset.name}",
                    "startSeconds": overlay["start"],
                    "durationSeconds": overlay["duration"],
                    "sourceStartSeconds": float(overlay.get("source_start", overlay.get("sourceStartSeconds", 0.0)) or 0.0),
                    "volume": float(overlay.get("volume", 0.0) or 0.0),
                    "mediaType": overlay.get("media_type") or ("image" if suffix != ".mp4" and suffix != ".mov" else "video"),
                })
            props_path.write_text(json.dumps({
                "durationSeconds": duration,
                "captions": captions,
                "aspectRatio": aspect_ratio,
                "focusKeyframes": focus_keyframes or [],
                "sourceWidth": source_width,
                "sourceHeight": source_height,
                "captionStyle": caption_style,
                "captionPosition": caption_position,
                "transition": transition,
                "transitionDurationSeconds": transition_duration,
                "brollOverlays": broll_props,
                "brandTemplate": brand_template,
                "brandPrimaryColor": brand_primary_color,
                "brandAccentColor": brand_accent_color,
                "brandFontFamily": brand_font_family,
                "brandLogoSrc": "brand-logo.png" if logo_copied else None,
                "outputFps": snapped_fps,
                "captionFontScale": float(caption_font_scale or 1.0),
                "captionTextColor": caption_text_color,
                "captionBackgroundColor": caption_background_color,
                "zoomSegments": zoom_segments or [],
                "callouts": callouts or [],
                "introCard": intro_card,
                "outroCard": outro_card,
            }),
                                  encoding="utf-8")
            rendered.unlink(missing_ok=True)
            proc = subprocess.run(
                [str(package), "render", "src/index.ts", "ClipForge", str(rendered),
                 f"--props={props_path}", "--codec=h264", "--concurrency=2", "--overwrite"],
                cwd=project, capture_output=True, text=True, timeout=3600,
            )
            if proc.returncode != 0 or not rendered.is_file() or rendered.stat().st_size == 0:
                raise PipelineError("Remotion render failed: " + (proc.stderr or proc.stdout)[-2500:])
            expected_audio = expect_audio
            if expected_audio is None:
                try:
                    source_media = probe_media(source)
                    expected_audio = any(
                        stream.get("codec_type") == "audio"
                        for stream in source_media.get("streams", []))
                except Exception:
                    expected_audio = None
            _validate_rendered_output(
                rendered, expected_width, expected_height, float(duration),
                snapped_fps, expected_audio)
            output.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(rendered), str(output))
            return output
        finally:
            public_media.unlink(missing_ok=True)
            if logo_copied:
                public_logo.unlink(missing_ok=True)
            for asset_path in copied_broll:
                asset_path.unlink(missing_ok=True)
            if broll_dir.exists():
                try:
                    broll_dir.rmdir()
                except OSError:
                    pass
            props_path.unlink(missing_ok=True)
            rendered.unlink(missing_ok=True)


def _broll_placements(captions: list[dict[str, Any]], duration: float,
                      assets: list[dict[str, Any]], *,
                      topics: list[str] | None = None,
                      scenes: list[float] | None = None) -> list[dict[str, Any]]:
    """Place user-supplied B-roll via contextual suggestions (Phase 7).

    Matching uses caption stems plus clip topics, snaps starts to nearby
    scene boundaries, and honours the licensing gate for external assets.
    Output keeps the legacy keys (asset_index/path/start/duration/keywords)
    and adds explanation/source/license metadata for the manifest.
    """
    from renderer.production import suggest_broll_with_reasons

    enriched = []
    for index, asset in enumerate(assets):
        enriched.append({
            "asset_index": index,
            "keywords": asset.get("keywords", []),
            "topics": asset.get("topics", []),
            "duration": asset.get("duration", 4.0),
            "source": asset.get("source"),
            "license": asset.get("license"),
        })
    result = suggest_broll_with_reasons(
        captions, enriched, topics=topics, scenes=scenes, duration=duration)
    placements: list[dict[str, Any]] = []
    for suggestion in result["suggestions"]:
        asset = assets[suggestion["asset_index"]]
        placements.append({
            "asset_index": suggestion["asset_index"],
            "path": str(asset["path"]),
            "start": suggestion["start"],
            "duration": suggestion["duration"],
            "end": suggestion["end"],
            "keywords": list(asset.get("keywords", [])),
            "matched_terms": suggestion["matched_terms"],
            "matched_caption": suggestion["matched_caption"],
            "explanation": suggestion["explanation"],
            "scene_aligned": suggestion["scene_aligned"],
            "source": suggestion["source"],
            "license": suggestion["license"],
        })
    return placements


def _prompt_tokens(prompt: str | None) -> set[str]:
    """Legacy literal-token helper; Phase 1 discovery lives in highlights."""
    from renderer.highlights import prompt_terms

    return prompt_terms(prompt)


def _candidate_score(text: str, start: float, end: float, scenes: list[float],
                     active_ranges: list[tuple[float, float]], prompt_terms: set[str]):
    """Backward-compatible shim over the Phase 1 explainable scorer."""
    from renderer import highlights

    duration = max(float(end), 1.0)
    units = highlights.normalize_segments(
        [{"start": float(start), "end": float(end), "text": text}], duration)
    if not units:
        return 0.0, {}, [], 0.0
    # A shim window spans the supplied text only; use its first unit for the
    # opening/ending signals while scoring the full text as one candidate.
    query = highlights.PromptQuery(
        literal_terms={highlights._stem(term): term for term in (prompt_terms or set())})
    config = highlights.resolve_selection_config(
        duration, min_seconds=1.0, max_seconds=max(2.0, float(end - start)),
        target_seconds=max(1.0, float(end - start)))
    factors, prompt_info, _extras = highlights._score_window(
        units, float(start), float(end), list(scenes or []), list(active_ranges or []), query, config)
    points = highlights.normalized_weights(highlights.load_score_weights())
    contributions = {name: round(points[name] * factors[name], 2) for name in highlights.FACTOR_NAMES}
    score = round(min(100.0, sum(contributions.values())), 1)
    reasons = [name.replace("_", " ") for name in highlights.FACTOR_NAMES if factors[name] >= 0.7]
    return score, contributions, reasons, float(prompt_info["prompt_match"])


def _rank_candidates(segments: list[dict[str, Any]], scenes: list[float],
                     duration: float, active_ranges: list[tuple[float, float]] | None = None,
                     prompt: str | None = None, *,
                     score_weights: dict[str, float] | None = None,
                     target_duration_seconds: float | None = None,
                     min_clip_seconds: float | None = None,
                     max_clip_seconds: float | None = None,
                     max_clips: int | None = None,
                     audience: str | None = None, tone: str | None = None,
                     aspect_ratio: str | None = None) -> list[dict[str, Any]]:
    """Rank highlight candidates via the Phase 1 engine (renderer.highlights)."""
    from renderer.highlights import rank_candidates

    return rank_candidates(
        segments, scenes, duration, active_ranges, prompt,
        weights=score_weights, min_seconds=min_clip_seconds,
        max_seconds=max_clip_seconds, target_seconds=target_duration_seconds,
        max_clips=max_clips, audience=audience, tone=tone, aspect_ratio=aspect_ratio)


def analyze_and_extract(source: Path, output_dir: Path, media: dict[str, Any],
                        progress: Callable[[int, str], None] = lambda *_: None,
                        clip_prompt: str | None = None, aspect_ratio: str = "9:16",
                        caption_style: str = "karaoke", caption_position: str = "bottom",
                        audio_cleanup: bool = True, transition: str = "none",
                        transition_duration: float = 0.5,
                        broll_assets: list[dict[str, Any]] | None = None,
                        score_weights: dict[str, float] | None = None,
                        target_duration_seconds: float | None = None,
                        min_clip_seconds: float | None = None,
                        max_clip_seconds: float | None = None,
                        max_clips: int | None = None,
                        audience: str | None = None,
                        tone: str | None = None,
                        transcription_language: str | None = None,
                        target_languages: list[str] | None = None) -> list[dict[str, Any]]:
    _aspect_dimensions(aspect_ratio)
    transition_duration = _validate_transition_options(transition, transition_duration)
    duration = float(media.get("format", {}).get("duration", 0))
    if duration <= 0:
        raise PipelineError("Media duration is missing or invalid")
    streams = media.get("streams", [])
    if not any(stream.get("codec_type") == "video" for stream in streams):
        raise PipelineError("Input must contain a video stream")
    if not any(stream.get("codec_type") == "audio" for stream in streams):
        raise PipelineError("Input has no audio stream; speech-led clipping requires audio")
    progress(18, "Detecting scene boundaries with PySceneDetect")
    scenes = _scene_times(source)
    progress(25, "Analyzing speech activity with Auto-Editor")
    active_ranges = _auto_editor_ranges(source, output_dir)
    progress(30, "Transcribing speech with WhisperX")
    segments, transcription_metadata = _transcribe(source, transcription_language)
    if not segments:
        raise PipelineError("WhisperX found no usable speech segments")
    progress(72, "Ranking explainable clip candidates")
    candidates = _rank_candidates(
        segments, scenes, duration, active_ranges, clip_prompt,
        score_weights=score_weights, target_duration_seconds=target_duration_seconds,
        min_clip_seconds=min_clip_seconds, max_clip_seconds=max_clip_seconds, max_clips=max_clips,
        audience=audience, tone=tone, aspect_ratio=aspect_ratio)
    if not candidates:
        raise PipelineError("No candidate segments fit the configured clip duration range")
    for _candidate in candidates:
        _candidate["source_language"] = transcription_metadata.get("detected_language")
    # Phase 6 multimodal pass: measured visual presence/activity by timestamp
    # (bounded sampling; degrades to a reported missing signal), then
    # validated generated metadata per clip via the model orchestrator.
    visual_samples = _visual_samples(source, duration)
    if visual_samples:
        from renderer.intelligence import attach_visual_intelligence
        for candidate in candidates:
            attach_visual_intelligence(candidate, visual_samples)
    try:
        from renderer.orchestration import Orchestrator
        orchestrator = Orchestrator(cache_dir=output_dir / "ai-cache")
        for candidate in candidates:
            intel = candidate.get("intelligence") or {}
            candidate["generated_metadata"] = orchestrator.generate_metadata(
                str(candidate.get("transcript") or ""),
                duration=float(candidate.get("duration", 0) or 0),
                audience_scores=intel.get("audience_scores"),
                narrative_type=(intel.get("narrative") or {}).get("type"),
                tone=tone,
                aspect_ratio=aspect_ratio,
            )
        # Phase 15: optional per-clip localized captions via the LLM
        # translation layer. Segment timestamps are preserved; translated
        # captions keep the source segment timing (word-level translated
        # timing is not available). Failures are recorded per language —
        # translations are never fabricated locally.
        localized_targets = [lang for lang in (target_languages or [])
                             if lang != transcription_metadata.get("detected_language")]
        for candidate in candidates:
            candidate["source_language"] = transcription_metadata.get("detected_language")
            if not localized_targets:
                continue
            caption_texts = [str(c.get("text") or "") for c in candidate.get("captions") or []]
            if not caption_texts:
                candidate["localized"] = {}
                continue
            localized: dict[str, Any] = {}
            localized_errors: dict[str, str] = {}
            for target_lang in localized_targets:
                try:
                    translated = orchestrator.translate_texts(
                        caption_texts,
                        source_language=str(transcription_metadata.get("detected_language") or "auto"),
                        target_language=target_lang,
                    )
                    localized[target_lang] = {
                        "captions": [{"start": c.get("start"), "end": c.get("end"), "text": text}
                                     for c, text in zip(candidate.get("captions") or [], translated["translations"])],
                        "provider": translated.get("provider"),
                        "model": translated.get("model"),
                    }
                except Exception as exc:
                    localized_errors[target_lang] = str(exc)[:300]
            candidate["localized"] = localized
            if localized_errors:
                candidate["localized_errors"] = localized_errors
        try:
            (output_dir / "ai-analysis.json").write_text(json.dumps({
                "model_usage": orchestrator.ledger_summary(),
                "providers": orchestrator.providers_status(),
                "visual_samples": len(visual_samples),
                "diarization": "whisperx" if os.getenv("CLIPFORGE_WHISPER_DIARIZE", "").strip().lower() in ("1", "true", "yes") else "unavailable",
                "source_language": transcription_metadata.get("detected_language"),
                "transcription_language_requested": transcription_metadata.get("requested_language"),
                "alignment": transcription_metadata.get("alignment"),
                "target_languages": list(target_languages or []),
            }, indent=2), encoding="utf-8")
        except Exception:
            pass
    except Exception:
        # Metadata generation is advisory; ranking/rendering must not fail on it.
        pass
    results = []
    from renderer.render_config import snap_fps

    output_width, output_height = _aspect_dimensions(aspect_ratio)
    for index, candidate in enumerate(candidates, 1):
        name = f"clip-{index:02d}.mp4"
        raw_path = extract_clip(source, output_dir / f"raw-{name}", candidate["start"], candidate["end"])
        video_stream = next(stream for stream in streams if stream.get("codec_type") == "video")
        speech_ranges = [
            (float(item.get("start", 0.0)), float(item.get("end", 0.0)))
            for item in candidate.get("captions", [])
            if float(item.get("end", 0.0)) > float(item.get("start", 0.0))
        ]
        # Diarized speaker ranges (when present) describe *that* speech is
        # active per speaker segment; they never locate a voice on screen.
        diarized_ranges = _speaker_ranges(segments, float(candidate["start"]), float(candidate["end"]))
        if diarized_ranges:
            speech_ranges = diarized_ranges
        focus_keyframes = _face_focus_keyframes(
            raw_path, candidate["duration"], speech_ranges=speech_ranges)
        cleaned_path = output_dir / f"cleaned-{name}"
        render_source = raw_path
        audio_cleanup_status = "disabled"
        try:
            if audio_cleanup:
                try:
                    render_source = _clean_audio(raw_path, cleaned_path)
                    audio_cleanup_status = "applied"
                except PipelineError:
                    # Preserve the original clip if optional cleanup is unavailable or fails.
                    cleaned_path.unlink(missing_ok=True)
                    audio_cleanup_status = "fallback_original"
            clip_topics = ((candidate.get("intelligence") or {}).get("topics") or [])
            clip_scenes = [point - float(candidate["start"]) for point in scenes
                           if float(candidate["start"]) <= point <= float(candidate["end"])]
            broll_placements = _broll_placements(
                candidate.get("captions", []), candidate["duration"], broll_assets,
                topics=clip_topics, scenes=clip_scenes)
            editor_source_dir = output_dir / "editor-source"
            editor_source_dir.mkdir(parents=True, exist_ok=True)
            editor_source_path = editor_source_dir / name
            shutil.copy2(raw_path, editor_source_path)
            source_width = int(video_stream.get("width", 0))
            source_height = int(video_stream.get("height", 0))
            try:
                source_fps = float(Fraction(video_stream.get("avg_frame_rate") or "30/1"))
            except Exception:
                source_fps = 30.0
            output_fps = snap_fps(source_fps)
            path = _render_with_remotion(render_source, output_dir / name, candidate["duration"],
                                         candidate.get("captions", []), aspect_ratio, focus_keyframes,
                                         source_width, source_height, caption_style, caption_position,
                                         transition, transition_duration, broll_placements,
                                         "classic", "#080b12", "#FDE047", "Arial", None,
                                         output_fps, 1.0, None, None, True)
        finally:
            raw_path.unlink(missing_ok=True)
            cleaned_path.unlink(missing_ok=True)
        results.append({**candidate, "name": name, "path": str(path),
                        "editor_source": f"editor-source/{name}",
                        "source_width": source_width, "source_height": source_height,
                        "render": {
                            "width": output_width,
                            "height": output_height,
                            "fps": output_fps,
                            "aspect_ratio": aspect_ratio,
                            "duration_seconds": candidate["duration"],
                        },
                        "focus_keyframes": focus_keyframes,
                        "scene_detection": "PySceneDetect",
                        "reframing": "face-aware" if focus_keyframes else "center-fallback",
                        "audio_cleanup": audio_cleanup_status,
                        "transition": transition,
                        "transition_duration_seconds": transition_duration,
                        "broll_placements": [{k: v for k, v in item.items() if k != "path"} for item in broll_placements],
                        "silence_analysis": "Auto-Editor" if active_ranges else "no_ranges_or_unavailable"})
        progress(72 + int(18 * index / len(candidates)), f"Rendering clip {index}/{len(candidates)} with FFmpeg")
    return results
