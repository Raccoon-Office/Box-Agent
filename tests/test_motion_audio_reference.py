"""Check encoded audio against its source mix through the shipped CLI."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from tests.skill_bundles import requires_bundle


CHECK = Path(__file__).parents[1] / "box_agent/skills/browser-use/scripts/check_motion.py"
PYTHON = os.getenv("BOX_AGENT_TEST_PYTHON") or sys.executable
FFMPEG = os.getenv("HYPERFRAMES_FFMPEG_PATH") or "ffmpeg"
FFPROBE = os.getenv("HYPERFRAMES_FFPROBE_PATH") or "ffprobe"
pytestmark = [
    pytest.mark.skipif(not all(map(shutil.which, (FFMPEG, FFPROBE))), reason="requires FFmpeg"),
    requires_bundle("browser-use")
]
requires_numpy = pytest.mark.skipif(not os.getenv("BOX_AGENT_TEST_PYTHON") and not importlib.util.find_spec("numpy"),
                                    reason="audio comparison requires managed Python or NumPy")


def encode(root, signal="anoisesrc=r=48000:d=4:seed=31", *, delay="0", effect="anull"):
    mix = root / "原始混音.wav"
    movie = root / "movie.mp4"
    subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", signal, mix], check=True, timeout=15)
    subprocess.run([
        FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=25:d=4",
        "-itsoffset", delay, "-i", mix, "-af", effect, "-c:a", "aac", "-c:v", "mpeg4", movie,
    ], check=True, timeout=15)
    return movie, mix


def inspect(movie, name, *args, rc=0, python_args=()):
    contact = movie.with_name(name + ".png")
    result = subprocess.run([PYTHON, *python_args, CHECK, movie, "--contact", contact, *args],
                            text=True, capture_output=True, timeout=20)
    assert result.returncode == rc, result.stdout + result.stderr
    if rc == 2:
        assert not contact.exists()
        return result.stdout + result.stderr
    row = json.loads(result.stdout)[0]
    assert row["contact_id"] == hashlib.sha256(contact.read_bytes()).hexdigest()
    return row


@requires_numpy
@pytest.mark.parametrize(("effect", "delay", "offset"), [
    ("volume=0.5", "0", 0),
    ("adelay=40", "0", 40),  # One frame is allowed at 25 fps.
    ("adelay=120", "0", 120),
    ("atrim=start=0.12,asetpts=PTS-STARTPTS", "0", -120),
    ("anull", "0.12", 120),  # Track timestamp, not encoded silence.
])
def test_timing_compares_decoded_aac_to_source_on_the_movie_clock(tmp_path, effect, delay, offset):
    movie, mix = encode(tmp_path, effect=effect, delay=delay)
    shifted = abs(offset) > 40
    row = inspect(movie, "review", "--require-audio", "--reference-mix", mix, rc=int(shifted))
    alignment = row["audio_alignment"]
    assert alignment["status"] == ("shifted" if shifted else "aligned")
    checks = row["verification"]
    assert ("mix_alignment" in checks["passed"]) == (not shifted)
    assert "audio_decode" in checks["passed"]
    assert {"listening", "audio_sync"} <= set(checks["needs_review"])
    assert checks["failed"] == row["issues"]
    assert alignment["offset_ms"] == pytest.approx(offset, abs=1)
    assert alignment["correlation"] > .8
    assert alignment["matched_windows"] == alignment["sampled_windows"] == 3
    assert row["visual_review"] == "required"
    assert bool(row["issues"]) == shifted


@requires_numpy
@pytest.mark.parametrize("signal", ["anullsrc=r=48000:d=4", "sine=frequency=440:duration=4"])
def test_ambiguous_audio_does_not_establish_alignment_or_fail_export(tmp_path, signal):
    movie, mix = encode(tmp_path, signal=signal, effect="adelay=100")
    row = inspect(movie, "uncertain", "--reference-mix", mix)
    assert not row["issues"]
    assert row["audio_alignment"]["status"] == "inconclusive"
    assert row["audio_alignment"]["offset_ms"] is None


@requires_numpy
@pytest.mark.parametrize("effect", [
    "adelay=800",  # Outside the search window.
    "asplit[a][b];[a]atrim=end=2.5[start];[b]atrim=start=2.4,asetpts=PTS-STARTPTS[end];"
    "[start][end]concat=n=2:v=0:a=1",  # Only the last window has a 100 ms shift.
])
def test_missing_or_conflicting_evidence_is_inconclusive(tmp_path, effect):
    movie, mix = encode(tmp_path, effect=effect)
    row = inspect(movie, "review", "--reference-mix", mix)
    assert row["audio_alignment"]["status"] == "inconclusive"


def test_reference_is_optional_and_requires_a_real_file_and_an_audio_track(tmp_path):
    movie, mix = encode(tmp_path)
    assert "audio_alignment" not in inspect(movie, "legacy", "--require-audio")
    assert "missing reference mix" in inspect(movie, "missing", "--reference-mix", tmp_path / "absent.wav", rc=2)
    assert "--silent" in inspect(movie, "conflict", "--silent", "--reference-mix", mix, rc=2)
    silent = tmp_path / "silent.mp4"
    subprocess.run([FFMPEG, "-v", "error", "-i", movie, "-an", "-c:v", "copy", silent], check=True, timeout=15)
    assert "missing required audio track" in inspect(silent, "no-sound", "--reference-mix", mix, rc=1)["issues"]


def test_plain_python_still_checks_picture_and_audio_when_comparison_is_unavailable(tmp_path):
    movie, mix = encode(tmp_path)
    row = inspect(movie, "plain", "--reference-mix", mix, "--audio-cue", "1", mix, python_args=("-I", "-S"))
    assert row["audio"] and row["motion"] and not row["issues"]
    assert row["audio_alignment"]["status"] == "inconclusive"
    assert "NumPy unavailable" in row["audio_alignment"]["reason"]
    assert row["audio_cues"][0]["status"] == "inconclusive"


BURST = "anoisesrc=r=48000:d=0.12:seed=31,adelay=1250,apad=whole_dur=4"


@requires_numpy
@pytest.mark.parametrize(("effect", "offset"), [
    ("volume=0.6", 0),
    ("adelay=120", 120),
    ("atrim=start=0.12,asetpts=PTS-STARTPTS", -120),
])
def test_cue_locates_a_transient_on_the_export_clock_and_adds_visual_neighbours(tmp_path, effect, offset):
    movie, stem = encode(tmp_path, BURST, effect=effect)
    row = inspect(movie, "review", "--audio-cue", "1.25", stem, "--audio-cue", "1.250", stem)
    cue, = row["audio_cues"]
    assert cue["status"] == ("shifted" if offset else "matched")
    assert "audio_cues[0]" in row["verification"]["needs_review" if offset else "passed"]
    assert "audio_sync" in row["verification"]["needs_review"]
    assert cue["offset_ms"] == pytest.approx(offset, abs=1)
    assert cue["onset_s"] == pytest.approx(1.25, abs=.01)
    assert cue["export_onset_s"] == pytest.approx(1.25 + offset / 1000, abs=.011)
    assert cue["correlation"] > .8
    assert not row["issues"] and row["visual_review"] == "required"
    assert {30, 31, 32}.issubset(row["contact_frames"])
    plain = inspect(movie, "plain", "--review-at", "1.25")
    assert "audio_cues" not in plain and row["contact_id"] == plain["contact_id"]


@requires_numpy
@pytest.mark.parametrize(("signal", "effect"), [
    ("anullsrc=r=48000:d=4", "anull"),
    ("sine=frequency=440:duration=4", "anull"),
    (BURST, "volume=0"),
])
def test_unidentifiable_cue_neither_confirms_timing_nor_fails_export(tmp_path, signal, effect):
    movie, stem = encode(tmp_path, signal, effect=effect)
    row = inspect(movie, "uncertain", "--audio-cue", "1.25", stem)
    cue, = row["audio_cues"]
    assert not row["issues"] and cue["status"] == "inconclusive"
    assert "audio_cues[0]" in row["verification"]["needs_review"]
    assert "audio_cues[0]" not in row["verification"]["passed"]
    assert cue["reason"] and cue["offset_ms"] is None and cue["export_onset_s"] is None


def test_audio_cue_requires_track_stem_and_bounded_shared_review_times(tmp_path):
    movie, stem = encode(tmp_path, BURST)
    silent = tmp_path / "silent.mp4"
    subprocess.run([FFMPEG, "-v", "error", "-i", movie, "-an", "-c:v", "copy", silent], check=True, timeout=15)
    cue = ["--audio-cue", "1.25", stem]
    assert "missing required audio track" in inspect(silent, "no-sound", *cue, rc=1)["issues"]
    assert "--silent" in inspect(movie, "conflict", *cue, "--silent", rc=2)
    assert "missing" in inspect(movie, "absent", "--audio-cue", "1", tmp_path / "absent.wav", rc=2)
    for t in ("nan", "-1", "4.1"):
        inspect(movie, "invalid", "--audio-cue", t, stem, rc=2)
    times = [arg for i in range(12) for arg in ("--review-at", str(i / 10))]
    inspect(movie, "excess", *times, *cue, rc=2)
    row = inspect(movie, "shared", *times, "--audio-cue", ".5", stem, "--audio-cue", "1", stem)
    assert len(row["audio_cues"]) == 2


def test_export_cannot_be_its_own_mix_or_isolated_cue(tmp_path):
    movie, _ = encode(tmp_path, BURST)
    alias = tmp_path / "alias.mp4"
    alias.hardlink_to(movie)
    row = inspect(movie, "self", "--reference-mix", alias, "--audio-cue", "1.25", movie)
    for result in (row["audio_alignment"], row["audio_cues"][0]):
        assert result["status"] == "inconclusive" and result["offset_ms"] is None
        assert "same file" in result["reason"]
    assert row["audio_alignment"]["sampled_windows"] == 0
    assert row["visual_review"] == "required" and row["audio"]
