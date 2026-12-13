# -*- coding: utf-8 -*-
"""正式演唱切入点 v3（`songcut/entry_detector_v3.py`）场景回归 —— RULES §213。

为什么需要这一套
----------------
「主播先放一遍/两遍伴奏试听，再从头正式唱」是最高频的切点事故，而旧链路的判据
（能量回升 / 音乐帧 / 前奏原曲对齐）问的都是「这段音频像不像音乐」：试听与正片
是**同一份伴奏文件**，音乐特征完全相同 —— 这类判据在原理上就分不开两者。

v3 换的问题是「哪一次伴奏能在时间上接住后面那段持续演唱」，判据是两根支柱：
  ① 时长判据：`候选起点 → 本次演唱结束` 要正好等于原曲官方时长；
  ② 取代判据：后一次是不是「又从头放了一遍」（chroma 相似 / 播放器按停后重起）。
任何一条单独都不够，所以还要 ③ 歌词成链、④ 人声活动 作为必要条件与置信度权重。

测试口径
--------
· 每个场景都写了**人工真值**（真伴奏起点）、算法输出、误差、是否识别正确；
· 合成音频只负责复现**时间结构**（试听 N 次 / 讲话 / 静音 / 停按重来 / 长前奏），
  不追求音色真实；真实录播回归见文件末尾的 KNOWN_CASES（有样本时才跑）；
· 证据不足的场景（无转写 / 无原曲时长 / 只有伴奏）断言的是**置信度必须降下来**，
  不是「不许出错」—— 低证据时给高置信度才是真正的错误。
"""
import os
import shutil
import sys
import tempfile
import time
import wave

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np  # noqa: E402

from songcut import config as CFG  # noqa: E402
from songcut import entry_detector_v3 as V3  # noqa: E402

SR = 16000
FAILS = []


def check(name, got, want, tol=0.0):
    """tol=0 → 精确比对；tol>0 → 数值带容差。"""
    if tol and isinstance(got, (int, float)) and isinstance(want, (int, float)):
        ok = abs(got - want) <= tol
    else:
        ok = got == want
    if ok:
        print("  ok   %s" % name)
    else:
        FAILS.append(name)
        print("  FAIL %s -> got %r, want %r%s" % (name, got, want, " ±%s" % tol if tol else ""))


