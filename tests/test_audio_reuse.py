# -*- coding: utf-8 -*-
"""音频复用 / 缓存失效回归（2026-12-14 轻量化优化）。

背景
----
一首歌的歌词对齐链会对**同一份 mp3** 反复解码：
`ctc_align._load_runs` / `char_align.timed_chars` / `ctc_align.fine_phrases`
各算一遍 `vocal_activity.detect_phrases`（每次 HPSS ≈12s）；切片则是逐段起
`ffmpeg -ss ... -i ...` 一次（一首歌 440 次、约 25s），再让 FunASR 用 ffmpeg
把 wav 读回来一次（又 440 次、约 24s）。

优化后：整段解码一次 → 内存切片 → ndarray 直接喂模型。**算法判据一个字没改**。
但这个改动有三处必须钉住的正确性风险，本测试逐条守：

  ① 缓存必须认「文件换了」—— 同一路径改了内容还命中的话，就是拿旧音频算新片；
  ② 指纹必须认「内容没变」—— 只按 mtime 会让同一切点重渲一次就全部失效
     （实测 `_tmp_slide` 里同一个 mp3 堆了 5 份、共 88MB）；
  ③ 内存切片必须与 ffmpeg 切出的样本**逐采样一致**，否则 ASR 文本会漂。

运行：python tests/test_audio_reuse.py
"""
import io
import os
import shutil
import subprocess
import sys
import tempfile
import wave

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np  # noqa: E402

from songcut import config as CFG          # noqa: E402
from songcut import vocal_activity as VA   # noqa: E402
from songcut import char_align as CH       # noqa: E402
from songcut import ctc_align as CA        # noqa: E402

FAILS = []
TMP = os.path.join(tempfile.gettempdir(), "songcut_audio_reuse")


def check(name, got, want, tol=0.0):
    if tol and isinstance(got, (int, float)) and isinstance(want, (int, float)):
        ok = abs(got - want) <= tol
    else:
        ok = got == want
    if ok:
        print("  ok   %s" % name)
    else:
        FAILS.append(name)
        print("  FAIL %s -> got %r, want %r%s"
              % (name, got, want, " ±%s" % tol if tol else ""))


def _wav(path, sr=16000, dur=6.0, seed=1, amp=0.30):
    """写一段「有声」wav：低频 + 中频 + 噪声，够让乐句检测有东西可判。"""
    n = int(sr * dur)
    t = np.arange(n) / float(sr)
    rng = np.random.default_rng(seed)
    x = (0.5 * np.sin(2 * np.pi * 180.0 * t)
         + 0.3 * np.sin(2 * np.pi * 520.0 * t)
         + 0.1 * rng.standard_normal(n))
    x *= (0.5 + 0.5 * np.sin(2 * np.pi * 1.5 * t))       # 起伏，避免整段恒定
    x = amp * x / max(1e-9, np.abs(x).max())
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((x * 32767).astype("<i2").tobytes())
    return path


def case_cache_invalidates():
    print("\n[1] 缓存必须认「文件换了」")
    p = os.path.join(TMP, "a.wav")
    _wav(p, dur=6.0, seed=1)
    y1 = VA.load_audio(p, sr=16000)
    y2 = VA.load_audio(p, sr=16000)
    check("同文件第二次命中同一对象", y2 is y1, True)
    check("长度正确（6s）", round(len(y1) / 16000.0, 2), 6.0, 0.02)

    # 同一路径写新内容（长度也不同）→ 必须重新解码
    _wav(p, dur=3.0, seed=2)
    y3 = VA.load_audio(p, sr=16000)
    check("内容变了就重新解码", y3 is y1, False)
    check("新内容长度（3s）", round(len(y3) / 16000.0, 2), 3.0, 0.02)

    # 逐字节不同、长度相同也要失效：mtime_ns + size 一起进 key
    _wav(p, dur=3.0, seed=9)
    y4 = VA.load_audio(p, sr=16000)
    check("同长但内容不同也重新解码", y4 is y3, False)


