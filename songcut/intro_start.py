# -*- coding: utf-8 -*-
"""intro_start.py —— 前奏起点定位（原曲对齐法）

【要解决的问题】
「伴奏从哪一秒开始放」是切点唯一正确的锚。历史做法全是**能量/音乐帧启发式**：
find_head 取最早合格音乐帧、head_after_valley 取深静音谷后沿、wave_refine 取
活动沿——在下面这些情形必然错：
  · 先说几句话再放伴奏（说话被当成前奏）→ 切早了
  · 先试唱一句、再重新开始（伪起点）      → 切早了
  · 直接以人声开场（前奏极短）           → 切晚了，第一句被吃掉
实测 2026-11-28《さよならミッドナイト》：把切点当成「第一句人声」→ 前奏 + 第
一句全丢，观众听到的是「一上来就从第二句唱」，片头还少了 7s 音乐。

【开源界的标准解法】
伴奏是直接播放的原曲文件，两者**同源**，所以这本质是「两个录音求时间偏移」：
  · audalign  https://github.com/benfmiller/audalign  （音频指纹 + 互相关，MIT）
  · librosa   chroma_cens + 互相关 / DTW
  · dejavu    https://github.com/worldveil/dejavu     （指纹识别）
它们都不问「这段能量像不像音乐」，只问「这段等于原曲的第几秒」。本模块用同一
原理，但不引入新依赖（librosa 项目已在用），并针对直播场景做四处加固：

  ① 12 移调搜索：主播常常升/降调唱（实测本首 +2 半音），chroma 不搜移调就
     只能得到 0.15 的噪声相关（旧实现因此把整条 DTW 校验判成不合格）。
  ② 全曲窗口：窗口必须覆盖整首歌。只用 100s 窗去匹 60/150/240s 处的参考片段
     等于拿不存在的音频求相关（实测给出四个互相矛盾 138s 的偏移）。
  ③ 能量级精修：chroma 帧长 ~0.4s，整体滞后；最后用 0.05s 能量包络找「静音谷
     → 骤升」的真实起音帧，切点落在谷底，不会切在字上。
  ④ 全曲残差复核：锚定后逐段回查，偏差必须全片 ≤0.35s。重复副歌会给出自洽的
     假峰（邻域法看不出），只有跨全曲的残差曲线能暴露。

【返回口径】
intro_abs = 原曲「有声起点(ref_head)」在**录播绝对时间轴**上的时刻，
           即她按下播放、伴奏真正出声的那一帧。
"""
import numpy as np

SR = 22050
HOP = 256

# 判定门槛
GATE_AGREE = 0.35        # 全曲残差：中位绝对偏差上限（秒）
GATE_SCORE = 0.30        # 归一化相关峰值下限
GATE_ROT_RATIO = 1.15    # 最佳移调 / 次佳移调：区分「真匹配」与「碰巧同和弦」
INTRO_LEAD = 0.06        # 切点放在起音前方的提前量（落进静音谷，不切字）


# ================================================================ 音频
def _ffmpeg_audio(ffmpeg, src, start=None, dur=None, sr=SR):
    """ffmpeg 直出单声道 float32（不落盘解析 wav）。"""
    import subprocess
    cmd = [ffmpeg, "-v", "error", "-nostdin"]
    if start is not None:
        cmd += ["-ss", "%.3f" % float(start)]
    if dur is not None:
        cmd += ["-t", "%.3f" % float(dur)]
    cmd += ["-i", src, "-map", "0:a:0", "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"]
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode != 0:
        raise RuntimeError("ffmpeg 解码失败: %s"
                           % p.stderr.decode("utf-8", "ignore")[:200])
    y = np.frombuffer(p.stdout, dtype="<f4").astype(np.float32)
    if y.size == 0:
        raise RuntimeError("解码得到空音频")
    return y


def load_ref(path, ffmpeg="ffmpeg"):
    return _ffmpeg_audio(ffmpeg, path, None, None, SR)


