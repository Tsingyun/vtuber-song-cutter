# -*- coding: utf-8 -*-
"""char_align.py —— 字符级强制对齐（Paraformer 逐字时间戳 → 每行真实起唱时刻）。

为什么需要它（2026-11-24 事故）：
《小跳蛙》《快乐的扑满》两首清唱，走「VAD 乐句段 + 段内按原曲节奏铺开」的分段
对齐。该通路有一条隐含假设——**段起点 = 段内第一行的起唱时刻**。这次两首的
第一个 VAD 段都吞进了 8~16 秒的无声/噪声前导（实测《小跳蛙》段 0 = 0.92~15.68s），
于是第 1、2 行被钉在 1.0s，而真实起唱在 9.5s —— 用户看到的就是「还没开始唱，
歌词已经滚到第二句」。整首的其余行也跟着这套锚点整体偏移。

本模块不再假设任何「段起点」，改为取模型自己的逐字时间：
  · Paraformer（关掉内置 VAD，直接喂短段）→ text + 每字 [start_ms, end_ms]
  · 歌词字串 vs ASR 字串做 LCS（difflib），得到每个命中字的绝对时刻
  · 每行取「该行第一个命中字」的时刻（行首字误识时按字距回推）
  · 锚点过离群检测（与邻域趋势偏差 > OUTLIER_S 视为重复段的误匹配）
  · 剩余行在锚点间按**原曲相对位置**插值

实测（11/22《小跳蛙》）：32 行命中 20 行，锚点相对原曲时间的偏移稳定在
−4.93~−5.14s（散布 0.2s），而旧通路第 1 行偏 −8.5s、第 2 行 −5.3s。
"""
import difflib
import io
import json
import os
import re
import subprocess
import sys

import numpy as np

from songcut import memo

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
from songcut import config as CFG      # noqa: E402

FFMPEG = CFG.ffmpeg()
PAD = 0.45          # 段前缓冲（与 ctc_align 一致，覆盖咬字前沿）
PAD_TAIL = 0.45
MIN_SEG = 1.2       # 忽略过短乐句
CHAR_SEC = 0.22     # 行首字未命中时，按平均字距回推
OUTLIER_S = 4.0     # 与邻域趋势偏差超过此值 → 判为重复段误匹配
WINDOW_S = 7.0      # 第二轮局部匹配的搜索半径（相对「原曲时间 + 全局偏移」）

_pf = None


def _log(*a):
    print(*a)


def _get_paraformer():
    """Paraformer 关掉内置 VAD/标点：必须保留被 SenseVoice 丢掉的清唱段。"""
    global _pf
    if _pf is not None:
        return _pf
    from funasr import AutoModel
    _pf = AutoModel(model="paraformer-zh", vad_model=None, punc_model=None,
                    device="cuda:0", disable_update=True,
                    disable_pbar=True, disable_log=True)
    return _pf


def _audio_tag(mp3_path):
    """切片缓存目录名：文件名 + 音频体积/修改时间。

    ⚠ 现管线已**不再落盘切片**（`timed_chars` / `slide_verify` 改成内存切片），
      本函数只为 `archive/` 下的一次性脚本保留；新代码请用 `_audio_fp`
      （内容指纹，重渲不变、切点一动就失效）。

    ⚠ 只用文件名会在「同一天改了切点、成品同名重出」时命中**上一轮的**滑窗/逐字
      缓存：新音频没被识别，QC 却拿旧音频的识别结果给新片打分。
      2026-11-27《五块钱的伞》切点后移 0.87s 复渲，滑窗立刻报「中位 +1.23s」假
      BLOCK（旧版真值 +0.36s），偏差恰好等于切点位移 —— 就是缓存没失效。
      带上 st_size + mtime 后，重新产出音频必然换目录。
    """
    base = re.sub(r"[^\w.-]+", "_", os.path.basename(mp3_path))[:50]
    try:
        st = os.stat(mp3_path)
        return "%s_%d_%d" % (base, st.st_size, int(st.st_mtime))
    except OSError:
        return base


