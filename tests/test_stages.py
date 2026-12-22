import json
import pytest
from songcut.stages import StageCache


def test_stage_dependencies(tmp_path):
    cache = StageCache(tmp_path)
    path = tmp_path / "audio"
    calls = []

    def make():
        calls.append(1)
        path.write_bytes(b"clip")
        return {"pad": 1}

    def run(source="A", version="1"):
        return cache.run("audio", [source, version], make, files=[path])

    assert run() == {"pad": 1}
    path.unlink()
    assert run() == {"pad": 1} and path.read_bytes() == b"clip"
    assert len(calls) == 1
    next(cache.root.glob("audio/*/0")).write_bytes(b"oops")
    run()
    next(cache.root.glob("audio/*/status.json")).write_text("{}")
    run()
    run("B")
    run("B", "2")
    assert len(calls) == 5


def test_stage_failure_and_refs(tmp_path):
    cache = StageCache(tmp_path)
    path = tmp_path / "ref"
    with pytest.raises(ZeroDivisionError):
        cache.run("reference", {}, lambda: 1/0)
    assert json.loads(next(cache.root.glob("reference/*/*.json")).read_bytes())["status"] == "failed"
    path.write_text("1")
    for _ in range(2):
        cache.run("reference", {}, lambda: str(path), references=lambda p: [p])
    path.write_text("2")
    cache.run("reference", {}, lambda: str(path), references=lambda p: [p])
    assert cache.hits == ["reference"]


def test_production_resume(tmp_path, monkeypatch):
    """Real scheduler, simulated network, acoustic and video backends."""
    import song_cutter as sc
    from pathlib import Path
    from collections import Counter
    calls = Counter()
    src = tmp_path / "source"
    src.write_bytes(b"recording")
    axis = tmp_path / "manual.lrc"
    axis.write_text("[00:02]line")
    track = tmp_path / "track"
    track.write_text("[]")
    cache = StageCache(tmp_path)
    cache.tools.update(ff="ff", fp="fp")
    monkeypatch.setattr(sc, "LRC_OVERRIDE", str(axis))
    monkeypatch.setattr(sc, "NO_RENDER", False)
    monkeypatch.setattr(sc, "resolve_album", lambda *a: ("test", None))
    monkeypatch.setattr(sc, "_live_trans", lambda *a: None)
    monkeypatch.setattr(sc, "_live_track", lambda *a, **kw: str(track))
    monkeypatch.setattr(sc, "_tail_silence_probe", lambda *a, **kw: (True, "ok"))
    monkeypatch.setattr(sc, "assert_src_covers", lambda *a: (900, 500))
    monkeypatch.setattr(sc, "_pre_render_gate", lambda **kw: ([], []))
    monkeypatch.setattr(sc.char_align, "slide_verify", lambda *a, **kw: {"judged": 0})
    monkeypatch.setattr(sc.timeline_sync, "match_ref", lambda *a, **kw: {"ok": False})
    monkeypatch.setattr(sc.timeline_sync, "analyze", lambda *a, **kw: {"ok": False})
    monkeypatch.setattr(sc.decor_pick, "pick", lambda *a, **kw:
                        dict(scheme=1, name="test", reason="test", auto=True, signals={}))
    monkeypatch.setattr(sc.lyrics_fetch, "fetch_lyrics_and_cover", lambda *a, **kw:
                        ("[00:02]line", None, {"netease_duration_ms": 100000}))
    monkeypatch.setattr(sc, "_rm_retry", lambda *a, **kw: True)

    def audio(ffmpeg, ffprobe, src, seg, cs, dur, ext, path):
        calls["audio"] += 1
        Path(path).write_bytes(Path(ext or src).read_bytes())
        return dur, 0

    def render(workdir, job, ffmpeg):
        calls["render"] += 1
        Path(job["out"]).write_bytes(b"render")

    def mux(cmd, **kw):
        calls["mux"] += 1
        return (1 if calls["mux"] == 1 else 0), "", "injected"

    monkeypatch.setattr(sc, "_prepare_audio", audio)
    monkeypatch.setattr(sc, "render_player_video", render)
    monkeypatch.setattr(sc, "run", mux)
    seg = dict(start=0, end=100, cut_start_abs=0, cut_end_abs=100, title_guess="demo")

    def produce():
        cache.hits.clear()
        stage = tmp_path / str(calls["mux"]) / "candidate"
        stage.mkdir(parents=True)
        return sc.produce_one("ff", "fp", str(src), seg, str(stage), "demo", "2026-01-01",
                              str(tmp_path), srt_entries=[], cache=cache)
    with pytest.raises(RuntimeError, match="混流"):
        produce()
    assert produce()["timeline_source"] == "override"
    assert {"render", "axis", "audio", "rough", "bounds", "track"} <= set(cache.hits)
    seg["note"] = "different text"
    produce()
    assert calls["render"] == 2 and calls["audio"] == 1
    assert {"axis", "bounds", "track"} <= set(cache.hits)
    axis.write_text("[00:02]edit")
    produce()
    assert "axis" not in cache.hits and "track" in cache.hits
    assert calls["audio"] == 1 and calls["render"] == 3
    ext = tmp_path / "ext"
    ext.write_bytes(b"audio")
    seg["audio_source"] = str(ext)
    produce()
    assert "track" in cache.hits and "axis" not in cache.hits and calls["audio"] == 2


def test_mux_and_qc_contract(tmp_path):
    from songcut import production, qc
    source = tmp_path / "silent.mp4"
    source.write_bytes(b"video")
    cmd = []
    production.mux("ffmpeg", {"out": str(source), "cover_sec": 3}, "sound", "out", "256k",
                   lambda args: (cmd.extend(args) or 0, "", ""), print)
    assert "adelay=3000:all=1,apad" in cmd and "-shortest" in cmd and not source.exists()
    entry = dict(cover_sec=3, tail_sec=2, orig_duration_s=100)
    results = qc.check_boundaries(entry, {"duration": 106}, 1)
    assert results[0]["ok"] and results[0]["where"]["actual_s"] == 100