def ref_head(y, sr=SR, blk=0.05, thr=-55.0, min_run=0.30):
    """原曲文件有声起点（秒）：跳过网易云文件常见的 1~2s 数字零前导。

    判据是 −55dB 且连续 0.30s，避免个别爆点把 head 拉到 0。
    """
    h = max(1, int(blk * sr))
    n = len(y) // h
    if n <= 0:
        return 0.0
    lv = np.array([
        20 * np.log10(max(float(np.sqrt(np.mean(y[i * h:(i + 1) * h] ** 2))), 1e-10))
        for i in range(n)
    ])
    on = (lv > thr).astype(np.int8)
    run = max(1, int(round(min_run / blk)))
    if on.size >= run:
        k = np.convolve(on, np.ones(run, dtype=np.int8), "valid")
        idx = np.where(k >= run)[0]
        if idx.size:
            return float(idx[0] * blk)
    idx = np.where(on)[0]
    return float(idx[0] * blk) if idx.size else 0.0


def _env_db(y, sr=SR, blk=0.05):
    h = max(1, int(blk * sr))
    n = len(y) // h
    return np.array([
        20 * np.log10(max(float(np.sqrt(np.mean(y[i * h:(i + 1) * h] ** 2))), 1e-10))
        for i in range(n)
    ])


# ================================================================ 特征
def chroma(y, sr=SR, hop=HOP):
    """chroma-CENS：对响度/音色/混响稳健，帧间可做余弦相关。返回 (T,12) float32。"""
    import librosa
    C = librosa.feature.chroma_cens(y=np.asarray(y, dtype=np.float32), sr=sr,
                                    hop_length=hop)
    C = np.ascontiguousarray(C.T.astype(np.float32))
    C -= C.mean(axis=1, keepdims=True)
    C /= (np.linalg.norm(C, axis=1, keepdims=True) + 1e-9)
    return C


def _slide_sim(long_c, seg_c):
    """seg_c 在 long_c 上逐帧滑动的余弦相似度。

    返回 sim[k] = mean_t dot(long_c[k+t], seg_c[t])，长度 len(long)-len(seg)+1。

    ⚠ 必须走 FFT：`np.correlate` 默认直接卷积，全曲长度（3 万帧 × 3 万帧 × 12 维）
      是上百亿次乘加，实测直接把进程拖死（SIGTERM）。fftconvolve 等价且 O(N log N)。
    """
    from scipy.signal import fftconvolve
    m = long_c.shape[0] - seg_c.shape[0] + 1
    if m <= 0:
        return np.zeros(0, dtype=np.float32)
    acc = np.zeros(m, dtype=np.float64)
    for d in range(long_c.shape[1]):
        acc += fftconvolve(long_c[:, d].astype(np.float64),
                           seg_c[::-1, d].astype(np.float64), mode="valid")
    return (acc / max(1, seg_c.shape[0])).astype(np.float32)


# ================================================================ 前奏回溯
INTRO_EXTRA_MAX = 30.0    # 锚点之前最多回看多少秒找「多出来的前奏」
QUIET_DB = -58.0          # 「断流/静音」判据（低于它才算真的没声音）
SOUND_DB = -52.0          # 之后必须稳定高于它，才算「伴奏起来了」
INTRO_MIN_EXTRA = 0.30    # 额外前奏短于这个就当没有（避免把起音前的气口当前奏）


def _bands_db_lo(y, sr=SR, blk=0.05):
    """逐块返回 (dB, 200Hz 以下能量占比)。

    低频占比是区分「伴奏」与「她说话」的廉价判据：说话 95% 在 200~2k，
    伴奏的贝斯/底鼓 95% 在 200Hz 以下（RULES §156 同口径）。
    """
    h = max(1, int(blk * sr))
    n = len(y) // h
    db = np.empty(n, dtype=np.float32)
    lo = np.empty(n, dtype=np.float32)
    win = np.hanning(h)
    for i in range(n):
        seg = y[i * h:(i + 1) * h]
        rms = float(np.sqrt(np.mean(seg ** 2)))
        db[i] = 20 * np.log10(rms) if rms > 0 else -200.0
        sp = np.abs(np.fft.rfft(seg * win)) ** 2
        f = np.fft.rfftfreq(h, 1.0 / sr)
        tot = float(sp.sum()) + 1e-20
        lo[i] = float(sp[f < 200].sum()) / tot
    return db, lo