def case_phrases_cache():
    print("\n[2] 乐句检测缓存：同文件同参数复用、不同参数重算")
    p = os.path.join(TMP, "b.wav")
    _wav(p, dur=8.0, seed=3)
    r1, s1, t1 = VA.phrases_of(p, merge_gap=0.18, min_run=0.6)
    r2, s2, t2 = VA.phrases_of(p, merge_gap=0.18, min_run=0.6)
    check("同参数第二次命中", s2 is s1, True)
    r3, s3, _t3 = VA.phrases_of(p, merge_gap=0.18, min_run=1.5)
    check("参数变了就重算", s3 is s1, False)
    check("结果与直算一致",
          [tuple(x) for x in r3], [tuple(x) for x in VA.detect_phrases(
              VA.load_audio(p), merge_gap=0.18, min_run=1.5)[0]])


def case_audio_fp():
    print("\n[3] 内容指纹：mtime 变了仍命中、内容变了立即失效")
    p = os.path.join(TMP, "c.wav")
    _wav(p, dur=5.0, seed=4)
    fp1 = CH._audio_fp(p)
    os.utime(p, None)                    # 只动 mtime
    fp2 = CH._audio_fp(p)
    check("mtime 变化不影响指纹", fp2, fp1)

    q = os.path.join(TMP, "c_copy.wav")
    shutil.copyfile(p, q)
    check("同内容不同路径：指纹前缀不同（含文件名）",
          CH._audio_fp(q).split("_")[-1], fp1.split("_")[-1])

    _wav(p, dur=5.0, seed=5)             # 内容变了（长度相同）
    fp3 = CH._audio_fp(p)
    check("内容变化立即换指纹", fp3 != fp1, True)


def case_disk_memo():
    print("\n[3b] 跨进程磁盘缓存：内容命中 / 内容变失效 / 坏文件不炸")
    from songcut import memo
    p = os.path.join(TMP, "m.wav")
    _wav(p, dur=5.0, seed=6)
    k1 = memo.content_key(p)
    os.utime(p, None)                    # 只动 mtime → 不该换 key
    check("mtime 变化不影响缓存 key", memo.content_key(p), k1)
    _wav(p, dur=5.0, seed=7)             # 内容变了（同长度）
    check("内容变化换 key", memo.content_key(p) != k1, True)

    ns, key = "_selftest", "unit_%d" % os.getpid()
    memo.save(ns, key, {"a": 1, "b": [1.5, "字"]})
    check("写进去读得回来", memo.load(ns, key), {"a": 1, "b": [1.5, "字"]})
    check("没存过的 key 返回 None", memo.load(ns, key + "_nope"), None)

    # 坏 JSON：必须当作未命中，绝不能抛出把流程打断
    pp = os.path.join(memo.CACHE_ROOT, ns, key + ".json")
    io.open(pp, "w", encoding="utf-8").write("{ 半截 json")
    check("缓存文件损坏 → 当作未命中", memo.load(ns, key), None)

    os.environ["SONGCUT_NO_MEMO"] = "1"
    memo.save(ns, key + "_off", 1)
    check("SONGCUT_NO_MEMO=1 时不写不读", memo.load(ns, key + "_off"), None)
    del os.environ["SONGCUT_NO_MEMO"]

    # 源码哈希：同一模块稳定，两个模块不同（改算法要能自动失效的依据）
    check("mod_ver 稳定", memo.mod_ver(VA), memo.mod_ver(VA))
    check("不同模块不同版本", memo.mod_ver(VA) != memo.mod_ver(CA), True)
    check("make_key 受参数影响",
          memo.make_key(VA, ["x", 1]) != memo.make_key(VA, ["x", 2]), True)

    shutil.rmtree(os.path.join(memo.CACHE_ROOT, ns), ignore_errors=True)


