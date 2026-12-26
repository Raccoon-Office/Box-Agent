"""Exercise the shipped movie checker against actual encoded frames."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from tests.skill_bundles import requires_bundle

CHECK = Path(__file__).parents[1] / "box_agent/skills/browser-use/scripts/check_motion.py"
FFMPEG = os.getenv("HYPERFRAMES_FFMPEG_PATH") or "ffmpeg"
FFPROBE = os.getenv("HYPERFRAMES_FFPROBE_PATH") or "ffprobe"
pytestmark = [
    pytest.mark.skipif(not all(map(shutil.which, (FFMPEG, FFPROBE))), reason="requires FFmpeg"),
    requires_bundle("browser-use")
]


def encode(tmp_path, source, audio=False):
    movie = tmp_path / "sample.mp4"
    inputs = ["-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-c:a", "aac"] if audio else []
    subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", source, *inputs, "-c:v", "mpeg4",
                    str(movie)], check=True, timeout=15)
    return movie


def inspect(movie, name, *windows, rc=0, options=()):
    contact = movie.with_name(name + ".png")
    args = [sys.executable, CHECK, movie, "--contact", contact, *options]
    for start, end in windows:
        args.extend(["--expect-motion", str(start), str(end)])
    result = subprocess.run(args, text=True, capture_output=True, timeout=20)
    assert result.returncode == rc, result.stdout + result.stderr
    if rc == 2:
        assert not contact.exists()
        return
    assert contact.read_bytes().startswith(b"\x89PNG")
    return json.loads(result.stdout)[0]


def test_an_intentional_hold_warns_but_only_fails_when_motion_was_requested(tmp_path):
    movie = encode(tmp_path, "color=navy:s=160x90:d=1:r=10")
    row = inspect(movie, "still")
    assert row["warnings"] and not row["issues"]
    row = inspect(movie, "expected", (0, 1), rc=1)
    assert "motion" in row["issues"][0]


def test_one_frame_action_at_review_time_is_not_a_frozen_export(tmp_path):
    movie = encode(tmp_path, "color=navy:s=160x90:d=1:r=30,drawbox=w=iw:h=ih:c=white:t=fill:enable='eq(n,10)'")
    row = inspect(movie, "flash", options=["--require-change", "--review-at", "0.333"])
    assert not row["issues"] and 10 in row["contact_frames"]
    # A single flash still does not establish continuous motion.
    assert not row["motion"][0]["moving"]


def test_check_each_shot_without_borrowing_motion_from_another_shot(tmp_path):
    movie = encode(tmp_path, "testsrc2=s=160x90:d=2:r=10,drawbox=w=iw:h=ih:c=blue:t=fill:enable='lt(n,10)'")
    row = inspect(movie, "both", (0, 1), (1, 2), rc=1)
    assert len(row["issues"]) == 1
    assert [part["moving"] for part in row["motion"]] == [False, True]
    assert not inspect(movie, "short", (1, 1.2))["issues"]
    for i, window in enumerate([(-1, 0), (1, 1), (0, "nan"), (1, 3), (0, 0.05)]):
        inspect(movie, f"bad-{i}", window, rc=2)


def test_a_single_cut_between_two_stills_does_not_establish_motion(tmp_path):
    movie = encode(tmp_path, "color=red:s=160x90:d=1:r=24,drawbox=w=iw:h=ih:c=blue:t=fill:enable='gte(n,12)'")
    assert inspect(movie, "cut", (0, 1), rc=1)["issues"]


def test_moving_detail_in_a_static_portrait_frame_is_detected(tmp_path):
    movie = encode(tmp_path, "testsrc2=s=24x24:d=1:r=20,pad=180:320:70:150:navy")
    assert inspect(movie, "portrait", (0, 1))["motion"][0]["moving"]


def test_many_shots_limit_sampling_and_do_not_exhaust_the_ffmpeg_expression_parser(tmp_path):
    movie = encode(tmp_path, "testsrc2=s=160x90:d=32:r=15")
    shots = [(i, i + 1) for i in range(32)]
    row = inspect(movie, "many", *shots)
    assert len(row["motion"]) == 32
    assert len(row["contact_frames"]) <= 5 + 12
    assert all(2 <= shot["samples"] <= 13 and shot["moving"] for shot in row["motion"])
    inspect(movie, "excessive", *shots, (0, 1), rc=2)


def test_review_at_keeps_original_samples_and_adds_neighbours_in_a_grid(tmp_path):
    movie = encode(tmp_path, "testsrc2=s=160x90:d=1:r=20")
    assert inspect(movie, "default")["contact_frames"] == [0, 5, 10, 14, 19]
    times = ["--review-at", "0.5", "--review-at", "0", "--review-at", "1", "--review-at", "0.5"]
    row = inspect(movie, "grid", options=times)
    assert row["contact_frames"] == [0, 1, 5, 9, 10, 11, 14, 18, 19]
    assert 1 < row["contact_columns"] < len(row["contact_frames"])
    assert int.from_bytes((tmp_path / "grid.png").read_bytes()[20:24], "big") > 180
    for i, options in enumerate([["--review-at", "nan"], ["--review-at", "2"], ["--review-at", ".5"] * 13]):
        inspect(movie, f"bad-time-{i}", options=options, rc=2)


def test_require_audio_checks_real_decoding_without_requiring_sound_for_every_movie(tmp_path):
    video = "testsrc2=s=160x90:d=1:r=10"
    silent = encode(tmp_path, video)
    assert not inspect(silent, "silent", options=["--silent"])["issues"]
    assert inspect(silent, "missing", options=["--require-audio"], rc=1)["issues"]
    inspect(silent, "conflict", options=["--silent", "--require-audio"], rc=2)
    folder = tmp_path / "sound"
    folder.mkdir()
    movie = encode(folder, video, audio=True)
    assert not inspect(movie, "sound", options=["--require-audio"])["issues"]
    assert inspect(movie, "unexpected", options=["--silent"], rc=1)["issues"]
    probe = subprocess.check_output([FFPROBE, "-v", "error", "-select_streams", "a:0", "-show_entries",
                                     "packet=pos,size", "-of", "json", movie], timeout=10)
    packet = json.loads(probe)["packets"][5]
    with movie.open("r+b") as f:
        f.seek(int(packet["pos"]))
        f.write(bytes(int(packet["size"])))
    row = inspect(movie, "damaged", options=["--require-audio"], rc=1)
    assert row["audio"] and "decode" in row["issues"][0]


def test_denser_contact_uses_one_grid_and_preserves_motion_and_cue_frames(tmp_path):
    movie = encode(tmp_path, "testsrc2=s=160x90:d=8:r=30")
    cues = [i * 0.5 for i in range(1, 13)]
    options = ["--contact-samples", "48"]
    for time in cues:
        options.extend(("--review-at", str(time)))
    row = inspect(movie, "dense", (0, 8), options=options)
    frames = set(round(239 * i / 47) for i in range(48))
    frames.update(int(t * 30) + offset for t in cues for offset in (-1, 0, 1))
    assert row["contact_frames"] == sorted(frames)
    assert row["motion"][0]["moving"] and row["visual_review"] == "required"
    for count in ("0", "4", "49"):
        inspect(movie, "out-of-range", options=("--contact-samples", count), rc=2)


def test_more_samples_than_available_frames_deduplicates_without_changing_video(tmp_path):
    movie = encode(tmp_path, "testsrc2=s=160x90:d=1:r=8")
    source = movie.read_bytes()
    row = inspect(movie, "all", options=("--contact-samples", "40"))
    assert row["contact_frames"] == list(range(8))
    assert movie.read_bytes() == source


def test_review_at_uses_real_frame_times_in_variable_frame_rate_video(tmp_path):
    # 30 fps for three seconds, then one frame every 0.7 s, like a paused screen recording.
    movie = tmp_path / "recording.mp4"
    subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=30:d=10", "-vf",
                    "select='lt(n,90)+not(mod(n-90,21))'", "-vsync", "vfr", "-c:v", "mpeg4", str(movie)],
                   check=True, timeout=15)
    row = inspect(movie, "recording", options=["--review-at", "5", "--review-at", "1"])
    assert len(row["contact_times"]) == len(row["contact_frames"])
    action = inspect(movie, "real-clock", (0.2, 0.8))
    for start in (0.2, 0.4, 0.6):
        assert any(start <= t < start + 0.2 for t in action["contact_times"])
    times = dict(zip(row["contact_frames"], row["contact_times"]))
    # At 5 s the frame from 4.4 s is still on screen, between 3.7 s and 5.1 s.
    assert [times[n] for n in (91, 92, 93)] == pytest.approx([3.7, 4.4, 5.1], abs=0.01)
    assert [times[n] for n in (29, 30, 31)] == pytest.approx([29 / 30, 1, 31 / 30], abs=0.01)
    assert times[max(times)] == pytest.approx(9.3, abs=0.01)


def test_contact_shows_the_action_even_when_uniform_samples_miss_it(tmp_path):
    movie = encode(tmp_path, "testsrc2=s=160x90:d=4:r=30")
    row = inspect(movie, "inside", (0.2, 0.8), (2.2, 2.8), options=["--review-at", "0.5"])
    frames = set(row["contact_frames"])
    # Keep the contact instant and neighbours, but also show approach and follow-through.
    assert {14, 15, 16} <= frames
    for start in (6, 66):
        for offset in (0, 6, 12):
            assert frames.intersection(range(start + offset, start + offset + 6))


def test_fading_a_static_shot_is_only_evidence_of_frame_change(tmp_path):
    movie = encode(tmp_path, "color=white:s=160x90:r=30:d=1,fade=in:0:30")
    row = inspect(movie, "fade", (0, 1))
    assert row["motion"][0]["moving"]
    assert row["motion_basis"] == "sampled_frame_difference"
    assert row["visual_review"] == "required"


def test_detail_row_uses_original_regions_in_requested_order_on_the_same_decode(tmp_path, monkeypatch, capsys):
    import hashlib
    import runpy
    from PIL import Image

    movie = encode(tmp_path, "color=black:s=160x90:d=1:r=10,"
                   "drawbox=x=0:y=0:w=16:h=16:c=red:t=fill:enable='eq(n,8)',"
                   "drawbox=x=144:y=74:w=16:h=16:c=lime:t=fill:enable='eq(n,3)',"
                   "drawbox=x=64:y=32:w=16:h=16:c=blue:t=fill:enable='eq(n,7)'")
    baseline = inspect(movie, "standard", options=["--review-at", "0.4"])
    assert "detail_frames" not in baseline
    boxes = [[8, 1, 1, 13, 13], [3, 144, 74, 16, 16], [7, 70, 38, 1, 1]]
    flags = [s for box in boxes for s in ("--detail-frame", *map(str, box))]
    contact = tmp_path / "detail.png"
    monkeypatch.setattr(sys, "argv", [str(CHECK), str(movie), "--contact", str(contact),
                                     "--review-at", "0.4", *flags])
    run, decodes = subprocess.run, []

    def observed(cmd, **kwargs):
        if "-i" in cmd:
            decodes.append(cmd)
        return run(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", observed)
    assert runpy.run_path(str(CHECK))["main"]() == 0
    row = json.loads(capsys.readouterr().out)[0]
    assert len(decodes) == 1 and decodes[0].count("-i") == 1
    assert row["detail_frames"] == boxes
    assert row["visual_review"] == "required"
    assert row["contact_id"] == hashlib.sha256(contact.read_bytes()).hexdigest()
    assert row["motion"] == baseline["motion"] and row["contact_frames"] == baseline["contact_frames"]
    with Image.open(tmp_path / "standard.png") as before, Image.open(contact) as after:
        assert after.crop((0, 0, *before.size)).tobytes() == before.tobytes()
        assert after.height > before.height + 100
        for i in range(3):
            pixel = after.getpixel((after.width * (2*i+1) // 6, before.height + 80))
            assert pixel[i] > 210 and sum(pixel) - pixel[i] < 40
        assert after.crop((0, after.height - 20, after.width, after.height)).convert("L").getextrema()[1] > 160


def test_invalid_detail_requests_never_create_a_sheet(tmp_path):
    movie = encode(tmp_path, "color=black:s=160x90:d=1:r=10")
    for i, box in enumerate([(-1, 0, 0, 5, 5), (10, 0, 0, 5, 5), (2, -1, 0, 5, 5),
                             (2, 2, 2, 0, 5), (2, 159, 80, 2, 5), (2, 1, 89, 1, 2)]):
        inspect(movie, f"invalid-{i}", options=["--detail-frame", *map(str, box)], rc=2)
    for frames in ((3, 3), (0, 1, 2, 3)):
        flags = [s for n in frames for s in ("--detail-frame", str(n), "0", "0", "10", "10")]
        inspect(movie, "invalid-count", options=flags, rc=2)
    bad = subprocess.run([sys.executable, CHECK, "demo.html", "--target", "#item",
                          "--detail-frame", "1", "0", "0", "2", "2"], capture_output=True, text=True, timeout=5)
    assert bad.returncode == 2 and "movie checks require --contact" in bad.stderr