def find_intro_head(ffmpeg, src, anchor_abs, max_back=INTRO_EXTRA_MAX, sr=SR):
    """在「歌曲零点」之前找回被切掉的伴奏前奏。

    背景（2026-11-29《さよならミッドナイト》实测，第三次返工）：
      她唱的是**伴奏版**，前奏比原唱版多 6.4s。chroma 全曲对齐把零点锚在
      「主歌进入」处（那里相似度峰值最高），多出来的前奏全在锚点之前，
      于是切点落在锚点上 → 成片一上来就唱，前奏整段丢失。

    这里从锚点向回找「近静音 → 持续有声」的边界，取**最靠后**（离锚点最近）
    的那个，并用低频占比确认那段是伴奏而不是她在说话。

    返回 (t_head, info)；找不到返回 (None, info)。
    """
    info = {}
    try:
        a0 = max(0.0, anchor_abs - max_back)
        need = anchor_abs - a0 + 1.0
        y = _ffmpeg_audio(ffmpeg, src, a0, need, sr)
        if len(y) < sr * 1.5:
            info["reason"] = "回溯窗口过短"
            return None, info
        db, lo = _bands_db_lo(y, sr, 0.05)
        ia = min(int(round((anchor_abs - a0) / 0.05)), db.size - 1)
        quiet_n, sustain_n = 7, 24          # 0.35s 静音 / 1.2s 持续有声
        head = None
        for j in range(quiet_n + 1, ia):
            if float(np.median(db[j - quiet_n:j])) > QUIET_DB:
                continue
            post = db[j:j + sustain_n]
            if post.size < int(sustain_n * 0.6):
                continue
            if float(np.percentile(post, 25)) < SOUND_DB:
                continue
            head = j                       # 保留最靠后的一个
        if head is None:
            info["reason"] = "锚点前无「静音→持续有声」边界"
            return None, info
        seg_lo = lo[head:ia]
        frac = float(np.mean(seg_lo > 0.5)) if seg_lo.size else 0.0
        info["lo_frac"] = round(frac, 3)
        if frac < 0.55:
            info["reason"] = "锚点前是说话段（低频占比 %.2f），不当前奏" % frac
            return None, info
        t_head = a0 + head * 0.05
        info["extra"] = round(anchor_abs - t_head, 3)
        return t_head, info
    except Exception as e:
        info["reason"] = str(e)[:120]
        return None, info


