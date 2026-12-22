from types import SimpleNamespace

import numpy as np

import song_cutter as sc
from songcut import asr_auto as asr, transcript


def test_events_and_resume(tmp_path, monkeypatch):
    video = tmp_path / "recording"
    video.write_bytes(b"abc")
    out = tmp_path / "test.srt"
    calls = []
    results = [dict(text="<|BGM|>。"), dict(text="<|Sing|>星光", confidence=.8, spk=3),
               dict(text="结束")]
    def generate(**kwargs):
        calls.append("infer")
        return [results[(calls.count("infer") - 1) % 3]]
    monkeypatch.setattr(asr, "_model", lambda device: SimpleNamespace(generate=generate))
    monkeypatch.setattr(asr, "decode_wav", lambda *a, **kw: calls.append("decode"))
    monkeypatch.setattr(asr, "_read_wav", lambda *a: np.ones(48000, dtype=np.float32))
    def run():
        return asr.transcribe_to_srt(video, out, chunk=1)
    assert run()["music_chunks"] == 2
    data, rows = transcript.load(out)
    assert rows[0].music_events == ["BGM"] and not rows[0].text
    assert rows[1] == transcript.Cue(1, 2, "星光", 1, ["Sing"], .8, "3")
    assert sc.parse_srt(out) == [(1, 2, "♫星光"), (2, 3, "结束")]
    assert run()["reused"] and len(calls) == 4
    video.write_bytes(b"adc")
    run()
    assert calls.count("decode") == 2 and calls.count("infer") == 3
    monkeypatch.setenv("SONGCUT_MODEL_REV", "new")
    run()
    assert calls.count("infer") == 6
    out.write_text(out.read_text(encoding="utf-8").replace("星光", "编辑"), encoding="utf-8")
    assert not transcript.load(out)[1]
    assert sc.parse_srt(out)[0][2] == "♫编辑"
