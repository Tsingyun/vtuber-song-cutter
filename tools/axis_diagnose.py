# -*- coding: utf-8 -*-
"""歌词轴逐句体检 —— 用纯声学的「人声乐句起点」当裁判，量出整轴该移多少。

为什么需要它：`lrc_drift_check` / `char_align` 都是拿「轴 vs 同一段音频」自证，
轴本身错的时候它们可能一起错（§199）；SRT 与官方 LRC 还常常同源（共享同一个偏晚）。
`vocal_activity` 只看能量与人声频段，**不读任何歌词文本**，是唯一独立的裁判。

误差结构决定修法：
  · 残差**齐整**（IQR / MAD 小）→ 常数偏移，整轴平移即可；
  · 残差**散开** → 不是平移问题（歌词本身错、重复副歌匹到别的遍数），
    平移只能把中位压到 0，逐句抖动还在 → 必须走逐句对齐（lyric-align / char_align）。

用法：
    python tools/axis_diagnose.py --mp4 X.mp4 --lrc segments/ov_X.lrc
    python tools/axis_diagnose.py --mp4 X.mp4 --lrc segments/ov_X.lrc --apply

`--apply` 会把整轴平移「稳健偏移」并写回（先备份 .bak），头注释 `# expect_head_pad=` 原样保留。
"""
import argparse
import io
import os
import re
import shutil
import statistics as st
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from songcut import vocal_activity as VA   # noqa: E402

TAG = re.compile(r"^\[(\d+):(\d+)\.(\d+)\](.*)$")


def parse_axis(path):
    """返回 (头注释行列表, [(秒, 原文行)])，注释行与正文分开存，写回时原样还原。"""
    head, rows = [], []
    with io.open(path, "r", encoding="utf-8") as f:
        for ln in f.read().splitlines():
            if not ln.strip():
                continue
            m = TAG.match(ln.strip())
            if m:
                t = int(m.group(1)) * 60 + int(m.group(2)) + int(m.group(3)) / 100.0
                # ⚠ 必须取 group(4)：正则末尾的 `(.*)` 已被 group(0) 吃掉，
                # 用 `ln[m.end(0):]` 永远切到空串 —— 写回时整片歌词文本会消失
                # （2026-12-08 实测，靠 .bak 才救回来）。
                rows.append((t, m.group(4)))
            else:
                head.append(ln)
    return head, rows


def extract_wav(mp4, ss=0.0, t=None):
    fd, out = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    cmd = ["ffmpeg", "-v", "error", "-y", "-ss", "%.3f" % ss]
    if t:
        cmd += ["-t", "%.3f" % t]
    cmd += ["-i", mp4, "-vn", "-ac", "1", "-ar", "11025", "-c:a", "pcm_s16le", out]
    subprocess.run(cmd, check=True)
    return out


def diagnose(rows, runs, cover=0.0, tol=2.0):
    """把每个轴行配到最近的乐句起点。返回 [(行号, 轴秒, 人声秒, 残差, 文本)]。"""
    starts = [a - cover for a, _ in runs]      # 换算到「正片内」口径
    res = []
    for i, (t, txt) in enumerate(rows, 1):
        cand = [p for p in starts if abs(p - t) <= tol]
        if not cand:
            continue
        p = min(cand, key=lambda x: abs(x - t))
        res.append((i, t, p, p - t, txt))
    return res


def robust_offset(res):
    """中位数 + MAD 剔除离群。均值会被「歌词本身打错」的行拉歪（Poker Face L32）。"""
    if not res:
        return None, [], 0.0
    d = [r[3] for r in res]
    med = st.median(d)
    mad = st.median([abs(x - med) for x in d]) or 0.0
    lim = max(2.5 * 1.4826 * mad, 0.30)        # 至少 0.3s 门槛，防 MAD 极小时误杀
    keep = [r for r in res if abs(r[3] - med) <= lim]
    out = [r for r in res if abs(r[3] - med) > lim]
    return st.median([r[3] for r in keep]) if keep else med, out, lim


def write_axis(path, head, rows, shift, backup=True):
    if backup:
        # 备份**永不覆盖**：重复 --apply 时若还写同一个 .bak，第二次就把「原件」
        # 换成「已平移过的中间态」，回滚点就丢了。已存在则加时间戳后缀。
        bak = path + ".bak"
        if os.path.exists(bak):
            import time
            bak = path + time.strftime(".%Y%m%d-%H%M%S.bak")
        shutil.copy2(path, bak)
    lines = list(head)
    for t, txt in rows:
        nt = max(0.0, t + shift)
        m = int(nt // 60)
        s = nt - m * 60
        lines.append("[%02d:%05.2f]%s" % (m, s, txt))
    # 自查：写回前后文本必须完全一致，只有时间戳变 —— 少一个字就是 bug，宁可报错
    _before = [r[1] for r in rows]
    with io.open(path, "w", encoding="utf-8", newline="") as f:
        f.write("\n".join(lines) + "\n")
    _head2, _rows2 = parse_axis(path)
    if [r[1] for r in _rows2] != _before:
        raise SystemExit("！写回自查失败：歌词文本与写回前不一致，请用 .bak 回滚")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mp4", required=True, help="成片 mp4 / 音频文件")
    ap.add_argument("--lrc", required=True, help="待体检的歌词轴")
    ap.add_argument("--cover", type=float, default=0.0, help="片头封面秒数（成片才有）")
    ap.add_argument("--tol", type=float, default=2.0, help="配对半径（秒）")
    ap.add_argument("--apply", action="store_true", help="把稳健偏移写回轴（先备份 .bak）")
    a = ap.parse_args()

    head, rows = parse_axis(a.lrc)
    wav = extract_wav(a.mp4)
    try:
        x = VA.load_audio(wav)
        runs, sal, times = VA.detect_phrases(x)
    finally:
        try:
            os.remove(wav)
        except OSError:
            pass

    print("轴 %s：%d 行（注释 %d 行）｜人声乐句 %d 个｜封面 %.2fs"
          % (os.path.basename(a.lrc), len(rows), len(head), len(runs), a.cover))
    res = diagnose(rows, runs, cover=a.cover, tol=a.tol)
    if not res:
        print("！没有一行能配上人声乐句 —— 检查 --cover / 音频是否对")
        return 2
    for i, t, p, d, txt in res:
        print("  L%-3d 轴 %7.2f  人声 %7.2f  残差 %+.2f  %s"
              % (i, t, p, d, txt[:36]))

    d = [r[3] for r in res]
    off, out, lim = robust_offset(res)
    print("\n可测 %d/%d 行（%.0f%%）｜残差 中位 %+.2f  均值 %+.2f  MAE %.2f  "
          "|偏差|<0.6s 占 %.0f%%"
          % (len(res), len(rows), 100.0 * len(res) / max(1, len(rows)),
             st.median(d), sum(d) / len(d), sum(abs(v) for v in d) / len(d),
             100.0 * sum(1 for v in d if abs(v) < 0.6) / len(d)))
    if out:
        print("离群 %d 行（|残差−中位| > %.2f，多为歌词本身打错 / 匹到别的遍数）："
              % (len(out), lim))
        for i, t, p, dd, txt in out:
            print("  L%-3d 残差 %+.2f  %s" % (i, dd, txt[:36]))
    print("\n>>> 稳健偏移 %+.2f s（整轴平移该值；负=轴偏晚，要往前移）" % off)

    if a.apply:
        write_axis(a.lrc, head, rows, off)
        print(">>> 已写回 %s（备份 %s.bak）" % (a.lrc, a.lrc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