# ================================================================ 主流程
def detect(ffmpeg, src, ref_path, rough_start, song_dur=None,
           back=40.0, fwd=60.0, log=print):
    """定位前奏起点（伴奏真正出声的那一帧）。

    参数
      rough_start  粗切点（SRT/LLM 给的演唱起点），只需在真值 ±(back) 内。
      song_dur     原曲有声时长（秒）。给了就把搜索窗拉到覆盖整首歌——
                   **这是正确性的前提**：窗口不覆盖整曲时，中后段参考片段
                   会匹到窗口里的任意相近段，给出完全自相矛盾的结果。
      back/fwd     窗口在 rough_start 前后额外留白。

    返回 dict(ok, intro_abs, rot, score, offsets, residual_med, notes, ...)
    """
    out = dict(ok=False, intro_abs=None, rot=0, score=0.0, offsets=[],
               residual_med=None, notes=[])
    try:
        yr = load_ref(ref_path, ffmpeg)
        h = ref_head(yr)
        music = yr[int(round(h * SR)):]
        music_len = len(music) / float(SR)
        out.update(ref_head=round(h, 3), ref_music=round(music_len, 3))

        if song_dur is None or song_dur <= 0:
            song_dur = music_len
        need = float(song_dur) + fwd
        t0 = max(0.0, rough_start - back)
        live = _ffmpeg_audio(ffmpeg, src, t0, need, SR)
        out["live_win"] = [round(t0, 3), round(t0 + len(live) / float(SR), 3)]
        if len(live) / float(SR) < 0.6 * float(song_dur):
            out["notes"].append(
                "录播窗口只有 %.1fs，短于原曲 %.1fs —— 无法做全曲对齐"
                % (len(live) / float(SR), song_dur))
            return out

        Cr = chroma(music)
        Cl = chroma(live)
        out.update(ref_frames=int(Cr.shape[0]), live_frames=int(Cl.shape[0]))

        # ① 12 移调全局扫描（整首歌作为一段，序列唯一，不会匹到重复副歌）
        peaks = []
        for rot in range(12):
            s = _slide_sim(Cl, np.roll(Cr, rot, axis=1))
            if s.size == 0:
                continue
            k = int(np.argmax(s))
            peaks.append((float(s[k]), rot, k))
        if not peaks:
            out["notes"].append("滑窗无结果（参考曲或录播窗过短）")
            return out
        peaks.sort(reverse=True)
        best_v, best_rot, best_k = peaks[0]
        second = peaks[1][0] if len(peaks) > 1 else 0.0
        out.update(rot=best_rot, score=round(best_v, 4),
                   rot_ratio=round(best_v / (second + 1e-9), 3),
                   rot_rank=[(round(v, 4), r) for v, r, _ in peaks[:3]],
                   intro_coarse=round(t0 + best_k * HOP / float(SR), 3))
        if best_v < GATE_SCORE:
            out["notes"].append("相关峰值过低（%.3f < %.2f）：原曲与直播伴奏不同源"
                                % (best_v, GATE_SCORE))
            return out
        if best_v / (second + 1e-9) < GATE_ROT_RATIO:
            out["notes"].append("最佳移调优势不足（%.2f× < %.2f×）：移调判定不可靠"
                                % (best_v / (second + 1e-9), GATE_ROT_RATIO))
            return out

        coarse = out["intro_coarse"]

        # ② 全曲残差复核：逐段回查，偏差必须全片一致
        offs = []
        for a in range(0, int(song_dur) - 12, max(20, int(song_dur / 12))):
            seg = np.roll(Cr[int(a * SR / HOP):int((a + 12) * SR / HOP)],
                          best_rot, axis=1)
            if seg.shape[0] < 4:
                continue
            lo = int((coarse + a - t0 - 4.0) * SR / HOP)
            hi = int((coarse + a - t0 + 4.0) * SR / HOP)
            lim = max(0, Cl.shape[0] - seg.shape[0])
            lo, hi = max(0, min(lo, lim)), max(0, min(hi, lim))
            if hi <= lo:
                continue
            sub = Cl[lo:hi + seg.shape[0] - 1]
            s = _slide_sim(sub, seg)
            if s.size == 0:
                continue
            k = int(np.argmax(s))
            if float(s[k]) < 0.35:            # 低相似度段不参与统计（局部搜索会打滑）
                continue
            offs.append(t0 + (lo + k) * HOP / float(SR) - a)
        if len(offs) >= 4:
            med = float(np.median(offs))
            dev = [abs(o - med) for o in offs]
            out.update(offsets=[round(o, 3) for o in offs],
                       residual_med=round(float(np.median(dev)), 3),
                       residual_max=round(float(np.max(dev)), 3))
            if float(np.median(dev)) > GATE_AGREE:
                out["notes"].append("全曲残差过大（中位 %.2fs > %.2fs）：中途有跳段/"
                                    "放的不是同版本" % (float(np.median(dev)), GATE_AGREE))
                return out
            coarse = med
        # 残差点不足时（短歌/大量静音）退回全局峰，但记一笔
        elif len(offs) == 0:
            out["notes"].append("残差点不足，仅用全局峰定位（可信度下降）")

        # ③ 能量级精修：找「静音谷 → 骤升」的真实起音帧
        pre, post = 2.5, 2.0
        a0 = max(0.0, coarse - pre)
        win = _ffmpeg_audio(ffmpeg, src, a0, pre + post, SR)
        db = _env_db(win, SR, 0.05)
        if db.size > 8:
            i0 = int(pre / 0.05)
            lo = max(1, i0 - 24)
            hi = min(db.size - 1, i0 + 24)
            # 起音 = 窗口内最大「本块 − 前 3 块中位数」跳变
            rise, idx = -1e9, i0
            for i in range(lo, hi):
                base = float(np.median(db[max(0, i - 3):i + 1]))
                r = float(db[i] - base)
                if r > rise:
                    rise, idx = r, i
            # 从起音点向前走到谷底（连续下行），切点落在谷里
            j = idx
            while j > lo + 1 and db[j - 1] <= db[j] + 0.5:
                j -= 1
            t_rise = a0 + idx * 0.05
            t_valley = a0 + j * 0.05
            out.update(rise_db=round(rise, 1), onset_env=round(t_rise, 3),
                       valley=round(t_valley, 3))
            # 起音不该离 chroma 锚太远（否则说明残差被某段带跑）
            if abs(t_rise - coarse) > 1.2:
                out["notes"].append(
                    "能量起音(%.2f) 与 chroma 锚(%.2f) 相差过大，取 chroma 锚"
                    % (t_rise, coarse))
            else:
                coarse = t_rise

        out["intro_abs"] = round(coarse, 3)
        # ④ 前奏回溯：choroma 锚点 = 「原曲有声起点」，但伴奏版前奏可能更长。
        #    锚点之前若有「静音/断流 → 持续伴奏」，那段就是被切掉的前奏。
        t_head, hinfo = find_intro_head(ffmpeg, src, coarse)
        if t_head is not None and (coarse - t_head) >= INTRO_MIN_EXTRA:
            out["intro_head"] = round(t_head, 3)
            out["extra_intro"] = round(coarse - t_head, 3)
            out["lo_frac"] = hinfo.get("lo_frac")
            cut = t_head
        else:
            if hinfo.get("reason"):
                out["notes"].append("前奏回溯: " + hinfo["reason"])
            cut = coarse
        out["cut_start"] = round(max(0.0, cut - INTRO_LEAD), 3)
        out["ok"] = True
        return out
    except Exception as e:
        out["notes"].append("定位异常: %s" % (str(e) or repr(e))[:200])
        return out


