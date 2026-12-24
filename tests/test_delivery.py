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


def test_review_still_renders_into_output_dir(run, tmp_path):
    """复核项不写正式台账，但成片照常存进 cuts/<日期>/（不再分 review/ 子目录）。"""
    for song in run.songs:
        song["needs_review"] = True
    assert run("--force") != 0
    assert len(run.calls) == 2 and not run.mf.exists()
    out_dir = tmp_path / "cuts" / "2026-01-01"
    kept = sorted(out_dir.glob("*.mp4"))
    assert len(kept) == 2 and all(p.stat().st_size > 0 for p in kept)
    assert not (out_dir / "review").exists()
    recs = sorted((tmp_path / "reports" / "review").glob("*.json"))
    assert len(recs) == 2
    for p in recs:
        d = json.loads(p.read_bytes())
        assert d["needs_review"] is True and Path(d["review_mp4"]).is_file()


def test_failed_qc_saves_cut_in_output_dir(run, tmp_path, monkeypatch):
    calls = []

    def qc(*a, **kw):
        calls.append(a)
        if len(calls) == 1:
            return dict(passed=False, elapsed_s=1,
                        blockers=[dict(id="A04", name="静音", detail="x", fix="y")],
                        warnings=[])
        return dict(passed=True, elapsed_s=1, blockers=[], warnings=[])
    monkeypatch.setattr(sc.QC, "run_qc", qc)
    assert run("--force") == 3
    songs = run.rows()
    assert len(songs) == 1 and songs[0]["qc"]["passed"] is True
    out_dir = tmp_path / "cuts" / "2026-01-01"
    kept = sorted(out_dir.glob("*.mp4"))
    assert len(kept) == 2 and sorted(p.read_text() for p in kept) == ["1", "2"]
    assert not (out_dir / "review").exists()
    rec = json.loads(next((tmp_path / "reports" / "review").glob("*.json")).read_bytes())
    assert rec["needs_review"] is True and Path(rec["review_mp4"]).parent == out_dir
    assert Path(rec["review_mp4"]).read_text() == "1"
    assert "自检" in rec["reason"]


def test_gate_blocked_still_renders_into_output_dir(run, tmp_path, monkeypatch):
    date = "2026-01-01"
    calls = []

    def render(ff, fp, src, seg, stage, disp, *a, **kw):
        calls.append(sc.REVIEW_CANDIDATE)
        if len(calls) == 1:
            raise sc.PreRenderGateError("G3 待人工复核：现场 100.0s / 参考 120.0s")
        (Path(stage) / (sc.out_basename(date, sc.sanitize(disp)) + ".mp4")).write_text("draft")
        return dict(cut_start=seg["start"], cut_end=seg["end"])
    monkeypatch.setattr(sc, "produce_one", render)
    assert run("--limit", "1", "--force") == 3
    assert calls == [False, True] and sc.REVIEW_CANDIDATE is False
    assert not run.mf.exists()
    out_dir = tmp_path / "cuts" / date
    kept = list(out_dir.glob("*.mp4"))
    assert len(kept) == 1 and kept[0].read_text() == "draft"
    assert not (out_dir / "review").exists()
    rec = json.loads(next((tmp_path / "reports" / "review").glob("*.json")).read_bytes())
    assert rec["needs_review"] is True and "G3" in rec["reason"]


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


def test_auto_to_remake_second(run, tmp_path, monkeypatch):
    date = "2026-01-01"
    source = str(tmp_path / "live.mp4")
    find = sc.find_video
    monkeypatch.setattr(sc, "find_video", lambda date, explicit="", **kw:
                        [source] if kw.get("all_sessions") else find(date, explicit))
    monkeypatch.setattr(auto, "probe_video", lambda *a: dict(duration_s=600, size_mb=1))
    monkeypatch.setattr(sys, "argv", ["auto", "--no-llm", "--no-scan",
                                      "--date", date, "--workdir", str(tmp_path)])
    monkeypatch.setattr(auto, "build_candidates", lambda *a, **kw:
                        [dict(name="A", t=1), dict(name="A", t=201)])
    monkeypatch.setattr(auto, "verify_candidate", lambda c, *a: (dict(
        title="A", rough_start=c["t"], rough_end=c["t"] + 100, rough_start_hms=str(c["t"]),
        rough_end_hms=str(c["t"] + 100), overlap=.9), True))

    def child(cmd, **kw):
        with monkeypatch.context() as patch:
            patch.setattr(sys, "argv", cmd[1:])
            return auto.subprocess.CompletedProcess(cmd, sc.main(), "", "")
    monkeypatch.setattr(auto.subprocess, "run", child)
    assert auto.main() == 0
    report = json.loads((tmp_path / "reports/auto" / (date + ".json")).read_bytes())
    assert [s["output"] for s in report["songs"]] == [s["mp4"] for s in run.rows()]
    first, second = run.rows()
    monkeypatch.setattr(sc, "detect_songs", lambda *a, **kw: pytest.fail("lost snapshot"))
    assert run("--only", "2", "--force") == 0
    assert run.rows()[0] == first
    assert Path(second["mp4"]).read_text() == "3"
    (tmp_path / "20260101-live.srt").write_text("changed")
    assert run("--only", "2", "--force") != 0
    assert Path(second["mp4"]).read_text() == "3"


def test_empty_qc(tmp_path):
    mf = tmp_path / "mf.json"
    delivery.atomic_json(mf, {"songs": [{"mp4": None}]})
    assert sc.QC.main(["--date", "2026-01-01", "--manifest", str(mf)]) != 0


def test_ledger_preserved_if_corrupt(run):
    assert run() == 0
    run.mf.write_bytes(b"broken")
    assert run("--force") != 0
    assert run.mf.read_bytes() == b"broken"
    assert len(run.calls) == 2


def test_two_sessions(run, tmp_path, monkeypatch):
    date = "2026-01-01"
    folder = tmp_path / date
    folder.mkdir()
    for name in ["早场", "晚场"]:
        (folder / ("20260101-" + name + ".mp4")).touch()
        (tmp_path / ("20260101-" + name + ".srt")).touch()
    seen = []

    def detect(cfg, dt, srt, path, **kw):
        seen.append((Path(srt).stem, path))
        return {"songs": run.songs[:1]}
    monkeypatch.setattr(sc, "detect_songs", detect)
    monkeypatch.setattr(sys, "argv", ["cut", "--date", date, "--no-kdocs", "--workdir", str(tmp_path)])
    assert sc.main() == 0
    assert len(set(path for _, path in seen)) == 2
    assert [Path(e["source"]).stem for e in run.rows()] == [name for name, _ in seen]
    assert len({e["mp4"] for e in run.rows()}) == 2
    assert len({e["performance_id"] for e in run.rows()}) == 2


def test_repeated_candidate_review():
    a = dict(title="A", rough_start=20, rough_end=200, overlap=.5, needs_review=True)
    b = dict(a, overlap=.8, needs_review=False)
    c = dict(b, rough_start=220, rough_end=400)
    first, second = auto.dedupe([a, b, c])
    assert first["needs_review"] and not second["needs_review"]


def test_concurrent_real_tasks(run, tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["cut", "--date", "2026-01-01", "--workdir", str(tmp_path),
                                     "--no-kdocs", "--src", str(tmp_path / "live.mp4"), "--force"])
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(lambda _: sc.main(), range(2))) == [0, 0]
    assert len(set(run.calls)) == 4
    assert len(run.rows()) == 2
