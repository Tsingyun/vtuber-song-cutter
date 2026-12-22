"""Contracts shared by the cut, timing, render and delivery stages."""
import os
from typing import NamedTuple, Optional


class Assets(NamedTuple):
    fetch_name: str
    artist: str
    tags: str
    lyrics: Optional[str]
    source_lyrics: str
    cover: Optional[str]
    info: dict


class Performance(NamedTuple):
    start: float
    end: float
    onset: Optional[float]
    rough: dict
    reference: Optional[dict]
    intro: Optional[dict]
    entry: Optional[dict]
    version: str
    sync: dict


class Axis(NamedTuple):
    lyrics: str
    reference: str
    source: str
    offset: Optional[float]


def mux(ffmpeg, job, audio, destination, bitrate, run, log):
    """Audio and video already live in a private staging directory."""
    cover = float(job.get("cover_sec") or 0)
    filters = ["apad"]
    if cover > .001:
        filters.insert(0, "adelay=%d:all=1" % round(cover * 1000))
    rc, _, error = run([ffmpeg, "-y", "-v", "error", "-i", job["out"], "-i", audio,
                        "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy",
                        "-af", ",".join(filters), "-c:a", "aac", "-b:a", bitrate,
                        "-movflags", "+faststart", "-shortest", destination])
    if rc:
        raise RuntimeError("混流失败，保留 %s：%s" % (job["out"], error[-300:]))
    try:
        os.remove(job["out"])
    except OSError as exc:
        log("中间片清理失败 " + str(exc))


def receipt(job, performance, assets, axis, snapshots, dec, _album, _album_year, log):
    cs, ce, onset_abs, ref, _, _, _e3, _e3_ver, sync = performance
    lrc_snap, src_snap = snapshots
    head_pad = job["head_pad"]
    linfo, artist = assets.info, assets.artist
    tl_src, tl_offset = axis.source, axis.offset
    tl_brief = None
    if sync.get("ok"):
        tl_brief = {k: sync[k] for k in ("slope", "onset_abs", "song_end_abs", "song_len",
                                         "rms", "med", "n", "sim", "corrected", "head")}
    _od = linfo.get("netease_duration_ms")
    if _od:
        _od = round(_od / 1000.0, 1)
        _dev = (ce - cs) / _od
        log("  原曲时长比对: 成片 %.1fs vs 原曲 %.1fs（%+.0f%%）" % (ce - cs, _od, (_dev - 1) * 100))
        if _dev > 1.10 or _dev < 0.93:
            log("  ⚠ 时长偏差超限（上限 +10%% / 下限 −7%%）：短了优先查前奏是否被掐"
                "（比对官方 LRC 首行偏移），长了查是否混入歌后闲聊；"
                "核定 seg.cut_start_abs/cut_end_abs 后 --force 重渲")
    expected_frames = (round(60 * job["cover_sec"]) + round(60 * job["tail_sec"])
                       + round(60 * (job["duration"] + job["head_pad"])))
    return {"lrc_path": lrc_snap, "lrc_src_path": src_snap, "expected_frames": expected_frames,
            "cut_start": cs, "cut_end": ce, "head_pad": round(head_pad, 3),
            "cover_sec": round(float(job.get("cover_sec") or 0.0), 3),
            "tail_sec": round(float(job.get("tail_sec") or 0.0), 3),
            "fade_sec": round(float(job.get("fade_sec") or 0.0), 3),
            # ⚠ artist 必须带出去（2026-12-08 实测）：produce_one 的返回值缺这一项时，
            #    主流程 entry = {..., **ref_extra} 里就没有 artist，manifest 全写 null ——
            #    画面是对的（job["artist"] 有值），但归档记录看不出原唱，事后无法核对。
            "artist": artist,
            "album": _album, "album_year": _album_year,
            "timeline_offset_s": (round(tl_offset, 2) if tl_offset is not None else None),
            "orig_duration_s": (round(linfo["netease_duration_ms"] / 1000.0, 1)
                                if linfo.get("netease_duration_ms") else None),
            "onset": round(onset_abs, 3) if onset_abs else None,
            "entry_shift": round(cs - ref["cut_start"], 3),
            # v3 检测摘要（台账用）：切点由谁定、置信度多少、是否需复核
            "entry_v3": ({"cut_start": round(float(_e3["cut_start"]), 3),
                          "confidence": _e3.get("confidence"),
                          "level": _e3.get("level"),
                          "need_review": bool(_e3.get("need_review")),
                          "version": _e3_ver,
                          "reason": (_e3.get("reason") or "")[:80]}
                         if (_e3 and _e3.get("ok")) else None),
            "timeline_source": tl_src, "timeline": tl_brief,
            "lyrics_source": linfo.get("lyrics_source"),
            "cover_source": linfo.get("cover_source"),
            "scheme": dec["scheme"], "scheme_name": dec["name"],
            "scheme_reason": dec["reason"], "scheme_auto": dec["auto"],
            "scheme_signals": dec["signals"]}


