import io
import json
from pathlib import Path
import threading
from types import SimpleNamespace

import numpy as np
import pytest

import auto_cut as auto
import song_cutter as sc
from renderer import live_render as live
from songcut import asr_auto as asr


@pytest.mark.parametrize("issue", ["decode", "encode", "short", "timeout", "write",
                                   "count", "ok", "rgba"])
def test_gpu(tmp_path, monkeypatch, issue):
    monkeypatch.setenv("LIVE_RGBA", "1" if issue == "rgba" else "0")
    target = tmp_path / "clip.mp4"
    target.write_bytes(b"old")
    r = live.LiveRenderer.__new__(live.LiveRenderer)
    r.out = str(target)
    r.W = r.H = r.fps = r.duration = 1
    r.cover_frames = r.tail_sec = r.head_pad = r.cut_start = 0
    r.src, r.preset, r.bitrate = "src", "p6", 1
    r.PIPE_TIMEOUT = .25
    killed = threading.Event()

    class Reader(io.BytesIO):
        def read(self, size):
            if issue == "timeout":
                killed.wait(2)
            return super().read(size)

    class Writer(io.BytesIO):
        def write(self, buf):
            if issue == "write":
                raise BrokenPipeError
            return super().write(buf[:1])

    class Process:
        returncode = None

        def __init__(self, cmd, **kwargs):
            self.decoder = "stdout" in kwargs
            if self.decoder:
                self.stdout = Reader(b"" if issue == "short" else bytes(1920 * 1080 * 3 // 2))
            else:
                Path(cmd[-1]).write_bytes(b"new")
                assert cmd[cmd.index("-pix_fmt") + 1] == ("rgba" if issue == "rgba" else "rgb24")
                self.stdin = Writer()

        def poll(self):
            return self.returncode

        def kill(self):
            self.returncode = -1
            killed.set()

        def wait(self, timeout):
            if self.returncode is None:
                self.returncode = int(issue == ("decode" if self.decoder else "encode"))
            return self.returncode

    def render(i):
        r._exchange(r._decoded)
        def read(buf, components, dtype):
            assert components == len(buf) == (4 if issue == "rgba" else 3)
        r.fbo = SimpleNamespace(use=lambda: None, read_into=read)
        r._emit()

    monkeypatch.setattr(live.subprocess, "Popen", Process)
    monkeypatch.setattr(live.subprocess, "check_output",
                        lambda *a, **kw: b"2" if issue == "count" else b"1")
    r.prepare = r._open_pipes
    r.render_frame = render
    if issue in ("ok", "rgba"):
        r.run()
        assert target.read_bytes() == b"new"
    else:
        with pytest.raises((RuntimeError, TimeoutError)):
            r.run()
        assert target.read_bytes() == b"old"
    assert not r._reader.is_alive() and not r._writer.is_alive()
    assert r.dec.stdout.closed and r.enc.stdin.closed
    assert r.dec.poll() is not None and r.enc.poll() is not None


@pytest.mark.parametrize("local", [False, True])
def test_auto_blocks(tmp_path, monkeypatch, local):
    calls = []
    entries = [(i, i + 1, "x") for i in range(120)]

    def model(*a):
        calls.append(1)
        if len(calls) == 2:
            raise TimeoutError
        if len(calls) == 1:
            return '{"singing": false,"segments":[]}'
        return json.dumps(dict(singing=True, timebase="local" if local else "absolute",
                               segments=[dict(start=5 if local else 65, end=55 if local else 115,
                                              lines=["x"])]))
    monkeypatch.setattr(sc, "call_llm", model)

    def invoke():
        return auto.llm_windows({"summarize": {}}, entries, block=60, overlap=0, workdir=tmp_path)
    with pytest.raises(RuntimeError):
        invoke()
    assert invoke() == invoke() == ([(65, 115, ["x"])], True)
    assert len(calls) == 3


def test_formal_chunks(tmp_path, monkeypatch):
    srt = tmp_path / "a.srt"
    srt.write_text("x")
    out = tmp_path / "out.json"
    calls = []

    def model(*a):
        calls.append(1)
        return "invalid" if len(calls) == 2 else '{"songs":[]}'
    monkeypatch.setattr(sc, "call_llm", model)
    monkeypatch.setattr(sc, "parse_srt", lambda *a: [(i, i+1, "x") for i in range(120)])
    monkeypatch.setattr(sc, "load_song_library", lambda: "")

    def invoke():
        return sc.detect_songs({"summarize": dict(chunk_minutes=1, inter_chunk_delay_sec=.01)},
                               "2026-01-01", str(srt), str(out))
    with pytest.raises(RuntimeError):
        invoke()
    assert not out.exists()
    assert invoke()["complete"] and len(calls) == 3


def test_asr_retry(tmp_path, monkeypatch):
    calls = []
    out = tmp_path / "out.srt"
    out.write_text("old")

    def generate(**kw):
        calls.append(1)
        if len(calls) == 2:
            raise OSError
        return [{"text": "ok"}]
    monkeypatch.setattr(asr, "_model", lambda *a: SimpleNamespace(generate=generate))
    monkeypatch.setattr(asr, "decode_wav", lambda *a, **kw: None)
    monkeypatch.setattr(asr, "_read_wav", lambda *a: np.ones(48000, dtype=np.float32))
    with pytest.raises(RuntimeError):
        asr.transcribe_to_srt("", str(out), chunk=1)
    assert out.read_text() == "old"
    assert asr.transcribe_to_srt("", str(out), chunk=1)["cues"] == 3
    assert len(calls) == 4


@pytest.mark.parametrize("span,review", [(30, True), (310, True), (240, True), (185, False)])
def test_live_duration(span, review):
    item = dict(rough_end=200, notes=[])
    auto.assess_duration(item, dict(span_s=span, end=span), 200, True)
    assert bool(item.get("needs_review")) == review
    assert item["rough_end"] >= span
    assert sc._parse_song_item(dict(start="0", end="25"))["needs_review"]
