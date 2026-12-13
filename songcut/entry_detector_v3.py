# -*- coding: utf-8 -*-
"""entry_detector_v3.py —— 正式演唱切入点识别（v3：演唱事件级）

【为什么要有这个模块】
---------------------------------------------------------------
主播正式唱一首歌之前，经常先「试听伴奏」一次或多次：放几秒 → 停 → 说两句 →
再放 → 可能试唱一句 → 再停 → 最后才完整地从头唱一遍。

旧链路是把切点当成**单点检测**问题来解的（`wave_refine` 找活动沿、
`timeline_sync.detect_entry` 找静音谷后的能量回升、`music_bounds.find_head`
取窗口内最早合格音乐帧、`head_after_valley` 取深静音谷后沿）。它们共享同一个
前提假设：**「伴奏开始响」= 「正式演唱开始」**。而试听伴奏在音频上和正式伴奏
同源同特征，所以这个前提在试听场景下必然被打破：

  · find_head 按设计取**最早**合格音乐帧（为了救回被说话打断的连续前奏）
    ⇒ 必然切进第一段试听。
  · head_after_valley 要求「真起点前有 ≤ −55dB 的深静音谷」。而播放器按停再放
    留下的空档经常只有 −45 ~ −55dB（音量没归零 / 播放器淡出），实测 12/13
    《修羅場》的两次暂停是 −65 ~ −82dB（够深，但随后还有一段 −57dB 的零碎），
    而更多场次根本没有深谷 —— 这条判据的适用面天生受限。
  · 只看「哪一段像音乐」无法区分试听与正式：两者都是同一份伴奏。

根因是**问题被建模错了**：这不是「找一个点」，而是「在若干次播放事件里，
认出哪一次是完整的那一遍」。

【v3 的判断链】
---------------------------------------------------------------
  原始录播窗口
    → ① 伴奏活动检测（低频 40–120Hz 持续能量 + Otsu 自适应阈值）
    → ② 候选伴奏事件（起止 / 时长 / 音乐可信度 / 前置静音 / 后续停顿）
    → ③ 人声活动（复用 vocal_activity）+ 歌词匹配（复用 lyric_locate 的 2-gram）
    → ④ 试听 vs 正式的关系判断（下面的核心判据）
    → ⑤ 正式伴奏起点精修（10ms 包络 + 静音谷回退）
    → ⑥ 置信度 / 复核提示

第 ④ 步的核心判据（本模块的立论）：

    **正式演唱 = 那个「从这里开始、正好能装下一整首歌」的伴奏事件。**
    `span_dur(i) = 本场音乐结束时刻 − 事件 i 起点`，
    对每个候选算 `|span_dur / 原曲时长 − 1|`，取最小的那个。

  为什么它天然成立：试听 N 秒后再正式播放，从试听起点算起的总时长 =
  试听 + 间隔 + 整首歌 ⇒ **系统性偏长**，偏长的量正是「试听 + 间隔」。
  不需要数试听次数、不需要静音谷、不需要固定阈值，也不需要知道正式前奏多长
  —— 长前奏只会让**所有**候选都不偏长，正确的那个仍然是误差最小的。
  实测 12/13《修羅場》：试听 7819.0 起（span 288.8s / 原曲 283.0s = +2.0%），
  正式 7824.8 起（283.0s = +0.0%）→ 选中后者，与人工核定值一致。

  唯一的必要输入是「原曲时长」，而这个值管线本来就有（网易云元数据
  `linfo["netease_duration_ms"]`，或 segments.orig_duration_s）。
  拿不到时降级到第 ④' 步：用「后续事件是否从头重放了同一段音频」
  （`restart_prob`）+ 歌词顺序回跳 + 事件是否跑到本场音乐结束 来判，
  并明确降低置信度。

【能力边界（必须知道，不要指望它做到）】
---------------------------------------------------------------
  · `vocal_activity` 只能证明「有人在发声」，**不能**区分唱歌与说话。所以本模块
    的 `voice_*` 字段叫「人声活动」而不是「演唱」；唱歌与讲话的区分只由
    歌词匹配（`lyric`）承担。
  · 歌词匹配依赖转写（ASR/字幕）。没有转写时 `lyric` 为空，置信度自动封顶，
    绝不伪造歌词证据。
  · 试听时如果主播**唱了整段副歌**，而正式那遍又唱了同一段，仅凭歌词会两边都
    像；此时靠时长判据分辨（试听那遍 span 仍偏长）。
  · 原曲时长给错（例如抓到了另一个版本）不会让排序失效（所有候选同向偏移，
    相对最优不变），但置信度会掉，`notes` 里会写明。

本模块**只输出检测结论，不改全局切点**。是否采用由调用方
（song_cutter.produce_one）按 `ENTRY_DETECTOR_VERSION` 决定。

【2026-12-14 实机回归后补的三条判据（都来自真实踩坑）】
---------------------------------------------------------------
  ① 起点前扩（`_extend_head`）：伴奏引子常常没有贝斯（钢琴/合成器单音），
     低频判据抓不到，事件起点会落在引子中段。所以从事件起点往回走：
     允许跨 ≤0.80s 的句内回落，但**跨过去要求对面那一段的电平与当前段差 ≤14dB**，
     且遇到 ≤−70dB 数字静音立刻停（那是播放器被按停，左边不属于本次播放）。
     实测 12/13《Kiss Me》引子 8310.96 起、低频事件 8320.96 起，前扩正好回到
     8310.96 —— 原来的 0.15s 容差会卡在引子内部的句读 8315.93 上（晚 5.0s）。
  ② 歌尾（`_song_end`）：`from_t` 本身已在歌尾静音里时，**不能**继续往后找，
     否则会锚到几十秒后的下一段 BGM（实测 span 溢出 30s，时长判据整体偏袒
     「更晚的候选」）。同时「下一次播放」不能用 `perf_last`（按 end_gap=10s
     连成的演唱链尾）—— 试听与正式间隔 3~10s 时会被并成同一次演唱，取代判据失效。
  ③ 无空档重播（`_split_repeats`）：她偶尔不留空档地重按播放，`hole_fill=1.0`
     会把两遍并成一个事件。用「事件内部某处的 6s chroma 与事件开头高度相似」
     （阈值 0.85，比跨事件的 0.70 严）把它切开；切出来的边界是精确证据，
     不允许再做前扩。
"""
import json
import os
import re
import subprocess

import numpy as np

