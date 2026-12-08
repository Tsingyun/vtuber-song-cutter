# -*- coding: utf-8 -*-
"""lyric-align 桥接：把行级强制对齐当成「锚点补充」，不是替换品。

为什么不能直接用它产出的轴 —— 2026-12-08 实测（Poker Face，重复副歌 4 遍）：
  · 覆盖率不足：auto pairing 0/58，阈值降到 0.2 也只有 28/58（48%）；
  · **更致命的是匹到别的遍数**：按顺序比对时偏差从 +0.36 一路涨到 **+76.20s**，
    因为「Po-po-po-poker face」「I'll get him hot」这些行在歌里出现 4 次，
    字符级模糊匹配只要整块错一遍，后面全部顺延（与 RULES §152 同一个坑）。
  · 它「匹不上就留空」是好习惯，但留空的行不能进成片（L02/L07 会拦）。

所以本工具的定位：
  **以现有轴为基准，只接受「与基准偏差 ≤ max-dev」的锚点**。
  偏差异常的行一律拒绝并列出 —— 那不是精度提升，是匹错了遍数。

用法：
    # 1) 看报告，不写盘
    python tools/lyric_align_bridge.py --audio seg.wav --lrc segments/ov_X.lrc --language en
    # 2) 采纳（生成新轴，原轴备份）
    python tools/lyric_align_bridge.py ... --apply
    # 3) 已有 ASR 缓存，跳过转写（秒出）
    python tools/lyric_align_bridge.py ... --segments _chk/al/segs.json

前置：`pip install "lyric-align[asr]"`（人声分离另需 demucs）。音频建议先用 Demucs
分出干声，官方实测干声 19/20 命中 / 0.50s，混音只有 8/20 / 1.59s。
"""
import argparse
import difflib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time

TAG = re.compile(r"^\[(\d+):(\d+)[.:](\d+)\](.*)$")


def parse_axis(path):
    head, rows = [], []
    with io.open(path, "r", encoding="utf-8") as f:
        for ln in f.read().splitlines():
            if not ln.strip():
                continue
            m = TAG.match(ln.strip())
            if m:
                t = int(m.group(1)) * 60 + int(m.group(2)) + int(m.group(3)) / 100.0
                rows.append([t, m.group(4)])       # ⚠ 取 group(4)，不能用 m.end(0)
            else:
                head.append(ln)
    return head, rows


def find_cli():
    cand = os.path.join(os.path.dirname(sys.executable), "Scripts", "lyric-align.exe")
    if os.path.exists(cand):
        return cand
    for p in os.environ.get("PATH", "").split(os.pathsep):
        f = os.path.join(p, "lyric-align.exe")
        if os.path.exists(f):
            return f
    raise SystemExit("找不到 lyric-align.exe，先 pip install \"lyric-align[asr]\"")


def run_align(cli, audio, lyrics_txt, seg_json, out_json, args):
    cmd = [cli]
    if seg_json and os.path.exists(seg_json):
        cmd += ["--segments", seg_json]
    else:
        cmd += [audio]
    cmd += [lyrics_txt, "-f", "json", "-o", out_json,
            "--threshold", str(args.threshold)]
    if args.language:
        cmd += ["--language", args.language]
    if args.model:
        cmd += ["--model", args.model]
    if not seg_json or not os.path.exists(seg_json):
        if args.separate:
            cmd.append("--separate")
        if args.dump_segments:
            cmd += ["--dump-segments", args.dump_segments]
        if args.no_vad:
            cmd.append("--no-vad")
    print("$ " + " ".join(cmd))
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    tail = (p.stdout or "") + (p.stderr or "")
    for ln in tail.strip().splitlines()[-3:]:
        print("  " + ln[:160])
    if not os.path.exists(out_json):
        raise SystemExit("lyric-align 没有产出 json，看上面日志")
    with io.open(out_json, "r", encoding="utf-8") as f:
        return json.load(f)


