# -*- coding: utf-8 -*-
"""intro_start_check.py —— 前奏起点自检（原曲对齐）

用法：
  python tools/intro_start_check.py --src <录播.mp4> --ref <原曲.mp3> --cut-start 4133.7
  python tools/intro_start_check.py --src <录播.mp4> --title <歌名> --artist <歌手> --cut-start 4133.7

退出码：
  0  定位成功且自洽（残差中位 ≤ 0.35s）
  2  定位失败或不可信 → 该切点不应直接出片
  3  参数/文件问题

判据（见 RULES §173）：
  · 12 移调搜索 —— 她常升降调唱，chroma 不旋转就匹不上
  · 全曲窗口   —— 窗口必须覆盖整首歌，否则中后段参考片段会匹到任意相近段
  · 能量级精修 —— 切点落在静音谷底，不切在字上
  · 全曲残差   —— 逐段回查，偏差必须全片一致
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True, help="录播文件")
    ap.add_argument("--ref", help="原曲参考音频（给了就不再联网匹配）")
    ap.add_argument("--title", help="歌名（配合 --artist 联网匹配原曲）")
    ap.add_argument("--artist", default="", help="歌手（歌词版本歌手）")
    ap.add_argument("--cut-start", type=float, required=True,
                    help="粗切点（SRT/LLM 给的演唱起点，容差 ±40s）")
    ap.add_argument("--song-dur", type=float, default=None,
                    help="原曲有声时长；缺省用参考音频实测")
    ap.add_argument("--ffmpeg", default="ffmpeg")
    ap.add_argument("--workdir", default=os.getcwd())
    args = ap.parse_args()

    if not os.path.exists(args.src):
        print("录播不存在: %s" % args.src)
        return 3

    from songcut import intro_start as IS

    ref = args.ref
    if not ref:
        if not args.title:
            print("需要 --ref 或 --title")
            return 3
        from songcut import timeline_sync as TS
        mi = TS.match_ref(args.title, args.artist, args.workdir)
        if not mi.get("ok"):
            print("原曲匹配失败: %s" % mi.get("reason"))
            return 2
        ref = mi["ref"]
        print("原曲: %s (id=%s)" % (ref, mi.get("sid")))
    if not os.path.exists(ref):
        print("参考音频不存在: %s" % ref)
        return 3

    r = IS.detect(args.ffmpeg, args.src, ref, args.cut_start, song_dur=args.song_dur)
    print("--- 证据 ---")
    for k in ("ok", "intro_abs", "cut_start", "rot", "rot_ratio", "score",
              "residual_med", "residual_max", "rise_db", "onset_env", "valley",
              "live_win", "ref_music"):
        print("  %-13s %s" % (k, r.get(k)))
    if r.get("offsets"):
        print("  残差样本     %s" % r["offsets"])
    if r.get("notes"):
        print("  说明         %s" % "；".join(r["notes"]))

    if not r.get("ok"):
        print("\n结论: FAIL —— 该切点不应直接出片")
        return 2
    print("\n结论: OK —— 切点应为 %.3f（起音 %.3f，前奏提前量 %.2fs）"
          % (r["cut_start"], r["intro_abs"], r["intro_abs"] - r["cut_start"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