# ================================================================ 参数
# 所有关键参数集中在这里，不散落在函数里。可在 config.json 的
# entry.params 里覆盖（同名键），或调用时传 params_override。
DEFAULTS = dict(
    # ---- 分析窗口（相对粗切点）----
    back=150.0,          # 粗起点之前回看多少秒（覆盖多次试听 + 说话）
    fwd=60.0,            # 粗终点之后留多少秒（原曲尾奏/淡出常在粗终点之后）
    tail_cap=120.0,      # fwd 的硬上限，避免把下一首歌拉进来

    # ---- 伴奏活动检测（低频持续能量）----
    bass_blk=0.10,       # 低频能量帧长（秒）
    bass_lo=40.0,        # 低频带下沿（Hz）：女声基频 165Hz+，人声在 40~120 里几乎无能量
    bass_hi=120.0,       # 低频带上沿（Hz）
    smooth_sec=0.50,     # 判定前的平滑窗（秒）
    min_sep_db=8.0,      # 两类中位数的最小分离度（dB）；低于它说明本场没有
                         # 「伴奏/说话」的对比（纯音乐窗口），改用 music_bounds 判据
    min_event=0.80,      # 候选伴奏事件最短时长（秒）
    hole_fill=1.00,      # 事件内部允许合并的「低频空档」（秒）—— 必须小于
                         # 「试听→正式」的典型停顿（实测 1.2~1.5s），否则会把
                         # 试听和正式并成一个事件

    # ---- 静音 / 边界 ----
    sil_db=-55.0,        # 「深静音」绝对判据（与 music_bounds.DEEP_SIL_DB 同口径）
    sil_rel_db=8.0,      # 相对底噪的「无声」判据（取两者较响者）
    sil_min=0.30,        # 判定「停顿」的最短时长（秒）
    snap_post_db=8.0,    # 边界吸附：停顿后那一段的电平要与事件中位相当（否则那是说话里的词间空档）
    lead=0.06,           # 切点落在伴奏起音之前的提前量（秒，与 intro_start.INTRO_LEAD 一致）
    head_extend=12.0,    # 选中事件起点向前「补回轻声前奏」的上限（秒）
    head_gap=0.80,       # 前扩时允许跨过的「句内空档」时长（伴奏引子句读常有 0.3~0.6s 回落）
    head_sim_db=14.0,    # 跨空档时，对面那一段的中位电平与当前段的最大允许差（dB）
    head_min_seg=0.30,   # 跨空档后对面那一段的最短长度（秒），过短视为说话/杂音
    tail_sil=1.20,       # 「本场演唱结束」判据：多长的停顿才算真的结束了
    tail_drop=18.0,      # 尾部停顿判据：比前段电平低这么多 dB 才算停顿

    # ---- 演唱链 / 时长判据 ----
    window_k=1.10,       # 窗口至少覆盖「粗起点 + 原曲 × 该系数」
    unknown_fwd=240.0,   # 原曲时长未知时，窗口至少从粗起点往后这么多秒
    chain_gap=20.0,      # 相邻事件归入同一条「演唱链」的最大间隔（秒）
    end_gap=10.0,        # 判「本次演唱到哪里结束」时允许跨过的最大间隔（秒）
    stop_db=-70.0,       # 「播放器按停」判据：跌到这么深才算真的停了（不是换气/停顿）
    stop_min=0.25,       # 按停的最短时长（秒）
    resume_gap=16.0,     # 按停后多久之内又起伴奏 → 上一次是被打断的尝试（秒）
    min_perf_ratio=0.55, # 可信演唱时长下限 = 原曲 × 该比例
    min_perf_s=40.0,     # 原曲时长未知时的绝对下限（秒）
    dur_gate=0.08,       # 硬闸门：|span/原曲 − 1| 超过它判「不是完整的一遍」
    dur_soft=0.10,       # 打分时把 |ratio−1| 归一化的分母

    # ---- 歌词匹配 ----
    lyric_line_thr=0.45, # 单句命中歌词的 2-gram 重合率阈值（与 lyric_locate.locate 一致）
    lyric_top=8,         # 「开头附近」的歌词行数（判断是否从歌头开始）
    restart_drop=4,      # 歌词行号往回跳超过这么多行 → 判「重来」

    # ---- 人声 ----
    voice=True,          # 是否做人声活动分析（false 时降级、置信度封顶）
    voice_th_db=6.0,     # vocal_activity 的抬升阈值（与该模块默认一致）
    voice_min_run=0.45,

    # ---- 重放相似度 ----
    restart_win=6.0,     # 比较两个事件「开头这一段」的长度（秒）
    restart_thr=0.70,    # chroma 相关阈值：高于它判「从头重放了同一段」
    intra_thr=0.85,      # 事件**内部**无空档重放：比跨事件更严（同源应≈1）
    intra_min=8.0,       # 事件内部重放点距起点至少这么远（秒），防段落循环误切

    # ---- 置信度 ----
    conf_high=0.75, conf_med=0.50, conf_low=0.30,
    review_below=0.60,   # 低于它要求人工复核
)

SR = 16000               # 与 music_bounds / onset_v2 同口径
_LOG_TAG = "[ENTRY_V3]"


def load_params(over=None):
    """默认参数 + config.json 的 entry.params + 调用方覆盖。"""
    p = dict(DEFAULTS)
    try:
        from songcut import config as CFG
        v = ((CFG.get("entry") or {}).get("params") or {})
        for k in list(p):
            if k in v and v[k] is not None:
                try:
                    p[k] = type(p[k])(v[k])
                except (TypeError, ValueError):
                    pass
    except Exception:
        pass
    for k, v in (over or {}).items():
        if k in p and v is not None:
            try:
                p[k] = type(p[k])(v)
            except (TypeError, ValueError):
                p[k] = v
    # 硬约束：hole_fill 必须小于「试听→正式」的典型停顿，否则会把两次播放并成一个
    p["hole_fill"] = float(min(max(0.2, p["hole_fill"]), 2.0))
    return p


def version(over=None):
    """最终切点的权威来源：legacy / v3 / compare。"""
    cand = (over or os.environ.get("SONGCUT_ENTRY_VERSION") or "").strip().lower()
    if cand not in ("legacy", "v3", "compare"):
        cand = ""
    if not cand:
        try:
            from songcut import config as CFG
            cand = str((CFG.get("entry") or {}).get("version") or "").strip().lower()
        except Exception:
            cand = ""
    return cand if cand in ("legacy", "v3", "compare") else "v3"


# ================================================================ 音频
def decode_window(ffmpeg, src, t0, dur, sr=SR):
    """整窗**只解码一次**，后续所有分析都在这个数组上做。"""
    cmd = [ffmpeg, "-v", "error", "-nostdin", "-ss", "%.3f" % max(0.0, float(t0)),
           "-i", src, "-t", "%.3f" % max(1.0, float(dur)),
           "-map", "0:a:0", "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"]
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode != 0:
        raise RuntimeError("音频解码失败：%s" % p.stderr.decode("utf-8", "ignore")[-200:])
    y = np.frombuffer(p.stdout, dtype="<f4").astype(np.float32)
    if y.size == 0:
        raise RuntimeError("解码得到空音频（窗口 %.1f~%.1f）" % (t0, t0 + dur))
    return y


def _env_db(x, sr, blk):
    """10ms 级 RMS 包络（dBFS）。用累加和实现，全窗 O(n)。"""
    h = max(1, int(round(blk * sr)))
    n = len(x) // h
    if n <= 0:
        return np.zeros(1, dtype=np.float64)
    c = np.concatenate(([0.0], np.cumsum(x.astype(np.float64) ** 2)))
    idx = np.arange(n) * h
    p = (c[idx + h] - c[idx]) / h
    return 20.0 * np.log10(np.sqrt(np.maximum(p, 0.0)) + 1e-12)


def _bass_db(x, sr, blk, lo, hi, chunk=2000):
    """低频带（默认 40~120Hz）逐帧能量（dB）。

    为什么是低频而不是 music_bounds 的 `beat − 0.5*flat`：
    2026-12-14 在 12/13 场实测 —— 摇滚编曲的 3s 频谱平坦度高达 0.42~0.56，
    与她说话（0.42~0.62）重叠，`score = beat − 0.5*flat` 在真演唱段**全部低于
    阈值 0.15**（真演唱 7825~7888 逐帧 score −0.18~+0.19，命中率 < 5%）。
    而 40~120Hz 的**绝对能量**把两者分得干干净净：伴奏持续 −16~−30dB，
    她说话 −35~−87dB 且剧烈起伏（女声基频 165Hz 以上，该带内几乎无能量）。
    """
    h = max(1, int(round(blk * sr)))
    n = len(x) // h
    if n <= 0:
        return np.zeros(1, dtype=np.float32)
    win = np.hanning(h).astype(np.float32)
    fr = np.fft.rfftfreq(h, 1.0 / sr)
    band = (fr >= lo) & (fr < hi)
    out = np.empty(n, dtype=np.float32)
    for a in range(0, n, chunk):
        b = min(n, a + chunk)
        seg = np.lib.stride_tricks.sliding_window_view(x[:n * h], h)[a * h:(b - 1) * h + h:h]
        S = np.abs(np.fft.rfft(seg * win, axis=1)) ** 2
        out[a:b] = 10.0 * np.log10(S[:, band].sum(axis=1) + 1e-20)
    return out


def _otsu(v, nb=96):
    """一维 Otsu 阈值（含 1%/99% 分位裁剪，避免数字静音把直方图拉爆）。"""
    lo, hi = np.percentile(v, 1), np.percentile(v, 99)
    if hi - lo < 1e-6:
        return float(np.median(v))
    vv = np.clip(v, lo, hi)
    hist, edges = np.histogram(vv, bins=nb, range=(lo, hi))
    tot = float(hist.sum()) or 1.0
    p = hist / tot
    c = (edges[:-1] + edges[1:]) / 2.0
    w0 = np.cumsum(p)
    w1 = 1.0 - w0
    cum = np.cumsum(p * c)
    m0 = cum / np.maximum(w0, 1e-12)
    m1 = (cum[-1] - cum) / np.maximum(w1, 1e-12)
    var = w0 * w1 * (m0 - m1) ** 2
    return float(c[int(np.argmax(var))])