def timed_chars(mp3_path, workdir, merge_gap=0.18, min_run=0.6, log=_log):
    """成片音频 → [(time_s, ch)]，时间相对 mp3 起点；按 VAD 细乐句分段识别。

    返回 None 表示模型/音频不可用（上游应降级到别的通路）。

    ⚠ 切片**不落盘**：原先每段 `ffmpeg -ss ... -t ... -i mp3 segNNN.wav` 一次
    （一首歌 56~62 次），再让 FunASR 用 ffmpeg 把 wav 读回来一次 —— 两遍都是纯
    进程启动开销。现在整段解码一次、内存切片直接喂模型（实测 text / timestamp
    与传文件逐字节一致，见 _tmp/exp_asr_ts.py）。
    """
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import vocal_activity as VA

    if not os.path.exists(mp3_path):
        return None
    # 跨进程结果缓存：逐字识别是纯函数（同一份 mp3 + 同一组参数 → 同一串字），
    # 但一次约 10~15s。改布局重渲这首歌时音频内容一个字都没变，重算纯浪费。
    _ck = None
    _fp = memo.content_key(mp3_path)
    if _fp:
        _ck = memo.make_key(sys.modules[__name__],
                            [_fp, "%.3f" % merge_gap, "%.3f" % min_run])
        _d = memo.load("chars", _ck)
        if isinstance(_d, list) and _d:
            log("  字符级识别: 复用上次结果（%d 字，输入未变）" % len(_d))
            return [(float(_t), str(_c)) for _t, _c in _d]
    x = VA.load_audio(mp3_path)
    if x is None or len(x) == 0:
        return None
    total = len(x) / VA.SR
    try:
        runs = VA.runs_of(mp3_path, merge_gap=merge_gap, min_run=min_run)
    except Exception as e:
        log("  ⚠ 乐句检测失败（%s）" % e)
        return None
    runs = [(s, e) for (s, e) in runs if e - s >= MIN_SEG]
    if not runs:
        return None
    try:
        model = _get_paraformer()
    except Exception as e:
        log("  ⚠ Paraformer 不可用（%s）" % e)
        return None

    x16 = VA.load_audio(mp3_path, sr=16000)
    chars, nseg, nfail = [], 0, 0
    for k, (s, e) in enumerate(runs):
        a, b = max(0.0, s - PAD), min(total, e + PAD_TAIL)
        i0, i1 = max(0, int(round(a * 16000))), min(len(x16), int(round(b * 16000)))
        if i1 - i0 < 160:
            nfail += 1
            continue
        seg = np.ascontiguousarray(x16[i0:i1], dtype=np.float32)
        try:
            r = model.generate(input=seg, output_timestamp=True, batch_size_s=60)
        except Exception:
            nfail += 1
            continue
        if not r:
            nfail += 1
            continue
        nseg += 1
        txt = (r[0].get("text") or "").replace(" ", "")
        ts = r[0].get("timestamp") or []
        for ch, pair in zip(txt, ts):
            try:
                chars.append((a + float(pair[0]) / 1000.0, ch))
            except (IndexError, TypeError, ValueError):
                break
    log("  字符级识别: %d 段（失败 %d）→ %d 字，覆盖 %.1f~%.1fs"
        % (nseg, nfail, len(chars),
           chars[0][0] if chars else -1, chars[-1][0] if chars else -1))
    if chars and _ck:
        memo.save("chars", _ck, [[float(_t), str(_c)] for _t, _c in chars])
    return chars or None


def _parse_lrc(lrc):
    """按行顺序返回 [(原时间, 文本)]。**保留空文本行**：渲染时每一条时间标签都
    占一行，若这里丢掉「只有时间、没有文字」的行，_rewrite 的行号就会和原文错位，
    后面的歌词会整体串行。"""
    rows = []
    for line in (lrc or "").splitlines():
        m = re.search(r"\[(\d{1,3}):(\d{2}(?:[.:]\d{1,3})?)\]", line)
        if not m:
            continue
        t = int(m.group(1)) * 60 + float(m.group(2).replace(":", "."))
        txt = re.sub(r"<[^>]*>", "", re.sub(r"\[[^\]]*\]", "", line)).strip()
        rows.append((t, txt))
    return rows


