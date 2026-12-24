# -*- coding: utf-8 -*-
"""渲前闸门 G5：滑窗验收样本少（4~7 行）时也必须生效（2026-12-25 好き雪事故）。"""
import song_cutter as sc

LRC = "[00:10.00]第一行歌词\n[00:15.00]第二行歌词\n"


def _gate(slide):
    linfo = {"netease_duration_ms": 200000, "lyrics_source": "test",
             "lyrics_tail_sec": 190.0}
    return sc._pre_render_gate(200.0, LRC, linfo, "test", 0.95, "2026-01-01", "T",
                               audit={"slide": slide})


def test_g5_fires_with_few_judged_rows():
    # 复刻 12/24 好き雪：judged=7（旧门槛 <8 直接跳过），中位 -1.23s、通过率 25%
    sv = {"judged": 7, "median_dev": -1.23, "p90_dev": -0.59, "hit_rate": 0.25, "fails": []}
    fail, _warn = _gate(sv)
    assert any(f.startswith("G5") for f in fail), fail


def test_g5_quiet_when_axis_good():
    sv = {"judged": 6, "median_dev": 0.10, "p90_dev": 0.30, "hit_rate": 0.90, "fails": []}
    fail, _warn = _gate(sv)
    assert not any(f.startswith("G5") for f in fail), fail


def test_g5_ignored_when_no_rows():
    sv = {"judged": 0, "median_dev": 0.0, "p90_dev": 0.0, "hit_rate": 0.0, "fails": []}
    fail, _warn = _gate(sv)
    assert not any(f.startswith("G5") for f in fail), fail