def _smooth(v, k):
    if k <= 1:
        return v
    ker = np.ones(k, dtype=np.float64) / float(k)
    pad = k // 2
    vv = np.concatenate((np.full(pad, v[0]), v, np.full(k - 1 - pad, v[-1])))
    return np.convolve(vv, ker, mode="valid")[:len(v)]


def _runs(mask):
    """布尔序列 → [(起, 止))（索引）。"""
    if mask.size == 0:
        return []
    d = np.diff(mask.astype(np.int8))
    starts = list(np.where(d == 1)[0] + 1)
    ends = list(np.where(d == -1)[0] + 1)
    if mask[0]:
        starts = [0] + starts
    if mask[-1]:
        ends = ends + [mask.size]
    return list(zip(starts, ends))


# ================================================================ 事件
def music_events(mask_series, t_series, P, mb_flags=None, t_mb=None):
    """布尔「伴奏活动」序列 → 候选伴奏事件（含填空洞、过短剔除）。"""
    m = np.asarray(mask_series, dtype=bool).copy()
    # 补洞：两段音乐之间 ≤ hole_fill 的空档视为同一段（前奏里唱歌词/换气）
    gap_n = max(1, int(round(P["hole_fill"] / float(P["bass_blk"]))))
    runs = _runs(m)
    for (s0, e0), (s1, e1) in zip(runs, runs[1:]):
        if s1 - e0 <= gap_n:
            m[e0:s1] = True
    runs = _runs(m)
    out = []
    for s, e in runs:
        a, b = float(t_series[s]), float(t_series[min(e, len(t_series) - 1)])
        if b - a < P["min_event"]:
            continue
        ev = dict(start=a, end=b, duration=round(b - a, 3))
        if mb_flags is not None and t_mb is not None:
            sel = [mb_flags[i] for i, t in enumerate(t_mb) if a - 0.5 <= t <= b + 0.5]
            ev["mb_frac"] = round(float(np.mean(sel)), 3) if sel else None
        out.append(ev)
    for i, ev in enumerate(out):
        ev["idx"] = i
    return out


def _snap_boundary(db_sm, t10, blk, t_guess, floor, ev_med, P, radius=1.6):
    """把粗边界贴到真实的「停顿/跳变」上。返回 round(t, 3)。

    优先找**停顿**，取离粗边界最近的那一次停顿的**后沿**：
      · 后沿而不是谷底中心 —— 切在谷中心会在封面后留一段静音（§210）；
      · 「离粗边界最近」而不是「最深的谷」—— 试听与正式之间常连续有两段停顿
        （按停的残响 + 真正重新播放前的空档），取最深会挑错那一段
        （实测 12/13《修羅場》：−82dB 在 7823.9、−77dB 在 7824.8，取最深就早 0.9s）。
    停顿判据用**相对事件电平**（低于自身中位 12dB 以上）：绝对阈值在
    「音频被压得很扁」的场次里抓不到浅谷。
    找不到停顿 → 退回「首次越过有声门槛的上升沿」。
    """
    i0 = max(0, int(round((t_guess - radius - t10) / blk)))
    i1 = min(len(db_sm) - 1, int(round((t_guess + radius - t10) / blk)))
    if i1 - i0 < 3:
        return round(t_guess, 3)
    pause = max(floor + 6.0, ev_med - 12.0)
    quiet_min = max(1, int(round(P["sil_min"] / blk)))
    post_n = max(1, int(round(0.50 / blk)))
    w = db_sm[i0:i1 + 1]
    best_t, best_d = None, 1e9
    i = i0
    while i <= i1:
        if w[i - i0] >= pause:
            i += 1
            continue
        j = i
        while j + 1 <= i1 and w[j + 1 - i0] < pause:
            j += 1
        if j - i + 1 >= quiet_min:
            t = t10 + (j + 1) * blk            # 停顿的后沿
            # 停顿之后必须**回到事件本身的电平**：说话里的词间空档也会满足「停顿」，
            # 但它后面跟的还是说话（比事件中位低一截），吸上去就会把切点拉进她的
            # 话音里（实测「说完话直接起伴奏」的场景早 1.4s，把「嗯」切进片头）。
            k0, k1 = j + 1, min(len(db_sm), j + 1 + post_n)
            if k1 - k0 >= 2:
                post = float(np.median(db_sm[k0:k1]))
                if abs(post - ev_med) > P["snap_post_db"]:
                    i = j + 1
                    continue
            d = abs(t - t_guess)
            if d < best_d:
                best_t, best_d = t, d
        i = j + 1
    if best_t is not None:
        return round(best_t, 3)
    # 无停顿：取「首次越过有声门槛并保持 0.12s」的上升沿
    thr = max(floor + P["sil_rel_db"], P["sil_db"] - 8.0)
    hold = max(1, int(round(0.12 / blk)))
    for k in range(i0, min(i1, len(db_sm) - hold - 1) + 1):
        if db_sm[k] >= thr and np.all(db_sm[k:k + hold] >= thr):
            return round(t10 + k * blk, 3)
    return round(t_guess, 3)


def _silence_before(db10, t10, blk, t, P, floor, cap=8.0):
    """事件起点之前「无声」持续了多久（秒）——决定切点能往前留多少。"""
    thr = max(floor + P["sil_rel_db"], P["sil_db"] - 8.0)
    # ⚠ 必须夹在数组范围内：事件可能正好落在窗口末尾（源文件比窗口短时的收窄），
    #   t 会略超最后一个样本 → IndexError（实测 A6：index 9864 / size 9850）。
    i = min(len(db10) - 1, int(round((t - t10) / blk)) - 1)
    n = 0
    lim = int(round(cap / blk))
    while i >= 0 and n < lim and db10[i] < thr:
        n += 1
        i -= 1
    return round(n * blk, 3)


def _stopped_after(db10, t10, blk, t_end, P):
    """事件（链尾）之后是否出现「播放器按停」——比普通停顿深得多的数字静音。

    实测 12/13《Kiss Me》：8307.5~8308.0 掉到 −174/−240dB（她按了暂停），
    0.75s 后重新起伴奏。这种「深静音 → 又起音乐」就是「上一次是被打断的尝试」，
    而普通停顿（换气、句间留白）只有 −45~−60dB，不会误判。
    """
    i0 = max(0, int(round((t_end - 3.0 - t10) / blk)))
    i1 = min(len(db10) - 1, int(round((t_end + 6.0 - t10) / blk)))
    need = max(1, int(round(P["stop_min"] / blk)))
    run = 0
    for i in range(i0, i1 + 1):
        if db10[i] < P["stop_db"]:
            run += 1
            if run >= need:
                return True
        else:
            run = 0
    return False


def _song_end(db10, t10, blk, floor, P, from_t):
    """本场「演唱结束」时刻：from_t 之后，一路有声到跌进停顿为止。

    判据必须是**相对**的：直播音频压得很扁，同一场里「音乐 −20dB / 停顿 −45dB
    / 数字静音 −240dB」三种电平并存。用固定阈值（−55/−63/−82）会两头出错：
    取低了把停顿当声音（实测 12/13《シュガーソングとビターステップ》尾部
    7707~7709 的 −45dB 停顿被判成有声，song_end 一路跑到 57s 之后的下一段 BGM，
    时长判据整个失效）；取高了把轻声尾奏当停顿。
    所以阈值 = 「前 25s 的 p75 电平 − tail_drop」。

    ⚠ 这条只需要**大致**准（±5%）：它只用于时长判据的门槛与排序，
      真实精度靠「重放取代」判据兜底。
    """
    sm = _smooth(db10, max(1, int(round(0.50 / blk))))
    i0 = max(0, int(round((from_t - t10) / blk)))
    back = max(25, int(round(25.0 / blk)))
    ref = float(np.percentile(sm[max(0, i0 - back):i0 + 1], 75)) if i0 > 0 else -20.0
    thr = max(floor + 6.0, ref - P["tail_drop"])
    quiet_n = max(1, int(round(P["tail_sil"] / blk)))
    last_sound, run = None, 0
    for i in range(i0, len(sm)):
        if sm[i] >= thr:
            last_sound = i
            run = 0
        else:
            run += 1
            if run >= quiet_n:
                if last_sound is not None:
                    return round(t10 + (last_sound + 1) * blk, 3), (
                        "跌进 %.1fs 停顿收尾（阈值 %.0fdB = 前段电平−%.0fdB）"
                        % (P["tail_sil"], thr, P["tail_drop"]))
                # from_t 本身就在停顿里（还没遇到任何有声帧就凑满了 quiet_n）：
                # 说明本场音乐在 from_t 之前就已经停了。**不能**继续往后找——
                # 实测 12/13《Kiss Me》歌尾 8546.4 收干净后，8549.0 起的是
                # 下一段 BGM（−21dB、低频 −9dB），一路算到 8577.4，
                # song_end 溢出 30s，时长判据整体偏袒「更晚的候选」。
                return round(from_t, 3), (
                    "起点处已在 %.1fs 停顿中，音乐在此之前收尾" % P["tail_sil"])
    end = round(t10 + (len(sm) - 1) * blk, 3)
    return end, "窗口内未见停顿（可能仍在唱/在说，尾点取窗口尾）"


