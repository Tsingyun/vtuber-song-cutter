import os
import sys

import numpy as np
import pytest

import song_cutter as sc
from songcut import char_align, memo, qc, vocal_activity
from tools import lrc_drift_check as drift


def test_session_pairs():
    a, b = ["20260101-同一个长长长长的标题%d点场" % h for h in (2, 20)]
    sources = [a + ".mp4", b + ".mp4"]
    srts = [b + ".srt", a + ".srt"]
    assert sc.pair_sessions(sources, srts) == dict(zip(sources, [[srts[1]], [srts[0]]]))
    assert not sc.match_srts_to_video(srts[:1], sources[0])
    assert not sc.match_srts_to_video(srts, "missing.mp4")
    assert sc.session_tag(a) != sc.session_tag(b)
    assert not any(sc.pair_sessions(sources, ["20260101-同一个长长长长的标题.srt"]).values())


def test_middle_edit(tmp_path):
    f = tmp_path / "audio"
    f.write_bytes(bytes(200000))
    stat = f.stat()
    keys = (memo.content_key, char_align._audio_fp, vocal_activity._file_key)
    old = [fn(f) for fn in keys]
    with f.open("r+b") as stream:
        stream.seek(100000)
        stream.write(b"x")
    os.utime(f, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert all(fn(f) != value for fn, value in zip(keys, old))


@pytest.mark.parametrize("text", ["[00:12]甲\n[00:04]乙", "[00:02]<00:05>甲<00:03>乙"])
def test_order(text):
    results = qc.check_lyrics(qc.parse_lrc(text), text, None, 30)
    assert any(r["id"] == "L04" and r["sev"] == qc.BLOCK for r in results)


@pytest.mark.parametrize("fault", ["offset", "drift", "local", "ok"])
def test_drift(monkeypatch, tmp_path, fault):
    f = tmp_path / "axis"
    f.write_text("\n".join("[%02d:00]歌词" % i for i in range(40)), encoding="utf8")
    monkeypatch.setattr(sys, "argv", ["probe", "--delivery", "--media", str(f), "--lrc", str(f)])
    monkeypatch.setattr(drift, "ROOT", str(tmp_path))
    monkeypatch.setattr(drift, "duration_of", lambda *a: 2400)
    monkeypatch.setattr(drift, "slice_windows", lambda *a: ([], None))
    monkeypatch.setattr(drift, "transcribe", lambda *a: [])
    values = {i: i * 60 + dict(offset=.85, drift=(i-20)*.06,
                              local=1.9 if 17 <= i < 20 else 0, ok=0)[fault] for i in range(40)}
    monkeypatch.setattr(drift, "lcs_match", lambda *a: (values, 80, 80))
    assert (drift.main() == 0) == (fault == "ok")


def test_visual_sample(monkeypatch):
    arr = np.zeros((120, 108, 192), dtype=np.uint8)
    arr[105:, 28:40, 120:160] = 255
    monkeypatch.setattr(qc, "grab_windows", lambda *a: {0: arr})
    assert qc.highlight_checks("", "", [1, 5, 10])[0]["sev"] == qc.WARN