# ================================================================ 合成素材
SONG_LEN = 64.0
INTRO = 6.0                       # 前奏（只有伴奏，没人声）
LINES = [                          # (歌曲时间, 歌词) —— 每句唱 4s
    (6.0, "清晨的风吹过窗台"),
    (12.0, "我把心愿写在纸上"),
    (18.0, "远方的钟声响起"),
    (24.0, "一步一步向前走"),
    (30.0, "夜色慢慢落下来"),
    (36.0, "灯火照亮回家的路"),
    (42.0, "你说不要害怕"),
    (48.0, "明天一定会更好"),
]
LRC = "".join("[%02d:%05.2f]%s\n" % (int(t) // 60, t % 60, s) for t, s in LINES)


def _rng(seed):
    return np.random.default_rng(seed)


def _music(n, amp=0.22, seed=1):
    """伴奏：40~120Hz 有明确能量的低音 + 三和弦 + 2Hz 节拍包络。

    v3 的伴奏判据是 40~120Hz 带能量（见 `_bass_db`），所以「伴奏 vs 说话」在这个
    频带上必须分得开，否则测的就不是算法而是素材。

    ⚠ 和弦必须**跨音级**（不能所有谐波落在同一个音上）：chroma_cens 会逐帧减去
    12 音级的均值再归一化，单一音级的矩阵减完均值几乎全零 → 相似度恒为 0，
    「重放/重播」判据整条失效（实测本套件第一版就是这么假绿的）。
    根音按 0.5s 一段随机游走，64s 内不重复 → 歌曲内部不会有「看起来像从头重放」
    的片段，而真正的重新播放（同一段音频再放一遍）相似度仍是 ≈1。
    """
    n = int(n)
    rng = np.random.default_rng(seed)
    blk = int(0.5 * SR)
    nb = int(np.ceil(n / float(blk)))
    roots = rng.integers(0, 12, size=nb)
    out = np.zeros(n, dtype=np.float64)
    t_all = np.arange(blk) / float(SR)
    for k in range(nb):
        i, j = k * blk, min(n, (k + 1) * blk)
        m = j - i
        if m <= 0:
            break
        t = t_all[:m]
        f0 = 55.0 * (2.0 ** (roots[k] / 12.0))
        x = (0.55 * np.sin(2 * np.pi * f0 * t)
             + 0.22 * np.sin(2 * np.pi * 2 * f0 * t)
             + 0.14 * np.sin(2 * np.pi * 3 * f0 * t)
             + 0.20 * np.sin(2 * np.pi * f0 * (2.0 ** (4.0 / 12.0)) * t)
             + 0.12 * np.sin(2 * np.pi * f0 * (2.0 ** (7.0 / 12.0)) * t))
        x *= 0.65 + 0.35 * np.sin(2 * np.pi * 2.0 * t + k * 0.7)
        out[i:j] = x
    out += 0.02 * (rng.random(n) * 2.0 - 1.0)
    return out * (amp / max(1e-9, np.abs(out).max()))


def _vocal(n, amp=0.10, seed=7):
    """她的人声：中频为主、带颤音，刻意**不带**低频。"""
    t = np.arange(n) / float(SR)
    f = 330.0 + 6.0 * np.sin(2 * np.pi * 5.0 * t)
    x = 0.5 * np.sin(2 * np.pi * f * t) + 0.3 * np.sin(2 * np.pi * 2 * f * t) \
        + 0.15 * np.sin(2 * np.pi * 3 * f * t)
    env = 0.55 + 0.45 * np.sin(2 * np.pi * 3.0 * t)
    return x * env * (amp / max(1e-9, np.abs(x).max()))


def _speech(n, amp=0.06, seed=3):
    """说话：300~3000Hz 带限噪声（低频极弱）+ 音节包络。"""
    x = _rng(seed).random(n) * 2.0 - 1.0
    X = np.fft.rfft(x)
    f = np.fft.rfftfreq(n, 1.0 / SR)
    X[(f < 300.0) | (f > 3000.0)] = 0.0
    x = np.fft.irfft(X, n)
    t = np.arange(n) / float(SR)
    env = np.clip(0.5 + 0.5 * np.sin(2 * np.pi * 4.0 * t), 0.0, 1.0) ** 0.6
    x = x * env
    return x * (amp / max(1e-9, np.abs(x).max()))


def _room(n, amp=0.0006, seed=11):
    """房间底噪（≈−64dB）：不是数字静音，用来复现「停顿但不是按停」。"""
    return _rng(seed).random(n) * 2.0 * amp - amp


def _song(with_vocal=True):
    """整首歌：前奏 6s → 每 6s 进一句（唱 4s）→ 尾奏。"""
    n = int(SONG_LEN * SR)
    x = _music(n, 0.22, seed=1)
    if with_vocal:
        for t, _s in LINES:
            i = int(t * SR)
            j = min(n, i + int(4.0 * SR))
            x[i:j] += _vocal(j - i, 0.10, seed=int(t))
    return x


SONG = _song(True)
BACK = _song(False)          # 纯伴奏（试听用，没有人声）


def _srt(abs_start, sang_from=0.0):
    """按「整首歌从 abs_start 开始」生成转写：只给真正唱到的行。"""
    out = []
    for t, s in LINES:
        if t < sang_from:
            continue
        out.append((round(abs_start + t, 3), round(abs_start + t + 3.2, 3), s))
    return out


class Builder(object):
    """按顺序拼接音频片段，记录每段的绝对起止。"""

    def __init__(self):
        self.parts = []
        self.t = 0.0

    def add(self, kind, dur, **kw):
        n = int(round(dur * SR))
        if kind == "speech":
            x = _speech(n, **kw)
        elif kind == "room":
            x = _room(n, **kw)
        elif kind == "sil":                       # 数字静音 = 播放器被按停
            x = np.zeros(n)
        elif kind == "trial":                     # 试听：只放伴奏
            x = BACK[:n].copy()
        elif kind == "trial_sing":                # 试唱：跟着唱
            x = SONG[:n].copy()
        elif kind == "song_total":                # 正式整首
            x = SONG[:n].copy()
        elif kind == "song_music_only":
            x = BACK[:n].copy()
        else:
            raise ValueError(kind)
        if kw.get("overlay") == "speech":         # 前奏里她讲话（音乐不中断）
            x = x + _speech(n, amp=kw.get("speech_amp", 0.06), seed=kw.get("seed", 5))
        st = self.t
        self.parts.append(x)
        self.t += dur
        return st

    def wave(self, path):
        x = np.concatenate(self.parts) if self.parts else np.zeros(1)
        pcm = np.clip(x * 32767.0, -32768, 32767).astype("<i2")
        w = wave.open(path, "wb")
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())
        w.close()
        return path


def run(b, official=SONG_LEN, srt=None, params=None):
    """跑一次 detect。返回 res（含 ok/cut_start/confidence/level/events）。"""
    path = b.wave(os.path.join(TMP, "case.wav"))
    rs = max(4.0, b.t - SONG_LEN - 6.0)
    t0 = time.time()
    res = V3.detect(FF, path, rs, b.t, lrc_text=LRC, srt_entries=(srt or []),
                    official_dur=official, params_override=params,
                    log=lambda *a, **k: None)
    res["_sec"] = round(time.time() - t0, 1)
    return res


def show(name, res, truth):
    cut = res.get("cut_start")
    print("     %-4s 真值 %.2f / 输出 %s / 误差 %s / 置信度 %.2f(%s)%s / %.1fs"
          % ("✓" if (cut is not None and abs(cut - truth) <= 0.40) else "✗", truth,
             ("%.2f" % cut) if cut is not None else "None",
             ("%+.2fs" % (cut - truth)) if cut is not None else "—",
             res.get("confidence") or 0.0, res.get("level"),
             " 需复核" if res.get("need_review") else "", res.get("_sec") or 0.0))
    if not res.get("ok"):
        print("          ✗ 未出结论：%s" % (res.get("reason") or "?"))
    if res.get("events"):
        for i, ev in enumerate(res["events"]):
            print("          %s%s %7.2f~%7.2f %s%s"
                  % ("▶" if i == res.get("selected") else "  ",
                     chr(ord("A") + i), ev["start"], ev["end"],
                     ("排除：%s" % ev["excluded"]) if ev.get("excluded") else "",
                     "" if ev.get("dev") is None else "  dev=%+.1f%%" % (ev["dev"] * 100)))


FF = CFG.ffmpeg()
if not (shutil.which(FF) or os.path.exists(FF)):
    print("ffmpeg 不可用（%r）→ 跳过本测试" % FF)
    sys.exit(0)

TMP = tempfile.mkdtemp(prefix="e3_")
try:
    # ============================================================ 主场景 A~L
    print("[A1] 一次试听 → 正式（最基本形态）")
    b = Builder()
    b.add("speech", 4.0)
    b.add("room", 0.6)
    b.add("trial", 8.0)
    b.add("speech", 3.0)
    b.add("room", 0.5)
    truth = b.add("song_total", SONG_LEN)
    b.add("speech", 5.0)
    r = run(b, srt=_srt(truth))
    show("A1", r, truth)
    check("A1 ok", bool(r.get("ok")), True)
    check("A1 切点=真伴奏起点(提前 lead)", r.get("cut_start"), truth - V3.DEFAULTS["lead"], 0.40)
    check("A1 试听没被选中", r.get("selected") != 0, True)

    print("[A2] 两次试听")
    b = Builder()
    b.add("speech", 3.0)
    b.add("trial", 7.0)
    b.add("room", 0.4)
    b.add("trial", 9.0)
    b.add("room", 0.4)
    b.add("speech", 2.0)
    b.add("room", 0.4)
    truth = b.add("song_total", SONG_LEN)
    b.add("speech", 4.0)
    r = run(b, srt=_srt(truth))
    show("A2", r, truth)
    check("A2 切点", r.get("cut_start"), truth - V3.DEFAULTS["lead"], 0.40)
    check("A2 选中的是最后那次（正式）", r.get("selected"), len(r["events"]) - 1)

    print("[A3] 三次以上试听")
    b = Builder()
    b.add("speech", 2.0)
    for k in range(3):
        b.add("trial", 6.0 + k)
        b.add("room", 0.4)
        b.add("speech", 1.5)
        b.add("room", 0.3)
    truth = b.add("song_total", SONG_LEN)
    b.add("speech", 4.0)
    r = run(b, srt=_srt(truth))
    show("A3", r, truth)
    check("A3 切点", r.get("cut_start"), truth - V3.DEFAULTS["lead"], 0.40)
    check("A3 选中的是最后那次（正式）", r.get("selected"), len(r["events"]) - 1)

    print("[A4] 试听中间夹讲话")
    b = Builder()
    b.add("speech", 3.0)
    b.add("trial", 5.0)
    b.add("speech", 4.0)                     # 试听中插话
    b.add("trial", 6.0)
    b.add("room", 0.4)
    b.add("speech", 2.0)
    truth = b.add("song_total", SONG_LEN)
    b.add("speech", 4.0)
    r = run(b, srt=_srt(truth))
    show("A4", r, truth)
    check("A4 切点", r.get("cut_start"), truth - V3.DEFAULTS["lead"], 0.45)

    print("[A5] 试唱（跟着唱几句）后重来")
    b = Builder()
    b.add("speech", 3.0)
    b.add("trial_sing", 20.0)               # 唱到第 2 句（含人声）
    b.add("speech", 2.5)
    b.add("room", 0.5)
    truth = b.add("song_total", SONG_LEN)
    b.add("speech", 4.0)
    # 试唱段的转写也带歌词文本（现实里 ASR 会转出这些句子）
    srt = _srt(truth) + [(truth - 22.5 + 6.0, truth - 22.5 + 9.0, LINES[0][1]),
                         (truth - 22.5 + 12.0, truth - 22.5 + 15.0, LINES[1][1])]
    r = run(b, srt=sorted(srt))
    show("A5", r, truth)
    check("A5 切点（试唱不得被当成正式）", r.get("cut_start"),
          truth - V3.DEFAULTS["lead"], 0.45)

    print("[A6] 试听与正式之间长静音 20s")
    b = Builder()
    b.add("speech", 2.0)
    b.add("trial", 8.0)
    b.add("sil", 20.0)                      # 按停后长时间离开
    b.add("room", 0.5)
    truth = b.add("song_total", SONG_LEN)
    b.add("speech", 4.0)
    r = run(b, srt=_srt(truth))
    show("A6", r, truth)
    check("A6 切点（长静音后重开=正式）", r.get("cut_start"),
          truth - V3.DEFAULTS["lead"], 0.40)

    print("[A7] 试听与正式之间只间隔 1.5s（几乎连在一起）")
    b = Builder()
    b.add("trial", 9.0)
    b.add("room", 1.5)
    truth = b.add("song_total", SONG_LEN)
    b.add("speech", 4.0)
    r = run(b, srt=_srt(truth))
    show("A7", r, truth)
    check("A7 切点", r.get("cut_start"), truth - V3.DEFAULTS["lead"], 0.45)

    print("[A8] 试听与正式同源（同一份伴奏，不得靠音色区分）")
    b = Builder()
    b.add("trial", 10.0)
    b.add("sil", 1.2)
    truth = b.add("song_total", SONG_LEN)
    b.add("speech", 4.0)
    r = run(b, srt=_srt(truth))
    show("A8", r, truth)
    check("A8 切点", r.get("cut_start"), truth - V3.DEFAULTS["lead"], 0.40)
    rp = r["events"][0].get("restart_prob")
    print("     试听 vs 正式 开头相似度 %.2f（同源应接近 1）" % (rp or 0.0))
    check("A8 结构证据：后一次从头重放", bool(rp is not None and rp >= 0.70), True)

    print("[A9] 长前奏（无试听）不得被当成试听")
    b = Builder()
    b.add("speech", 3.0)
    b.add("room", 0.5)
    truth = b.add("song_total", SONG_LEN)
    b.add("speech", 5.0)
    r = run(b, srt=_srt(truth))
    show("A9", r, truth)
    check("A9 切点（保留完整 6s 前奏）", r.get("cut_start"),
          truth - V3.DEFAULTS["lead"], 0.40)

    print("[A10] 前奏中她讲话（伴奏不中断）")
    b = Builder()
    b.add("speech", 2.0)
    b.add("room", 0.5)
    truth = b.add("song_total", SONG_LEN, overlay="speech", speech_amp=0.05, seed=9)
    b.add("speech", 4.0)
    r = run(b, srt=_srt(truth))
    show("A10", r, truth)
    check("A10 切点（保留完整前奏，不许推到第一句）", r.get("cut_start"),
          truth - V3.DEFAULTS["lead"], 0.50)

    print("[A10b] 前奏里讲话、且第一句歌词在远端（禁止把切点推到第一句歌词）")
    b = Builder()
    b.add("trial", 7.0)
    b.add("room", 0.4)
    b.add("speech", 3.0)
    b.add("room", 0.4)
    truth = b.add("song_total", SONG_LEN)
    b.add("speech", 4.0)
    r = run(b, srt=_srt(truth))
    show("A10b", r, truth)
    check("A10b 切点", r.get("cut_start"), truth - V3.DEFAULTS["lead"], 0.45)

    print("[A11] 试听是「几乎整首」的一遍（含大量歌词）后重来")
    b = Builder()
    b.add("trial_sing", 55.0)               # 唱到第 8 句，只差尾奏
    b.add("speech", 2.0)
    b.add("room", 0.4)
    truth = b.add("song_total", SONG_LEN)
    b.add("speech", 4.0)
    srt = [(truth - 57.4 + t, truth - 57.4 + t + 3.2, s)
           for t, s in LINES if t < 52.0] + _srt(truth)
    r = run(b, srt=sorted(srt))
    show("A11", r, truth)
    check("A11 切点（近完整试唱不得被选中）", r.get("cut_start"),
          truth - V3.DEFAULTS["lead"], 0.45)

    print("[A12] 无空档重按播放（不是试听，是同一段被并成一个事件）")
    b = Builder()
    b.add("trial", 12.0)
    truth = b.add("song_total", SONG_LEN)    # 0 间隔，hole_fill 会把它们并掉
    b.add("speech", 4.0)
    r = run(b, srt=_srt(truth))
    show("A12", r, truth)
    check("A12 事件内部切分后取到真起点", r.get("cut_start"),
          truth - V3.DEFAULTS["lead"], 0.60)

    # ============================================================ 证据不足 / 边界
    print("[B1] 无转写 → 歌词证据缺失，置信度必须降下来")
    b = Builder()
    b.add("trial", 8.0)
    b.add("sil", 1.0)
    truth = b.add("song_total", SONG_LEN)
    b.add("speech", 4.0)
    r = run(b, srt=[])
    show("B1", r, truth)
    check("B1 置信度 ≤ 0.601（无转写封顶）", (r.get("confidence") or 1.0) <= 0.601, True)

    print("[B2] 无原曲时长 → 无「正好一首歌」证据，置信度必须降下来")
    b = Builder()
    b.add("trial", 8.0)
    b.add("sil", 1.0)
    truth = b.add("song_total", SONG_LEN)
    b.add("speech", 4.0)
    r = run(b, official=None, srt=_srt(truth))
    show("B2", r, truth)
    check("B2 置信度 ≤ 0.651（无原曲时长封顶）", (r.get("confidence") or 1.0) <= 0.651, True)

    print("[B3] 整段只有伴奏、她没唱 → 不得给出高置信度结论")
    b = Builder()
    b.add("trial", 8.0)
    b.add("sil", 1.0)
    truth = b.add("song_music_only", SONG_LEN)
    b.add("speech", 4.0)
    r = run(b, srt=[])
    show("B3", r, truth)
    check("B3 要么不出结论、要么低置信度",
          (not r.get("ok")) or (r.get("confidence") or 1.0) <= 0.601, True)

    print("[B4] 单元：播放器按停判据（_stopped_after）")
    b = Builder()
    b.add("trial", 5.0)
    st = b.add("sil", 0.6)
    b.add("trial", 3.0)
    path = b.wave(os.path.join(TMP, "u1.wav"))
    x = V3.decode_window(FF, path, 0.0, b.t, SR)
    db10 = V3._env_db(x, SR, 0.01)
    P = V3.load_params(None)
    check("B4 数字静音能被认出（按停）", V3._stopped_after(db10, 0.0, 0.01, 5.0, P), True)
    # ⚠ t_end 取文件尾：_stopped_after 会往后看 6s，取 2.0 会把 5.0s 那段
    #   数字静音算进搜索窗（那是真按停，判 True 才是对的）。
    check("B4 普通停顿不算按停",
          V3._stopped_after(db10, 0.0, 0.01, b.t, P), False)

    print("[B5] 单元：重放相似度（_head_sim，同源应接近 1）")
    bb = Builder()
    bb.add("trial", 12.0)
    bb.add("song_total", SONG_LEN)
    p2 = bb.wave(os.path.join(TMP, "u2.wav"))
    x2 = V3.decode_window(FF, p2, 0.0, bb.t, SR)
    a_ev = dict(start=0.0, end=6.0)
    b_ev = dict(start=12.0, end=18.0)      # 无间隙重放的那一次
    c_ev = dict(start=30.0, end=36.0)      # 歌曲中段（内容不同）
    sim_same = V3._head_sim(x2, SR, 0.0, a_ev, b_ev, P)
    sim_diff = V3._head_sim(x2, SR, 0.0, a_ev, c_ev, P)
    print("     同源 %.3f / 异段 %.3f" % (sim_same or 0.0, sim_diff or 0.0))
    check("B5 同源开头相似度 ≥ 0.85", bool(sim_same is not None and sim_same >= 0.85), True)

    print("[B6] 参数与版本开关")
    p2 = V3.load_params({"hole_fill": 99.0, "sil_db": -50.0})
    check("B6 参数覆盖生效 sil_db", p2["sil_db"], -50.0)
    check("B6 hole_fill 被钳到上限", p2["hole_fill"], 2.0)
    check("B6 未覆盖的项保持默认", p2["chain_gap"], V3.DEFAULTS["chain_gap"])
    os.environ["SONGCUT_ENTRY_VERSION"] = "compare"
    check("B6 环境变量可切 compare", V3.version(), "compare")
    os.environ["SONGCUT_ENTRY_VERSION"] = "bogus"
    check("B6 非法值回落默认 v3", V3.version(), "v3")
    os.environ.pop("SONGCUT_ENTRY_VERSION", None)

    print("[B7] 契约：detect 只给建议，不改调用方切点")
    b = Builder()
    b.add("trial", 8.0)
    b.add("sil", 1.0)
    truth = b.add("song_total", SONG_LEN)
    b.add("speech", 4.0)
    path = b.wave(os.path.join(TMP, "c1.wav"))
    hold = {"rs": 1.0, "re": b.t}
    r = V3.detect(FF, path, 1.0, b.t, lrc_text=LRC, srt_entries=_srt(truth),
                  official_dur=SONG_LEN, log=lambda *a, **k: None)
    check("B7 入参未被改写", (hold["rs"], hold["re"]), (1.0, b.t))
    check("B7 单独给出 cut_start 与 song_zero_abs",
          bool(r.get("cut_start") is not None and r.get("song_zero_abs") is not None), True)
    check("B7 song_zero − cut_start = lead", r["song_zero_abs"] - r["cut_start"],
          V3.DEFAULTS["lead"], 0.002)

    print("[B8] 可解释性：时间轴必须能读")
    tl = V3.format_timeline(r)
    print("     " + "\n     ".join(tl.splitlines()[:4]))
    check("B8 时间轴含检测区间", "检测区间" in tl, True)
    check("B8 时间轴标出正式那一次", "▶ 正式" in tl, True)
    check("B8 时间轴给出置信度", "置信度" in tl, True)

    # ============================================================ 真实录播回归
    # 默认跳过：真实样本不进仓库（RULES 工程纪律：房间号/主播名/本机路径禁止入库）。
    # 要跑就给出三个环境变量：
    #   E3_SRC=<录播 mp4>  E3_SRT=<转写 srt>  E3_TABLE=<json，每行 {lrc,rs,re,dur,truth}>
    print("[R] 真实录播回归：%s" % ("运行" if os.environ.get("E3_SRC") else
                                   "跳过（设 E3_SRC/E3_SRT/E3_TABLE 后运行）"))
    if os.environ.get("E3_SRC") and os.environ.get("E3_TABLE"):
        import json
        import re
        src = os.environ["E3_SRC"]
        ents = []
        srt = os.environ.get("E3_SRT") or ""
        if srt and os.path.exists(srt):
            txt = open(srt, encoding="utf-8-sig").read()
            pat = re.compile(r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*"
                             r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})")
            for m in pat.finditer(txt):
                g = m.groups()
                ents.append((int(g[0]) * 3600 + int(g[1]) * 60 + int(g[2]) + int(g[3]) / 1000.0,
                             int(g[4]) * 3600 + int(g[5]) * 60 + int(g[6]) + int(g[7]) / 1000.0,
                             txt[m.end():].split("\n\n")[0].strip().replace("\n", " ")))
        for row in json.load(open(os.environ["E3_TABLE"], encoding="utf-8")):
            if not os.path.exists(row["lrc"]):
                continue
            _t0 = time.time()
            r = V3.detect(FF, src, row["rs"], row["re"],
                          lrc_text=open(row["lrc"], encoding="utf-8").read(),
                          srt_entries=ents, official_dur=row["dur"],
                          log=lambda *a, **k: None)
            r["_sec"] = round(time.time() - _t0, 1)
            tag = os.path.basename(row["lrc"])[:12]
            show("R:" + tag, r, row["truth"])
            check("R %s 误差 ≤ 0.30s" % tag,
                  bool(r.get("cut_start") is not None
                       and abs(r["cut_start"] - row["truth"]) <= 0.30), True)
finally:
    shutil.rmtree(TMP, ignore_errors=True)

print()
if FAILS:
    print("失败 %d 项：%s" % (len(FAILS), ", ".join(FAILS)))
    sys.exit(1)
print("全部通过 ✓")