# ================================================================ 证据：人声
def voice_runs(x, P):
    """全窗人声活动（复用 vocal_activity）。返回 [(起, 止)]，相对窗口起点。"""
    try:
        from songcut import vocal_activity as VA
        runs, _sal, _t = VA.detect_phrases(
            x, sr=SR, th_db=P["voice_th_db"], min_run=P["voice_min_run"])
        return [(float(a), float(b)) for a, b in runs]
    except Exception:
        return []


def _voice_evidence(ev, runs, t_off):
    """把窗口内的人声乐句落到事件上。**注意：讲话同样会被检出**（能力边界）。"""
    a, b = ev["start"], ev["end"]
    sel = [(x + t_off, y + t_off) for x, y in runs if (x + t_off) < b and (y + t_off) > a]
    if not sel:
        return dict(voice_s=0.0, voice_frac=0.0, voice_max_run=0.0, voice_first=None)
    tot = sum(min(y, b) - max(x, a) for x, y in sel)
    spans = [min(y, b) - max(x, a) for x, y in sel]
    return dict(voice_s=round(tot, 2),
                voice_frac=round(tot / max(0.1, b - a), 3),
                voice_max_run=round(max(spans), 2),
                voice_first=round(max(a, sel[0][0]) - a, 2))


# ================================================================ 证据：歌词
def _lrc_lines(lrc_text):
    """[(官方歌曲时间, 正文)]，只取有时戳的行。"""
    try:
        from songcut import lyric_locate as LL
        return [(float(t), tx) for t, tx in LL.lrc_lines(lrc_text or "")]
    except Exception:
        out = []
        for ln in (lrc_text or "").splitlines():
            m = re.match(r"\[(\d{1,3}):(\d{1,2}(?:\.\d+)?)\](.*)$", ln.strip())
            if m and m.group(3).strip():
                out.append((int(m.group(1)) * 60 + float(m.group(2)), m.group(3).strip()))
        return out


def _line_pairs(entries, lines, P):
    """每条转写句子 → 最匹配的歌词行号。

    返回 [(起, 止, 行号, 重合率)]，只保留重合率 ≥ 阈值的。
    这是「连续多句 + 顺序」判定的原料：单句命中不算证据，成链的才算。
    """
    from songcut import lyric_locate as LL
    grams_l = [LL.grams(tx) for _t, tx in lines]
    out = []
    for a, b, tx in (entries or []):
        g = LL.grams(tx)
        if len(g) < 2:
            continue
        best_i, best_r = None, 0.0
        for i, gl in enumerate(grams_l):
            if len(gl) < 2:
                continue
            r = len(gl & g) / float(min(len(gl), len(g)))
            if r > best_r:
                best_r, best_i = r, i
        if best_i is not None and best_r >= P["lyric_line_thr"]:
            out.append((float(a), float(b), int(best_i), round(float(best_r), 3)))
    out.sort(key=lambda z: z[0])
    return out


def _lyric_evidence(pairs, t_from, t_to, n_lines, P):
    """把匹配对落到某段时间窗上，给出覆盖率 / 顺序链 / 是否回跳重来。"""
    sel = [p for p in pairs if t_from - 1.0 <= p[0] <= t_to]
    if not sel or n_lines <= 0:
        return dict(n=0, cov=0.0, chain=0, first_idx=None, last_idx=None,
                    restart=False, span=0.0, lines=[])
    idxs = [p[2] for p in sel]
    # 最长递增子序列 = 「按歌词顺序连续唱下去」的最长链
    import bisect
    tails = []
    for i in idxs:
        k = bisect.bisect_left(tails, i)
        if k == len(tails):
            tails.append(i)
        else:
            tails[k] = i
    chain = len(tails)
    # 回跳：行号比已到达的最高行往回跳了 restart_drop 以上 → 她重新开始了
    peak, restart = -1, False
    for i in idxs:
        if i < peak - P["restart_drop"]:
            restart = True
            break
        peak = max(peak, i)
    return dict(n=len(set(idxs)), cov=round(len(set(idxs)) / float(n_lines), 3),
                chain=chain, first_idx=min(idxs), last_idx=max(idxs),
                restart=bool(restart),
                span=round(sel[-1][1] - sel[0][0], 2),
                lines=[p[2] for p in sel])


# ================================================================ 证据：重放
def _split_repeats(x, sr, t_off, events, P):
    """把「无空档重新播放」从**事件内部**切开。

    她偶尔会在试听结束后不留空档地重按播放（两次伴奏首尾相接），这时
    `hole_fill=1.0` 会把两遍并成**一个**事件 —— 事件起点变成试听起点，
    切点整整早一个试听长度，而「按停（数字静音）/停顿谷」判据全都看不见，
    因为物理上确实没有空档。

    结构证据：真正重新播放的那一处，其后的内容与事件开头是**同一段音频**
    （都从原曲 0s 开始），chroma 逐帧余弦相关会接近 1；而歌曲内部的重复
    （主歌→副歌、副歌再现）只相似、不会同源。所以这里用比跨事件更严的阈值
    `max(restart_thr, intra_thr)`，并且要求「重放点」与事件起点至少隔
    `intra_min` 秒（太短的多半是同一次播放里的循环段落）。
    """
    if not events:
        return events
    try:
        from songcut import intro_start as IS
    except Exception:
        return events
    w, thr = P["restart_win"], max(P["restart_thr"], P["intra_thr"])
    out = []
    for ev in events:
        d = ev["end"] - ev["start"]
        if d < w * 2 + P["intra_min"]:
            out.append(ev)
            continue
        i0 = int((ev["start"] - t_off) * sr)
        i1 = int((ev["end"] - t_off) * sr)
        seg = x[max(0, i0):max(1, i1)]
        try:
            ca = IS.chroma(seg, sr=sr)
        except Exception:
            out.append(ev)
            continue
        # chroma 帧率由 intro_start.chroma 内部决定 → 用总帧数反推每帧秒数
        fps = ca.shape[0] / max(1e-6, d)
        k = max(4, int(round(w * fps)))
        if ca.shape[0] < 2 * k + int(round(P["intra_min"] * fps)):
            out.append(ev); continue
        head = ca[:k]
        nfr, cuts = ca.shape[0], []
        lag_min = int(round(P["intra_min"] * fps))
        best = (-1.0, 0)
        for o in range(lag_min, nfr - k + 1):
            blk = ca[o:o + k]
            s = float(np.mean(np.sum(blk * head, axis=1)))
            if s >= thr and s > best[0]:
                best = (s, o)
        if best[1]:
            cuts = [best[1]]
        if not cuts:
            out.append(ev)
            continue
        # 依次切分（多个重放点：3 次试听以上）
        cur = ev["start"]
        for o in cuts:
            t = round(ev["start"] + o / fps, 3)
            if t - cur < P["intra_min"]:
                continue
            out.append(dict(start=round(cur, 3), end=t, duration=round(t - cur, 3),
                            split_at=round(t, 3)))
            cur = t
        # 切分点本身就是「她重新按了播放」的精确边界（结构证据），不允许
        # _extend_head 再往前扩 —— 否则会一路退回上一次试听里（实测 12s 试听 +
        # 无间隙重放，前扩把切点从 12.00 拉回 9.83）。
        out.append(dict(start=round(cur, 3), end=ev["end"],
                        duration=round(ev["end"] - cur, 3), split_boundary=True))
        ev_last = out[-1]
        ev_last["split_of"] = ev.get("start")
    for i, ev in enumerate(out):
        ev["idx"] = i
    return out
