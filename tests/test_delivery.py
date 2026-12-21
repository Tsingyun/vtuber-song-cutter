import json
from pathlib import Path
import sys
from concurrent.futures import ThreadPoolExecutor
import time

import pytest

import auto_cut as auto
import song_cutter as sc
from songcut import delivery


@pytest.fixture
def run(tmp_path, monkeypatch):
    date = "2026-01-01"
    src = tmp_path / "live.mp4"
    src.touch()
    (tmp_path / "20260101-live.srt").write_text("test")
    monkeypatch.setattr(sc, "REC_ROOT", str(tmp_path))
    monkeypatch.setattr(sc, "SRT_DIR", str(tmp_path))
    monkeypatch.setattr(sc, "open_log", lambda *a: None)
    monkeypatch.setattr(sc, "load_sum_cfg", lambda: {})
    monkeypatch.setattr(sc, "ffprobe_json", lambda *a: dict(
        format=dict(duration=900), streams=[dict(codec_type="video", width=10, height=10)]))
    songs = [dict(title_guess="A", start=i, end=i+100, confidence=1,
                  start_hms=str(i), end_hms=str(i+100)) for i in (1, 201)]
    monkeypatch.setattr(sc, "detect_songs", lambda *a, **kw: dict(songs=songs))
    monkeypatch.setattr(sc, "parse_srt", lambda *a: [(0, 1, "x")])
    calls = []

    def render(ff, fp, src, seg, stage, disp, *a, **kw):
        calls.append(stage)
        (Path(stage) / (sc.out_basename(date, disp) + ".mp4")).write_text(str(len(calls)))
        return dict(cut_start=seg["start"], cut_end=seg["end"])

    monkeypatch.setattr(sc, "produce_one", render)
    monkeypatch.setattr(sc, "verify_specs", lambda *a: dict(
        duration=100, width=10, height=10, fps=60, video_codec="v", audio_codec="a",
        video_bitrate_kbps=1, audio_bitrate_kbps=1, size_mb=3))
    monkeypatch.setattr(sc.SPEC, "check", lambda *a: (True, []))
    monkeypatch.setattr(sc.QC, "run_qc", lambda *a, **kw: dict(
        passed=True, elapsed_s=1, blockers=[], warnings=[]))

    def invoke(*opts):
        monkeypatch.setattr(sys, "argv", ["cut", "--date", date, "--no-kdocs",
                            "--src", str(src), "--workdir", str(tmp_path), *opts])
        return sc.main()
    invoke.mf = tmp_path / "cuts" / date / "manifest.json"
    invoke.rows = lambda: json.loads(invoke.mf.read_bytes())["songs"]
    invoke.calls = calls
    invoke.songs = songs
    return invoke


def test_resume_and_remake_second(run):
    assert run("--limit", "1") == run() == 0
    first, second = run.rows()
    assert len(run.calls) == 2 and first["performance_id"] != second["performance_id"]
    assert run("--only", "2", "--force") == 0
    assert run.rows()[0] == first and Path(first["mp4"]).read_text() == "1"
    assert Path(second["mp4"]).read_text() == "3"
    assert len(set(run.calls)) == 3


@pytest.mark.parametrize("mode", ["--dry-run", "--no-render", "--no-qc", "qc", "io", "render", "spec"])
def test_protect(run, mode, monkeypatch):
    assert run() == 0
    before = run.mf.read_bytes()

    def fail(*a, **kw):
        raise OSError("injected")
    if mode == "qc":
        monkeypatch.setattr(sc.QC, "run_qc", fail)
    if mode == "io":
        monkeypatch.setattr(delivery, "atomic_json", fail)
    if mode == "render":
        monkeypatch.setattr(sc, "produce_one", fail)
    if mode == "spec":
        monkeypatch.setattr(sc.SPEC, "check", lambda *a: (False, []))
    assert run("--force", *([mode] if mode.startswith("-") else [])) == (
        0 if mode == "--dry-run" else 3)
    assert before == run.mf.read_bytes()
    assert [Path(e["mp4"]).read_text() for e in run.rows()] == ["1", "2"]


def test_concurrent(tmp_path):
    def write(i):
        with delivery.exclusive(tmp_path / "lock"):
            f = tmp_path / "mf"
            old = json.loads(f.read_bytes()) if f.exists() else []
            time.sleep(.05)
            delivery.atomic_json(f, old + [i])
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(write, range(2)))
    assert sorted(json.loads((tmp_path / "mf").read_bytes())) == [0, 1]


def test_auto_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["auto", "--workdir", str(tmp_path)])
    monkeypatch.setattr(sc, "open_log", lambda *a: None)
    monkeypatch.setattr(sc, "REC_ROOT", str(tmp_path))
    assert auto.main() != 0


def test_review_never_rendered(run):
    for song in run.songs:
        song["needs_review"] = True
    assert run("--force") != 0 and not run.calls and not run.mf.exists()


@pytest.mark.parametrize("mode", ["review", "failed", "empty", "missing-output"])
def test_auto_status(tmp_path, monkeypatch, mode):
    monkeypatch.setattr(sys, "argv", ["auto", "--no-llm", "--no-scan", "--workdir", str(tmp_path)])
    monkeypatch.setattr(sc, "open_log", lambda *a: None)
    monkeypatch.setattr(sc, "find_video", lambda *a, **kw: ["live.mp4"])
    monkeypatch.setattr(auto, "probe_video", lambda *a: dict(duration_s=600, size_mb=1))
    monkeypatch.setattr(auto, "find_upstream_srt", lambda *a: ["live.srt"])
    monkeypatch.setattr(sc, "parse_srt", lambda *a: [(0, 2, "x")])
    monkeypatch.setattr(auto, "build_candidates", lambda *a, **kw:
                        [] if mode == "empty" else [{"name": "A"}])
    monkeypatch.setattr(auto, "verify_candidate", lambda *a: (dict(
        title="A", rough_start=0, rough_end=200, rough_start_hms="0",
        rough_end_hms="200", overlap=.9, needs_review=mode == "review"), True))
    calls = []

    def child(cmd, **kw):
        calls.append(cmd)
        return auto.subprocess.CompletedProcess(cmd, int(mode == "failed"), "", "")
    monkeypatch.setattr(auto.subprocess, "run", child)
    assert auto.main() != 0
    assert len(calls) == int(mode in ("failed", "missing-output"))
    report = json.loads(next((tmp_path / "reports/auto").glob("*.json")).read_bytes())
    if mode == "review":
        assert report["songs"][0]["needs_review"]
    if mode == "failed":
        assert report["errors"]
