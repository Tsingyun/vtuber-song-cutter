# -*- coding: utf-8 -*-
"""封面主标题断行规则回归（2026-12-25《Snowman》被切成 Sno / wman 事故）。"""
from renderer.live_render import split_title_lines


def big(_s):
    return 260.0


def small(_s):
    return 150.0


def test_latin_single_word_never_splits():
    assert split_title_lines("Snowman", big) == ["Snowman"]
    assert split_title_lines("Believer", big) == ["Believer"]
    assert split_title_lines("Supercalifragilistic", big) == ["Supercalifragilistic"]


def test_latin_breaks_only_at_spaces():
    rows = split_title_lines("Poker Face", big)
    assert rows == ["Poker", "Face"]
    for t in ("Do You Want to Build a Snowman?", "Into the Unknown", "Don't Stop",
              "Snow halation", "WHITE ALBUM"):
        rows = split_title_lines(t, big)
        assert 1 <= len(rows) <= 2
        # 拼回去（补回断点处的空格）必须是原文，且每行都是完整单词
        assert " ".join(rows) == t
        words = t.split(" ")
        rebuilt = []
        for r in rows:
            k = len(r.split(" "))
            rebuilt.append(" ".join(words[:k]))
            words = words[k:]
        assert rebuilt == rows


def test_cjk_rules_preserved():
    # 4 字短标题单行字号够大 -> 不拆（366日）
    assert split_title_lines("366日", big) == ["366日"]
    # 同样 4 字但单行太小 -> 按 40% 拆
    assert split_title_lines("春夏秋冬", small) == ["春夏", "秋冬"]
    # 3 字以内不拆
    assert split_title_lines("喜欢你", small) == ["喜欢你"]
    # 长日文标题拆两行，字符不丢
    t = "あなたに出会わなければ~夏雪冬花~"
    rows = split_title_lines(t, big)
    assert len(rows) == 2 and "".join(rows) == t