def _head_sim(x, sr, t_off, ev_a, ev_b, P):
    """两个事件「开头 restart_win 秒」的 chroma 相似度 → 判「是否从头重放了同一段」。

    ⚠ 只用它判「后一次是不是把前一段重放了一遍」，**不用它判「哪一次才是真的」**
      （试听与正式是同一份伴奏，相似度对分辨真假没有信息量）。
    """
    try:
        from songcut import intro_start as IS
        w = P["restart_win"]
        la = min(w, ev_a["end"] - ev_a["start"])
        lb = min(w, ev_b["end"] - ev_b["start"])
        if la < 2.0 or lb < 2.0:
            return None
        sa = x[int((ev_a["start"] - t_off) * sr):int((ev_a["start"] - t_off + la) * sr)]
        sb = x[int((ev_b["start"] - t_off) * sr):int((ev_b["start"] - t_off + lb) * sr)]
        if sa.size < sr or sb.size < sr:
            return None
        ca = IS.chroma(sa, sr=sr)
        cb = IS.chroma(sb, sr=sr)
        n = min(ca.shape[0], cb.shape[0])
        if n < 8:
            return None
        ca, cb = ca[:n], cb[:n]
        # 逐帧余弦相关的均值（对齐、不退让时间轴）——重放时接近 1
        sim = float(np.mean(np.sum(ca * cb, axis=1)))
        return round(max(0.0, min(1.0, sim)), 3)
    except Exception:
        return None


# ================================================================ 判定
def _chains(events, P):
    """演唱链：相邻事件间隔 ≤ chain_gap 就连起来（说话/换气不断链）。"""
    for i, ev in enumerate(events):
        j, end = i, ev["end"]
        while j + 1 < len(events) and events[j + 1]["start"] - end <= P["chain_gap"]:
            j += 1
            end = max(end, events[j]["end"])
        ev["chain_last"] = j


def judge(events, ctx, P):
    """给每个事件算证据 + 排除原因 + 优选分；返回 (选中下标, 说明)。"""
    official = ctx.get("official_dur")
    n_lines = ctx.get("n_lines") or 0
    pairs = ctx.get("pairs") or []

    for ev in events:
        # 时长判据的起点用「补回轻声前奏之后的伴奏起点」（detect 里算好的 head_start），
        # 不用低频判据给的事件起点 —— 理由见 detect 里那段注释。
        base = ev.get("head_start") or ev["start"]
        ev["span_dur"] = round(ev["song_end"] - base, 3)
        ev["ratio"] = (round(ev["span_dur"] / official, 4) if official else None)
        ev["dev"] = (abs(ev["ratio"] - 1.0) if ev["ratio"] is not None else None)
        ev["lyric"] = _lyric_evidence(pairs, ev["start"], ev["song_end"], n_lines, P)
        ev["fit"] = (round(max(0.0, 1.0 - ev["dev"] / P["dur_soft"]), 3)
                     if ev["dev"] is not None else None)
        ev["excluded"] = None
        ev["superseded_by"] = None

    # ---- 取代判据（本模块的第二根支柱）----
    # 「后面那次播放是不是把这一段又从歌头放了一遍」——若是，前一次就是试听/废掉的
    # 那一遍。这是唯一不依赖「原曲时长精确值」的结构证据，也是长前奏场景的保险：
    # 正式前奏里插话会把音乐切成两段，但那两段的**内容不同**（前奏 A 段 vs B 段），
    # 不会命中这里，所以不会被误判成「重来」。
    for i, ev in enumerate(events[:-1]):
        j = ev.get("next_idx")
        if j is None or j >= len(events):
            continue
        nxt = events[j]
        rp = ev.get("restart_prob")
        by_restart = rp is not None and rp >= P["restart_thr"]
        by_stop = bool(ev.get("stopped")) and (nxt["start"] - ev["end"] <= P["resume_gap"])
        if not (by_restart or by_stop):
            continue
        if official and nxt["span_dur"] < official * 0.85:
            continue
        ev["superseded_by"] = nxt["start"]
        ev["superseded_why"] = ("后一次从头重放了同一段（相似度 %.2f）" % rp) if by_restart \
            else "本次播放被按停，%.1fs 后重新起伴奏" % (nxt["start"] - ev["end"])

    # ---- 必要条件（不满足就出局；不参与加权，避免「唱得久」抵消「没在唱」）----
    for ev in events:
        if ev.get("music_conf") is not None and ev["music_conf"] < 0.35:
            ev["excluded"] = "伴奏活动占比过低（%.2f）" % ev["music_conf"]
        elif ev["superseded_by"] is not None:
            ev["excluded"] = "被后一次取代（%.2fs 起：%s）" % (
                ev["superseded_by"], ev.get("superseded_why") or "重复播放")
        elif ev["span_dur"] < (max(P["min_perf_s"], P["min_perf_ratio"] * official)
                               if official else P["min_perf_s"]):
            ev["excluded"] = "到本场音乐结束只有 %.1fs，装不下整首歌" % ev["span_dur"]
        elif (ctx.get("have_transcript") and ev["lyric"]["n"] == 0
              and ev.get("voice_s", 0.0) < 3.0):
            ev["excluded"] = "整段既无歌词命中也无持续人声 → 只是放了伴奏"

    alive = [e for e in events if not e["excluded"]]
    if not alive:
        return None, "全部候选都被排除（%s）" % "；".join(
            "%s:%s" % (e["start"], e["excluded"]) for e in events[:4])

    if official:
        # 核心判据：谁的「起点→音乐结束」最接近一整首歌
        ranked = sorted(alive, key=lambda e: (round(e["dev"], 4), e["start"]))
        why = "时长判据：|起点→音乐结束 − 原曲 %.1fs| 最小" % official
    else:
        ranked = sorted(alive, key=lambda e: e["start"])
        why = "时长未知：取最靠前的完整演唱（已被「重放取代」剔除的除外）"

    best = ranked[0]
    second = ranked[1] if len(ranked) > 1 else None

    # 硬闸门：偏差过大 → 不是「完整的一遍」，宁可低置信度也不硬给
    if official and best["dev"] is not None and best["dev"] > P["dur_gate"]:
        return best["idx"], ("最优候选仍偏离原曲时长 %.1f%%（> %.0f%%）："
                             "可能版本不同 / 中途掐断 / 原曲时长有误，需人工复核"
                             % (best["dev"] * 100, P["dur_gate"] * 100))

    # 优选分（仅在通过的候选之间比较；权重集中在此处，便于复核）
    for ev in alive:
        lq = 0.5 * min(1.0, ev["lyric"]["cov"] / 0.60) + 0.5 * min(1.0, ev["lyric"]["chain"] / 6.0)
        vq = min(1.0, ev.get("voice_frac", 0.0) / 0.45)
        ev["score"] = round(0.5 * (ev["fit"] if ev["fit"] is not None else 0.5)
                            + 0.3 * lq + 0.2 * vq, 4)
    return best["idx"], why


def _confidence(best, second, ctx, P):
    """置信度：0~1 + 等级 + 需否人工复核。

    设计原则（对应「不能把所有证据简单相加」）：
      · 时长相符是**主证据**，但单独满分也只有 0.45；
      · 歌词成链是唯一能证明「她在唱这首歌」的证据，缺它不能给高分；
      · 没有原曲时长 / 没有转写时按封顶处理，绝不伪造高分。
    """
    c, notes = 0.0, []
    official = ctx.get("official_dur")

    if official and best.get("dev") is not None:
        # 归一化分母用 dur_gate（= 硬闸门），不用更严的 0.05：否则 6% 偏差
        # 已经把主证据清零、却又仍然放行，评分和闸门自相矛盾。
        c += 0.45 * max(0.0, 1.0 - best["dev"] / P["dur_gate"])
        if best["dev"] > 0.02:
            notes.append("时长偏差 %.1f%%" % (best["dev"] * 100))
    else:
        c += 0.15
        notes.append("无原曲时长 → 时长判据降级")

    ly = best.get("lyric") or {}
    if ly.get("n"):
        c += 0.25 * (0.5 * min(1.0, ly["cov"] / 0.60) + 0.5 * min(1.0, ly["chain"] / 6.0))
        if ly.get("chain", 0) < 3:
            notes.append("歌词只成链 %d 行" % ly.get("chain", 0))
    else:
        notes.append("无歌词命中")

    c += 0.15 * min(1.0, best.get("voice_frac", 0.0) / 0.45)
    if (best.get("voice_frac") or 0.0) < 0.15:
        notes.append("人声活动稀疏")

    if second is not None:
        d = (second.get("score") or 0.0) - (best.get("score") or 0.0)
        margin = min(1.0, abs(d) / 0.15)
        c += 0.15 * margin
        if margin < 0.5:
            notes.append("与次优候选（%.2fs 起）区分度不足" % second["start"])
    else:
        c += 0.15

    # 封顶
    caps = []
    if not official:
        caps.append((0.65, "无原曲时长"))
    if not ctx.get("have_transcript"):
        caps.append((0.60, "无转写，歌词证据不可用"))
    elif not best.get("lyric", {}).get("n"):
        caps.append((0.60, "歌词未命中"))
    if not P.get("voice"):
        caps.append((0.70, "未做人声分析"))
    for v, r in caps:
        if c > v:
            c = v
            notes.append("置信度按「%s」封顶 %.2f" % (r, v))

    c = round(max(0.0, min(1.0, c)), 3)
    lvl = ("high" if c >= P["conf_high"] else
           "medium" if c >= P["conf_med"] else
           "low" if c >= P["conf_low"] else "none")
    return c, lvl, (c < P["review_below"]), notes