# ================================================================ 轴
def _fmt(t):
    t = max(0.0, float(t))
    return "[%02d:%06.3f]" % (int(t // 60), t % 60)


def build_axis(lrc_text, intro_abs, cut_start, head_pad=0.0):
    """由「歌曲零点」直接生成成片轴。

    口径（与 DTW 路径一致）：LRC 时间戳是**歌曲时间**，t=0 即原曲有声起点，
    也就是 intro_abs。所以

        成片时刻 = intro_abs + t_lrc − cut_start + head_pad
                 = t_lrc + (起音提前量) + head_pad

    ⚠ 不要再用 `t_lrc − ref_head`：ref_head 是**参考文件**的静音前导（网易云
      常带 1~2s 数字零），LRC 的时间基不含它，减掉会让整轴早 1~2s。

    保留逐字时间戳（<mm:ss.xx>），一并平移。
    """
    import re
    base = intro_abs - cut_start + head_pad
    out = []
    for ln in (lrc_text or "").splitlines():
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        m = re.match(r"\[(\d{1,3}):(\d{1,2}(?:\.\d+)?)\](.*)$", s)
        if not m:
            out.append(s)
            continue
        t = int(m.group(1)) * 60 + float(m.group(2))
        body = m.group(3)

        def _shift(mm):
            v = int(mm.group(1)) * 60 + float(mm.group(2)) + base
            v = max(0.0, v)
            return "<%02d:%06.3f>" % (int(v // 60), v % 60)

        body = re.sub(r"<(\d{1,3}):(\d{1,2}(?:\.\d+)?)>", _shift, body)
        out.append(_fmt(t + base) + body)
    return "\n".join(out) + "\n" if out else None


def refine_axis(ffmpeg, src, ref_path, axis_text, cut_start, intro_abs, rot=0,
                window=6.0, seg_len=8.0, min_sim=0.45, gate=0.60, tol=0.50,
                log=print):
    """逐行实测校正：常数偏移吃不掉「中途跳段 / 局部改唱」。

    场景（2026-11-28《さよならミッドナイト》实测）：她在尾段把伴奏跳过了 3.1s，
    之后三行歌词整体早 3.1s。只看全曲中位残差（0.05s）完全正常，因为只有末三行错。

    做法：每行按名义时刻在录播里反查（移调 chroma，±window），得实测偏差 dev_i。

    ⚠ 单行偏差不可信：重复句（同一句唱两遍）会让局部搜索跳到另一遍，偏差自洽
      且邻域一致——单看一行分不出「真跳段」和「打滑」。所以只采信**连续 ≥2 行
      彼此一致**（±tol）且 |dev|>gate 的段；没有实测的行沿用前一段的偏移
      （跳段是阶跃，会一直延续到下一个阶跃）。

    返回 (new_text, report)。report 含每行 dev/sim/是否采信，便于复核。
    """
    import re
    base = float(intro_abs) - float(cut_start)
    rows = []
    for ln in (axis_text or "").splitlines():
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        m = re.match(r"\[(\d{1,3}):(\d{1,2}(?:\.\d+)?)\](.*)$", s)
        if m:
            rows.append([int(m.group(1)) * 60 + float(m.group(2)), m.group(3)])
        else:
            rows.append([None, s])
    idx = [i for i, r in enumerate(rows) if r[0] is not None]
    if len(idx) < 4:
        return axis_text, dict(ok=False, reason="有效行不足")

    yr = load_ref(ref_path, ffmpeg)
    h = ref_head(yr)
    Cr = chroma(yr[int(round(h * SR)):])
    t_last = max(rows[i][0] for i in idx)
    live = _ffmpeg_audio(ffmpeg, src, cut_start, t_last + 20.0, SR)
    Cl = chroma(live)

    devs, sims = {}, {}

    def _measure(i, slen, win):
        t_vid = rows[i][0]
        a = max(0.0, t_vid - base)
        seg = np.roll(Cr[int(a * SR / HOP):int((a + slen) * SR / HOP)], rot, axis=1)
        if seg.shape[0] < 6:
            return None, 0.0
        lo = int(max(0.0, t_vid - win) * SR / HOP)
        hi = int((t_vid + win) * SR / HOP)
        lim = max(0, Cl.shape[0] - seg.shape[0])
        lo, hi = max(0, min(lo, lim)), max(0, min(hi, lim))
        if hi <= lo:
            return None, 0.0
        s = _slide_sim(Cl[lo:hi + seg.shape[0] - 1], seg)
        if not s.size:
            return None, 0.0
        k = int(np.argmax(s))
        return (lo + k) * HOP / float(SR) - t_vid, float(s[k])

    for i in idx:
        d, sv = _measure(i, seg_len, window)
        if d is not None:
            devs[i] = d
            sims[i] = sv

    def _group():
        steps, run = [], []
        for i in idx:
            d = devs.get(i)
            if d is not None and sims.get(i, 0.0) >= min_sim and abs(d) > gate:
                if run and abs(d - devs[run[-1]]) <= tol:
                    run.append(i)
                else:
                    if len(run) >= 2:
                        steps.append((run[0], run[-1],
                                      float(np.median([devs[j] for j in run]))))
                    run = [i]
            else:
                if len(run) >= 2:
                    steps.append((run[0], run[-1],
                                  float(np.median([devs[j] for j in run]))))
                run = []
        if len(run) >= 2:
            steps.append((run[0], run[-1], float(np.median([devs[j] for j in run]))))
        return steps

    steps = _group()
    # 二次测量：有「大偏移」却没形成一致段的行 —— 短片段在重复句上配到了另一遍。
    # 换成接近两倍的参考片段（序列更唯一）重测，才能把「真跳段」和「打滑」分开。
    covered = set()
    for (a, b, _v) in steps:
        covered.update(i for i in idx if a <= i <= b)
    unresolved = [i for i in idx
                  if i not in covered and devs.get(i) is not None
                  and abs(devs[i]) > gate]
    if unresolved and len(unresolved) <= max(6, len(idx) // 4):
        improved = 0
        for i in unresolved:
            d, sv = _measure(i, seg_len * 1.9, window * 1.6)
            if d is None or sv < min_sim:
                continue
            if abs(d) < gate or abs(d - devs[i]) > 0.3:
                devs[i] = d
                sims[i] = sv
                improved += 1
        if improved:
            steps = _group()

    offs = {i: 0.0 for i in idx}
    for (a, b, v) in steps:
        for i in idx:
            if i >= a:
                offs[i] = v
    applied = sum(1 for i in idx if abs(offs[i]) > 1e-6)

    out, prev = [], -1.0
    for i, (t, body) in enumerate(rows):
        if t is None:
            out.append(body)
            continue
        d = offs.get(i, 0.0)
        tn = max(0.0, t + d)
        if tn <= prev:
            tn = prev + 0.25
        setv = tn - t

        def _sh(mm):
            v = max(0.0, int(mm.group(1)) * 60 + float(mm.group(2)) + setv)
            return "<%02d:%06.3f>" % (int(v // 60), v % 60)

        body = re.sub(r"<(\d{1,3}):(\d{1,2}(?:\.\d+)?)>", _sh, body)
        out.append(_fmt(tn) + body)
        prev = tn

    rep = dict(ok=True, n=len(idx), applied=applied, steps=steps,
               devs={i: round(devs[i], 3) for i in devs},
               low_sim=[i for i in idx if sims.get(i, 0.0) < min_sim])
    return "\n".join(out) + "\n", rep


def axis_check(ffmpeg, src, ref_path, axis_text, cut_start, intro_abs=None, rot=0,
               nominal=None, sample=14, log=print):
    """轴体检：逐行用 chroma 在录播里反查实际位置，给出偏差分布。

    这是唯一能证明「歌词和画面同步」的自证手段——比看抽帧强，因为它在全曲
    范围做数值比对。

    参数
      axis_text  待检的轴（成片相对 cut_start 的时间）
      nominal    每行对应的**官方歌曲时间**（拍平好的 float 列表）。轴经过逐行
                 校正后不再是常数偏移，必须用官方时间取参考片段、用轴时间当
                 搜索中心，否则会把「校正过」的行误判成错位。

    返回 dict(ok, n, med, med_abs, p90, worst, rows)。
    """
    try:
        import re
        yr = load_ref(ref_path, ffmpeg)
        h = ref_head(yr)
        Cr = chroma(yr[int(round(h * SR)):])
        rows = []
        for ln in axis_text.splitlines():
            m = re.match(r"\[(\d{1,3}):(\d{1,2}(?:\.\d+)?)\](.*)$", ln.strip())
            if m:
                rows.append((int(m.group(1)) * 60 + float(m.group(2)), m.group(3)))
        if not rows:
            return dict(ok=False, reason="轴为空")
        base = (float(intro_abs) - float(cut_start)) if intro_abs is not None else 0.0
        if not nominal or len(nominal) != len(rows):
            nominal = [max(0.0, t - base) for t, _ in rows]
        dur = max(t for t, _ in rows) + 20.0
        live = _ffmpeg_audio(ffmpeg, src, cut_start, dur, SR)
        Cl = chroma(live)
        idxs = np.linspace(0, len(rows) - 2, min(sample, len(rows) - 1)).astype(int)
        devs = []
        for i in idxs:
            t_vid = rows[i][0]
            t_song = max(0.0, float(nominal[i]))
            seg = np.roll(Cr[int(t_song * SR / HOP):int((t_song + 10) * SR / HOP)],
                          rot, axis=1)
            if seg.shape[0] < 8:
                continue
            lo = int(max(0.0, (t_vid - 6.0)) * SR / HOP)
            hi = int((t_vid + 6.0) * SR / HOP)
            lim = max(0, Cl.shape[0] - seg.shape[0])
            lo, hi = max(0, min(lo, lim)), max(0, min(hi, lim))
            if hi <= lo:
                continue
            s = _slide_sim(Cl[lo:hi + seg.shape[0] - 1], seg)
            if s.size == 0:
                continue
            k = int(np.argmax(s))
            t_live = (lo + k) * HOP / float(SR)
            devs.append((t_live - t_vid, float(s[k])))
        if len(devs) < 4:
            return dict(ok=False, reason="有效行不足（%d）" % len(devs))
        d = np.array([x[0] for x in devs])
        ad = np.abs(d)
        res = dict(ok=float(np.median(ad)) <= 0.6, n=len(devs),
                   med=round(float(np.median(d)), 3),
                   med_abs=round(float(np.median(ad)), 3),
                   p90=round(float(np.percentile(ad, 90)), 3),
                   worst=round(float(np.max(ad)), 3),
                   sim=round(float(np.mean([x[1] for x in devs])), 3))
        return res
    except Exception as e:
        return dict(ok=False, reason=str(e)[:160])