def _cjk(t):
    return "".join(ch for ch in str(t) if "\u4e00" <= ch <= "\u9fff")


def _lcs(a, b):
    if not a or not b:
        return 0
    prev = [0] * (len(b) + 1)
    for ca in a:
        cur = [0]
        for j, cb in enumerate(b):
            cur.append(prev[j] + 1 if ca == cb else max(prev[j + 1], cur[j]))
        prev = cur
    return prev[-1]


def _score(a, b):
    a, b = _cjk(a), _cjk(b)
    if len(a) < 2 or len(b) < 1:
        return 0.0
    return _lcs(a, b) / float(min(len(a), len(b)))


def _lcs_hits(rows, chars):
    """全局 LCS → {行号: (时刻, 命中字数)}。"""
    L, idx_of = [], []
    for i, (_t, txt) in enumerate(rows):
        for ch in txt:
            if "\u4e00" <= ch <= "\u9fff":
                L.append(ch)
                idx_of.append(i)
    A = [c for _t, c in chars]
    if not L or not A:
        return {}
    sm = difflib.SequenceMatcher(None, "".join(L), "".join(A), autojunk=False)
    per_line = {}
    for blk in sm.get_matching_blocks():
        for j in range(blk.size):
            li = idx_of[blk.a + j]
            per_line.setdefault(li, []).append((blk.a + j, chars[blk.b + j][0]))
    anchors = {}
    for li, hs in per_line.items():
        hs.sort()
        off, t = hs[0]
        nth = sum(1 for q in idx_of[:off] if q == li)     # 行内第几个字
        anchors[li] = (t - CHAR_SEC * nth, len(hs))
    return anchors