# ================================================================ 主入口
def detect(ffmpeg, src, rough_start, rough_end, lrc_text="", srt_entries=None,
           official_dur=None, params_override=None, json_path=None,
           timeline_out=None, log=print):
    """识别「正式演唱」的伴奏起点。返回 dict；**不改调用方的切点**。

    参数
      rough_start/rough_end  粗演唱区间（LLM/SRT 给的，绝对秒），只用于定窗口
      lrc_text               官方歌词（带时间戳），用于歌词匹配
      srt_entries            [(绝对起, 绝对止, 文本)] 转写
      official_dur           原曲官方时长（秒），可 None（会降级）
      json_path              机器可读结果落盘路径
      timeline_out           可解释时间轴的落盘路径（文本）
    返回
      ok / cut_start / song_zero_abs / confidence / level / need_review /
      events / selected / reason / notes / window / official_dur / lyric
    """
    P = load_params(params_override)
    res = dict(ok=False, version="v3", cut_start=None, song_zero_abs=None,
               confidence=0.0, level="none", need_review=True, events=[],
               selected=None, reason="", notes=[], official_dur=official_dur,
               window=None, lyric=None, metrics={})
    try:
        rs, re_ = float(rough_start), float(rough_end)
        if re_ < rs:
            rs, re_ = re_, rs
        fwd = min(P["fwd"], P["tail_cap"])
        a = max(0.0, rs - P["back"])
        b = re_ + fwd
        # ⚠ 粗区间来自 LLM/SRT，**不能**当真：它经常只覆盖「开始唱的那几十秒」
        #   （实测 12/13《シュガーソングとビターステップ》粗区间 7474~7537 只有
        #   62s，而这首歌 254s，窗口按粗终点 +60s 收尾 → 歌尾落在窗外，song_end
        #   取到窗外，时长判据整个失效，切点被推到窗口左沿 7324）。
        #   所以窗口必须保证「从粗起点开始能装下一整首歌」。
        if official_dur and official_dur > 0:
            b = max(b, rs + P["window_k"] * float(official_dur) + 10.0)
        else:
            b = max(b, rs + P["unknown_fwd"])
        dur = b - a
        res["window"] = [round(a, 3), round(b, 3)]
        log("%s 检测区间 %.2f~%.2f（%.1fs；粗切点 %.2f~%.2f）"
            % (_LOG_TAG, a, b, dur, rs, re_))

        x = decode_window(ffmpeg, src, a, dur, SR)
        real_dur = len(x) / float(SR)
        # ⚠ 源文件比计划窗口短（当场最后一首、录播还没写完）时必须**收窄窗口**：
        #   下游所有时间都按窗口长度推算，留一个 60s 的「虚拟尾巴」会让
        #   `_song_end` / 前扩 / 相似度去索引不存在的样本（实测直接
        #   IndexError: index 9864 out of bounds for size 9850）。
        if real_dur + 0.05 < dur:
            res["notes"].append("源文件在 %.1fs 结束 → 检测窗口收窄到 %.1fs（原计划 %.1fs）"
                                % (a + real_dur, real_dur, dur))
            b = a + real_dur
        db10 = _env_db(x, SR, 0.01)
        t10 = a
        floor = float(np.percentile(db10, 5))
        floor = max(-90.0, min(-35.0, floor))

        # ---------- ① 伴奏活动 ----------
        bass = _bass_db(x, SR, P["bass_blk"], P["bass_lo"], P["bass_hi"])
        tb = a + np.arange(len(bass)) * P["bass_blk"]
        sm = _smooth(bass.astype(np.float64), max(1, int(round(P["smooth_sec"] / P["bass_blk"]))))
        thr = _otsu(sm)
        hi_med = float(np.median(sm[sm > thr])) if np.any(sm > thr) else 0.0
        lo_med = float(np.median(sm[sm <= thr])) if np.any(sm <= thr) else 0.0
        sep = hi_med - lo_med
        mask = sm > thr
        source = "bass"
        if sep < P["min_sep_db"]:
            # 本场没有「伴奏/说话」的对比（整窗都在放音乐，或低频很轻）→
            # 退回 music_bounds 的乐音性判据，两条证据取并
            source = "bass+music_bounds(分离度仅 %.1fdB)" % sep
            try:
                from songcut import music_bounds as MB
                prof = MB.profile_array(x, SR, a)
                if prof:
                    mf = MB._music_flags(prof)
                    t_mb = [p[0] for p in prof]
                    mb = np.array(mf, dtype=bool)
                    for i, t in enumerate(tb):
                        j = min(range(len(t_mb)), key=lambda k: abs(t_mb[k] - t))
                        if mb[j]:
                            mask[i] = True
            except Exception as e:
                res["notes"].append("music_bounds 兜底失败：%s" % (str(e) or repr(e))[:80])
        res["metrics"].update(bass_thr=round(thr, 2), bass_sep_db=round(sep, 1),
                              bass_source=source, floor_db=round(floor, 1))

        events = music_events(mask, tb, P)
        if not events:
            res["reason"] = "窗口内未检出任何伴奏事件（分离度 %.1fdB）" % sep
            log("%s %s" % (_LOG_TAG, res["reason"]))
            return res

        # 边界精修：粗边界来自 1s 网格的低频标志（精度 ±1s）→ 用 100ms 平滑后的
        # 10ms 包络贴到真实的停顿谷 / 上升沿上。
        db_sm = _smooth(db10, max(1, int(round(0.10 / 0.01))))
        for ev in events:
            i0 = max(0, int((ev["start"] - t10) / 0.01))
            i1 = max(i0 + 1, min(len(db_sm), int((ev["end"] - t10) / 0.01)))
            med = float(np.median(db_sm[i0:i1])) if i1 > i0 else floor
            ev["start_raw"], ev["end_raw"] = ev["start"], ev["end"]
            ev["start"] = _snap_boundary(db_sm, t10, 0.01, ev["start"], floor, med, P)
            ev["end"] = _snap_boundary(db_sm, t10, 0.01, ev["end"], floor, med, P)
            if ev["end"] - ev["start"] < P["min_event"]:
                ev["end"] = round(ev["start"] + P["min_event"], 3)
        # 相邻事件精修后可能重叠 → 共用同一个谷底边界。
        # ⚠ 这里不能像过去那样用「上一段 end + 0.01」硬裁：那会把切点从真正的
        #   伴奏起点推到裁剪值上（实测 12/13《修羅場》因此早 0.37s，落进上一段
        #   试听的尾巴里）。取两者重叠区的起点当共同边界，后面还会做一次谷底吸附。
        events.sort(key=lambda e: e["start"])
        kept = []
        for ev in events:
            ev["duration"] = round(ev["end"] - ev["start"], 3)
            if kept and ev["start"] < kept[-1]["end"]:
                shared = round(max(ev["start"], kept[-1]["start"]), 3)
                kept[-1]["end"] = shared
                kept[-1]["duration"] = round(shared - kept[-1]["start"], 3)
                ev["start"] = shared
                ev["duration"] = round(ev["end"] - ev["start"], 3)
                if kept[-1]["duration"] < P["min_event"]:
                    kept.pop()
            if ev["duration"] < P["min_event"]:
                continue
            ev["idx"] = len(kept)
            kept.append(ev)
        events = kept

        # 「无空档重按播放」：hole_fill 并掉的两遍在这里切开（见 _split_repeats）。
        events = _split_repeats(x, SR, a, events, P)
        if not events:
            res["reason"] = "切分后无候选事件"
            log("%s %s" % (_LOG_TAG, res["reason"]))
            return res

        for ev in events:
            sel = mask[(tb >= ev["start"] - 0.15) & (tb <= ev["end"] + 0.15)]
            ev["music_conf"] = round(float(np.mean(sel)), 3) if sel.size else 0.0
            ev["silence_before"] = _silence_before(db10, t10, 0.01, ev["start"], P, floor)
            ev["silence_after"] = _silence_before(db10, t10, 0.01, ev["end"] + 0.15, P, floor)

        _chains(events, P)
        # 每个候选各自算「演唱结束时刻」：沿「间隔 ≤ end_gap」的事件链一路走到底，
        # 再从最后一个事件往后找停顿。
        # ⚠ 不能用全局最后一个事件当锚：窗口尾巴上经常是**下一段 BGM / 歌后闲聊**，
        #   锚会被拉到它身上（实测 12/13《シュガーソングとビターステップ》在歌尾
        #   之后 7715s 又起了下一段 BGM，全局锚 → song_end 晚 57s → 时长判据失效）。
        #   end_gap 取 10s：比歌内「低频缺席的安静段落」间隔（实测最长 8.8s）大，
        #   比「歌尾→下一段 BGM」的间隔（实测 13.8s）小。
        for ev in events:
            last = ev
            for nxt in events[ev["idx"] + 1:]:
                if nxt["start"] - last["end"] > P["end_gap"]:
                    break
                last = nxt
            ev["chain_last"] = last["idx"]
            ev["perf_last"] = last["idx"]
            ev["song_end"], ev["song_end_note"] = _song_end(
                db10, t10, 0.01, floor, P, max(last["end"] - 0.50, last["start"]))
            ev["stopped"] = _stopped_after(db10, t10, 0.01, last["end"], P)
            # 「伴奏起点」= 事件起点向前补回轻声前奏（渐强/无贝斯引子）。
            # 时长判据用它当起点：低频判据抓不到引子，直接用事件起点会凭空
            # 多出几秒偏差、系统性偏袒「引子短」的候选（实测 12/13《Kiss Me》
            # G 事件 8320.96 起、真正伴奏 8310.96；用事件起点偏差 6.6%，
            # 用补过前奏的起点只有 2.4%）。
            ev["head_start"] = (ev["start"] if ev.get("split_boundary") else
                                _extend_head(db10, t10, 0.01, ev["start"],
                                             ev["start"] - P["head_extend"], floor, P))
        res["metrics"]["song_end"] = events[0]["song_end"]
        res["metrics"]["song_end_note"] = events[0]["song_end_note"]

        # ---------- ② 人声 ----------
        vrun = voice_runs(x, P) if P.get("voice") else []
        for ev in events:
            ev.update(_voice_evidence(ev, vrun, a))

        # ---------- ③ 歌词 ----------
        lines = _lrc_lines(lrc_text)
        entries = [(float(t0), float(t1), tx) for t0, t1, tx in (srt_entries or [])
                   if tx and str(tx).strip()]
        pairs = _line_pairs(entries, lines, P) if (lines and entries) else []
        res["lyric"] = dict(n_lines=len(lines), n_entries=len(entries), n_pairs=len(pairs))

        # ---------- ④ 重放相似度 ----------
        # 「下一次播放」就是下一个事件（事件之间已经隔着 > hole_fill 的空档）。
        # ⚠ 不能用 `perf_last`（按 end_gap=10s 连成的演唱链尾）：试听与正式之间
        #   常只隔一句说话（3~6s），会被并成「同一次演唱」，取代判据直接失效
        #   （实测 A1/A2/B2 就是这么漏判的）。
        for i, ev in enumerate(events):
            ev["next_idx"] = (i + 1) if i + 1 < len(events) else None
            ev["restart_prob"] = None
            if ev["next_idx"] is not None:
                cand = events[ev["next_idx"]]
                if cand["start"] - ev["end"] <= P["chain_gap"]:
                    ev["restart_prob"] = _head_sim(x, SR, a, ev, cand, P)

        ctx = dict(official_dur=official_dur, n_lines=len(lines), pairs=pairs,
                   have_transcript=bool(entries))
        sel_idx, why = judge(events, ctx, P)
        res["reason"] = why
        if sel_idx is None:
            log("%s 判定失败：%s" % (_LOG_TAG, why))
            return res

        best = events[sel_idx]
        res["selected"] = sel_idx
        res["events"] = events

        # ---------- ⑤ 起点精修 ----------
        song_zero = best.get("head_start") or best["start"]
        cut = max(0.0, round(song_zero - P["lead"], 3))
        best["song_zero"] = round(song_zero, 3)
        best["cut_start"] = cut

        res["song_zero_abs"] = round(song_zero, 3)
        res["cut_start"] = cut
        best["selected"] = True

        # ---------- ⑥ 置信度 ----------
        second = None
        alive = [e for e in events if not e.get("excluded") and e["idx"] != sel_idx]
        if alive:
            alive.sort(key=lambda e: (e.get("dev") if e.get("dev") is not None else 9e9,
                                      -e["start"]))
            second = alive[0]
        conf, lvl, review, cnotes = _confidence(best, second, ctx, P)
        res.update(confidence=conf, level=lvl, need_review=review, ok=True)
        res["notes"].extend(cnotes)
        _en = best.get("song_end_note") or ""
        if "可能偏早" in _en or "未见停顿" in _en:
            res["notes"].append("演唱结束点：" + _en)

        # ---------- 日志 ----------
        log("%s 候选伴奏事件 %d 个（源 %s）" % (_LOG_TAG, len(events), source))
        for ev in events:
            log("%s   %s %8.2f~%8.2f(%.1fs) music=%.2f voice=%.0fs(%.0f%%) "
                "lyric=%d行/链%d 前置静音%.2fs span=%.1fs%s%s"
                % (_LOG_TAG, "→" if ev["idx"] == sel_idx else " ",
                   ev["start"], ev["end"], ev["duration"], ev["music_conf"],
                   ev.get("voice_s", 0.0), (ev.get("voice_frac") or 0) * 100,
                   ev.get("lyric", {}).get("n", 0), ev.get("lyric", {}).get("chain", 0),
                   ev.get("silence_before", 0.0), ev["span_dur"],
                   (" dev=%+.1f%%" % (ev["dev"] * 100)) if ev.get("dev") is not None else "",
                   ("  排除:%s" % ev["excluded"]) if ev.get("excluded") else ""))
        log("%s 选中第 %d 个事件（%.2f 起）；依据：%s" % (_LOG_TAG, sel_idx + 1, best["start"], why))
        log("%s 正式伴奏起点 %.3f → 切点 %.3f（提前 %.2fs）  置信度 %.2f/%s%s"
            % (_LOG_TAG, song_zero, cut, P["lead"], conf, lvl,
               "  ⚠ 需人工复核" if review else ""))
        for n in res["notes"]:
            log("%s   · %s" % (_LOG_TAG, n))

        if json_path:
            save_json(res, json_path)
        if timeline_out:
            try:
                with open(timeline_out, "w", encoding="utf-8") as f:
                    f.write(format_timeline(res) + "\n")
            except Exception:
                pass
        return res
    except Exception as e:
        res["reason"] = "检测异常：%s" % (str(e) or repr(e))[:200]
        if os.environ.get("SONGCUT_DEBUG") == "1":      # 调试用：带栈
            import traceback
            traceback.print_exc()
        log("%s %s" % (_LOG_TAG, res["reason"]))
        return res


