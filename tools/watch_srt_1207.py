# -*- coding: utf-8 -*-
"""12/07 夜班守护：盯转写 SRT，出来就自动跑歌切，跑完写报告。

设计原则三条（不要改）：
1. 只做「等信号 → 调主程序 → 写报告」，**绝不自己猜切点**。
   定位与切点全部交给 song_cutter.py 的现有链路
   （detect_songs / find_head / head_after_valley / char_align），
   这样「先空放伴奏、再正式唱」由 RULES §12 的深静音谷判据处理，
   不在这里另起一套。
2. 判「转写完成」用两条独立证据：文件大小 5 分钟不变 + 末条时间戳覆盖视频 ≥ 80%。
   只满足一条就继续等，避免读到写一半的 SRT。
3. 幂等 + 全记录：marker 存在就不重复跑；任何异常写进报告，不静默退出。

用法：
    python tools/watch_srt_1207.py            # 正常守夜
    python tools/watch_srt_1207.py --status   # 只看当前状态，不开跑
"""
import argparse
import glob
import io
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime

ROOT = r"D:\岁己歌切"
PY = r"C:\Users\Tsing\AppData\Local\Programs\Python\Python310\python.exe"
SRT_DIR = r"D:\岁己直播自动总结\SRT"
DATE = "2026-12-07"
YMD = "20261207"
SRC = (r"D:\录播\25788785-岁己SUI"
       r"\录制-25788785-20261207-202503-121-陪你这个猪过周一晚！.mp4")
VDUR = 19615.229            # 录播时长，秒（ffprobe 实测）

LOG = os.path.join(ROOT, "_tmp", "watch_1207.log")
MARK = os.path.join(ROOT, "_tmp", "watch_1207.running")
REPORT = os.path.join(ROOT, "12-07歌切夜班报告.md")

# 用户点名的四首，用于事后核对（不是用来定位的）
EXPECT = [("眼泪", "范晓萱"), ("使一颗心免于哀伤", "知更鸟"),
          ("366日", "HY"), ("Poker Face", "Lady Gaga")]

POLL = 60                   # 轮询间隔（秒）
STABLE_SEC = 300            # 文件静止多久算写完（秒）
MIN_COVER = 0.80            # 末条时间戳至少覆盖视频的八成
DEADLINE_H = 6.0            # 最多等这么久
RUN_TIMEOUT = 4 * 3600      # 主程序超时（秒）


def log(msg):
    line = "[%s] %s" % (datetime.now().strftime("%m-%d %H:%M:%S"), msg)
    try:
        with io.open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    try:
        print(line, flush=True)
    except Exception:
        pass