def _robust_offset(anchors, rows):
    """锚点偏差的中位数 / MAD。MAD 小 = 全曲速度恒定，可用「单一全局偏移」判据。"""
    ds = sorted(anchors[li][0] - rows[li][0] for li in anchors)
    n = len(ds)
    if n < 5:
        return None, None
    med = ds[n // 2] if n % 2 else 0.5 * (ds[n // 2 - 1] + ds[n // 2])
    dev = sorted(abs(d - med) for d in ds)
    m = len(dev)
    mad = dev[m // 2] if m % 2 else 0.5 * (dev[m // 2 - 1] + dev[m // 2])
    return med, mad


def _window_hits(rows, chars, med, win=WINDOW_S):
    """第二轮：按「原曲时间 + 全局偏移」预测每行位置，只在预测窗内做局部 LCS。

    为什么必须这么做（2026-11-25 事故）：整首歌的**副歌出现三遍**，全局 LCS 会
    把靠后的行匹到别的遍数上。11/22《快乐的扑满》实测 L29~L32 被匹到第三遍副歌
    （整体偏 +4.5s），连带把正确的 L28 判成离群剔除 —— 于是 L28 之后整段向右
    平移约 20 秒，用户听到的就是「45 秒之后全对不上」。
    局部窗把候选锁死在该行该在的位置，重复段无法跨窗抢锚点。
    """
    out = {}
    for li, (t0, txt) in enumerate(rows):
        tgt = _cjk(txt)
        if len(tgt) < 2:
            continue
        pred = t0 + med
        sub = [(t, ch) for (t, ch) in chars
               if pred - win <= t <= pred + win and "\u4e00" <= ch <= "\u9fff"]
        if len(sub) < 2:
            continue
        sm = difflib.SequenceMatcher(None, tgt,
                                     "".join(ch for _t, ch in sub),
                                     autojunk=False)
        hit = None
        for blk in sm.get_matching_blocks():
            if blk.size >= 2:                  # 局部匹配要求 >=2 字，1 字太容易撞
                hit = (blk.a, blk.b, blk.size)
                break
        if hit is None:
            continue
        off, boff, size = hit
        out[li] = (sub[boff][0] - CHAR_SEC * off, size)
    return out


def _hit_anchors(rows, chars):
    """两轮锚点：全局 LCS 定全局偏移 → 局部窗逐行修正。chars 为 cut 相对时间。"""
    anc = _lcs_hits(rows, chars)
    if len(anc) < 5:
        return anc
    med, _mad = _robust_offset(anc, rows)
    if med is None:
        return anc
    anc.update(_window_hits(rows, chars, med))
    return anc


def _drop_outliers(anchors, rows):
    """两层离群剔除。

    ① 全局偏移一致时（MAD 小），用中位偏差做判据 —— 这是抓「整块行被匹到别的
       遍数」的唯一有效手段：那种错误**彼此自洽**，邻域线性预测完全看不出问题
       （11/22 实测 L29~L32 一起偏 +4.5s，邻域法全部放行）。
    ② 邻域线性预测兜底，对付速度真的不均匀的情形。
    """
    keys = sorted(anchors)
    if len(keys) < 5:
        return anchors
    bad = set()
    med, mad = _robust_offset(anchors, rows)
    if med is not None and mad <= 4.0:
        tol = max(3.0, 5.0 * mad)
        for li in keys:
            if abs(anchors[li][0] - rows[li][0] - med) > tol:
                bad.add(li)
        if len(bad) > 0.35 * len(keys):
            # 一旦要剔除三分之一以上，说明「全曲恒定偏移」这个前提本身就不成立
            bad.clear()
    for k, li in enumerate(keys):
        if li in bad:
            continue
        t_abs, _n = anchors[li]
        # 用前后最近的锚点做线性预测（跨过本行，避免自证）
        prv = keys[max(0, k - 3):k]
        nxt = keys[k + 1:k + 4]
        if not prv or not nxt:
            continue
        t0, a0 = rows[prv[-1]][0], anchors[prv[-1]][0]
        t1, a1 = rows[nxt[0]][0], anchors[nxt[0]][0]
        if t1 <= t0:
            continue
        pred = a0 + (rows[li][0] - t0) / (t1 - t0) * (a1 - a0)
        if abs(t_abs - pred) > OUTLIER_S:
            bad.add(li)
    for li in bad:
        anchors.pop(li, None)
    return anchors


def _interp(rows, anchors, cut_start, cut_end):
    """锚点 → 每行 cut 相对时间（锚点间按原曲相对位置插值 + 单调 + 片尾兜底）。"""
    pts = sorted((rows[li][0], t) for li, (t, _n) in anchors.items())
    clean = []
    for t_old, t_new in pts:                     # 两侧严格单调
        if clean and (t_new <= clean[-1][1] or t_old <= clean[-1][0]):
            continue
        clean.append((t_old, t_new))
    pts = clean
    dur = cut_end - cut_start

    def _slope(a, b):
        return min(2.0, max(0.5, (b[1] - a[1]) / max(1e-6, b[0] - a[0])))

    def to_cut(t_old):
        if not pts:
            return None
        if t_old <= pts[0][0]:
            k = _slope(pts[0], pts[1]) if len(pts) > 1 else 1.0
            return max(0.0, pts[0][1] - (pts[0][0] - t_old) * k)
        if t_old >= pts[-1][0]:
            k = _slope(pts[-2], pts[-1]) if len(pts) > 1 else 1.0
            return pts[-1][1] + (t_old - pts[-1][0]) * k
        for i in range(len(pts) - 1):
            (t0, a0), (t1, a1) = pts[i], pts[i + 1]
            if t0 <= t_old <= t1:
                return a0 + (t_old - t0) / max(1e-6, t1 - t0) * (a1 - a0)
        return pts[-1][1]

    out = [to_cut(t) for t, _ in rows]
    # 最小行距保护：锚点过密时两行会被压成 0.0x 秒（QC L05 的 BLOCK 线是 0.4s），
    # 而「短行」判据会因此把整条时间轴判为不可用 —— 实测《快乐的扑满》就卡在这里。
    min_gap = 0.45
    for i in range(1, len(out)):
        if out[i] is not None and out[i - 1] is not None \
                and out[i] - out[i - 1] < min_gap:
            out[i] = out[i - 1] + min_gap
    # 片尾兜底：越界的行在「上一行~片尾前 0.3s」之间均分，每行至少 0.55s
    limit = max(0.05, dur - 0.30)
    over = [k for k, v in enumerate(out) if v is not None and v > limit]
    if over:
        p = over[0]
        base = out[p - 1] if p > 0 else 0.0
        n = len(out) - p
        limit = min(max(0.05, dur - 0.25), max(base + 0.55 * n, dur - 1.0))
        if limit <= base:
            limit = min(max(0.05, dur - 0.10), base + 0.55 * n)
        for k in range(p, len(out)):
            out[k] = base + (limit - base) * ((k - p + 1) / float(n))
    return out


def _rewrite(lrc, rows, new_t):
    """按行顺序把时间戳写回原文（保留 <mm:ss.xx> 逐字标签的相对偏移）。"""
    out, k, last = [], 0, -1.0
    for line in (lrc or "").splitlines():
        m = re.search(r"\[(\d{1,3}):(\d{2}(?:[.:]\d{1,3})?)\]", line)
        if not m:
            if not re.search(r"<\d{1,3}:\d{2}", line):
                out.append("")
            continue
        if k >= len(new_t) or new_t[k] is None:
            out.append(line)                 # 无新时间 → 原样保留，不丢行
            k += 1
            continue
        t_old = rows[k][0]
        t_new = max(last + 0.02, new_t[k])
        last = t_new
        d = t_new - t_old

        def sub(mm, _d=d):
            s = int(mm.group(1)) * 60 + float(mm.group(2).replace(":", ".")) + _d
            s = max(0.0, s)
            return "[%02d:%05.2f]" % (int(s // 60), s % 60)
        out.append(re.sub(r"\[(\d{1,3}):(\d{2}(?:[.:]\d{1,3})?)\]", sub, line,
                          count=1))
        k += 1
    return "\n".join(out).strip()


def _audio_fp(path):
    """音频内容指纹（切片缓存目录名）。

    ⚠ 不能用 mtime：同一切点重渲一次 mtime 就变，320 个切片 + 320 次 ASR 全部重跑
      （实测 `_tmp_slide` 里同一个 mp3 因 mtime 不同堆了 5 份、共 88MB）。
    ⚠ 也不能只用文件名：切点改了、成品同名重出时会命中**上一轮**的识别结果，
      拿旧音频的文本给新片打分（2026-11-27《五块钱的伞》假 BLOCK 就是这么来的）。
    用 size + 首尾各 32KB 的 md5：libmp3lame 是确定性的，同内容必同指纹；
    切点动 0.05s、编码参数变了，size 与首尾都会变 → 自动失效。
    """
    import hashlib
    p = os.path.abspath(path)
    try:
        st = os.stat(p)
    except OSError:
        return re.sub(r"[^\w.-]+", "_", os.path.basename(path))[:50]
    h = hashlib.md5()
    h.update(("%d|" % st.st_size).encode())
    with io.open(p, "rb") as f:
        h.update(f.read(32768))
        if st.st_size > 65536:
            f.seek(-32768, os.SEEK_END)
            h.update(f.read(32768))
    base = re.sub(r"[^\w.-]+", "_", os.path.basename(path))[:50]
    return "%s_%s" % (base, h.hexdigest()[:16])


def slide_verify(lrc_text, mp3_path, workdir, win=1.5, hop=0.75, log=_log):
    """时间轴独立验收：滑窗 ASR 逐窗文本 → 每行「首次出现」时刻 → 与 LRC 比。

    为什么不用 audit_timeline：它只接受 <=6s 的 SRT 短句，两首歌各只有 11 个
    可判样本，且长合并句（正是出错最狠的地方）全被跳过 —— 于是 8 秒的整体错位
    也能拿到「命中率 100%」。这里改成固定网格滑窗（不同模型、不同粒度、不依赖
    VAD），样本覆盖整片。

    返回 {judged, hit_rate, median_dev, p90_dev, fails}；median_dev 是本片
    「歌词比实际演唱早/晚多少」的中位数，绝对值 > 1.0s 即判整体错位。

    ⚠ 判据只认 CJK 字符（`_cjk`/`_score`），英文/纯假名歌词一行都判不出来：
      实测 12/13《Kiss Me》整首跑完 320 窗、50.9s，最后 devs 为空直接返回。
      所以在切片之前先看「有没有能被判定的行」，一行都没有就直接返回
      （判据结果本来也是 judged=0，等价）。
    """
    rows = _parse_lrc(lrc_text)
    info = {"judged": 0, "hit_rate": None, "median_dev": None,
            "p90_dev": None, "fails": []}
    if len(rows) < 4 or not os.path.exists(mp3_path):
        return info
    if not any(len(_cjk(txt)) >= 3 for (_t, txt) in rows):
        info["reason"] = "歌词无可判定的中文字（英文/假名歌），滑窗验收不适用"
        log("  滑窗验收：跳过（%s）" % info["reason"])
        return info
    total = 0.0
    try:
        r = subprocess.run([CFG.ffprobe(), "-v", "error", "-show_entries",
                            "format=duration", "-of", "csv=p=0", mp3_path],
                           capture_output=True, text=True)
        total = float(r.stdout.strip() or 0)
    except Exception:
        total = 0.0
    if total <= 0:
        return info

    # 网格是固定参数（win/hop）的纯函数 → 窗口文本可以按音频内容复用。
    _tag = _audio_fp(mp3_path)
    d = os.path.join(workdir, "_tmp_slide", _tag)
    os.makedirs(d, exist_ok=True)
    cache_p = os.path.join(d, "texts.json")
    times = []
    t = 0.0
    while t + win <= total + 0.01:
        times.append(round(t, 3))
        t += hop
    if not times:
        return info
    texts = None
    if os.path.exists(cache_p):
        try:
            c = json.load(io.open(cache_p, encoding="utf-8"))
            if (c.get("win") == win and c.get("hop") == hop
                    and len(c.get("texts") or []) == len(times)):
                texts = c["texts"]
                log("  滑窗验收：复用识别结果（%d 窗，%s）"
                    % (len(texts), os.path.basename(d)))
        except Exception:
            texts = None
    if texts is None:
        try:
            from songcut import ctc_align as CA
            import vocal_activity as VA
            model = CA._get_model()
        except Exception as e:
            log("  ⚠ 验收模型不可用（%s）" % e)
            return info
        x16 = VA.load_audio(mp3_path, sr=16000)
        if len(x16) == 0:
            return info
        texts = []
        step = 8                    # 一批 8 窗：模型内部 batch_size_s=120 是按时长切的
        for k in range(0, len(times), step):
            batch, keep = [], []
            for j in range(k, min(k + step, len(times))):
                i0 = int(round(times[j] * 16000))
                i1 = min(len(x16), int(round((times[j] + win) * 16000)))
                if i1 - i0 < 160:
                    continue
                batch.append(np.ascontiguousarray(x16[i0:i1], dtype=np.float32))
                keep.append(j)
            if not batch:
                texts.extend([""] * (min(k + step, len(times)) - k))
                continue
            try:
                res = model.generate(input=batch, language="auto",
                                     use_itn=False, batch_size_s=120)
            except Exception:
                res = []
            for j in range(min(k + step, len(times)) - k):
                s = ""
                if j < len(res):
                    s = re.sub(r"<\|[^|]*\|>", "", res[j].get("text") or "").strip()
                texts.append(s)
        try:
            io.open(cache_p, "w", encoding="utf-8", newline="").write(json.dumps(
                {"win": win, "hop": hop, "texts": texts,
                 "at": __import__("time").strftime("%Y-%m-%d %H:%M:%S")},
                ensure_ascii=False))
        except OSError:
            pass

    devs = []
    prev_hit = -1e9
    prev_txt = ""
    _cj = [_cjk(s) for s in texts]
    for li, (t_row, txt) in enumerate(rows):
        tgt = _cjk(txt)
        if len(tgt) < 3:
            continue
        # ⚠ 只认「行首」4 个字，不做整行匹配。
        # 旧实现用 _score(整行, 窗文本) >= 0.55 找命中窗，然后 dev 取「窗中心 − 行起点」。
        # 一行 14 字要 4~5s，1.5s 的窗从行首出发只能覆盖 4~5 字（score≈0.35），永远不达标；
        # 达标的那一窗必然是**行中后段**，于是 dev 恒为正 —— 长行全部被误判「偏晚 1~2s」。
        # 11/26《易燃易爆炸》滑窗中位 +1.83s、通过率 29%，其实轴只偏 0.34s（L09 互证），
        # 假 BLOCK 直接拦掉了一条本来可用的片子。
        # 改成「窗文本里命中行首 4 字中的 2 个」即算开始唱，dev 取窗起点 + 0.3（首字在窗内
        # 前 1/3 出现），既有下界也不会被行中段带跑。
        head = tgt[:4]
        need = min(2, len(head))
        same = (txt.strip() == prev_txt.strip())
        lo = max(t_row - 6.0, prev_hit + (2.5 if same else 0.3))
        first = None
        for i, ws in enumerate(times):
            if ws > t_row + 6.0:
                break
            if ws + win < lo:
                continue
            s = _cj[i]
            if sum(1 for ch in head if ch in s) >= need and _score(txt, s) >= 0.30:
                first = ws
                break
        if first is None:
            info["fails"].append((round(t_row, 1), None, txt[:12]))
            prev_txt = txt
            continue
        dev = (first + 0.30) - t_row
        devs.append(dev)
        info["judged"] += 1
        prev_hit = first
        prev_txt = txt
        if abs(dev) > 1.5:
            info["fails"].append((round(t_row, 1), round(dev, 2), txt[:12]))
    if not devs:
        return info
    devs.sort()
    info["median_dev"] = round(devs[len(devs) // 2], 2)
    info["p90_dev"] = round(devs[int(len(devs) * 0.9)], 2)
    n_all = info["judged"] + len([f for f in info["fails"] if f[1] is None])
    info["hit_rate"] = round(
        sum(1 for d in devs if abs(d) <= 1.5) / float(max(1, n_all)), 3)
    info["cover"] = round(len(devs) / float(max(1, len(rows))), 3)
    info["summary"] = ("滑窗验收 %d/%d 行：中位偏差 %+.2fs，P90 %+.2fs，"
                       "通过率 %.0f%%"
                       % (info["judged"], len(rows), info["median_dev"],
                          info["p90_dev"], info["hit_rate"] * 100))
    return info


def align_lrc_chars(lrc_text, chars, cut_start, cut_end, log=_log):
    """主入口：chars 为 **cut 相对时间** 的 [(t, ch)]。返回 (lrc, info)。"""
    info = {}
    rows = _parse_lrc(lrc_text)
    if len(rows) < 4 or not chars:
        info["summary"] = "歌词/字符不足（%d 行 / %d 字）" % (len(rows), len(chars))
        return None, info
    anchors = _hit_anchors(rows, chars)
    if len(anchors) < 3:
        info["summary"] = "字符锚点仅 %d 个" % len(anchors)
        return None, info
    raw_n = len(anchors)
    anchors = _drop_outliers(anchors, rows)
    if len(anchors) < 3:
        info["summary"] = "剔除离群后锚点仅 %d 个" % len(anchors)
        return None, info
    new_t = _interp(rows, anchors, cut_start, cut_end)
    gaps = []
    keys = sorted(anchors)
    for a, b in zip(keys, keys[1:]):
        gaps.append((anchors[b][0] - anchors[a][0], rows[a][0]))
    info["anchors"] = len(anchors)
    info["anchors_raw"] = raw_n
    info["rows"] = len(rows)
    if gaps:
        g, at = max(gaps)
        info["max_gap_s"] = round(g, 1)
        info["max_gap_at"] = round(at, 1)
    info["summary"] = ("字符级对齐 %d 行（命中 %d 行 / 剔除离群 %d）"
                       % (len(rows), len(anchors), raw_n - len(anchors)))
    return _rewrite(lrc_text, rows, new_t), info