def _extend_head(db10, t10, blk, start, lim, floor, P, x=None, t_off=0.0):
    """从选中事件的起点**向前补回轻声前奏**。

    「伴奏真正起点」往往是渐强/riser 或一段没有低频的引子（钢琴/合成器单音），
    低频判据抓不到，耳朵却听得见。所以从低频起点往回走，只要**还是同一段伴奏**
    就继续。判据分三层：

    ① 数字静音硬停：路上出现 ≤ stop_db（−70dB）的帧 → 播放器在这里被按停过，
       左边的时间轴属于上一次播放，**一律不跨**（实测 12/13《Kiss Me》
       8307.5~8308.0 为 −174/−240dB）。
    ② 句内空档可跨：伴奏引子里本句与下句之间常有 0.3~0.6s 的回落
       （实测同一首 8315.4~8315.9 从 −42dB 落到 −54dB，只有 0.5s）。所以允许
       ≤ head_gap（0.80s）的空档；**不能**用 0.15s——那会把切点卡在引子内部的
       句读上（实测停在 8315.93，真值 8310.90，晚 5.0s）。
    ③ 跨空档要比电平：跨过去之前先看对面那一段的中位电平，与当前段差 ≤ head_sim_db
       才认。她说话是 −70dB 量级、伴奏 −30dB 量级（实测差 40dB），一跨就会露馅；
       有了这条，② 才敢放宽到 0.8s，不会顺着说话一路倒推 12s。

    停止条件（任一）：跨空档 > head_gap、对面电平不可比、对面段长 < head_min_seg、
    碰到数字静音、走满 head_extend。
    """
    thr = max(floor + P["sil_rel_db"], P["sil_db"] - 8.0)
    # 深静音下限固定 −55dB（music_bounds.DEEP_SIL_DB 同口径）。**不能**跟着 floor 漂，
    # 否则压缩得很扁的场次里 −70dB 的停顿会被当成「还有声音」，前扩会一路
    # 穿到上一段试听里（实测把 7824.8 的切点拉回 7814.6）。
    deep = P["sil_db"]
    stop_db = P["stop_db"]
    # ⚠ 「段」必须建在 100ms 平滑包络上：10ms 原始包络里伴奏每 0.2~0.6s 就掉一次
    #   −46dB 的瞬时空隙，段落会被切成几十个碎片，长度判据（head_min_seg）根本
    #   过不了。数字静音仍查**原始**帧，平滑会把它抹淡。
    sm = _smooth(db10, max(1, int(round(0.10 / blk))))
    n = len(db10)
    i_lim = max(0, int(round((lim - t10) / blk)))
    snd = (sm >= thr) & (db10 > deep)
    gap_n = max(1, int(round(P["head_gap"] / blk)))
    min_seg = max(1, int(round(P["head_min_seg"] / blk)))

    i = min(n - 1, int(round((start - t10) / blk)) - 1)
    while i >= i_lim and not snd[i]:
        if db10[i] <= stop_db:            # ① 按停 → 左边不是本次播放
            return round(start, 3)
        i -= 1
    if i < i_lim:
        return round(start, 3)

    cur_end = i
    while True:
        j = cur_end
        while j - 1 >= i_lim and snd[j - 1]:
            j -= 1
        med = float(np.median(sm[j:cur_end + 1]))
        # ③ 先跳过空档（顺带查数字静音），再看对面电平
        k, g, stopped = j - 1, 0, False
        while k >= i_lim and not snd[k]:
            if db10[k] <= stop_db:
                stopped = True
                break
            g += 1
            k -= 1
            if g > gap_n:
                break
        if stopped or g > gap_n or k < i_lim or not snd[k]:
            return round(max(lim, t10 + j * blk), 3)
        p_end = k
        p_beg = k
        while p_beg - 1 >= i_lim and snd[p_beg - 1]:
            p_beg -= 1
        if p_end - p_beg + 1 < min_seg:
            return round(max(lim, t10 + j * blk), 3)
        pmed = float(np.median(sm[p_beg:p_end + 1]))
        if abs(pmed - med) > P["head_sim_db"]:
            return round(max(lim, t10 + j * blk), 3)
        cur_end = p_end