def pair_by_text(axis_rows, la_rows):
    """按**文本**配对，不按行号。

    行数常常不一致（lyric-align 会合并/丢弃某些行），zip 硬配会让从某行起
    整体错位 —— Poker Face 实测就是从这里开始出现 +15s / +76s 的假偏差。
    用 difflib 的文本相似度做序列对齐，比行号可靠。
    """
    a = [r[1].strip() for r in axis_rows]
    b = [(x.get("line") or "").strip() for x in la_rows]
    sm = difflib.SequenceMatcher(a=a, b=b, autojunk=False)
    pairs = []
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op in ("equal", "replace"):
            for k in range(max(i2 - i1, j2 - j1)):
                i = i1 + k
                j = j1 + k
                if i < len(a) and j < len(b):
                    pairs.append((i, j))
    return pairs


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--audio", default=None, help="音频/切段 wav（--segments 可省）")
    ap.add_argument("--lrc", required=True, help="现有轴（作基准，也是文本来源）")
    ap.add_argument("--out", default=None, help="输出轴路径（默认 <lrc>.aligned）")
    ap.add_argument("--segments", default=None, help="已有 ASR segments json（复用，跳过转写）")
    ap.add_argument("--dump-segments", default=None, help="把本次 ASR 结果存下来复用")
    ap.add_argument("--language", default=None, help="en / ja / zh …")
    ap.add_argument("--model", default=None, help="faster-whisper 型号，默认 medium")
    ap.add_argument("--threshold", type=float, default=0.2, help="匹配阈值（拉丁默认 0.5 偏高）")
    ap.add_argument("--separate", action="store_true", help="先用 Demucs 分人声（强烈建议）")
    ap.add_argument("--no-vad", action="store_true", help="慢速演唱关掉 VAD")
    ap.add_argument("--max-dev", type=float, default=0.8,
                    help="锚点与基准的最大允许偏差；超过视为「匹到别的遍数」")
    ap.add_argument("--apply", action="store_true", help="把采纳的锚点写回轴（备份 .bak）")
    a = ap.parse_args()

    if not a.audio and not (a.segments and os.path.exists(a.segments)):
        raise SystemExit("需要 --audio（或用 --segments 复用已有转写）")

    head, rows = parse_axis(a.lrc)
    if not rows:
        raise SystemExit("轴是空的：%s" % a.lrc)

    # 中间文件一律进 `_tmp/lyric_align/`，不落在 segments/ 里 —— 轴目录保持干净，
    # 也不会因为一次误跑让「目录里多出个 _al_out.json」被当成轴（2026-12-08 实测踩到）。
    work = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "_tmp", "lyric_align",
                        os.path.splitext(os.path.basename(a.lrc))[0])
    os.makedirs(work, exist_ok=True)
    lyrics_txt = os.path.join(work, "_al_lyrics.txt")
    with io.open(lyrics_txt, "w", encoding="utf-8", newline="") as f:
        f.write("\n".join(r[1] for r in rows) + "\n")

    cli = find_cli()
    out_json = os.path.join(work, "_al_out.json")
    la = run_align(cli, a.audio, lyrics_txt, a.segments, out_json, a)

    pairs = pair_by_text(rows, la)
    print("\n配对 %d/%d 行（按文本，非行号）" % (len(pairs), len(rows)))

    acc, rej, unm = [], [], []
    for i, j in pairs:
        x = la[j]
        t0, txt = rows[i]
        if not x.get("matched") or x.get("start") is None:
            unm.append((i + 1, txt, None))
            continue
        t1 = float(x["start"])
        dev = t1 - t0
        if abs(dev) <= a.max_dev:
            acc.append((i, t1, dev, txt))
        else:
            rej.append((i + 1, dev, float(x.get("score") or 0), txt))

    for i, t1, dev, txt in acc:
        print("  ✓ L%-3d %7.2f → %7.2f  %+0.2f  %s" % (i + 1, rows[i][0], t1, dev, txt[:34]))
    if rej:
        print("\n✗ 拒绝 %d 行（|偏差| > %.2f，几乎都是匹到别的遍数）："
              % (len(rej), a.max_dev))
        for n, dev, sc, txt in rej:
            print("     L%-3d 偏差 %+6.2f  sim %.2f  %s" % (n, dev, sc, txt[:34]))
    if unm:
        print("\n· 未匹配 %d 行（原轴时间保留）" % len(unm))

    print("\n>>> 采纳 %d / 拒绝 %d / 未匹配 %d（共 %d 行）｜覆盖率 %.0f%%"
          % (len(acc), len(rej), len(unm), len(rows),
             100.0 * len(acc) / max(1, len(rows))))
    if len(acc) < 0.3 * len(rows):
        print("！采纳率不足 30% —— 不值得改轴，先查音频/语言/阈值")

    if not a.apply:
        print("\n（未写盘。确认无误后加 --apply）")
        return 0
    if len(acc) < 0.3 * len(rows):
        raise SystemExit("！采纳率过低，拒绝写盘（避免把轴改坏）")

    for i, t1, dev, txt in acc:
        rows[i][0] = t1
    rows.sort(key=lambda r: r[0])       # 采纳后可能微调顺序，保持时间单调
    bak = a.lrc + ".bak"
    if os.path.exists(bak):
        bak = a.lrc + time.strftime(".%Y%m%d-%H%M%S.bak")
    shutil.copy2(a.lrc, bak)
    dst = a.out or (os.path.splitext(a.lrc)[0] + ".aligned.lrc")
    lines = list(head)
    for t, txt in rows:
        m = int(t // 60)
        lines.append("[%02d:%05.2f]%s" % (m, t - m * 60, txt))
    with io.open(dst, "w", encoding="utf-8", newline="") as f:
        f.write("\n".join(lines) + "\n")
    print(">>> 已写 %s（备份 %s）" % (dst, bak))
    return 0


if __name__ == "__main__":
    sys.exit(main())