def case_slide_skip():
    print("\n[4] 滑窗验收：无中文歌词时直接跳过（不再空跑 320 窗）")
    p = os.path.join(TMP, "d.wav")
    _wav(p, dur=5.0, seed=6)
    lrc_en = "\n".join("[00:%02d.00]hello world line %d" % (i * 5, i)
                       for i in range(6))
    r = CH.slide_verify(lrc_en, p, TMP, log=lambda *_a, **_k: None)
    check("judged=0", r.get("judged"), 0)
    check("hit_rate=None（与真实跑完一致）", r.get("hit_rate"), None)
    check("给了跳过原因", "不适用" in (r.get("reason") or ""), True)
    check("没有落任何切片目录", os.path.isdir(os.path.join(TMP, "_tmp_slide")), False)

    # 有中文 → 不该早退（判据不适用时不能顺手把它也跳掉）
    lrc_zh = "\n".join("[00:%02d.00]夜色渐深你还在唱第%d句" % (i * 5, i)
                       for i in range(6))
    r2 = CH.slide_verify(lrc_zh, p, TMP, log=lambda *_a, **_k: None)
    check("中文歌词没有早退", "不适用" in (r2.get("reason") or ""), False)


def case_seg_matches_ffmpeg():
    print("\n[5] 内存切片与 ffmpeg 切片：样本级一致")
    p = os.path.join(TMP, "e.wav")
    _wav(p, dur=8.0, seed=7)
    x16 = VA.load_audio(p, sr=16000)
    a, b = 2.0, 5.0
    seg = CA._seg_audio(x16, 16000, a, b)
    check("切片长度", len(seg), int((b - a) * 16000))

    w = os.path.join(TMP, "e_seg.wav")
    subprocess.run([CFG.ffmpeg(), "-y", "-v", "error", "-ss", "%.3f" % a,
                    "-t", "%.3f" % (b - a), "-i", p, "-ar", "16000", "-ac", "1", w],
                   check=True)
    with wave.open(w, "rb") as f:
        ref = np.frombuffer(f.readframes(f.getnframes()), dtype="<i2").astype(
            np.float32) / 32768.0
    n = min(len(seg), len(ref))
    check("长度一致（ffmpeg 允许 ±1 帧）", abs(len(seg) - len(ref)) <= 2, True)
    diff = float(np.max(np.abs(seg[:n] - ref[:n]))) if n else 9.9
    check("波形最大绝对差 ≤ 1/32768（量化级）", diff <= 1.0 / 32768.0 + 1e-6, True)
    print("       实测最大差 %.2e" % diff)


def case_pipeline_untouched():
    print("\n[6] 契约：本轮优化没有改动判据参数与对外签名")
    check("vocal_activity.detect_phrases 参数集",
          sorted(VA.DEFAULT.keys()),
          ["base_pct", "base_sec", "fmax", "fmin", "harm_margin",
           "merge_gap", "min_run", "th_db"])
    check("ctc_align MATCH_MIN 未变", CA.MATCH_MIN, 0.55)
    check("ctc_align PAD 未变", (CA.PAD, CA.PAD_TAIL, CA.MIN_SEG), (0.45, 0.45, 1.2))
    check("_seg_audio 交给模型的是 float32",
          CA._seg_audio(VA.load_audio(os.path.join(TMP, "e.wav"), sr=16000),
                        16000, 1.0, 2.0).dtype.name, "float32")


def main():
    shutil.rmtree(TMP, ignore_errors=True)
    os.makedirs(TMP, exist_ok=True)
    print("=== 音频复用 / 缓存失效回归（%s）===" % TMP)
    try:
        case_cache_invalidates()
        case_phrases_cache()
        case_audio_fp()
        case_disk_memo()
        case_slide_skip()
        case_seg_matches_ffmpeg()
        case_pipeline_untouched()
    finally:
        if not FAILS:
            shutil.rmtree(TMP, ignore_errors=True)
    if FAILS:
        print("\n✗ %d 项失败：%s" % (len(FAILS), "；".join(FAILS)))
        return 1
    print("\n全部通过 ✓")
    return 0


if __name__ == "__main__":
    sys.exit(main())