# ================================================================ 可解释性
def format_timeline(res):
    """人能直接读的时间轴：

        试听 A → 讲话 → 试听 B → 正式 C → 前奏 → 正式演唱
    """
    if not res.get("events"):
        return "%s 未检出候选事件：%s" % (_LOG_TAG, res.get("reason") or "?")
    evs = res["events"]
    sel = res.get("selected")
    lines = []
    w = res.get("window") or [0, 0]
    lines.append("%s 检测区间 %.2f ~ %.2f" % (_LOG_TAG, w[0], w[1]))
    if res.get("official_dur"):
        lines.append("            原曲时长 %.1fs" % res["official_dur"])
    for i, ev in enumerate(evs):
        tag = "正式" if i == sel else "试听"
        head = "%s %-4s %8.2f–%8.2f (%6.2fs)" % (
            "▶" if i == sel else " ", "%s%s" % (tag, chr(ord("A") + i) if i < 26 else "?"),
            ev["start"], ev["end"], ev["duration"])
        bits = ["music=%.2f" % ev.get("music_conf", 0.0),
                "voice=%.0fs" % ev.get("voice_s", 0.0),
                "lyric=%d行/链%d" % (ev.get("lyric", {}).get("n", 0),
                                    ev.get("lyric", {}).get("chain", 0))]
        if ev.get("ratio") is not None:
            bits.append("span=%.1fs(%+.1f%%)" % (ev["span_dur"], ev["dev"] * 100))
        if ev.get("head_start") and abs(ev["head_start"] - ev["start"]) >= 0.10:
            bits.append("前奏前扩%.2fs" % (ev["start"] - ev["head_start"]))
        if ev.get("restart_prob") is not None and ev["restart_prob"] >= 0.70:
            bits.append("后续重放同段(%.2f)" % ev["restart_prob"])
        lines.append(head + "  " + " ".join(bits))
        if ev.get("excluded"):
            lines.append("        └ 排除：%s" % ev["excluded"])
        elif i != sel:
            lines.append("        └ 未选中：不是「正好装下一整首歌」的那一次")
    lines.append("切点 %.3fs（正式伴奏起点 %.3fs）  置信度 %.2f/%s%s" % (
        res.get("cut_start") or 0.0, res.get("song_zero_abs") or 0.0,
        res.get("confidence") or 0.0, res.get("level") or "none",
        "  ⚠ 需人工复核" if res.get("need_review") else ""))
    if res.get("reason"):
        lines.append("依据：%s" % res["reason"])
    for n in (res.get("notes") or []):
        lines.append("  · %s" % n)
    return "\n".join(lines)


def _jsonable(o):
    if isinstance(o, dict):
        return {str(k): _jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_jsonable(v) for v in o]
    if isinstance(o, (np.floating, np.integer)):
        return float(o)
    if isinstance(o, np.ndarray):
        return [_jsonable(v) for v in o.tolist()]
    if isinstance(o, float) and (o != o or o in (float("inf"), float("-inf"))):
        return None
    return o


def save_json(res, path):
    try:
        d = os.path.dirname(os.path.abspath(path))
        if d:
            os.makedirs(d, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(json.dumps(_jsonable(res), ensure_ascii=False, indent=1))
        return True
    except Exception:
        return False


# ================================================================ CLI
def _main(argv):
    """单曲调试入口：
        python -m songcut.entry_detector_v3 <录播> <粗起> <粗止> [--lrc 文件] [--srt 文件]
                                           [--dur 秒] [--json out]
    """
    import argparse
    from songcut import config as CFG
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("rough_start", type=float)
    ap.add_argument("rough_end", type=float)
    ap.add_argument("--lrc", default=None)
    ap.add_argument("--srt", default=None)
    ap.add_argument("--dur", type=float, default=None)
    ap.add_argument("--json", default=None)
    ap.add_argument("--back", type=float, default=None)
    a = ap.parse_args(argv)
    lrc = open(a.lrc, encoding="utf-8").read() if a.lrc else ""
    ents = []
    if a.srt:
        txt = open(a.srt, encoding="utf-8-sig").read()
        pat = re.compile(r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*"
                         r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})")
        for m in pat.finditer(txt):
            g = m.groups()
            t0 = int(g[0]) * 3600 + int(g[1]) * 60 + int(g[2]) + int(g[3]) / 1000.0
            t1 = int(g[4]) * 3600 + int(g[5]) * 60 + int(g[6]) + int(g[7]) / 1000.0
            tail = txt[m.end():]
            body = tail.split("\n\n")[0].strip().replace("\n", " ")
            if body:
                ents.append((t0, t1, body))
    ov = {"back": a.back} if a.back else None
    r = detect(CFG.ffmpeg(), a.src, a.rough_start, a.rough_end, lrc_text=lrc,
               srt_entries=ents, official_dur=a.dur, params_override=ov,
               json_path=a.json)
    print(format_timeline(r))
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    import sys
    sys.exit(_main(sys.argv[1:]))