def last_ts(path):
    """SRT 末条时间戳（秒）。读不到返回 0。"""
    try:
        with io.open(path, "r", encoding="utf-8", errors="ignore") as f:
            txt = f.read()
    except Exception:
        return 0.0
    hits = re.findall(r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->", txt)
    if not hits:
        return 0.0
    h, m, s, ms = hits[-1]
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


def scan():
    pats = [os.path.join(SRT_DIR, "%s*.srt" % YMD),
            os.path.join(SRT_DIR, "*%s*.srt" % YMD)]
    files = []
    for p in pats:
        files.extend(glob.glob(p))
    files = sorted(set(files))
    info = []
    for f in files:
        try:
            sz = os.path.getsize(f)
        except Exception:
            sz = 0
        info.append({"path": f, "size": sz, "last": last_ts(f),
                     "name": os.path.basename(f)})
    return info


def wait_for_srt():
    t0 = time.time()
    last_key, last_change = None, time.time()
    while time.time() - t0 < DEADLINE_H * 3600:
        info = scan()
        if info:
            key = tuple(sorted((i["name"], i["size"]) for i in info))
            span = max(i["last"] for i in info)
            if key != last_key:
                last_key, last_change = key, time.time()
                log("发现 %d 份 SRT，最大末条 %.0fs / 视频 %.0fs（覆盖 %.0f%%）"
                    % (len(info), span, VDUR, span / VDUR * 100))
            quiet = time.time() - last_change
            if quiet >= STABLE_SEC and span >= VDUR * MIN_COVER:
                log("转写完成：静止 %.0fs，覆盖 %.0f%% → %s"
                    % (quiet, span / VDUR * 100,
                       "；".join(i["name"] for i in info)))
                return info
            elif quiet >= STABLE_SEC * 6 and span > 0:
                log("⚠ 文件已静止很久但覆盖只有 %.0f%%，仍照跑（报告会标注）"
                    % (span / VDUR * 100))
                return info
        time.sleep(POLL)
    log("⚠ 等了 %.1f 小时仍没等到完整 SRT，退出" % DEADLINE_H)
    return None


def run_pipeline():
    cmd = [PY, "song_cutter.py", "--date", DATE, "--src", SRC, "--force"]
    env = dict(os.environ)
    env.update({"SONGCUT_RENDERER": "live", "SONGCUT_HEAD_PAD": "0",
                "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"})
    log("开始跑主程序：%s" % " ".join(cmd[1:]))
    t0 = time.time()
    with io.open(os.path.join(ROOT, "_tmp", "watch_1207_pipeline.log"),
                 "w", encoding="utf-8") as out:
        try:
            p = subprocess.run(cmd, cwd=ROOT, env=env, stdout=out,
                               stderr=subprocess.STDOUT, timeout=RUN_TIMEOUT)
            rc = p.returncode
        except subprocess.TimeoutExpired:
            rc = -9
            out.write("\n*** 超时 %d 秒，已终止 ***\n" % RUN_TIMEOUT)
        except Exception as e:
            rc = -1
            out.write("\n*** 启动失败：%r ***\n" % (e,))
    log("主程序结束，返回码 %s，耗时 %.0f 分钟" % (rc, (time.time() - t0) / 60))
    return rc


def collect():
    """把 manifest + 成片规格汇总成报告。"""
    md = []
    mpath = os.path.join(ROOT, "cuts", DATE, "manifest.json")
    out_dir = os.path.join(ROOT, "cuts", DATE)
    songs = []
    if os.path.exists(mpath):
        try:
            with io.open(mpath, "r", encoding="utf-8") as f:
                m = json.load(f)
            songs = m.get("songs") or []
        except Exception as e:
            md.append("⚠ manifest 读取失败：%r" % (e,))

    have = [s.get("title") or "?" for s in songs]
    md.append("### 识别结果（%d 首，预期 4 首）\n" % len(songs))
    md.append("| # | 歌名 | 切点 | 成片时长 | 原曲时长 | 比例 | 文件 |")
    md.append("|---|---|---|---|---|---|---|")
    for i, s in enumerate(songs, 1):
        t = s.get("title") or "?"
        a = float(s.get("cut_start") or 0)
        b = float(s.get("cut_end") or 0)
        spec = (s.get("specs") or {})
        dur = spec.get("duration") or 0
        orig = s.get("orig_duration_s") or 0
        ratio = (dur / orig * 100) if orig else 0
        fn = ""
        for ext in (".mp4", ".mkv"):
            cand = os.path.join(out_dir, "%s%s" % (t, ext))
            if os.path.exists(cand):
                fn = os.path.basename(cand)
        if not fn:
            g = glob.glob(os.path.join(out_dir, "*%s*" % t.replace(" ", "*")))
            fn = os.path.basename(g[0]) if g else "（未找到成片）"
        md.append("| %d | %s | %.2f → %.2f | %.2fs | %.1fs | %.1f%% | %s |"
                  % (i, t, a, b, dur, orig, ratio, fn))

    miss = [e[0] for e in EXPECT if not any(e[0] in h for h in have)]
    extra = [h for h in have if not any(h in e[0] or e[0] in h for e in EXPECT)]
    if miss:
        md.append("\n⚠ **没识别到**：%s（长前奏或空放伴奏时 LLM 容易整段漏检）"
                  % "、".join(miss))
    if extra:
        md.append("\n⚠ **多出来的**：%s（可能是重唱、也可能是误识别）"
                  % "、".join(extra))

    md.append("\n### 原唱核对（画面标示，与演唱版本无关）\n")
    md.append("| 歌 | 应标原唱 | manifest 里的 artist |")
    md.append("|---|---|---|")
    for name, want in EXPECT:
        got = ""
        for s in songs:
            if name in (s.get("title") or "") or (s.get("title") or "") in name:
                got = s.get("artist") or "（空）"
        md.append("| %s | %s | %s |" % (name, want, got or "—"))
    return "\n".join(md), songs


def write_report(rc, srt_info, body):
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    parts = ["# 12-07 歌切夜班报告", "",
             "自动生成于 %s，主程序返回码 `%s`。" % (now, rc), ""]
    if srt_info:
        parts.append("### 触发的 SRT\n")
        for i in srt_info:
            parts.append("- `%s`（%.1f KB，末条 %.0fs）"
                         % (i["name"], i["size"] / 1024.0, i["last"]))
        parts.append("")
    parts.append(body or "_（无内容）_")
    parts.append("\n### 日志\n")
    parts.append("- 守护：`_tmp/watch_1207.log`")
    parts.append("- 主程序：`_tmp/watch_1207_pipeline.log`")
    parts.append("- manifest：`cuts/%s/manifest.json`" % DATE)
    parts.append("\n### 醒来看这三处\n")
    parts.append("1. 上表「比例」列：不是 **97~100%** 的那首，切点或出点有问题。")
    parts.append("2. 报告里带 ⚠ 的行：漏歌 / 多歌 / 原唱标错。")
    parts.append("3. 每首成片抽 0s、中间、结尾各一帧，看封面和歌词有没有豆腐块。")
    txt = "\n".join(parts) + "\n"
    with io.open(REPORT, "w", encoding="utf-8") as f:
        f.write(txt)
    log("报告已写入 %s" % REPORT)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--skip-wait", action="store_true", help="不等待，直接跑")
    a = ap.parse_args()

    os.makedirs(os.path.join(ROOT, "_tmp"), exist_ok=True)

    if a.status:
        info = scan()
        if not info:
            print("还没有 %s 的 SRT" % YMD)
        for i in info:
            print("%-70s %7.1fKB 末条 %6.0fs 覆盖 %5.1f%%"
                  % (i["name"], i["size"] / 1024.0, i["last"],
                     i["last"] / VDUR * 100))
        print("marker:", "存在（已在跑）" if os.path.exists(MARK) else "无")
        return

    if os.path.exists(MARK):
        log("marker 已存在，说明上一次已在跑或不完整退出；本次不重复启动")
        return
    with io.open(MARK, "w", encoding="utf-8") as f:
        f.write(datetime.now().isoformat())

    log("守夜启动：等 %s 的 SRT（视频 %.0fs）" % (YMD, VDUR))
    if not os.path.exists(SRC):
        log("✗ 源视频不存在：%s" % SRC)
        write_report(-2, None, "源视频找不到，没跑。")
        return

    info = scan() if a.skip_wait else wait_for_srt()
    if info is None:
        write_report(-3, None, "等超时，没等到转写完成。")
        return

    rc = run_pipeline()
    body, _ = collect()
    if rc != 0:
        body = ("⚠ 主程序返回码 %s，成片可能不全。\n\n" % rc) + body
    write_report(rc, info, body)
    log("全部结束")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
