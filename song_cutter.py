#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
song_cutter.py —— 全自动歌切主脚本

流程：SRT 转写 → 在线歌单表当日歌单（权威数据源）+ LLM 识别（google_search 联网核对）
      → 交叉验证修正歌名 → 切 MP3
      → 波形精修切点（伴奏起点定位 / 尾音静音果断切分，缓冲含讲话则提前截断）
      → 提取 MP3 → 歌词/封面自动匹配（LRCLIB → 网易云）
      → 播放器界面离线逐帧渲染 4K60（canvas → JPEG 流 → ffmpeg libx264 钉码率）
      → ffmpeg 混流 → ffprobe 规格校验 → 自动清理临时文件（仅留视频成品）

      --raw-cut：保留旧的「直接切源视频」档（产物为原始画面切片）

用法：
  python song_cutter.py --date 2026-09-25                # 完整流程
  python song_cutter.py --date 2026-09-25 --dry-run      # 只识别不切
  python song_cutter.py --date 2026-09-25 --redetect     # 强制重跑 LLM 识别
  python song_cutter.py --date 2026-09-25 --min-confidence 0.6
  python song_cutter.py --date 2026-09-25 --refresh-kdocs   # 强制重拉在线歌单表
  python song_cutter.py --date 2026-09-25 --keep-mp3        # 保留 MP3（默认验证通过后删除）

约定：
  * SRT 复用上游转写项目产物（全场统一时间轴，与视频 0 点对齐）；
  * LLM 配置可复用外部 config.json 的 summarize 段（模型 + 代理），见 config.json 的 llm_config；
  * 视频源用「录播根目录/日期/」下的压缩归档 MP4（音轨无损，源为 1080P60）；
  * 幂等：识别结果与切割成品均存在时跳过；日志写 cuts/<date>/cutter.log。
"""
import argparse
import difflib
import glob
import io
import json
import os
import random
import re
import shutil
import tempfile
import subprocess
import sys
import time
from pathlib import Path

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
from songcut import chunks, delivery, memo, stages, production, transcript as structured
from songcut import config as CFG                     # noqa: E402  集中配置（config.json）
from songcut import lyrics_fetch                      # noqa: E402  歌词/封面自动匹配
from songcut import lyric_align                       # noqa: E402  歌词时间轴对齐
from songcut import ctc_align                         # noqa: E402  CTC 强制对齐
from songcut import char_align                        # noqa: E402  字符级强制对齐（Paraformer 逐字时间戳）
from songcut import wave_refine                       # noqa: E402  波形边界精修
from songcut import decor_pick                        # noqa: E402  标题装饰方案自动匹配
from songcut import timeline_sync                     # noqa: E402  切入点检测 + 时间轴同步
from songcut import intro_start                       # noqa: E402  前奏起点（原曲对齐，权威）
from songcut import entry_detector_v3 as ENTRY3       # noqa: E402  正式演唱切入点 v3（事件识别）
from songcut import spec as SPEC                     # noqa: E402  成片规格唯一真源（RULES §86）
try:
    from songcut import qc as QC                       # noqa: E402  成片自检（PASS/WARN/BLOCK 判定化）
except Exception as _qc_e:                             # numpy 缺失等 → 自检降级，不阻断主流程
    QC = None
    _QC_IMPORT_ERR = str(_qc_e)

SRT_DIR = CFG.expand(CFG.get("srt_dir") or "")
SUM_CFG = CFG.expand(CFG.get("llm_config") or "")
REC_ROOT = CFG.expand(CFG.get("recording_root") or "")
DEFAULT_WORKDIR = CFG.expand(CFG.get("workdir") or ROOT)
SONG_LIB_JSON = CFG.expand(CFG.get("song_library_json") or "")

# 在线歌单表（当日演唱歌名的权威数据源）：地址与表序号见 config.json 的 songlist 段
KDOCS_URL = CFG.path("songlist", "url", default="") or ""
KDOCS_SHEET_INDEX = int(CFG.path("songlist", "sheet_index", default=3) or 3)
KDOCS_TTL_H = int(CFG.path("songlist", "ttl_hours", default=12) or 12)   # 歌单缓存有效期（小时）
KDOCS_FETCH_CJS = os.path.join(ROOT, "renderer", "kdocs_fetch.cjs")
NODE_CANDIDATES = CFG.node_candidates()
NODE_PATH_ENV = CFG.node_modules_path()

# live 版式（主播画面 + 动态歌词）渲染器：NVDEC 解码 + moderngl 合成 + NVENC 编码
_LIVE_RENDER = os.path.join(ROOT, "renderer", "live_render.py")
_FACE_TRACK = os.path.join(ROOT, "tools", "face_track.py")
# 只到切点/时间轴/MP3 为止，不渲染（--no-render，调试切入点专用）：
# 验证切入点或歌词轴改动时，没必要为每首歌等 3~4 分钟渲染，更不能覆盖已有成片。
NO_RENDER = False
# 复核成片模式：待复核/闸门拦截的歌曲仍渲染一版供人工核看，但不进入正式台账。
REVIEW_CANDIDATE = False

# 画面底部注释行的字数上限：只放得下一句短句（中文 ≈40 字）
NOTE_MAX_CHARS = 40
# 切点自检：ASR 对齐推出的「原曲起点 − 切点」超过此值 → 判切点没对齐。
# 负值 = 起点晚于原曲起点（前奏被掐）；正值 = 起点早于原曲起点（混入多余静音/说话）。
TL_OFFSET_WARN_S = 3.0
MIN_SEC, MAX_SEC = 40, 900          # 单首合理区间
LRC_OVERRIDE = ""                   # --lrc-override：人工核定的歌词时间轴
PAD_START, PAD_END = 1.5, 2.0       # 边界留白（秒）

# ---- 成片输出规格（2026-09-29 起默认 4K60：1080P 下小字与歌词边缘不够锐利） ----
# res=2 → 3840×2160（画布放大 + setTransform 整体缩放，设计坐标恒为 1920×1080）
# res=1 → 1920×1080（回退档，渲染快约 4 倍）
OUT_RES = 2
# 视频码率(bps)：B站「真 4K」不被强制二压的安全区间是 16000~18500 kbps，
# 超过 19000 反而必然触发二压、画质更低；取中值 18 Mbps。
OUT_BITRATE = 18_000_000
# 音轨：B站要求 AAC-LC、≤320 kbps、双声道，取上限
OUT_AUDIO_BR = "320k"
# 编码器：4K 必须走 ffmpeg（Chromium 软件 H.264 码率控制饱和，实测 18 Mbps 目标只能出 4.24 Mbps）

# ---- 结尾渐隐（2026-12-03）----
# 旧片收得太硬：唱完最后一字画面直接停住，观感像被掐断。现在在歌曲结束前
# FADE_SEC 开始压暗，歌末落在全黑，再保持 TAIL_SEC 黑场收尾。
# ⚠ 只加**画面**帧（音轨由混流侧 apad 补静音），音频内容一秒都不动。
FADE_SEC = 2.6                     # 渐隐时长（秒）：在「歌曲真正结束」之前启动
TAIL_SEC = 0.7                     # 渐隐完成后的纯黑保持（秒）

RENDER_TMP_ROOTNAME = "_render_tmp"  # 中间产物根目录（与 cuts/ 物理隔离）
GB = 1024 ** 3
MB = 1024 ** 2
# 码率验收下限（kbps）：低于此值视为未达标（用户要求「至少 4000」防二压模糊）。
# 4K 目标 18 Mbps，留足余量；res=1 同口径校验。
MIN_VIDEO_KBPS = 4000
# 第 N 次演唱编号：写入左下角档案号「<前缀>·P.N」；None 时退回仅前缀
PERF_NO = None


def footer_left_text():
    """左下角档案号文案：有演唱编号 → <前缀>·P.<N>，否则仅 <前缀>。
    前缀取 config.json 的 streamer.archive_prefix。"""
    pfx = CFG.path("streamer", "archive_prefix", default="SONG ARCHIVE") or "SONG ARCHIVE"
    return ("%s·P.%d" % (pfx, PERF_NO)) if PERF_NO else pfx


# ---------------- 基础工具 ----------------
# ---------------- 基础工具 ----------------
def log(msg, level="info", **kv):
    """控制台/文本日志 + 结构化事件流。

    为什么要第二份：全仓 604 处 print 没法统计「哪一环在降级、慢在哪」。
    这里保留人读的文本，同时把同一句话写进 events.jsonl（一行一个 JSON），
    之后无论是 grep 还是脚本汇总都不必再解析中文。level 只是粗分档
    （info / warn / fail），不引入 logging 的层次体系 —— 管线是脚本，不是服务。
    """
    line = time.strftime("[%H:%M:%S] ") + msg
    print(line, flush=True)
    if log._fh:
        log._fh.write(line + "\n")
        log._fh.flush()
    if log._ev:
        try:
            rec = {"t": round(time.time(), 3), "level": level, "msg": msg}
            rec.update(kv)
            log._ev.write(json.dumps(rec, ensure_ascii=False) + "\n")
            log._ev.flush()
        except Exception:
            pass          # 事件流永远不许影响主流程


log._fh = None
log._ev = None


def open_log(workdir, date):
    d = os.path.join(workdir, "cuts", date)
    os.makedirs(d, exist_ok=True)
    log._fh = io.open(os.path.join(d, "cutter.log"), "a", encoding="utf-8")
    # 结构化事件流：一行一个 JSON（时间戳/级别/消息/附带的键值）。
    # 逐首的耗时、降级原因、闸门结论都往这里写，之后才能回答「慢在哪一环」。
    log._ev = io.open(os.path.join(d, "events.jsonl"), "a", encoding="utf-8")


log._fh = None


def hms_to_sec(s):
    s = s.strip()
    parts = s.split(":")
    parts = [p.replace(",", ".") for p in parts]
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    return float(parts[0])


def sec_to_hms(t):
    t = max(0, int(round(t)))
    return "%02d:%02d:%02d" % (t // 3600, (t % 3600) // 60, t % 60)


def run(cmd, timeout=1800):
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    return p.returncode, p.stdout, p.stderr


# ---------------- SRT 解析 ----------------
def parse_srt(path):
    _, events = structured.load(path)
    if events:
        return [cue.entry() for cue in events if cue.text]
    txt = io.open(path, encoding="utf-8-sig").read()
    pat = re.compile(r"(\d{2}:\d{2}:\d{2},\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2},\d{3})\s*\n(.*?)(?=\n\n|\Z)", re.S)
    out = []
    for m in pat.finditer(txt):
        s, e, t = hms_to_sec(m.group(1)), hms_to_sec(m.group(2)), m.group(3).strip()
        if t:
            out.append((s, e, t))
    out.sort(key=lambda x: x[0])
    return out


# ---------------- LLM 识别（L2） ----------------
SYSTEM_PROMPT = (
    "你是直播录播分析助手，擅长从语音转写文本中定位唱歌片段。"
    "输出必须是严格合法的 JSON，不要任何多余文本、注释或 markdown 代码围栏。"
)

USER_TMPL = """下面是一场直播的语音转写（每行形如 [HH:MM:SS] 文本，时间为该句在录播中的起点）。
请找出其中所有「唱歌片段」：主播完整演唱一首歌的段落（清唱、跟伴奏唱、哼唱整段都算）。
不算：随口哼一两句、只放原曲不唱、只是聊到歌名。

要求：
1. 每个片段给出 start / end（格式 HH:MM:SS，与转写时间轴同一坐标系）：
   - start：开始演唱的时刻（若唱歌前有报歌名/互动，取互动结束后真正开唱的时间）；
   - end：唱完收尾的时刻（唱完后的鼓掌/感谢不算）。
2. title_guess：歌名。请结合歌词内容与上下文判断，并纠正转写中的谐音错误（转写常把歌名/歌词听错）。
   ★ 重要：先拿识别出的歌词与文末「参考歌单」比对，能用歌单里的歌名解释的，必须直接采用歌单原名；
   歌单外的歌，请凭歌词特征检索核实真实歌名（不要凭模糊印象猜近音词）；
   检索后仍确定不了的才写"未知"，不要编造。
3. lang：歌曲主要语言（zh/ja/en/other）。
4. confidence：0~1 的整体把握（识别确定且边界清晰给高分）。
5. evidence：1~2 条原文依据（逐字引用转写里的句子，如报歌名的话或歌词行）。
6. 按演唱顺序输出；宁缺毋滥，没把握的片段 confidence 如实给低分。

转写全文如下：
{transcript}

参考歌单（主播唱过的歌，歌名以此为准，每行一个）：
{song_library}
"""


def load_sum_cfg():
    """载入 LLM 配置。

    优先 config.json 的 llm_config 所指文件（沿用上游结构：summarize 段 + paths 段）；
    未配置时回退到 config.json 的 llm 段，保证全新克隆也能给出可照做的提示。
    """
    if SUM_CFG and os.path.exists(SUM_CFG):
        return json.load(io.open(SUM_CFG, encoding="utf-8"))
    llm = CFG.get("llm") or {}
    log("提示：未配置 llm_config，改用 config.json 的 llm 段（模型 %s）" % (llm.get("model") or "未设置"))
    return {"summarize": llm, "paths": {}}


# 备用模型链：主模型过载（503）或配额（429）时依次顶替。
# 不写进共享 config（那套被上游总结流程用着），只在本模块兜底。
DETECT_MODEL_FALLBACKS = ("gemini-3.5-flash", "gemini-2.5-flash",
                          "gemini-3.7-flash", "gemini-3.6-flash", "gemini-3.8-flash")


def _model_chain(sc):
    first = sc.get("model") or "gemini-3.8-flash"
    seen, chain = set(), []
    for mm in [first] + list(sc.get("fallback_models") or []) + list(DETECT_MODEL_FALLBACKS):
        if mm and mm not in seen:
            seen.add(mm)
            chain.append(mm)
    return chain


def _call_google(sc, system_prompt, user_content):
    """调用 Gemini 生成；失败按「接地 → 无接地 → 换模型」逐级降级。

    两个坑（2026-11-24 实测）：
    ① `google_search` 接地走**独立配额**，配额耗尽时只回 429。旧实现把它当整体
       配额受限直接降级 GLM，而 GLM 对「整段转写找唱歌片段」只会**逐行吐废条目**
       （start==end、把闲聊当歌）→ 识别结果清零，且日志看着像"本段没唱"。
       ⇒ 429 先去掉接地重试，识别不需要联网（歌名核实在出片前人工做）。
    ② 主模型（gemini-4-hydrogen）会回 503「high demand」，属瞬时过载，但同一 key
       下的 3.5-flash / 2.5-flash 当时正常。⇒ 必须带模型降级链，别把单模型
       的过载当成整条通道挂掉。
    ③ 推理型模型 thinking 会吃掉输出预算，8192 时见过 finishReason=MAX_TOKENS
       但 text 为空；输出上限抬到 16k 起，空回复则换模型。
    """
    import requests
    base = (sc.get("api_host") or
            "https://generativelanguage.googleapis.com/v1beta/models").rstrip("/")
    proxies = None
    if sc.get("proxy"):
        proxies = {"http": sc["proxy"], "https": sc["proxy"]}
    try:
        max_out = max(16384, int(sc.get("max_output_tokens") or 0))
    except Exception:  # noqa
        max_out = 16384
    root = {
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_content}]}],
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": max_out},
    }
    bodies = [dict(root, tools=[{"google_search": {}}]), root]   # 先带接地，429 再去接地
    errs = []
    primary = sc.get("model") or ""
    for model in _model_chain(sc):
        url = "%s/%s:generateContent?key=%s" % (base, model, sc.get("api_key", ""))
        drop_model = False
        for bi, body in enumerate(bodies):
            for attempt in (1, 2):
                try:
                    r = requests.post(url, json=body, timeout=(20, 600), proxies=proxies)
                except Exception as e:  # noqa
                    errs.append("%s 网络错误 %s" % (model, repr(e)[:60]))
                    time.sleep(5 * attempt)
                    continue
                if r.status_code == 200:
                    cand = (r.json().get("candidates") or [{}])[0]
                    text = "".join(p.get("text", "") for p in
                                   ((cand.get("content") or {}).get("parts") or []))
                    if text.strip():
                        if model != primary:
                            log("  改用备用模型 %s（%s 不可用）" % (model, primary))
                        if bi:
                            log("  （本次未带搜索接地）")
                        return text
                    errs.append("%s 空回复（%s）" % (model, cand.get("finishReason")))
                    drop_model = True
                    break
                errs.append("%s HTTP %s %s"
                            % (model, r.status_code, r.text[:120].replace("\n", " ")))
                if r.status_code == 429 and bi == 0:
                    log("  %s 搜索接地配额受限（429），去掉接地重试…" % model)
                    break                      # 换下一个 body（无接地）
                drop_model = True              # 5xx / 其余 4xx：放弃本模型
                break
            if drop_model:
                break
        if errs:
            log("  模型 %s 跳过：%s" % (model, errs[-1][:110]))
    raise RuntimeError("LLM 调用失败：" + "；".join(errs[-3:]))


def _call_zhipu(system_prompt, user_content):
    """备用通道：智谱 GLM（OpenAI 兼容），key 取 config.json 的 credentials.glm_credentials_file。"""
    import requests
    _gk = CFG.expand(CFG.path("credentials", "glm_credentials_file",
                              default="~/.songcut/glm_credentials.json"))
    cred = json.load(io.open(_gk, encoding="utf-8"))
    key = cred.get("api_key", "")
    url = "https://open.bigmodel.cn/api/paas/v4/chat/completions"
    payload = {
        "model": "glm-4-flash",
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
        "temperature": 0.2,
        "max_tokens": 8192,
    }
    headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
    last_err = None
    for attempt in range(1, 4):
        try:
            r = requests.post(url, json=payload, headers=headers, timeout=(20, 300))
            if r.status_code == 200:
                msg = (r.json().get("choices") or [{}])[0].get("message") or {}
                text = (msg.get("content") or "").strip()
                if text:
                    return text
                last_err = "空响应"
            else:
                last_err = "HTTP %s: %s" % (r.status_code, r.text[:200])
        except Exception as e:  # noqa
            last_err = repr(e)
        log("  GLM 第 %d 次尝试失败：%s" % (attempt, last_err))
        time.sleep(6 * attempt)
    raise RuntimeError("GLM 调用失败：%s" % last_err)


def call_llm(sc, system_prompt, user_content):
    try:
        return _call_google(sc, system_prompt, user_content)
    except RuntimeError as e:
        log("  " + str(e) + "，切换智谱 GLM 备用通道…")
        return _call_zhipu(system_prompt, user_content)


def extract_json(text):
    """稳健解析 LLM 回复：去代码围栏 → 容忍字符串内换行（strict=False）→
    优先取完整 {"songs":[…]} / 顶层数组，否则收集回复中所有完整的单首对象并去重。"""
    t = text.strip()
    t = re.sub(r"```+(?:json)?", "", t)          # 去掉所有 markdown 围栏标记
    dec = json.JSONDecoder(strict=False)
    positions = sorted([i for i, ch in enumerate(t) if ch in "{["])
    songs_out, seen = [], set()
    for i in positions:
        try:
            obj, _end = dec.raw_decode(t, i)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("songs"), list):
            songs_out = [x for x in obj["songs"] if isinstance(x, dict)]
            break                                 # 完整顶层结构，最优解
        if isinstance(obj, list):
            cand = [x for x in obj if isinstance(x, dict)]
            if cand:
                songs_out, done = cand, True
                break
        if isinstance(obj, dict) and "start" in obj and "end" in obj:
            key = json.dumps(obj, sort_keys=True, ensure_ascii=False)
            if key not in seen:
                seen.add(key)
                songs_out.append(obj)             # 碎裂输出中的完整单首对象，继续扫
    if songs_out:
        return {"songs": songs_out}
    # 空数组是合法结果：「本段没有唱歌片段」的模型常直接回 []，
    # 不能当解析失败（否则会被记成"该段识别失败"，看起来像漏检）
    if re.fullmatch(r"\[\s*\]|\{\s*\"songs\"\s*:\s*\[\s*\]\s*\}", t.strip()):
        return {"songs": []}
    raise ValueError("回复中找不到合法 JSON：" + t[:200])


def load_song_library():
    """从统计站歌曲库导出歌名清单（每行一个），失败返回空串。"""
    try:
        data = json.load(io.open(SONG_LIB_JSON, encoding="utf-8"))
        names = sorted({d["song_name"] for d in data if d.get("song_name")})
        return "\n".join(names)
    except Exception as e:  # noqa
        log("警告：歌曲库加载失败（%s），识别将不接地歌单" % e)
        return ""


_LIB_CACHE = None


def lookup_library_artist(title):
    """从统计站曲库查歌名的原唱歌手，作为歌词抓取的 artist_hint。

    同名歌曲极多（如《泡泡》就有牛佳钰、娃娃 Waa Wei 两版），不带歌手提示时
    LRCLIB / 网易云搜索会把「搜索排序第一」当成正确版本，导致成片配了不相干的歌词。
    """
    global _LIB_CACHE
    if not SONG_LIB_JSON:
        return ""
    if _LIB_CACHE is None:
        try:
            _LIB_CACHE = json.load(io.open(SONG_LIB_JSON, encoding="utf-8"))
        except Exception:
            _LIB_CACHE = []
    tn = norm_title(title)
    if not tn:
        return ""
    for d in _LIB_CACHE or []:
        if norm_title(d.get("song_name") or "") == tn:
            return (d.get("artist") or "").strip()
    return ""


# ---------------- 在线歌单表（权威歌名数据源） ----------------
def fetch_kdocs_songs(workdir, force=False):
    """读取在线歌单表（第 3 表）（kdocs_fetch.cjs 经 WPS JSAPI 抓取）。
    成功 → 返回 {songs_by_date: {date: [{name, requester, note}]}} 并写缓存；
    失败 → 打印具体原因，返回 None（调用方回退到 LLM 识别方案）。"""
    cache = os.path.join(workdir, "kdocs_songs.json")
    if not force and os.path.exists(cache):
        age_h = (time.time() - os.path.getmtime(cache)) / 3600
        if age_h < KDOCS_TTL_H:
            try:
                d = json.load(io.open(cache, encoding="utf-8"))
                if d.get("ok"):
                    log("歌单表：使用缓存（%.1fh 前，%d 天记录）" % (age_h, d.get("days", 0)))
                    return d
            except Exception:
                pass
    if not os.path.exists(KDOCS_FETCH_CJS):
        log("回退原因：找不到取数脚本 %s" % KDOCS_FETCH_CJS)
        return None
    env = dict(os.environ)
    env["NODE_PATH"] = NODE_PATH_ENV
    for node in NODE_CANDIDATES:
        if not (shutil.which(node) or os.path.exists(node)):
            continue
        log("读取在线歌单表（%s）…" % KDOCS_URL)
        try:
            p = subprocess.run([node, KDOCS_FETCH_CJS, cache, KDOCS_URL],
                               capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=180, env=env)
        except Exception as e:
            log("回退原因：调用 node 失败（%s）" % e)
            continue
        if p.returncode == 0 and os.path.exists(cache):
            try:
                d = json.load(io.open(cache, encoding="utf-8"))
                if d.get("ok"):
                    log("金山文档歌单获取成功：%d 天记录" % d["days"])
                    return d
                log("回退原因：%s" % d.get("error"))
            except Exception as e:
                log("回退原因：取数结果解析失败（%s）" % e)
        else:
            detail = (p.stdout or p.stderr or "").strip()[:200]
            log("回退原因：kdocs_fetch 退出码 %s%s" % (p.returncode, "，" + detail if detail else ""))
    log("回退原因：所有 node 候选均不可用或抓取失败")
    return None


def kdocs_titles_for(kdocs, date):
    """取某日的确认歌名列表（按表格行序=演唱顺序）。"""
    if not kdocs:
        return []
    return [s["name"] for s in (kdocs.get("songs_by_date") or {}).get(date, []) if s.get("name")]


def norm_title(t):
    return re.sub(r"[\s\u3000·・～~\-—_（）()【】\[\]]", "", str(t)).lower()


def cross_validate_titles(songs, expected):
    """用金山文档当日歌单交叉验证并修正识别歌名。返回修正条数。"""
    if not expected:
        return 0
    exp_norm = {norm_title(x): x for x in expected}
    used, fixed = set(), 0
    for sng in songs:
        g = norm_title(sng["title_guess"])
        if g in exp_norm:
            sng["title_source"] = "kdocs"
            used.add(g)
            continue
        best_n, best_src, score = None, None, 0.0
        for en, eo in exp_norm.items():
            if en in used:
                continue
            r = difflib.SequenceMatcher(None, g, en).ratio()
            if r > score:
                best_n, best_src, score = eo, en, r
        if best_src and score >= 0.55:
            old = sng["title_guess"]
            sng["title_guess"] = best_n
            sng["title_source"] = "kdocs"
            sng["kdocs_similarity"] = round(score, 2)
            used.add(best_src)
            fixed += 1
            log("  歌名修正（金山文档，相似度 %.2f）：%s → %s" % (score, old, best_n))
        else:
            sng["title_source"] = "llm"
    if len(expected) != len(songs):
        log("  ⚠ 数量对账：统计表当日 %d 首，识别 %d 首（请人工复核漏检/多检）" % (len(expected), len(songs)))
    else:
        log("  数量对账：统计表与识别结果一致（%d 首）✓" % len(expected))
    missing = [x for x in expected if norm_title(x) not in used]
    if missing:
        log("  ⚠ 统计表中有、但未识别到：%s" % "、".join(missing))
    extra = [s["title_guess"] for s in songs if s.get("title_source") == "llm"]
    if extra:
        log("  ℹ 清单外识别出的歌：%s" % "、".join(extra))
    return fixed


def _clean_time_field(v):
    """从 LLM 给出的时间字段中提取 HH:MM:SS（容忍混入的换行/围栏等垃圾字符）。"""
    m = re.search(r"(\d{1,2}):(\d{2}):(\d{2})", str(v))
    return m.group(0) if m else str(v)


DETECT_CHUNK_CTX = 120.0   # 分块识别：块前后各带多少秒上下文（防跨界歌被切半）


def _build_detect_prompt(transcript, lib, expected_titles, chunk_note=""):
    """拼识别提示词；chunk_note 非空时置顶（分块模式的时间轴说明）。"""
    prompt = (USER_TMPL.replace("{transcript}", transcript)
                       .replace("{song_library}", lib or "（歌单加载失败，跳过接地）"))
    if expected_titles:
        prompt += ("\n\n★ 今日已确认歌单（在线歌单表当日记录，权威参考，按演唱顺序）：\n"
                   + "\n".join("%d. %s" % (i + 1, t) for i, t in enumerate(expected_titles))
                   + "\n要求：识别片段应与该清单一一对应（数量与顺序尽量一致）；"
                     "title_guess 必须直接采用清单中的歌名原文，不要改写；"
                     "若本场未唱清单中的某首、或唱了清单外的歌，请在 evidence 中说明。")
    if chunk_note:
        prompt = chunk_note + "\n\n" + prompt
    return prompt


def _parse_song_item(sng, idx=0):
    """把 LLM 给出的单个片段清洗成内部结构；不可用时返回 None。"""
    try:
        st = hms_to_sec(_clean_time_field(sng.get("start", "")))
        en = hms_to_sec(_clean_time_field(sng.get("end", "")))
    except Exception:
        log("  丢弃无法解析时间的条目 #%d" % (idx + 1))
        return None
    reversed_time = en <= st
    if reversed_time:
        st, en = en, st
    return {
        "needs_review": bool(sng.get("needs_review") or reversed_time
                             or not MIN_SEC <= en - st <= MAX_SEC),
        "title_guess": str(sng.get("title_guess") or "未知").strip() or "未知",
        "start": st, "end": en,
        "lang": str(sng.get("lang") or "zh"),
        "confidence": float(sng.get("confidence") or 0.5),
        "evidence": sng.get("evidence") or [],
    }


def _merge_song_items(items):
    """合并分块识别结果。

    跨界歌会被相邻两块各看到一半（块间带 DETECT_CHUNK_CTX 秒上下文），
    所以「时间区间重叠」即视为同一首：取并集，歌名优先保留非「未知」的那个。
    现场重唱的两段中间隔着整段间奏、区间不重叠，仍是两条。
    """
    out = []
    for it in sorted(items, key=lambda x: (x["start"], -x["end"])):
        hit = None
        for o in out:
            inter = min(o["end"], it["end"]) - max(o["start"], it["start"])
            shorter = min(o["end"] - o["start"], it["end"] - it["start"])
            if (shorter > 0 and inter > 0.4 * shorter) or abs(o["start"] - it["start"]) <= 20:
                hit = o
                break
        if hit is None:
            out.append(dict(it))
            continue
        hit["needs_review"] = bool(hit.get("needs_review") or it.get("needs_review"))
        hit["start"] = min(hit["start"], it["start"])
        hit["end"] = max(hit["end"], it["end"])
        hit["confidence"] = max(hit.get("confidence", 0), it.get("confidence", 0))
        if hit.get("title_guess") in (None, "", "未知") and \
                it.get("title_guess") not in (None, "", "未知"):
            hit["title_guess"] = it["title_guess"]
        for ev in (it.get("evidence") or []):
            if ev not in (hit.get("evidence") or []):
                hit.setdefault("evidence", []).append(ev)
    out.sort(key=lambda x: x["start"])
    return out


def _detect_chunked(cfg, entries, lib, expected_titles, out_json, chunk_sec,
                    delay=5.0, ctx=DETECT_CHUNK_CTX, force=False):
    """分块识别：长转写整篇灌入时备用通道召回率断崖（RULES §148）。

    块内时间戳仍是全场绝对时间，模型无需偏移；越界片段按块窗口丢弃。
    返回 (items, failed)；failed 里是识别失败或不可解析的段，需人工复核。
    """
    t0, t1 = entries[0][0], entries[-1][1]
    bounds, t = [], t0
    while t < t1:
        bounds.append((t, t + chunk_sec))
        t += chunk_sec
    items, failed = [], []
    for i, (lo, hi) in enumerate(bounds, 1):
        sub = [(s, e, x) for s, e, x in entries if lo - ctx <= s < hi]
        if not sub:
            chunks.checkpoint(str(out_json) + ".chunks", ["empty", lo, hi], lambda: [], index=i)
            continue
        seg_txt = "\n".join("[%s] %s" % (sec_to_hms(s), x.replace("\n", " "))
                             for s, e, x in sub)
        note = ("【分段说明】本场转写过长，已切成 %d 段分别识别，这是第 %d 段（本段 %d 句）。\n"
                "时间戳均为全场绝对时间，与完整转写同一坐标系，不要做任何偏移。\n"
                "只输出 start 落在 %s ~ %s 之间的片段；"
                "若一首歌在第 %d 段开始前就已起唱、仅因上下文被带入，不要重复输出。"
                % (len(bounds), i, len(sub), sec_to_hms(lo), sec_to_hms(hi), i))
        prompt = _build_detect_prompt(seg_txt, lib, expected_titles, note)
        log("  分块 %d/%d：%s ~ %s（%d 句）…"
            % (i, len(bounds), sec_to_hms(lo), sec_to_hms(hi), len(sub)))
        def recognize():
            raw = call_llm(cfg["summarize"], SYSTEM_PROMPT, prompt)
            data = json.loads(re.sub(r"```(?:json)?", "", raw).strip(), strict=False)
            songs = data if isinstance(data, list) else data["songs"]
            if not isinstance(songs, list):
                raise ValueError("无有效歌单")
            found = []
            for k, song in enumerate(songs):
                it = _parse_song_item(song, k)
                if it and song.get("timebase", "absolute") == "local":
                    it["start"] += lo
                    it["end"] += lo
                if not it or not lo - 5 <= it["start"] < hi + 5:
                    raise ValueError("分块坐标越界或无效")
                found.append(it)
            if i < len(bounds) and delay > 0:
                time.sleep(delay)
            return found

        try:
            items.extend(chunks.checkpoint(str(out_json) + ".chunks",
                                          [cfg["summarize"], SYSTEM_PROMPT, prompt, lo, hi, MIN_SEC, MAX_SEC,
                                           stages.versions(_detect_chunked, _parse_song_item)],
                                          recognize, force, index=i))
        except Exception as exc:
            failed.append((i, sec_to_hms(lo), sec_to_hms(hi), str(exc)[:120]))
    return _merge_song_items(items), failed


def same_path(a, b):
    """路径比较不受分隔符/相对写法影响（D:/x 与 D:\\x 视为同一文件）。"""
    try:
        return os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b)))
    except (TypeError, ValueError):
        return a == b


def detect_songs(cfg, date, srt_path, out_json, force=False, expected_titles=None):
    fingerprint = memo.content_key(srt_path)
    lib = load_song_library()
    signature = chunks.digest([cfg.get("summarize"), SYSTEM_PROMPT, USER_TMPL, expected_titles, lib,
                               MIN_SEC, MAX_SEC, PAD_START, PAD_END, DETECT_CHUNK_CTX,
                               stages.versions(_recognize, _detect_chunked, _parse_song_item, _merge_song_items,
                                               _build_detect_prompt, parse_srt, "transcript")])
    pending = str(out_json) + ".pending"
    if os.path.exists(out_json) and not force and not os.path.exists(pending):
        data = json.load(io.open(out_json, encoding="utf-8"))
        log("识别缓存已存在：%s（%d 首，--redetect 可重跑）" % (out_json, len(data.get("songs", []))))
        if (data.get("date", date) == date and data.get("complete", True) and data.get("srt_sha256", fingerprint) == fingerprint
                and not data.get("failed_chunks") and same_path(data.get("srt"), srt_path)):
            # Historical segments and human corrections remain authoritative.
            if ("detection_key" not in data or data["detection_key"] == signature
                    or data.get("generated_digest") != chunks.digest(data.get("songs"))):
                return data

    cache = stages.StageCache(os.path.dirname(os.path.abspath(out_json)), log)
    result = cache.run(
        "recognition", [fingerprint, signature, date, str(srt_path)],
        lambda: _recognize(cfg, date, srt_path, out_json, force, expected_titles, lib,
                           fingerprint, pending, signature),
        code=(_recognize, _detect_chunked), refresh=force or os.path.exists(pending),
        accept=lambda v: bool(v["songs"]) and v["complete"])
    delivery.atomic_json(out_json, result)
    if os.path.exists(pending):
        os.remove(pending)
    log("识别完成：%d 首 → %s" % (len(result["songs"]), out_json))
    return result


def _recognize(cfg, date, srt_path, out_json, force, expected_titles, lib,
               fingerprint, pending, signature):
    entries = parse_srt(srt_path)
    lines = []
    for s, e, t in entries:
        lines.append("[%s] %s" % (sec_to_hms(s), t.replace("\n", " ")))
    transcript = "\n".join(lines)
    prompt = _build_detect_prompt(transcript, lib, expected_titles)
    log("转写规模：%d 句 / %d 字，歌单 %d 字" % (len(lines), len(transcript), len(lib)))
    sum_cfg = cfg.get("summarize") or {}
    try:
        chunk_min = int(sum_cfg.get("chunk_minutes") or 0)
    except Exception:  # noqa
        chunk_min = 0
    span = (entries[-1][1] - entries[0][0]) if entries else 0.0
    cleaned = []
    if chunk_min > 0 and span > chunk_min * 60 * 1.5:
        # 长转写必须分块：整篇灌入时备用通道只扫片头就收工（RULES §148）
        log("识别分块：全场 %s，按每段 %d 分钟切开（块间重叠 %.0fs 上下文）"
            % (sec_to_hms(span), chunk_min, DETECT_CHUNK_CTX))
        try:
            delay = float(sum_cfg.get("inter_chunk_delay_sec") or 5)
        except Exception:  # noqa
            delay = 5.0
        delivery.atomic_json(pending, {"complete": False})
        items, failed = _detect_chunked(cfg, entries, lib, expected_titles,
                                        out_json, chunk_min * 60, delay=delay, force=force)
        cleaned = list(items)
        if failed:
            log("  ⚠ 有 %d 段没识别成功、内容未被覆盖，需人工复核：%s"
                % (len(failed), "；".join("%s~%s(%s)" % (a, b, c) for _i, a, b, c in failed)))
            raise RuntimeError("分块识别未完成，下次仅重试失败块")
        log("  分块合并后：%d 首" % len(cleaned))
    else:
        log("调用 LLM 识别…")
        raw = call_llm(cfg["summarize"], SYSTEM_PROMPT, prompt)
        io.open(out_json + ".raw.txt", "w", encoding="utf-8", newline="").write(raw)  # 留存原始回复
        try:
            data = extract_json(raw)
        except ValueError:
            log("  JSON 解析失败，原始回复已留存：%s.raw.txt" % out_json)
            raise
        for i, sng in enumerate(data.get("songs") or []):
            it = _parse_song_item(sng, i)
            if it:
                cleaned.append(it)
    cleaned.sort(key=lambda x: x["start"])
    for i, sng in enumerate(cleaned):
        sng["seq"] = i + 1
        sng["identity_start"] = sng["start"]

    # 边界留白（防重叠）
    cleaned.sort(key=lambda x: x["start"])
    for i, sng in enumerate(cleaned):
        s = sng["start"] - PAD_START
        e = sng["end"] + PAD_END
        if i > 0:
            s = max(s, cleaned[i - 1]["end"] + 0.5)
        sng["start"], sng["end"] = max(0, s), e
        sng["start_hms"], sng["end_hms"] = sec_to_hms(sng["start"]), sec_to_hms(sng["end"])

    return {"version": 2, "complete": True, "srt_sha256": fingerprint,
              "detection_key": signature, "generated_digest": chunks.digest(cleaned),
              "date": date, "srt": srt_path, "songs": cleaned}


# ---------------- 视频定位与规格 ----------------
def ffprobe_json(ffprobe, path):
    rc, out, err = run([ffprobe, "-v", "error", "-print_format", "json",
                        "-show_format", "-show_streams", path])
    if rc != 0:
        raise RuntimeError("ffprobe 失败：%s" % err[:200])
    return json.loads(out)


def find_video(date, explicit="", *, all_sessions=False):
    """定位当天录播（排除压缩残留，必要时回退到录播根目录）。

    explicit 非空时直接用它：同一天多场（下午场 + 晚上场）「最长」不代表
    「有唱歌」，必须由调用方点场。

    两个坑（2026-10-11 实测）：
    ① 日期目录可能残留上游压缩**中断**的半成品，形如
       `<name>_compressed.mp4.part.mp4` —— 后缀确实是 `.mp4`，会被旧版选中，
       但 moov atom 缺失、ffprobe 直接报 `Invalid data`，整条链路随即崩掉。
       ⇒ 必须按 `.part` 排除（与 transcript_hub.find_video 一致）。
    ② 上游压缩流水线中断时，**原始录播（flv）会留在录播根目录**而没被搬进
       日期子目录 ⇒ 日期目录只剩 .part 残件。此时需回退到根目录按场次日期匹配。
    """
    exts = (".mp4", ".flv", ".mkv")
    if explicit:
        if not os.path.exists(explicit):
            raise FileNotFoundError("--src 指定的录播不存在：" + explicit)
        log("录播由 --src 显式指定：%s" % os.path.basename(explicit))
        return explicit
    d = os.path.join(REC_ROOT, date)
    ymd = re.sub(r"\D", "", str(date))
    vids = []
    if os.path.isdir(d):
        names = os.listdir(d)
        vids = [os.path.join(d, f) for f in names
                if f.lower().endswith(exts) and ".part" not in f.lower()]
        if any(f.lower().endswith(exts) and ".part" in f.lower() for f in names):
            log("提示：日期目录里存在 .part（上游压缩进行中），该场只能用根目录下的原始文件")
    root_vids = []
    if os.path.isdir(REC_ROOT):
        root_vids = [os.path.join(REC_ROOT, f) for f in os.listdir(REC_ROOT)
                     if f.lower().endswith(exts) and ".part" not in f.lower()
                     and ymd in re.sub(r"\D", "", f)]
    if root_vids:
        if not vids:
            log("提示：日期目录无可用录播（多为压缩中断残留），回退录播根目录下的原始文件")
        else:
            log("提示：录播根目录另有 %d 个当天原始文件，一并纳入候选"
                "（日期目录里可能只存了当天另一场）" % len(root_vids))
    vids = vids + root_vids
    if not vids:
        raise FileNotFoundError("日期目录下没有可用录播文件：" + d)

    def _dur(p):
        try:
            return float(ffprobe_json(CFG.ffprobe(), p).get("format", {})
                         .get("duration", 0) or 0)
        except Exception:
            return 0.0

    scored = sorted(((_dur(p), os.path.getsize(p), p) for p in vids),
                    key=lambda x: (x[0], x[1]), reverse=True)
    for _du, _sz, _p in scored:
        log("  录播候选 %.1fs / %dMB：%s" % (_du, _sz // 1048576, os.path.basename(_p)))
    sessions = {}
    for _, _, path in scored:
        sessions.setdefault(session_name(path), path)
    if all_sessions:
        return [sessions[k] for k in sorted(sessions)]
    if len(sessions) != 1:
        raise ValueError("多场录播，请指定 --src")
    return next(iter(sessions.values()))


def session_name(path):
    stem = os.path.splitext(os.path.basename(path))[0].casefold()
    return re.sub(r"_compressed$", "", stem)


def session_tag(path):
    import hashlib
    return session_name(path)[:14] + "-" + hashlib.sha256(
        session_name(path).encode()).hexdigest()[:16]


def match_srts_to_video(srts, src):
    """仅接受唯一匹配。场次时间冲突时，即使标题一致也不复用。"""
    video = session_name(src)

    def parts(name):
        hour = re.search(r"(\d{1,2})点场", name)
        name = re.sub(r"^\d{8}[-_]?", "", name)
        name = re.sub(r"\s*(?:\d{4}年.*|\d+点场.*)$", "", name)
        return name.strip("-_ "), int(hour[1]) if hour else None

    title, hour = parts(video)
    exact, possible = [], []
    for path in srts:
        name = session_name(path)
        other, when = parts(name)
        if hour is not None and when is not None and hour != when:
            continue
        if name == video or name == session_tag(src):
            exact.append(path)
        elif other and (other == title or re.search(
                r"(?:^|[-_\s])" + re.escape(other) + r"(?:$|[-_\s])", title)):
            possible.append(path)
    matches = exact or possible
    return matches if len(matches) == 1 else []


def pair_sessions(sources, srts):
    pairs = {src: match_srts_to_video(srts, src) for src in sources}
    used = [s for paths in pairs.values() for s in paths]
    return {src: [s for s in paths if used.count(s) == 1] for src, paths in pairs.items()}


def sanitize(name):
    return re.sub(r'[\\/:*?"<>|]', "_", name).strip()


def out_basename(date, disp):
    """成片文件名统一格式：

        【<演唱者>】歌名【YYYYMMDD歌切】

    例：2026-09-28 + ひまわりの約束
        → 【示例UP主】ひまわりの約束【20260928歌切】
    date 中的非数字字符一律剔除（兼容 2026-09-28 / 20260928）；
    对 2026.9.28 这类缺前导零的写法会自动补零为 20260928。
    disp 传入前请先 sanitize（本函数不再二次处理，避免双重转义）。
    """
    m = re.match(r"\s*(\d{4})\D+(\d{1,2})\D+(\d{1,2})", str(date))
    if m:
        ymd = "%s%02d%02d" % (m.group(1), int(m.group(2)), int(m.group(3)))
    else:
        ymd = re.sub(r"\D", "", str(date))
    who = CFG.path("streamer", "name", default="") or "Song Cut"
    return "【%s】%s【%s歌切】" % (who, disp, ymd)


# ---------------- 切割 ----------------
def cut_one(ffmpeg, src, seg, out_mp4, out_mp3, fast_copy=False):
    dur = seg["end"] - seg["start"]
    ss = seg["start"]
    # MP3（192k，重编码保证容器兼容）
    rc, _, err = run([ffmpeg, "-y", "-v", "error", "-ss", "%.3f" % ss, "-i", src, "-t", "%.3f" % dur,
                      "-vn", "-c:a", "libmp3lame", "-b:a", "192k",
                      "-metadata", "title=%s" % seg["title_guess"],
                      "-metadata", "artist=%s" % (CFG.path("streamer", "name", default="") or ""),
                      "-metadata", "date=%s" % seg.get("date", ""),
                      "-id3v2_version", "3", out_mp3])
    if rc != 0:
        raise RuntimeError("MP3 切割失败：%s" % err[-300:])
    # MP4（1080P60 H.264 NVENC 精确重编码；fast_copy 用流复制快速档）
    if fast_copy:
        cmd = [ffmpeg, "-y", "-v", "error", "-ss", "%.3f" % ss, "-i", src, "-t", "%.3f" % dur,
               "-c", "copy", "-movflags", "+faststart", out_mp4]
    else:
        cmd = [ffmpeg, "-y", "-v", "error", "-ss", "%.3f" % ss, "-i", src, "-t", "%.3f" % dur,
               "-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "23",
               "-b:v", "0", "-maxrate", "16M", "-bufsize", "32M",
               "-r", "60", "-c:a", "aac", "-b:a", "256k",
               "-movflags", "+faststart", out_mp4]
    rc, _, err = run(cmd, timeout=3600)
    if rc != 0:
        raise RuntimeError("MP4 切割失败：%s" % err[-300:])


def verify_specs(ffprobe, path):
    info = ffprobe_json(ffprobe, path)
    v = next((s for s in info["streams"] if s.get("codec_type") == "video"), {})
    a = next((s for s in info["streams"] if s.get("codec_type") == "audio"), {})
    num, den = (v.get("avg_frame_rate") or "0/1").split("/")
    fps = round(float(num) / float(den or 1), 2) if float(den or 0) else 0
    dur = float(info["format"].get("duration", 0) or 0)
    size = float(info["format"].get("size", 0) or 0)
    # 视频码率验收：优先取流级 bit_rate；MP4 未写入时用 (总大小-音轨大小)/时长 兜底
    vbr = int(v.get("bit_rate") or 0)
    abr = int(a.get("bit_rate") or 0)
    if not vbr and dur > 0:
        vbr = int(max(0.0, size - abr * dur / 8) * 8 / dur)
    return {
        "width": v.get("width"), "height": v.get("height"),
        "fps": fps, "video_codec": v.get("codec_name"), "frames": int(v.get("nb_frames") or 0),
        "audio_codec": a.get("codec_name"),
        "duration": round(dur, 2),
        "size_mb": round(size / 1048576, 1),
        "video_bitrate_kbps": round(vbr / 1000),
        "audio_bitrate_kbps": round(abr / 1000),
    }


# ---------------- 播放器渲染（4K60 成品） ----------------
def _win_permanent_delete_file(path):
    """Windows 下直接调 Win32 DeleteFileW 永久删除单个文件，绕过 os.remove 安全删除 hook。
    成功返回 True；非 Windows / ctypes 不可用 / 调用失败均返回 False（交回退逻辑处理）。"""
    try:
        if os.name != 'nt':
            return False
        import ctypes
        res = ctypes.windll.kernel32.DeleteFileW(path)
        return res != 0
    except Exception:
        return False


def _ps_remove(path, is_dir=False):
    """PowerShell 降级永久删除（绕过 os.remove 安全删除 hook，直接 Remove-Item -Force）。"""
    q = path.replace("'", "''")
    cmd = ("Remove-Item -LiteralPath '%s' -Force -Recurse -ErrorAction Stop" % q) if is_dir \
        else ("Remove-Item -LiteralPath '%s' -Force -ErrorAction Stop" % q)
    try:
        r = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', cmd],
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=180)
        return r.returncode == 0
    except Exception:
        return False


RECYCLE_JUNK_MARKS = ("_render_tmp", ".render.mp4")


def _rm_retry(path, tries=4, sleep_s=0.4, log=None):
    """删文件，遇 OSError 重试（Windows 大文件必需）。

    ⚠ Windows 上删除十几 GB 的大文件会**偶发瞬时失败**（杀软 / 索引服务 /
      shell 删除钩子此刻仍持有句柄），等 0.4s 重试几乎必成。不重试会静默留下
      一个巨额文件 —— 实测 14.47 GB 只清掉一半。
    ⚠ 一律**永久删除**：优先 ctypes 直接调 Win32 DeleteFileW（绕过 os.remove 安全删除
      hook，不进回收站），失败降级 PowerShell Remove-Item -Force，最后 os.remove 兜底。
      绝不能让几十 GB 的 mjpeg 进 $RECYCLE.BIN —— 那样空间不立即释放，下次预检会误判。
    返回 True 表示「此刻路径已不存在」（本来就不存在也算，幂等）。
    """
    for i in range(tries):
        # 1) ctypes 直接永久删除（绕过可能把 os.remove 转软删的 hook）
        if _win_permanent_delete_file(path) and not os.path.lexists(path):
            return True
        # 2) PowerShell 降级
        if _ps_remove(path, False) and not os.path.lexists(path):
            return True
        # 3) os.remove 兜底
        try:
            os.remove(path)
            return True
        except FileNotFoundError:
            return True
        except (NotADirectoryError, IsADirectoryError, PermissionError) as e:
            # 传进来的是目录：os.remove 在 Windows 上抛 PermissionError
            if log:
                log("  ⚠ 删除失败（不是普通文件，请用 rmtree）：%s —— %s" % (path, e))
            return False
        except OSError as e:
            if i + 1 < tries:
                time.sleep(sleep_s)
            elif log:
                log("  ⚠ 删除失败（已重试 %d 次，可能被占用）：%s —— %s" % (tries, path, e))
    return False


def render_tmp_dir(workdir, date):
    """渲染中间产物目录：`_render_tmp/<date>/`。

    ⚠ 必须与成片目录 `cuts/<date>/` **物理隔离**：
      · mjpeg / 分段 mp4 / concat 清单 / .render.mp4 全在这里
      · 渲染失败或崩溃后一眼可辨，可整体清理
      · 不会被 `_trash/` 的旧片备份机制误判，正式输出目录保持干净
    """
    d = os.path.join(workdir, RENDER_TMP_ROOTNAME, str(date))
    os.makedirs(d, exist_ok=True)
    return d


def _prune_empty_tmp_dir(workdir, date):
    """本次渲染收尾后，`_render_tmp/<date>/` 空了就顺手删掉，不留空壳。"""
    d = os.path.join(workdir, RENDER_TMP_ROOTNAME, str(date))
    try:
        if os.path.isdir(d) and not os.listdir(d):
            os.rmdir(d)
    except OSError:
        pass


def _live_track(src, cs, ce, workdir, title="", key=None):
    """面部视觉中心轨迹（双眼中点）。缓存命中即复用，缺失才跑跟踪。

    跟踪是纯 CPU（NVDEC 解码 + OpenCV 掩膜），一首 5 分钟的歌约 1340 个采样帧，
    重复跑一遍要一分多钟，所以按「源文件 + 切点 + 片长」做键缓存到 _media_cache/。
    失败返回 None —— 渲染器会退回「画面中心」，绝不因此中断出片。
    """
    key = key or chunks.digest([stages.fingerprint(src), cs, ce])
    out = os.path.join(workdir, "_media_cache", "_track_%s.json" % key)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    if not os.path.exists(_FACE_TRACK):
        log("  ⚠ 找不到面部跟踪脚本，画面退回居中裁切：%s" % _FACE_TRACK)
        return None
    log("  面部跟踪：识别双眼中点 → 3 级降级（戴镜/低头/侧脸），预计 1~2 min")
    t0 = time.time()
    rc = subprocess.call([sys.executable, _FACE_TRACK, "--src", src,
                          "--start", "%.3f" % cs, "--end", "%.3f" % ce, "--out", out])
    if rc != 0 or not os.path.exists(out):
        log("  ⚠ 面部跟踪失败（rc=%d），画面退回居中裁切" % rc)
        return None
    try:
        with io.open(out, "r", encoding="utf-8") as f:
            st = (json.load(f).get("stats") or {})
        log("  面部轨迹：%.1fs｜眼 %s / 模板 %s / 保持 %s｜眼距中位 %s"
            % (time.time() - t0, st.get("eyes"), st.get("tpl"), st.get("hold"),
               st.get("eye_dist_median")))
    except (OSError, ValueError):
        pass
    return out


def resolve_album(workdir, title, artist, sid, seg):
    """画面左下角的「专辑 / 发行年份」：segments 显式标注 > 网易云原曲专辑 > 不显示。

    取值顺序的理由（RULES §178）：
      ① segments 里手写的 `album` / `album_year` 是**人工核实过**的资料，优先级最高
         （画面标原唱、但网易云只有翻唱版时，只能靠这一条把正确专辑钉死）；
      ② 否则用 match_ref 命中的 sid 去查网易云专辑：sid 是在歌手硬校验**之后**才
         保留的候选，因此是原唱版条目（翻唱版候选已被过滤掉）；拿不到 sid（网易云
         无原唱、或原曲非免费下载失败）就**什么都不显示**，绝不拿翻唱版的专辑充数；
      ③ 两者都没有 → 返回 (None, None)，渲染器不画这一行（宁缺毋滥，绝不编造）。

    返回 (album_name|None, year|None)，两者可独立缺失。
    """
    _a = str(seg.get("album") or "").strip()
    _y = seg.get("album_year")
    try:
        _y = int(_y) if _y not in (None, "") else None
    except (TypeError, ValueError):
        _y = None
    if _a or _y:
        return (_a or None), _y
    if not sid:
        return None, None
    _key = sanitize("%s_%s" % (title or "", artist or ""))[:60] or "album"
    _cache = os.path.join(workdir, "_media_cache", "_album_%s.json" % _key)
    rec = None
    if os.path.exists(_cache):
        try:
            with io.open(_cache, "r", encoding="utf-8") as f:
                rec = json.load(f)
        except (OSError, ValueError):
            rec = None
    if rec is None:
        try:
            from songcut import lyrics_sync as LS
            rec = LS.Netease().album_info(sid) or {"album": None, "year": None}
        except Exception as e:                       # noqa: BLE001
            log("  ⚠ 专辑信息查询失败（%s）→ 画面不显示专辑行" % (str(e) or repr(e))[:80])
            return None, None
        try:
            os.makedirs(os.path.dirname(_cache), exist_ok=True)
            with io.open(_cache, "w", encoding="utf-8", newline="") as f:
                f.write(json.dumps(rec, ensure_ascii=False))
        except OSError:
            pass
    _a2 = str((rec or {}).get("album") or "").strip() or None
    _y2 = (rec or {}).get("year")
    try:
        _y2 = int(_y2) if _y2 else None
    except (TypeError, ValueError):
        _y2 = None
    if _a2 or _y2:
        log("  专辑信息：%s %s（网易云原曲元数据）"
            % (_a2 or "?", _y2 or ""))
    else:
        log("  专辑信息：未确认 → 画面不显示专辑行")
    return _a2, _y2


def _live_trans(title, lrc_text, workdir):
    """取中文译文（网易云 tlyric），写成与正片轴逐行对齐的 .zh.lrc。

    入参是**歌词正文**（不是路径）：produce_one 里的 `lrc` 变量在 override 分支
    已被替换成文本本身，当成路径去 open 会静默失败。
    译文只影响排版不影响时间轴：to_lrc() 直接沿用我方时间戳，行序一一对应。
    中文歌 / 取不到 / 网络失败一律返回 None，渲染器不画译文行。
    """
    try:
        from songcut import lyrics_trans as LT
    except Exception as e:                     # noqa: BLE001
        log("  ⚠ 译文模块不可用（%r），跳过译文" % (e,))
        return None
    if not (lrc_text or "").strip():
        return None
    try:
        import hashlib
        tr_key = sanitize(title)[:24] + "_" + hashlib.sha256(lrc_text.encode()).hexdigest()[:20]
        rec = LT.fetch_and_cache(title, lrc_text, Path(workdir) / "_media_cache",
                                 key=tr_key)
    except Exception as e:                     # noqa: BLE001
        log("  ⚠ 译文获取失败（%r），本片只出原文" % (e,))
        return None
    if not rec or not (rec.get("lrc") or "").strip():
        log("  译文：未取到（中文歌或平台无译文）→ 只出原文")
        return None
    out = os.path.join(workdir, "_media_cache",
                       "_tr_%s.zh.lrc" % tr_key)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    # ⚠ 译文缓存里的时间戳是**上一版轴**的，不能直接拿来对行：
    # 本片的轴可能已经整体平移过（override 补静音 / 重核锚点），沿用旧时间戳会让
    # 每一行都对不上、译文整片不显示（实测差 4.0s，画面上只看得到原文）。
    # 译文只贡献「文字」，时间一律取我方轴：先按时间戳对齐，再退化成行序对齐。
    try:
        ours = LT.parse_lrc(lrc_text)
        cand = LT.parse_lrc(rec.get("lrc") or "")
    except Exception:                          # noqa: BLE001
        ours, cand = [], []
    idx = {}
    if ours and cand:
        by_t = {}
        for k, (ts, txt) in enumerate(cand):
            by_t[round(ts * 100)] = txt
        for k, (ts, _txt) in enumerate(ours):
            txt = by_t.get(round(ts * 100))
            if txt:
                idx[k] = txt
        if len(cand) == len(ours) and len(idx) < len(ours) * 0.6:
            # 时间戳对不上的行占多数、且行数一致 → 行序即对应关系
            #（网易云译文与本片轴同为逐行；轴整体平移时就是这种情况）
            idx = {k: txt for k, (_ts, txt) in enumerate(cand)}
            log("  译文：缓存时间戳与本片轴不同步，按行序重挂（%d 行）" % len(idx))
    if not idx:
        log("  译文：缓存与本片轴对不上，本片只出原文")
        return None
    io.open(out, "w", encoding="utf-8", newline="").write(LT.to_lrc(lrc_text, idx))
    log("  译文：%d 行 → %s" % (len(idx), os.path.basename(out)))
    return out


def _render_player_video_live(workdir, job, ffmpeg=None):
    """live 版式：主播实时画面（面部居中）+ 动态歌词 → 4K60，全显卡直算。

    不落中间帧：解码 NVDEC → moderngl 合成 → 回读 → NVENC，一帧都不上盘。
    """
    job_f = os.path.join(os.path.dirname(job["out"]), "_render_job.json")
    delivery.atomic_json(job_f, job)
    # 探针按演唱保存独立歌词，避免任务目录清理后引用失效。
    try:
        key = os.path.basename(os.path.dirname(job_f))
        folder = os.path.join(workdir, "_render_tmp", "_still", key)
        os.makedirs(folder, exist_ok=True)
        axis = shutil.copyfile(job["lrc"], os.path.join(folder, "axis.lrc"))
        delivery.atomic_json(os.path.join(folder, "job.json"),
                             dict(job, lrc=axis, out=os.path.join(folder, "preview.mp4")))
    except OSError as exc:
        log("静帧探针保存失败：" + str(exc))
    if not os.path.exists(_LIVE_RENDER):
        raise RuntimeError("找不到 live 渲染器：%s" % _LIVE_RENDER)
    env = dict(os.environ, FFPROBE_BIN=CFG.ffprobe())
    if ffmpeg:
        env["FFMPEG_BIN"] = ffmpeg
    py = sys.executable or "python"
    log("[render] live 版式：NVDEC 解码 + moderngl 合成 + NVENC 编码 → %s" % job["out"])
    proc = subprocess.run([py, _LIVE_RENDER, "--job", job_f], env=env)
    if proc.returncode != 0:
        raise RuntimeError("live 渲染失败（rc=%d）" % proc.returncode)


def render_player_video(workdir, job, ffmpeg=None):
    """画面渲染：live 版式（主播画面 + 动态歌词），全显卡直算。"""
    return _render_player_video_live(workdir, job, ffmpeg)


def _lrc_line_starts(lrc):
    """取出 LRC 各行起始时间（秒），供时间轴体检用。"""
    out = []
    for ln in (lrc or "").splitlines():
        m = re.search(r"\[(\d{1,3}):(\d{2}(?:[.:]\d{1,3})?)\]", ln)
        if m:
            out.append(int(m.group(1)) * 60 + float(m.group(2).replace(":", ".")))
    return out


def _lrc_min_line_dur(lrc):
    ts = _lrc_line_starts(lrc)
    if len(ts) < 2:
        return None
    return min(b - a for a, b in zip(ts, ts[1:]))


def _shift_lrc(lrc_text, pad):
    """LRC 全部时间戳后移 pad 秒（片头补静音后，歌词时间轴同步平移）。

    ⚠ 必须同时平移增强型逐字标签 <mm:ss.xx>：只移行首 [mm:ss.xx] 会让行首与
    逐字标签相差 pad，卡拉OK 填充整行错位（曾出现行首 1.65s、首字 0.80s 的劈叉）。
    """
    def rep(m):
        t = max(0.0, float(m.group(2)) * 60 + float(m.group(3)) + pad)
        return "%s%02d:%05.2f%s" % (m.group(1), int(t // 60), t % 60, m.group(4))
    return re.sub(r"([\[<])(\d+):(\d+(?:\.\d+)?)([\]>])", rep, lrc_text)


HEAD_SIL_TARGET = 1.0     # 片头静音目标时长（秒）
HEAD_SIL_MIN = 0.8        # 低于该值则补插静音


def _ensure_head_silence(ffmpeg, mp3_path, target=HEAD_SIL_TARGET, min_sil=HEAD_SIL_MIN):
    """保证 MP3 片头有 ~target 秒静音（听感上给伴奏一个"起手"）。
    检测前导静音长度，不足 min_sil 则在最前方插入静音；返回实际插入秒数。"""
    rc, _, err = run([ffmpeg, "-v", "info", "-t", "5", "-i", mp3_path,
                      "-af", "silencedetect=noise=-50dB:d=0.05", "-f", "null", "-"])
    txt = err or ""
    leading = 0.0
    m = re.search(r"silence_start:\s*([-\d.]+)", txt)
    if m and float(m.group(1)) <= 0.05:
        me = re.search(r"silence_end:\s*([\d.]+)", txt)
        if me:
            leading = float(me.group(1))
    if leading >= min_sil:
        # 原片自带的前导静音已经够长：不插入，但**必须返回它**。
        # 渲染器/轴平移要的是「cut 起点内容相对 mp3 起点的偏移」，返回 0 会让
        # 歌词与音画一起提前 leading 秒（§180）。
        return leading
    pad = max(0.0, target - leading)
    if pad <= 0.01:
        return leading
    ms = int(round(pad * 1000))
    tmp = mp3_path + ".pad.mp3"
    rc, _, err = run([ffmpeg, "-y", "-v", "error", "-i", mp3_path,
                      "-af", "adelay=%d:all=1" % ms,
                      "-c:a", "libmp3lame", "-b:a", "192k", tmp])
    if rc != 0 or not os.path.exists(tmp):
        log("  ⚠ 片头静音插入失败：%s" % (err or "")[-160:])
        return 0.0
    os.replace(tmp, mp3_path)
    # ⚠ 返回「mp3 头部前导静音总量」= leading + pad，**不是插入量 pad**（§180）。
    # 旧版返回 pad，原片自带的 leading（本例 0.065s）就被漏掉，成片里 cut 起点内容
    # 实际出现在 leading+pad 处，而渲染器只按 pad 减 —— 歌词比人声早那 0.065s。
    return leading + pad


class PreRenderGateError(Exception):
    """渲染前闸门未通过：成片已可判定为废片/错片，不值得再花 14 分钟去渲。"""


# 时长可信度上限：真唱跨度必 ≤ 官方时长 ×(1+余量)（现场加唱/拖拍不会超过 35%）。
# 2026-10-08 事故：网易云限流时 orig 静默取到 LRCLIB 的 131.3s（《反方向的钟》真实 258s），
# 成片被切掉一半且全程零报错 —— 这是唯一能拦住「时长填错」的判据。
DUR_TRUST_MAX = 0.35
DUR_LOWER, DUR_UPPER = 0.93, 1.10     # 成片/原曲 时长的合理区间（与收尾段日志同口径）
GATE_IGNORE = False                   # --ignore-gate：闸门降级为警告（应急放行）
GATE_ALLOW_NO_LRC = False             # --allow-no-lrc：放行无歌词的片


def review_mode():
    """当前是否在产出「待复核成片」：不进入正式台账，仅供人工看片。"""
    return bool(REVIEW_CANDIDATE)


def _pick_timeline(src_lrc, srt_entries, out_mp3, cs, ce, head_pad, workdir, log=print):
    """两条降级通路都算一遍，用「短 ASR 句体检命中率」挑更好的那条。

    为什么不是固定顺序：11/22 实测《小跳蛙》细片段通路 100%、《快乐的扑满》
    反而是 SRT 通路更好（0.95 vs 0.84）—— 谁是更优解取决于这首歌的换气是否清晰，
    事先无法判断，只能各算一次再用独立裁判选。裁判（audit_timeline）不看时间轴，
    只看「那一刻高亮的行是不是正在唱的那行」，选优不会自证。
    """
    cands = []
    # ① 字符级强制对齐（2026-11-24 新增，精度最高，优先使用）：
    #    下面两条通路都建立在「VAD 段起点 = 段内首行起唱时刻」之上。这次两首清唱的
    #    第一个 VAD 段都吞进了 8~16 秒无声前导（《小跳蛙》实测段 0 = 0.92~15.68s），
    #    于是 L1 被钉在 1.0s，而真实起唱在 9.5s —— 用户看到的「还没开始唱，歌词
    #    已经滚到第二句」。字符级通路取模型自己的逐字时间，不依赖任何段起点假设。
    _ch = None
    try:
        _ch = char_align.timed_chars(out_mp3, workdir, log=log)
    except Exception as _e:
        log("  ⚠ 字符级识别失败（%s）" % _e)
    if _ch:
        _rel = [(t - head_pad, c) for (t, c) in _ch]
        _lc, _ic = char_align.align_lrc_chars(src_lrc, _rel, cs, ce, log=log)
        _nr = len([x for x in (src_lrc or "").splitlines()
                   if re.search(r"\[\d{1,3}:\d{2}", x)])
        if _lc and _ic.get("anchors", 0) >= max(4, 0.2 * _nr):
            return _lc, _ic, "chars"
        if _lc or _ic.get("anchors") is not None:
            log("  ⚠ 字符级锚点偏少（%s / %d 行），改用分段对齐"
                % (_ic.get("anchors", 0), _nr))
    try:
        ph = ctc_align.fine_phrases(out_mp3, workdir, log=log)
    except Exception as _e:
        ph = []
        log("  ⚠ 细片段识别失败（%s）" % _e)
    if len(ph) >= 5:
        ent = [(cs + s - head_pad, cs + e - head_pad, t) for (s, e, t) in ph]
        l, inf = lyric_align.align_lrc_piecewise(src_lrc, ent, cs, ce)
        if l:
            cands.append(("phrases", l, inf, len(ph)))
    l2, inf2 = lyric_align.align_lrc_piecewise(src_lrc, srt_entries, cs, ce)
    if l2:
        cands.append(("asr-piecewise", l2, inf2, len(srt_entries)))
    best = None
    for tag, l, inf, n in cands:
        ll = _shift_lrc(l, head_pad) if head_pad > 0 else l
        a = lyric_align.audit_timeline(ll, srt_entries, cs, head_pad)
        rate = a.get("rate")
        log("  候选时间轴 %-14s 锚点 %-3d 命中率 %s（通过 %d 错位 %d）"
            % (tag, inf.get("anchors", 0),
               "n/a" if rate is None else "%.0f%%" % (rate * 100),
               a.get("ok", 0), a.get("bad", 0)))
        if best is None or (rate is not None and (best[4] is None or rate > best[4])):
            best = (tag, l, inf, n, rate)
    # 相差 12 个百分点以内时优先细片段：它给出的是逐句真实换气边界，
    # 而 SRT 通路只能对 20~28s 的合并句做均分/插值。文本体检本身有噪声
    # （ASR 会吐「再继续轻哼」这类垃圾句，判不出就记 skip），不宜唯它是从。
    ph = [c for c in cands if c[0] == "phrases"]
    if ph and best and best[0] != "phrases" and best[4] is not None:
        p = ph[0]
        pa = lyric_align.audit_timeline(
            _shift_lrc(p[1], head_pad) if head_pad > 0 else p[1],
            srt_entries, cs, head_pad).get("rate")
        if pa is not None and pa >= best[4] - 0.12:
            log("  选优: 细片段 %.0f%% vs 最优 %.0f%%，差距 %.0f 个百分点 → 取细片段"
                % (pa * 100, best[4] * 100, (best[4] - pa) * 100))
            best = (p[0], p[1], p[2], p[3], pa)
    if not best:
        return None, {}, None
    if best[2].get("max_gap_s", 0) > 15:
        log("  ⚠ 锚点空窗 %.1fs（@%.1fs）：该段只能靠插值，务必抽帧复核"
            % (best[2]["max_gap_s"], best[2].get("max_gap_at", 0)))
    return best[1], best[2], best[0]      # 返回**未加 head_pad** 的版本，由调用方统一平移


def _pre_render_gate(dur, lrc, linfo, tl_src, cov, date, disp, audit=None,
                     src_lrc=None):
    """渲染前闸门：返回 (fail[], warn[])。fail 非空 → 不该进渲染。

    只拦「成片一定有问题」的硬伤，判据全部来自既有常量与已发生的事故，
    不引入新阈值。每条都写明怎么修，避免拦下来却不知道下一步做什么。
    """
    fail, warn = [], []
    # G1 区间非法：比 MIN_SEC 还短的片段不是一首歌
    if dur < MIN_SEC:
        fail.append("G1 片段时长 %.1fs < 下限 %ds：切点没落在歌上，先核定 "
                    "seg.cut_start_abs/cut_end_abs" % (dur, MIN_SEC))
    # G2 无歌词：铁律「歌词不许遗漏」，没有歌词的片等于没做
    if not (lrc or "").strip():
        msg = ("G2 未取到歌词（来源=%s）：出片会整段无字幕。先确认歌名与歌手，"
               % (linfo.get("lyrics_source") or "无"))
        if GATE_ALLOW_NO_LRC:
            warn.append(msg + "本次按 --allow-no-lrc 放行")
        else:
            fail.append(msg + "或用 --allow-no-lrc 明确放行")
    # 时长偏差只说明需要核定现场版本，不能据此推断尾部必为闲聊。
    _od = linfo.get("netease_duration_ms")
    if not _od or _od <= 0:
        fail.append("G3 待人工复核：缺少可靠原曲时长")
    elif not DUR_LOWER <= dur / (_od / 1000) <= 1.05:
        fail.append("G3 待人工复核：现场 %.1fs / 参考 %.1fs，请核对首尾、清唱及加唱段"
                    % (dur, _od / 1000))
    # G4 歌词残缺：outro/重复副歌掉了（保留为警告，由人工决定是否放行）
    if lrc and cov is not None and cov < 0.80:
        warn.append("G4 歌词完整性 %.0f%% < 80%%：末行 %.1fs / 片段 %.1fs，疑漏 outro 或"
                    "重复副歌，请复核歌词版本" % (cov * 100,
                                               linfo.get("lyrics_tail_sec", 0.0), dur))
    # G5 时间轴错位（2026-11-24 新增）：QC 只查行时长/重叠，查不出「唱的与显示的不是同一句」。
    #    11/22《小跳蛙》分段对齐把 L24 漂了 8s 仍 0 BLOCK 出片。判据来自 audit_timeline：
    #    用短 ASR 句（VAD 语音活动真值）取句中点，看该时刻高亮的行是不是正在唱的那行。
    # 门槛从 8 降到 4（2026-12-25《好き！雪！本気マジック》事故）：快歌/英文词多时
    # 滑窗只能判出 7 行（judged=7），旧门槛直接整条 G5 不生效 —— 实测中位 -1.23s、
    # 通过率 25%（字幕整体慢约 1.2s，用户听出来的），预检却呈「无 G5 结论」直接出片。
    # 4 行以上的中位偏差同样能说明整轴错位；样本少时宁可拦下来人工看一眼。
    if audit and audit.get("slide") and audit["slide"].get("judged", 0) >= 4:
        _sv = audit["slide"]
        _md, _p90 = _sv.get("median_dev") or 0.0, _sv.get("p90_dev") or 0.0
        _hr = _sv.get("hit_rate") or 0.0
        _msg = ("G5 时间轴验收：中位偏差 %+.2fs / P90 %+.2fs / 通过率 %.0f%%"
                "（滑窗 ASR 独立复测 %d 行）" % (_md, _p90, _hr * 100,
                                                _sv.get("judged", 0)))
        # 阈值收紧（2026-12-01）：旧值 |md|>1.2 才拦，而 11/30《海海海》实测轴整体
        # 晚 1.2s（官方 LRC 打轴与她的实际演唱错位），G5 报 -1.03 只判 WARN 直接出片，
        # 用户一眼就听出「字幕慢半秒到一秒」。人对 0.5s 就能感知，验收阈值必须低于
        # 感知阈值：>0.85s 一律拦下（此时真实偏差约 0.5~0.6s）。
        if abs(_md) > 0.85 or _p90 > 2.2:
            fail.append(_msg + "。歌词与演唱整体不同步（唱到下一句还停在上一句 / "
                              "还没开口就滚）。⚠ 先查「官方 LRC 打轴 vs 实际演唱」："
                              "伴奏与原曲 chroma 同步、而人声对不上时，轴要按实测人声"
                              "平移（k=1 常数偏移），别信 axis_check 的「自证中位 0」。"
                              "先 --force 重取时间轴；仍不行则手工 "
                              "--lrc-override（口径：cut 相对时间、不含补静音）")
        elif abs(_md) > 0.50 or _p90 > 1.6 or _hr < 0.60:
            warn.append(_msg + "。个别行偏早/偏晚，建议抽帧复核")
    elif audit and audit.get("ok") is not None and audit.get("rate") is not None:
        _n = audit["ok"] + audit["bad"]
        if _n >= 6:
            _r = audit["rate"]
            _msg = ("G5 时间轴命中率 %.0f%%（%d/%d 判得出）：歌词与演唱不同步，"
                    "用户看到的就是「唱到下一句还停在上一句」" % (_r * 100, audit["ok"], _n))
            if _r < 0.65:
                fail.append(_msg + "。先用 --force 重取时间轴；仍不行则手工做 "
                                  "--lrc-override（口径：cut 相对时间、不含补静音）")
            elif _r < 0.85:
                warn.append(_msg + "。建议抽帧复核 %s" % (audit.get("fails") or ""))

    # G6 轴几何（2026-12-10 新增）：成轴 vs 源轴，首行差与末行差必须**一致**。
    #    12/10《夜もすがら君想ふ》《成全》的自动建轴把整轴压缩到 70%（末行被打到 70%
    #    位置），而 L09 只报 MAE 0.4~0.7、G5 滑窗 ASR 也照样给高分 —— 重复副歌让「匹到
    #    别的遍数」的偏差自洽。结果 250s×2 的 4K 渲染白跑。这条判据是纯文本几何，
    #    零成本、确定性，必须在渲染前拦。
    if (src_lrc or "").strip() and (lrc or "").strip() \
            and src_lrc.strip() != lrc.strip():
        _a, _b = _lrc_times(lrc), _lrc_times(src_lrc)
        if len(_a) >= 3 and len(_b) >= 3:
            if len(_a) < 0.9 * len(_b):
                fail.append("G6 成轴 %d 行 / 源轴 %d 行：漏行超过 10%%，出片会缺整段歌词"
                            "（先查歌词版本是否抓错、或 outro 是否被截）" % (len(_a), len(_b)))
            else:
                _d0, _d1 = _a[0] - _b[0], _a[-1] - _b[-1]
                _span = _b[-1] - _b[0]
                _k = (_a[-1] - _a[0]) / _span if _span > 1 else 1.0
                _msg = ("G6 轴几何：首行差 %+.2fs / 末行差 %+.2fs（差 %+.2fs），"
                        "斜率 k=%.3f" % (_d0, _d1, _d1 - _d0, _k))
                if abs(_d1 - _d0) > 2.5:
                    fail.append(_msg + "。整轴被压缩或拉伸 —— 末行被打到 %.0f%% 位置。"
                                "这类片 L09/G5 都会自证「没问题」，渲完才发现等于白跑。"
                                "修：把权威轴写到 segments/ov_<歌名>.lrc（口径=cut 相对、"
                                "不含补静音）并加 SONGCUT_AUTO_OV=1；确认她在清唱/"
                                "自带节奏时才用 --ignore-gate 放行" % (_k * 100))
                elif abs(_k - 1.0) > 0.03:
                    warn.append(_msg + "。轴有轻微伸缩，渲后跑一次 tools/axis_diagnose.py")
                elif abs(_d0) > 5.0:
                    warn.append(_msg + "。整轴常数平移较大，确认是伴奏版本前奏更长"
                                       "（按「宁可多前奏」保留）还是轴整体错了")
    return fail, warn


def _lrc_times(text):
    """取 lrc 的全部 [mm:ss.xx] 时间（秒），忽略注释/元信息行。"""
    out = []
    for ln in (text or "").splitlines():
        m = re.match(r"\[(\d{1,3}):(\d{1,2}(?:\.\d+)?)\]", ln.strip())
        if m:
            out.append(int(m.group(1)) * 60 + float(m.group(2)))
    return out


def _tail_silence_probe(ffmpeg, src, cs, ce, window=4.0, log=print):
    """出点体检（2026-12-10 新增）：cut_end 之后必须立刻是**静音区**。

    12/10《忽然之间》第一版出点定在 7466.6，那里她已经在念「唱完你这…谢 kcoe 的
    温柔天许」，渲完才被 QC 的 A04/V03 抓出来。这里用 100ms 能量在渲染前直接判：
      · 出点后 1.5s 内出现 > -50dB → 还在出声（说话/伴奏没结束）
      · 出点后 4s 内找不到 ≥0.5s 的 ≤ -70dB 连续静音 → 不是天然断口
    返回 (ok, msg)。
    """
    import subprocess
    import array
    import math
    t0 = max(0.0, ce - 1.0)
    cmd = [ffmpeg, "-v", "error", "-ss", "%.3f" % t0, "-t", "%.3f" % (window + 1.0),
           "-i", src, "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le", "-"]
    try:
        raw = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             timeout=90, check=True).stdout
    except Exception as e:                                   # noqa: BLE001
        return False, "出点体检：待复核（解码失败 %s）" % repr(e)[:60]
    if not raw:
        return False, "出点体检：待复核（无音频）"
    a = array.array("h")
    a.frombytes(raw[:len(raw) // 2 * 2])
    sr, n = 8000, 800                                       # 100ms 一帧
    fr = []
    for i in range(0, len(a) - n, n):
        s = 0
        for v in a[i:i + n]:
            s += v * v
        rms = math.sqrt(s / float(n)) / 32768.0
        fr.append((t0 + i / float(sr), -180.0 if rms <= 1e-9 else 20.0 * math.log10(rms)))
    after = [(t, d) for (t, d) in fr if t >= ce]
    if not after:
        return False, "出点体检：待复核（窗口不足）"
    # 判据（2026-12-10 二次修订）：**出点本身必须落在静音谷里**，
    # 而不是「出点之后不许有声音」—— 她唱完 1 秒后本来就开口说话（成全：7924.5 起
    # -26dB 的闲聊），拿「之后 4s 有没有声音」去判会把好片判废。
    # 真事故是《忽然之间》7466.6 那版：**切点上她已经在说话**（-17dB）。
    _i = 0
    for _k, (_t, _d) in enumerate(after):
        if _t <= ce:
            _i = _k
    _at = after[max(0, _i - 1):_i + 2]                        # cut_end ±0.1s
    _lv = sum(d for (_t, d) in _at) / float(len(_at))
    if _lv > -60.0:
        return False, ("G7 出点体检：cut_end=%.2f 落在有声区（±0.1s 均值 %.0fdB）"
                       " —— 出点没落在静音谷，成片尾部会带半句说话/伴奏。"
                       "往前后各扫 3s 找 −90dB 以下的数字静音再定 cut_end" % (ce, _lv))
    return True, ("出点体检：cut_end=%.2f 处 %.0fdB（±0.1s 均值）"
                  " ✓ 落在静音谷" % (ce, _lv))


def lyric_time_span(entries, lrc_text, t0, t1, line_thr=0.5):
    """在 [t0, t1] 的转写里找「唱到的歌词」首句起点 / 末句终点。

    给音乐边界检测当锚点（music_bounds.find_head / find_tail）。

    ⚠ 必须**逐行歌词**匹配，不能拿整首歌词做 2-gram 全集去比对：那样歌后的
    闲聊里只要出现几个常用字就算命中（实测晚婚末句被推到 7214s——她唱完
    19s 后随口哼的半句「她难不能我」被算成末句），尾部切点会整个跑飞。

    ⚠ 末句取的是该句转写的**结束**时间：歌声通常延续好几秒，只取开始时间
    会让尾部切点提前十几秒，把尾奏切掉。
    """
    try:
        from songcut import lyric_locate as LL
    except Exception:
        return None, None
    lines = LL.lrc_lines(lrc_text or "")
    if not lines:
        return None, None
    win = [(a, b, t) for (a, b, t) in entries
           if t0 <= a <= t1 and (t or "").strip()]
    if not win:
        return None, None
    grams_win = [(a, b, LL.grams(t)) for (a, b, t) in win]
    hits = []
    for _lt, tx in lines:
        gl = LL.grams(tx)
        if len(gl) < 2:
            continue
        best_r, best_a, best_b = 0.0, None, None
        for i, (a, b, g) in enumerate(grams_win):
            u = g
            if i + 1 < len(grams_win) and grams_win[i + 1][0] - b < 2.0:
                u = g | grams_win[i + 1][2]      # ASR 常把两句并成一句
            if not u:
                continue
            r = len(gl & u) / float(len(gl))
            if r > best_r:
                best_r, best_a, best_b = r, a, b
        if best_r >= line_thr and best_a is not None:
            hits.append((float(best_a), float(best_b)))
    if not hits:
        return None, None
    hits.sort()
    return hits[0][0], hits[-1][1]


# 源文件仍在录制时，切点终点距「文件当前尾部」至少应有的余量（秒）。
# 小于它说明源可能还在增长，尾奏/尾句可能尚未落盘 —— 只告警，不阻断。
LIVE_TAIL_MARGIN = 20.0


def assert_src_covers(ffprobe_path, src, ce, tag="源文件"):
    """切点终点是否已经落盘（2026-10-27 实测，见 RULES 43）。

    对**仍在录制**的 flv 用 `-ss` 读到超过真实尾部时，ffmpeg 的表现是
    **返回码 0、输出静默截断甚至 0 字节**，一个字都不报错：
        ss=尾部-3s  → 只要到 7.16s（应为 15s），rc=0
        ss=尾部+30s → 0 字节，rc=0
    主链原来只判 `rc != 0`，会一路把这当成正常结果继续渲染 ⇒ 必须显式校验。

    返回 (src_dur, margin)，时长不可用时拒绝出片。
    """
    try:
        info = ffprobe_json(ffprobe_path, src)
        dur = float(info.get("format", {}).get("duration", 0) or 0)
    except Exception as exc:
        raise RuntimeError("无法读取%s时长" % tag) from exc
    if not dur > 0:
        raise ValueError("无效素材时长")
    if dur + 1e-6 < ce:
        raise RuntimeError(
            "%s当前只录到 %.1fs，而切点终点在 %.1fs（差 %.1fs）——"
            "文件可能仍在录制，尾奏/尾句还没写进磁盘。"
            "请等这首歌录完，或把 cut_end_abs 前移到已落盘区间再切。"
            % (tag, dur, ce, ce - dur))
    return dur, dur - ce


def _rough_cut(ffmpeg, src, seg, scratch):
    # 1. 切点：优先人工核定（seg.cut_start_abs/cut_end_abs，诊断/复核后手工锁定），
    #    否则波形精修（切点以音频波形为准：伴奏起点 / 尾音静音果断切分）。
    #    BGM 不停的实况里自动终点会把歌后闲聊吞进来（泡泡实例 +20s），此时人工核定。
    _ex_s, _ex_e = seg.get("cut_start_abs"), seg.get("cut_end_abs")
    if _ex_s is not None and _ex_e is not None:
        cs, ce = float(_ex_s), float(_ex_e)
        ref = {"cut_start": cs, "cut_end": ce, "onset": cs, "silence_at": None,
               "notes": ["人工核定切点（跳过波形精修）"]}
        onset_abs = cs
        log("  切点: 人工核定 %.2f → %.2f（%.1fs）" % (cs, ce, ce - cs))
    else:
        ref = wave_refine.refine_segment(ffmpeg, src, seg["start"], seg["end"],
                                         tmp_dir=os.path.join(scratch, "_tmp"))
        for nline in ref["notes"]:
            log("  波形: " + nline)
        cs, ce = ref["cut_start"], ref["cut_end"]
        log("  切点精修: %.2f → %.2f（%.1fs；粗切点 %.2f→%.2f）" % (
            cs, ce, ce - cs, seg["start"], seg["end"]))

        # 1.5 切入点检测（默认执行）：说话段 → 静音谷 → 能量回升起点。
        #     修复「粗切点偏晚吞掉渐强前奏」——wave_refine 只向回搜 12s 且切点
        #     不低于粗起点，粗点落在歌中间时（寄明月实例偏晚 15s+）无能为力。
        det = timeline_sync.detect_entry(ffmpeg, src, seg["start"], seg["end"],
                                         tmp_dir=os.path.join(scratch, "_tmpwav"), log=log)
        onset_abs = None
        if det.get("ok"):
            onset_abs = det["onset"]
            new_cs, moved, _note = timeline_sync.refine_head(cs, det)
            log("  切入点检测: onset=%.3f 静音谷=%.2f~%.2f%s" % (
                onset_abs, det["valley"][0], det["valley"][1],
                ("，cut_start %.2f → %.2f" % (cs, new_cs)) if moved else "，与精修切点一致，维持"))
            if moved:
                cs = new_cs
        else:
            log("  切入点检测: 不可用（%s）→ 维持波形精修切点" % det.get("reason", "?"))

    return cs, ce, onset_abs, ref


def _prepare_audio(ffmpeg, ffprobe, src, seg, cs, dur, _audio_src, out_mp3):
    # 3. 提取 MP3（192k，尾部 1.2s 淡出防硬切/爆音）
    if _audio_src:
        _adur = 0.0
        try:
            _adur = float(ffprobe_json(ffprobe, _audio_src)
                          .get("format", {}).get("duration", 0) or 0)
        except Exception:
            pass
        if _adur <= 0:
            raise RuntimeError("外部音轨无法读取时长：%s" % _audio_src)
        dur = _adur
        rc, _, err = run([ffmpeg, "-y", "-v", "error", "-i", _audio_src, "-vn",
                          "-af", "afade=t=out:st=%.3f:d=1.2" % max(0.0, dur - 1.3),
                          "-c:a", "libmp3lame", "-b:a", "192k",
                          "-metadata", "title=%s" % seg["title_guess"],
                          "-id3v2_version", "3", out_mp3])
        if rc != 0:
            raise RuntimeError("外部音轨转码失败：%s" % err[-300:])
        log("  音轨: 外部拼接 %.2fs → 192k 重编码完成" % dur)
    else:
        rc, _, err = run([ffmpeg, "-y", "-v", "error", "-ss", "%.3f" % cs, "-i", src,
                          "-t", "%.3f" % dur, "-vn",
                          "-af", "afade=t=out:st=%.3f:d=1.2" % max(0.0, dur - 1.3),
                          "-c:a", "libmp3lame", "-b:a", "192k",
                          "-metadata", "title=%s" % seg["title_guess"],
                          "-id3v2_version", "3", out_mp3])
        if rc != 0:
            raise RuntimeError("MP3 提取失败：%s" % err[-300:])
        # 提取结果长度复核（ffmpeg 越过源尾部时 rc=0 但输出被静默截断，只能靠长度发现）
        _msz = os.path.getsize(out_mp3) if os.path.exists(out_mp3) else 0
        _mdur = 0.0
        if _msz >= 10240:
            try:
                _mdur = float(ffprobe_json(ffprobe, out_mp3)
                              .get("format", {}).get("duration", 0) or 0)
            except Exception:
                _mdur = 0.0
        if _msz < 10240 or (_mdur and _mdur < dur - 1.5):
            raise RuntimeError(
                "MP3 只提取到 %.1fs / %d 字节（期望 %.1fs）—— 源文件尾部尚未落盘"
                "（仍在录制？）或切点越过文件尾。已中止，避免产出废片。"
                % (_mdur, _msz, dur))
        if _mdur and abs(_mdur - dur) > 1.5:
            log("  ⚠ MP3 时长 %.1fs 与切点跨度 %.1fs 不符（差 %+.1fs）"
                % (_mdur, dur, _mdur - dur))

    # 3.2 片头静音保障：确保开头 ~1s 静音（不足则插入），避免"一进来就是伴奏"
    #
    # SONGCUT_HEAD_PAD=0（现为默认）：**不补**这段静音。成片的音轨出声点 = cover_sec
    # + head_pad，补 1s 静音就等于「封面结束后还要再静 1 秒」——观众看到的是切过去了
    # 却没声音、画面还定格在首帧的空档（§172 / §210 实测 1~2s）。
    # 「封面第 3 秒落地即出声即运动」现在就是默认行为。
    # ⚠ 必须在 _ensure_head_silence 之前判断：那个函数会**改写 mp3 文件**，
    #   先补再改 head_pad 会让音轨多出一段静音且时间轴对不上。
    # SONGCUT_HEAD_PAD 默认 0（2026-12-14 改）：补静音会把切点内容整体推后
    # head_pad 秒，而渲染器为保住音画同步只能「冻结首帧」等它 → 观众看到的是
    # 「封面切走后画面定格 1~2 秒才出声」。12/13 三首实测定格 1.635 / 1.000 /
    # 1.928s，正是各自 head_pad。§172 已定：静音期只应存在于封面之内，
    # 正片第一帧就要有声有动。要旧的「补 ~1s 起手」时显式传 SONGCUT_HEAD_PAD=1.0。
    _hp_env = (os.environ.get("SONGCUT_HEAD_PAD") or "0").strip()
    if _hp_env:
        try:
            head_pad = max(0.0, float(_hp_env))
        except ValueError:
            head_pad = _ensure_head_silence(ffmpeg, out_mp3)
        else:
            if head_pad < 0.005:
                head_pad = 0.0
                log("  片头不补静音（SONGCUT_HEAD_PAD=0）：封面结束那一帧即出声，无空档")
    else:
        head_pad = _ensure_head_silence(ffmpeg, out_mp3)
    if head_pad > 0:
        log("  片头补静音 %.2fs（原前导静音不足 %.1fs）" % (head_pad, HEAD_SIL_MIN))

    return dur, head_pad


def _override_path(workdir, seg, disp):
    # 自动取手工轴（2026-12-09）：一批歌各带自己的权威轴时，--lrc-override 只能给
    # 一个文件。SONGCUT_AUTO_OV=1 且未显式给 override 时，逐首查
    # `segments/ov_<歌名>.lrc`（项目约定的权威轴位置），命中就用该首自己的。
    # 默认关闭 —— 别的日期 segments/ 里可能有同名 ov 轴，不能默默改它们的行为。
    _ov_path = LRC_OVERRIDE
    if _ov_path and not os.path.isfile(_ov_path):
        raise FileNotFoundError(_ov_path)
    if not _ov_path and os.environ.get("SONGCUT_AUTO_OV") == "1":
        for _cand in (seg.get("performance_id"), disp):
            _cand = (_cand or "").strip()
            if not _cand:
                continue
            _p = os.path.join(workdir, "segments", "ov_%s.lrc" % sanitize(_cand))
            if os.path.exists(_p):
                _ov_path = _p
                log("  歌词时间轴: 自动取手工轴 %s（SONGCUT_AUTO_OV=1）" % _p)
                break
    return _ov_path


def _align_axis(ffmpeg, src, srt_entries, out_mp3, cs, ce, head_pad, workdir,
                date, base, lrc, src_lrc, sync, _intro, _ref_info, _ov_path):
    # 3.5 歌词时间轴——四级策略：
    #   A) 精确同步（默认）：原曲锚点 + DTW 速度比（误差 0.1s 级）；
    #   B) CTC 强制对齐：SenseVoice 词级时间戳 + 人声乐句融合（实测 MAE 0.002s，
    #      不依赖原曲；原曲 DTW 失效/无参考时首选）；
    #   C) ASR 对齐（降级）：FunASR 演唱行配对 + 聚类常数偏移；
    #   D) 原始时间轴（兜底）。
    tl_src = "raw"
    tl_offset = None          # ASR 对齐推出的「原曲起点 − 切点」，用于切点自检
    if _ov_path and os.path.exists(_ov_path):
        # ⚠ 自噬保护（2026-11-28 实测踩到）：override 文件如果是**本片的歌词快照**
        # （cuts/<成片名>.lrc），那它每跑一次都会被 head_pad 再平移一遍 ——
        # 跑 4 次就整体晚 4s，而 QC 的 L09 只会把偏差报出来、不会拦（人工轴自证）。
        # 权威轴必须放 segments/ov_<歌名>.lrc，那里从来不被写。
        _snap_abs = os.path.join(workdir, "cuts", date, base + ".lrc")
        if os.path.normcase(os.path.abspath(_ov_path)) == os.path.normcase(_snap_abs):
            raise ValueError(
                "--lrc-override 指向的正是本片的歌词快照：%s\n"
                "  快照每次出片都会被 head_pad 再平移一遍，越跑越晚（实测 4 次累计晚 4s）。\n"
                "  请把权威轴放 segments/ov_<歌名>.lrc（口径：cut 相对时间、不含补静音）再指那里。"
                % _ov_path)
        _ov_text = io.open(_ov_path, encoding="utf-8").read()
        # 前奏闸门（2026-11-24 事故）：override 的「首行相对时间」应当≈原曲官方首行
        # 时间。如果它只有 1~2s 而抓取稿首行有 20s，说明切点落在了第一句歌词上，
        # 卡拉OK 伴奏的前奏整段被切掉 —— 这种片子 QC 全绿（L02/L09/滑窗都是拿人工轴
        # 自证），但观众听到的是「人声一上来就唱」。三首同时中招过一次，必须拦。
        def _f1(txt):
            for _ln in txt.splitlines():
                _m = re.match(r"\[(\d+):(\d+(?:\.\d+)?)\]", _ln.strip())
                if _m:
                    return int(_m.group(1)) * 60 + float(_m.group(2))
            return None
        _f_ov, _f_off = _f1(_ov_text), _f1(lrc or "")
        if _f_ov is not None and _f_off is not None and (_f_off - _f_ov) > 6.0:
            log("  ⚠ 前奏闸门：override 首行 %.1fs，抓取稿首行 %.1fs（差 %.1fs）——"
                " 抓取稿是原曲时间轴，差这么多通常是切点落在第一句歌词、"
                "把伴奏前奏整段切掉了；确认 cut_start_abs 是否应为「伴奏起点」。"
                % (_f_ov, _f_off, _f_off - _f_ov))
        lrc = _ov_text
        tl_src = "override"
        # QC 参照文本同源：override 就是人工核定的权威轴，若 src_lrc 仍留抓取稿
        # （通常只有官方第一遍），L02 必然把「现场重复段」全判成多余行而 BLOCK
        # （2026-11-24《东风破》实测：源 16 行 / 成片 36 行，L09 MAE 0.139s 却报不通过）。
        src_lrc = lrc
        log("  歌词时间轴: 使用手工轴 %s（%d 行，跳过对齐链）"
            % (_ov_path, len(lrc.splitlines())))
        # ⚠ override 文件按「cut 相对时间」书写，与 dtw/asr/ctc 三条路径口径一致；
        # 片头补静音会让成片时间轴整体后移 head_pad，这里必须同步平移，
        # 否则渲染出的歌词会比人声早 head_pad（0.93s 级），QC 的 L09 也会系统性偏差。
        #
        # 轴文件可用首行注释声明 `# expect_head_pad=0.811`：建轴时按该值把「成片时刻」
        # 换算成 override 口径，渲染时也按该值平移回去。若这次实测的补静音量与声明
        # 不同（切点微调、源片前导静音变化都会影响），仍按声明值平移 —— 歌词只关心
        # 「相对画面的位置」，用实测值反而会把整轴推走 (实测−声明) 秒。
        _ov_pad = head_pad
        _m_exp = re.search(r"expect_head_pad\s*=\s*([0-9.]+)", _ov_text)
        if _m_exp:
            _ov_pad = float(_m_exp.group(1))
            if abs(_ov_pad - head_pad) > 0.05:
                log("  ⚠ 轴文件声明 expect_head_pad=%.3f，本次实测补静音 %.3f（差 %+.3f）；"
                    "按声明值平移以保持歌词与画面的相对关系"
                    % (_ov_pad, head_pad, head_pad - _ov_pad))
        if lrc and _ov_pad > 0:
            lrc = _shift_lrc(lrc, _ov_pad)
            log("  歌词时间轴: 片头补静音 %.3fs → 歌词整体后移（override 口径对齐）" % _ov_pad)
    # 3.5a 前奏锚点直接建轴（2026-11-29）：原曲对齐成功时偏移是**实测值**，
    #      不再让 DTW/CTC 二次推断 —— 重复副歌会让 DTW 匹到别的遍数，主播移调
    #      会让 chroma 校验整体失配（实测本首升 2 个半音，旧链因此判「不合格」
    #      并降级到 CTC，38 行里 17 行靠插值）。
    #      建完立即做全曲数值体检（每行反查实际演唱位置），不过关就丢弃、走降级链。
    if tl_src == "raw" and lrc and _intro and _intro.get("ok"):
        _ax = intro_start.build_axis(lrc, _intro["intro_abs"], _intro["cut_start"],
                                     head_pad)
        _rf = {}
        if _ax:
            # 逐行实测校正：跳段/局部改唱时常数偏移不够用（末三行曾整体早 3.1s）
            _ax, _rf = intro_start.refine_axis(ffmpeg, src, _ref_info["ref"], _ax,
                                               _intro["cut_start"],
                                               _intro["intro_abs"],
                                               rot=_intro["rot"], log=log)
            if _rf.get("applied"):
                log("  轴校正: %d 行按实测位移（跳段 %s）"
                    % (_rf["applied"],
                       "，".join("%+.1fs×%d行" % (v, b - a + 1)
                                for a, b, v in (_rf.get("steps") or [])) or "?"))
        _nom = []
        for _ln in lrc.splitlines():
            _s = _ln.strip()
            if not _s or _s.startswith("#"):
                continue
            _m = re.match(r"\[(\d{1,3}):(\d{1,2}(?:\.\d+)?)\]", _s)
            if _m:
                _nom.append(int(_m.group(1)) * 60 + float(_m.group(2)))
        _chk = intro_start.axis_check(ffmpeg, src, _ref_info["ref"], _ax,
                                      _intro["cut_start"],
                                      intro_abs=_intro["intro_abs"],
                                      rot=_intro["rot"], nominal=_nom, log=log)
        if _ax and _chk.get("ok"):
            lrc, tl_src = _ax, "intro"
            log("  歌词时间轴: 前奏锚点映射（%d 行，整体 %+.3fs）· 体检 %d 行 "
                "中位%+.2fs P90 %.2fs 最差 %.2fs"
                % (len([x for x in _ax.splitlines() if x.strip()]),
                   _intro["intro_abs"] - _intro["cut_start"], _chk["n"],
                   _chk["med"], _chk["p90"], _chk["worst"]))
        else:
            log("  ⚠ 前奏锚点轴体检未通过（%s）→ 丢弃，改走对齐链"
                % (_chk.get("reason") or "中位 %.2fs P90 %.2fs 最差 %.2fs"
                   % (_chk.get("med_abs", 9.0), _chk.get("p90", 9.0),
                      _chk.get("worst", 9.0))))
    if tl_src == "raw" and lrc and sync.get("ok"):
        lrc2 = timeline_sync.render_lrc(sync, lrc, head_pad)
        if lrc2:
            lrc, tl_src = lrc2, "dtw"
            log("  歌词时间轴: 精确同步（原曲锚点+DTW，%d 行）" % len(lrc.splitlines()))
    if tl_src == "raw" and lrc:
        lrc2, cinfo = ctc_align.align_lrc(lrc, out_mp3, workdir, log=log)
        if lrc2:
            lrc, tl_src = lrc2, "ctc"
            log("  歌词时间轴: CTC 强制对齐（%d 行，匹配率 %.0f%%）"
                % (len(lrc2.splitlines()), cinfo["match_ratio"] * 100))
    if tl_src == "raw" and lrc:
        if srt_entries:
            lrc, ainfo = lyric_align.align_lrc(lrc, srt_entries, cs, ce)
            tl_src = "asr"
            log("  歌词时间轴: ASR 对齐降级（%s）" % ainfo.get("summary", "?"))
            tl_offset = ainfo.get("offset_in_cut")
            # 常数偏移只成立在「跟着原曲伴奏唱」的场合。主播清唱/自带节奏时速度比随段而变，
            # 匹配行数会低到个位数（实测《小跳蛙》1/32 行、报出 −13.22s 假偏移），
            # 此时改走分段对齐：单调 DP 取锚点 + 块间线性插值（RULES §149）。
            _nl = len([x for x in (src_lrc or "").splitlines()
                       if re.search(r"\[\d{1,3}:\d{2}", x)])
            if ainfo.get("matched", 0) < max(3, 0.5 * _nl):
                _lrc3, _pinfo, _tag3 = _pick_timeline(
                    src_lrc, srt_entries, out_mp3, cs, ce, head_pad, workdir, log)
                if _lrc3:
                    log("  歌词时间轴: %s（%s）" % (_pinfo.get("summary"), _tag3))
                    lrc, tl_src, tl_offset = _lrc3, _tag3, None
                else:
                    log("  ⚠ 分段对齐不可用（%s），沿用上面的结果"
                        % _pinfo.get("summary", "?"))
            if tl_offset is not None and abs(tl_offset) > TL_OFFSET_WARN_S:
                log("  ⚠ 切点自检：ASR 对齐偏移 %+.2fs（阈值 %.1fs）——疑切点未对齐：%s"
                    % (tl_offset, TL_OFFSET_WARN_S,
                       "起点晚于原曲起点，前奏被掐掉" if tl_offset < 0
                       else "起点早于原曲起点，混入了额外静音/说话"))
                log("     建议 seg.cut_start_abs = %.2f（现 %.2f，差 %+.2f）后 --force 重渲"
                    % (cs + tl_offset, cs, tl_offset))
        else:
            log("  歌词时间轴: 无原曲对齐结果且无 SRT，保持原时间轴")
        if lrc and head_pad > 0:
            lrc = _shift_lrc(lrc, head_pad)   # 片头补静音 → 歌词整体后移，保持同步

    # 3.75 时间轴体检兜底（2026-11-24）：DTW/CTC 在「清唱 + ASR 质量差」时会把若干行
    #     压到 0.1~0.3s（L05 BLOCK，画面上等于一行闪一下）。此时用分段对齐重算，
    #     取「最短行更宽」的那一版——《快乐的扑满》CTC 56% 出了 4 行 0.1s。
    if tl_src in ("ctc", "dtw") and srt_entries and src_lrc:
        _dmin = _lrc_min_line_dur(lrc)
        if _dmin is not None and _dmin < 0.5:
            _lrc4, _pinfo, _tag4 = _pick_timeline(
                src_lrc, srt_entries, out_mp3, cs, ce, head_pad, workdir, log)
            _d4 = _lrc_min_line_dur(_lrc4) if _lrc4 else None
            if _lrc4 and _d4 is not None and _d4 > _dmin:
                log("  歌词时间轴: %s 有 %.1fs 短行 → 改用分段对齐（%s · %s）"
                    % (tl_src, _dmin, _tag4, _pinfo.get("summary")))
                lrc, tl_src = _lrc4, _tag4
                if head_pad > 0:
                    lrc = _shift_lrc(lrc, head_pad)
            else:
                log("  ⚠ 时间轴有 %.1fs 短行，分段对齐未能改善（%s）"
                    % (_dmin, _pinfo.get("summary", "?")))

    return lrc, src_lrc, tl_src, tl_offset


def _performance_bounds(ffmpeg, src, seg, scratch, srt_entries, out_dir, base,
                        cs, ce, onset_abs, src_lrc, lrc, linfo, _ref_info):
    _ex_s, _ex_e = seg.get("cut_start_abs"), seg.get("cut_end_abs")
    reliable = True
    # 2.2 音乐边界精修（2026-10-10）：用**录播音频自身**的伴奏起点/终点覆盖切点。
    #     旧链路 detect_entry 找的是「能量回升」，而说话也是能量、前奏却是轻声
    #     （实测前奏比说话低 11dB）→ 系统性「切掉前奏 / 包进说话」。实测事故：
    #     昨日青空前奏 26s 被切掉 23s；晚婚片头塞进 7s 说话。详见 music_bounds。
    #     人工核定切点（cut_start_abs/cut_end_abs）时跳过，尊重人工。
    if _ex_s is None or _ex_e is None:
        try:
            from songcut import music_bounds as MB
            _tf, _tl = lyric_time_span(srt_entries or [], src_lrc,
                                       min(cs, seg["start"]) - 5.0, ce + 5.0)
            if _tf is not None and _tl is not None and _tl > _tf:
                log("  歌词锚点: 首句 %.2f（%s） 末句尾 %.2f（%s）"
                    % (_tf, sec_to_hms(_tf), _tl, sec_to_hms(_tl)))
                _ph = MB.profile(ffmpeg, src, _tf - 52.0, _tf + 8.0,
                                 tmp_dir=os.path.join(scratch, "_tmp"))
                _nh, _hn = MB.find_head(_ph, _tf)
                # 2.2.1 「假切入」剔除（2026-10-10）：find_head 按设计取窗口内**最早**的
                #       合格音乐帧（为的是救回被说话打断的连续前奏），而「先放一小段伴奏 /
                #       先试唱一句，再重新开始」与真前奏在音频特征上**同源**（都低平坦度 +
                #       有节拍，score 都过阈值）→ 必然切进伪起点。实测：昨日青空 7575.02
                #       （吞进 7580~7588 的说话 + 两段静音）、晚婚 6877.25（吞进试唱与
                #       说话，片头多 30s 闲聊）。两例唯一稳定共性是「真起点前有一段
                #       ≤ −55dB 的深静音谷」，且该谷紧邻 detect_entry 的回升点 → 取谷后起点。
                if _nh is not None:
                    _n2, _vn = MB.head_after_valley(
                        ffmpeg, src, _nh, onset_abs, _tf,
                        tmp_dir=os.path.join(scratch, "_tmp"))
                    if _n2 is not None:
                        log("  音乐边界·头: 假切入剔除 %.2f → %.2f（%s）"
                            % (_nh, _n2, _vn))
                        _nh, _hn = _n2, _vn
                elif onset_abs is not None and cs < onset_abs - 1.0:
                    # 2.2.2 find_head **失败**时的兜底（2026-10-13 新增）。
                    #   find_head 在「首句歌词之前存在长段人声+伴奏」时必然返回 None
                    #   （人声压过 beat → 帧判 non-music → g_non > MAX_GAP_NONMUSIC），
                    #   旧实现此分支整段跳过 → 保留**波形精修**切点。而波形精修是能量
                    #   启发式，其自身日志会打「未找到覆盖块，取粗起点前最后活动沿」——
                    #   那个「最后活动沿」可能正是起唱前的说话尾音（实测 2026-10-13
                    #   《刻在我心底的名字》：精修点 5241.55 落在她说「嗯」的 5242~5244
                    #   里，而成片 A04 因此报片头 12.5s 静音）。
                    #   此时管线**已经**算出正确值：`切入点检测` 的 onset（
                    #   实测 5252.430，静音谷 5248.61~5252.60），它是紧邻硬静音谷的
                    #   伴奏回升点 → 直接对 onset 再跑一次 head_after_valley 取谷后起点。
                    #   判据与 2.2.1 完全一致（≤ −55dB 深谷 + 紧邻 onset），只是把
                    #   「候选」换成波形精修点，不再依赖 find_head 的产出。
                    _n2, _vn = MB.head_after_valley(
                        ffmpeg, src, cs, onset_abs, _tf,
                        tmp_dir=os.path.join(scratch, "_tmp"))
                    if _n2 is not None:
                        log("  音乐边界·头: find_head 未检出 → 切入点静音谷兜底 "
                            "%.2f → %.2f（%s）" % (cs, _n2, _vn))
                        _nh, _hn = _n2, _vn
                    else:
                        log("  音乐边界·头: find_head 未检出，且切入点静音谷兜底不适用"
                            "（%s）→ 维持 %.2f" % (_vn, cs))
                if _nh is not None and abs(_nh - cs) > 0.5:
                    log("  音乐边界·头: %.2f → %.2f（%s，原切点 %+.2fs）"
                        % (cs, _nh, _hn, _nh - cs))
                    cs = _nh
                else:
                    log("  音乐边界·头: 维持 %.2f（%s）"
                        % (cs, _hn or "未检出，与现切点一致"))
                # 尾部特征窗：末句往前 14s 到往后 150s。为什么不是 62s（2026-10-13）：
                #   末句歌词与她「实际唱完」之间可以隔很久（末段副歌重复 / 加唱 / 长尾奏），
                #   2026-10-13《刻在我心底的名字》末句尾 5491.75、唱到 5558、伴奏 5567 才停
                #   → 62s 窗刚够不到静音边界，find_tail 只能拿「最后一个像音乐的帧」交差，
                #   把 78.8s 真演唱切掉。窗口放到 150s 后静音边界（5567.25）落在窗内。
                _pt = MB.profile(ffmpeg, src, _tl - 14.0, _tl + 150.0,
                                 tmp_dir=os.path.join(scratch, "_tmp"))
                _nt, _tn = MB.find_tail(_pt, _tl, fwd=144.0,
                                        ffmpeg=ffmpeg, src=src,
                                        tmp_dir=os.path.join(scratch, "_tmp"))
                if _nt is not None and abs(_nt - ce) > 0.5:
                    log("  音乐边界·尾: %.2f → %.2f（%s，原切点 %+.2fs）"
                        % (ce, _nt, _tn, _nt - ce))
                    ce = _nt
                else:
                    log("  音乐边界·尾: 维持 %.2f（%s）"
                        % (ce, _tn or "未检出，与现切点一致"))
            else:
                log("  音乐边界: 歌词锚点不足（首句=%s 末句=%s）→ 维持波形精修切点"
                    % (_tf, _tl))
        except Exception as _e:
            reliable = False
            log("  音乐边界: 跳过（%s）" % (str(_e) or repr(_e))[:120])

    # 2.45 前奏起点（原曲对齐 · 权威判定）2026-11-29 —— RULES §173
    #   旧链路全靠能量/音乐帧启发式（find_head 取最早合格音乐帧、head_after_valley
    #   取深静音谷后沿、wave_refine 取活动沿），在三种情形**必然**错位：
    #     ① 先说几句话再放伴奏 → 说话被当前奏，切早（11/28 实测早 16.92s）
    #     ② 先试唱一句再重新开始 → 伪起点，切早（昨日青空 / 晚婚）
    #     ③ 几乎无前奏直接开唱   → 切点被推到第一句人声，连前奏带第一句一起丢
    #        （11/28《さよならミッドナイト》实测丢 7s，成片从第二句唱起）
    #   根因是这些判据都在问「这段能量像不像音乐」，而正确答案只取决于
    #   「这段等于原曲的第几秒」。伴奏就是原曲文件本身（同源），所以这是纯
    #   对齐问题 —— 开源界（audalign 音频指纹 / librosa chroma 互相关 / DTW）
    #   的标准做法。测出偏移即**覆盖**上面全部启发式结果。
    _intro = None
    try:
        if _ex_s is not None:
            # 人工核定切点（RULES 铁律）：清唱/无伴奏片的原曲对齐必然跑飞，
            # 前奏对齐在这里只负责给 2.5 提供参考曲，绝不能覆盖 cs。
            log("  前奏起点: 人工核定切点 %.2f → 跳过原曲对齐覆盖" % cs)
        elif _ref_info.get("ok"):
            _intro = intro_start.detect(ffmpeg, src, _ref_info["ref"], cs, log=log)
            if _intro.get("ok"):
                log("  前奏起点: %.3f（原曲对齐 移调%+d 峰值%.2f 残差中位%.3fs "
                    "起音+%.0fdB 谷%.3f）→ 切点 %.2f → %.2f"
                    % (_intro["intro_abs"], _intro["rot"], _intro["score"],
                       _intro.get("residual_med") or 0.0, _intro.get("rise_db") or 0.0,
                       _intro.get("valley") or 0.0, cs, _intro["cut_start"]))
                cs = _intro["cut_start"]
                onset_abs = _intro["intro_abs"]
            else:
                log("  前奏起点: 原曲对齐不可用（%s）→ 沿用启发式切点 %.2f"
                    % ("；".join(_intro.get("notes") or ["?"]), cs))
        else:
            log("  前奏起点: 无参考原曲（%s）→ 沿用启发式切点 %.2f"
                % (_ref_info.get("reason", "?"), cs))
    except Exception as _e:
        reliable = False
        log("  前奏起点: 跳过（%s）" % (str(_e) or repr(_e))[:120])

    # 2.48 正式演唱切入点 v3（2026-12-13）—— RULES §213
    #   上面 1.5 / 2.2 / 2.45 三步问的都是同一类问题：「这段音频像不像音乐」。
    #   而「先放一遍/两遍试听，再从头正式唱」里，试听与正片是**同一份伴奏文件**：
    #   编曲、chroma、甚至指纹完全一致 —— 任何音乐性判据在这类场次上必然失效
    #   （实测 12/13《Kiss Me》试听 3 次、《修羅場》2 次，《シュガー》直接把
    #   试听切进了成片）。v3 换了一个问题：**哪一次伴奏能在时间上接住后面那段
    #   持续演唱**（时长判据 + 「按停/重放」取代判据，见 entry_detector_v3）。
    #   它只产出建议；采不采纳由 ENTRY_DETECTOR_VERSION 决定，人工核定永远最高优先。
    _e3, _e3_ver = None, ENTRY3.version()
    if _e3_ver != "legacy":
        if _ex_s is not None:
            log("  切入点 v3: 人工核定 %.2f 优先 → 跳过自动检测" % cs)
        else:
            try:
                _od3 = linfo.get("netease_duration_ms")
                _od3 = (float(_od3) / 1000.0) if _od3 else seg.get("orig_duration_s")
                _e3 = ENTRY3.detect(
                    ffmpeg, src, seg["start"], seg["end"],
                    lrc_text=(src_lrc or lrc or ""),
                    srt_entries=srt_entries or [],
                    official_dur=(float(_od3) if _od3 else None),
                    json_path=os.path.join(out_dir, base + ".entry_v3.json"),
                    timeline_out=os.path.join(out_dir, base + ".entry_v3.txt"),
                    log=log)
            except Exception as _e:
                reliable = False
                log("  切入点 v3: 异常跳过（%s）→ 沿用 %.2f"
                    % ((str(_e) or repr(_e))[:120], cs))
                _e3 = None
            if _e3 and _e3.get("ok"):
                _new3 = float(_e3["cut_start"])
                _d3 = _new3 - cs
                if _e3_ver == "compare":
                    # compare：只报差异，**不动切点**（新旧必须用同一原始音频与时间范围）
                    log("  切入点 v3（compare·不改切点）: legacy %.2f / v3 %.2f → "
                        "差 %+.2fs；置信度 %.2f/%s（%s）"
                        % (cs, _new3, _d3, _e3["confidence"], _e3["level"],
                           base + ".entry_v3.txt"))
                elif abs(_d3) >= 0.02:
                    log("  切入点 v3: 采信 %.2f → %.2f（%+.2fs，置信度 %.2f/%s）%s"
                        % (cs, _new3, _d3, _e3["confidence"], _e3["level"],
                           "  ⚠ 需人工复核" if _e3.get("need_review") else ""))
                    cs = _new3
                    # 轴口径（§210）：歌词/人声锚点都是**绝对时刻**，只有切点边界变，
                    # 所以把 _intro 的 cut_start 同步换掉 —— 轴随切点整体平移。
                    if _intro:
                        _intro["cut_start"] = cs
                else:
                    log("  切入点 v3: 与现切点一致（%.2f，差 %+.3fs）" % (cs, _d3))
                for _n3 in (_e3.get("notes") or []):
                    log("  切入点 v3 · %s" % _n3)
            elif _e3:
                log("  切入点 v3: 未采纳（%s）→ 沿用启发式 %.2f"
                    % ((_e3.get("reason") or "检测失败")[:120], cs))

    if _e3_ver != "compare" and _e3 and _e3.get("need_review") and _ex_s is None:
        if REVIEW_CANDIDATE:
            log("  切入点 v3 需人工复核（复核成片仍产出）：" + str(_e3.get("reason")))
        else:
            raise PreRenderGateError("切入点需人工复核：" + str(_e3.get("reason")))
    return cs, ce, onset_abs, _intro, _e3, _e3_ver, reliable


def _qc_inputs(mp4, entry, deep, cache, ffmpeg):
    fields = ("cut_start", "cut_end", "head_pad", "cover_sec", "tail_sec", "fade_sec",
              "orig_duration_s", "timeline_offset_s", "renderer", "title")
    stem = os.path.splitext(mp4)[0]
    lyrics = [memo.content_key(entry[k]) for k in
              ("lrc_path", "lrc", "lrc_src_path", "ref_lrc_path") if entry.get(k)]
    lyrics.extend(memo.content_key(stem + suffix) for suffix in (".lrc", ".src.lrc"))
    return [stages.fingerprint(mp4), lyrics, {k: entry.get(k) for k in fields}, deep,
            cache.tool(ffmpeg), cache.tool(CFG.ffprobe())]


def _checkpoint_render(cache, job, workdir, ffmpeg, media):
    """Resume only checked video intermediates. QC still runs on the muxed file."""
    from renderer.live_render import FSRC, font_path
    params = {k: v for k, v in job.items() if k not in {"source", "out", "audio"}}
    for k in ("lrc", "track", "trans", "watermark", "sticker"):
        if params.get(k):
            params[k] = memo.content_key(params[k])
    fonts = {k: stages.fingerprint(font_path(k)) for k in FSRC}
    cache.run("render", [media, params, fonts, os.getenv("LIVE_RGBA")],
              lambda: render_player_video(workdir, job, ffmpeg),
              files=[job["out"]], code=("renderer/live_render.py", _render_player_video_live),
              packages=("moderngl", "numpy", "Pillow"))


def _fetch_assets(seg, workdir, cs, ce, srt_entries, _audio_src, cache):
    # 2. 歌词 + 封面自动匹配（封面：网易云专辑图；歌名识别不受影响）
    #    artist_hint：曲库里的原唱歌手，用于让搜索结果对准正确版本。
    #    ref_text：本片段的演唱转写，用于「歌词正文 vs 实际唱了什么」字面比对——
    #              同名不同歌的错版本（如《泡泡》牛佳钰版 vs 娃娃版）一测即出。
    #
    #    ⚠ 演唱版本 vs 原唱标注（用户 2026-10-09 定稿）：fetch_title 是实际演唱
    #    版本名（如「晚婚 (Live)」），歌词/原曲时长/DTW 对齐按它抓 —— 换成原唱版
    #    会导致前奏时长不符（江蕙版《晚婚》前奏 ~59s 套进切点 → 前 59s 全说话）、
    #    Live 改词句丢对齐。歌手名/封面由 segments 的 artist/cover_path 显式
    #    注入原唱（auto_cut 从曲库取），与演唱版本解耦。
    fetch_name = (seg.get("fetch_title") or seg["title_guess"] or "").strip()
    # segments.artist_hint：显式指定「抓哪一版歌词/时长」的歌手提示，优先于曲库原唱。
    # 用途：实唱是改编版（如《唯一》唱邓紫棋改编、画面仍标原唱告五人）。
    # 只影响歌词/时长抓取；画面原唱名 artist 与封面 cover_path 仍由 segments 显式指定。
    _hint = (seg.get("artist_hint") or "").strip() or lookup_library_artist(fetch_name)
    ref_text = ""
    # ⚠ audio_source 时 cs/ce 是**外部音轨**的时间轴，和 SRT（源视频绝对时间）不是同一个
    #   坐标系。拿 cs/ce 去切转写会取到完全无关的一段 → 字面重合率跌到 3%，把正确缓存
    #   判成「同名不同歌」重抓并覆盖（2026-11-20《给我一个理由忘记》实测）。取词一律用
    #   seg 的 start/end（源视频里的真实演唱位置）。
    _rt_a, _rt_b = (seg["start"], seg["end"]) if _audio_src else (cs, ce)
    if srt_entries:
        ref_text = "\n".join(t for (a, b, t) in srt_entries if _rt_a - 2 <= a <= _rt_b + 2)
    def fetch():
        return lyrics_fetch.fetch_lyrics_and_cover(
            fetch_name, artist_hint=_hint, dur=ce - cs, ref_text=ref_text,
            cache_dir=os.path.join(workdir, "_media_cache"),
        # 封面归属必须用**原唱**（artist），不能用 artist_hint（那只是歌词版本）：
        # 《唯一》hint=邓紫棋 曾把封面换成 G.E.M. 版，违反「画面标原唱」铁律。
            cover_artist=(seg.get("artist") or "").strip())
    local = os.path.join(workdir, "_media_cache", "_lrc_%s.json" % lyrics_fetch.cache_key(fetch_name))
    lrc, cover_path, linfo = cache.run(
        "lyrics", [fetch_name, _hint, ce - cs, chunks.digest(ref_text), seg.get("artist"),
                   lyrics_fetch.FETCH_COVER],
        fetch, code=("lyrics_fetch", fetch), packages=("opencc-python-reimplemented",),
        references=lambda v: [local, v[1]],
        accept=lambda v: bool(v[0]) and not v[2].get("warn_lyrics_mismatch"))
    # 原唱封面显式覆盖（segments.cover_path，auto_cut 按曲库原唱抓取；缺失则回退抓取结果）
    _orig_cov = (seg.get("cover_path") or "").strip() if isinstance(seg.get("cover_path"), str) else seg.get("cover_path")
    if _orig_cov and not os.path.isfile(_orig_cov):
        raise FileNotFoundError(_orig_cov)
    if _orig_cov:
        cover_path = _orig_cov
        linfo["cover_source"] = "原唱封面(曲库:%s)" % (seg.get("artist") or "?")
    if _hint:
        log("  曲库歌手提示: %s" % _hint)
    # segments 可显式指定原曲官方时长（秒）——G3 闸门与 manifest.orig_duration_s 都以它为先。
    # ⚠ 2026-10-19 修：G3 的报错文案一直写着「请联网核实后写入 segments 的
    #   orig_duration_s」，但代码只读 linfo（缓存/歌词站），补了 segments 仍被同一句拦住。
    #   真实案例《雪の轍》：缓存给的是 274.0s 原版，而她放的是 203.2s 高田詩緒 Remix，
    #   若按缓存值出片，QC D01 会算成 193.1/274.0=0.70 判 BLOCK。
    #   这里统一归一化进 linfo，让下游（闸门/清单/日志）只有一个口径。
    _seg_orig = seg.get("orig_duration_s")
    try:
        _seg_orig = float(_seg_orig) if _seg_orig else None
    except (TypeError, ValueError):
        _seg_orig = None
    if _seg_orig:
        _od_old = linfo.get("netease_duration_ms")
        linfo["netease_duration_ms"] = int(round(_seg_orig * 1000))
        if _od_old and abs(_od_old / 1000.0 - _seg_orig) > 1.5:
            log("  ⚠ 原曲时长以 segments 为准：%.1fs（歌词站/缓存给的是 %.1fs）"
                % (_seg_orig, _od_old / 1000.0))
    src_lrc = lrc or ""          # 抓取原文快照：QC 用它做「逐字一致」比对（拦截漏行/翻唱版）
    # segs.lrc_drop_lines：实况「删减版」时，官方歌词末尾若干行实际上没被唱到。
    # ⚠ 不是「漏行」豁免开关 —— 必须先用 ASR 证明确实没有人声（2026-10-10《昨日青空》
    #   实测：官方 44 行，实况只唱 41 行；末 3 行落点 7836~7866 本场 SenseVoice 0 字 +
    #   上游 SRT 7810~7869 无条目 + 波形淡出到数字零，三重证据）。
    # ⚠⚠ 必须**同时剔除「渲染用歌词轴 lrc」与「QC 参考文本 src_lrc」**：
    #   2026-10-13《恋爱困难少女》实测，原实现只剔 src_lrc（QC 参考）→ 未唱的 8 行
    #   （L52 歌中台词「你先吃我突然有个会要开」+ L53~L59 制作人员 credits）照样进
    #   CTC 对齐、照样渲染进成片 → QC L02 报「源 51 行 / 成片 59 行，多 8 行」BLOCK，
    #   且 L05 尾部 8 行全部 0.0s（CTC 把匹配不上的行压成零时长）。
    # ⚠⚠ 行号口径 = **非空行**序号（与 segments 里行号的推导方式一致）。
    #   2026-10-13《屑屑》实测：源歌词含空行（#22/#54），按「原始行号」剔 [53,54,55]
    #   会把真唱末句「有一段旋律 在我没洗的脑袋循环」+「音乐制作」误剔、却留下
    #   「贝斯/混音」两条 credits —— 空行使两种编号错位，剔错后成片末句字幕整句消失。
    _drop = seg.get("lrc_drop_lines") or []
    if _drop and lrc:
        _set = {int(x) for x in _drop}
        _ls = lrc.splitlines()
        _ne = 0
        _keep, _dropped = [], []
        for _l in _ls:
            if _l.strip():
                _ne += 1
                if _ne in _set:
                    _dropped.append(_l)
                    continue
            _keep.append(_l)
        if _dropped:
            log("  歌词剔除: 实况未唱的 %d 行（原文 %d → %d 行，非空行号 %s）"
                % (len(_dropped), len(_ls), len(_keep), sorted(_set)))
            for _l in _dropped:
                log("    - %s" % _l)
            lrc = "\n".join(_keep)
            src_lrc = lrc          # QC 参考文本与渲染轴保持一致，否则 L02 必然报「多 N 行」
        else:
            log("  ⚠ 歌词剔除: 行号 %s 未命中任何非空行，未剔除任何内容" % sorted(_set))
    # ⚠ note 会显示在主画面底部（给观众看的文案），不是技术备注位。
    #   超长会被播放器缩到 9px + 省略号，虽不再溢出画面，但一整行术语压在画面底部观感很差。
    #   技术细节写 note_technical（不上屏）。这里硬拦，避免整片渲完才发现。
    _note = (seg.get("note") or "").strip()
    if len(_note) > NOTE_MAX_CHARS:
        log("  ⚠ 歌曲注释 %d 字，超过 %d 字上限（画面底部只放得下一句短句）→ 已忽略 note，"
            "技术细节请写 note_technical" % (len(_note), NOTE_MAX_CHARS))
        log("    被忽略的内容：%s…" % _note[:60])
        seg["note"] = ""
        seg["note_rejected"] = _note
    elif _note:
        log("  歌曲注释（%d 字，上屏）：%s" % (len(_note), _note))
    #⚠ 取原唱要**优先 segments 的显式标注**：歌词站的 artist 字段常误配翻唱者
    #   （2026-10-08实测《反方向的钟》LRCLIB 返回「乐乐仔」，原唱应为周杰伦）。
    #   下方 meta 用的也是同一个值，这里必须同步，否则日志会打印出
    #   与画面不同的原唱名，误导排查（画面其实是对的）。
    artist = (seg.get("artist") or linfo.get("artist") or "").strip()
    tags = seg.get("tags") or "翻唱, 现场版"
    # 歌词完整性：末行时间戳 / 本片段时长的覆盖率。低于 80% 基本可断定尾部歌词掉了
    # （重复副歌、outro 是重灾区），显式告警以便人工复核，避免默默渲染残缺歌词。
    _cov = linfo.get("lyrics_coverage")
    log("  歌词: %s（%d 行）| 原唱: %s%s | 封面: %s" % (
        linfo.get("lyrics_source"), len((lrc or "").splitlines()),
        artist or "未知",
        "（歌词站标 %s，已用segments 标注纠正）" % linfo["artist"]
        if seg.get("artist") and linfo.get("artist")
        and seg["artist"] != linfo["artist"] else "",
        linfo.get("cover_source")))
    if lrc and _cov is not None and (ce - cs) > 1:
        _flag = " ⚠ 疑似残缺，请复核是否漏 outro/重复副歌" if _cov < 0.80 else ""
        log("  歌词完整性: 末行 %.1fs / 片段 %.1fs = %.0f%%%s" % (
            linfo.get("lyrics_tail_sec", 0.0), ce - cs, _cov * 100, _flag))
    if linfo.get("warn_t2s"):
        log("  ⚠ %s" % linfo["warn_t2s"])
    if linfo.get("warn_lyrics_mismatch"):
        log("  ⚠⚠ 歌词版本存疑：%s" % linfo["warn_lyrics_mismatch"])
    elif ref_text and linfo.get("lyrics_overlap") is not None:
        log("  歌词一致性: 与演唱内容字面重合 %.0f%%（OK）"
            % (linfo["lyrics_overlap"] * 100))

    return production.Assets(fetch_name, artist, tags, lrc, src_lrc, cover_path, linfo)


def _analyze_performance(cache, media, ffmpeg, ffprobe, src, seg, workdir,
                         out_dir, base, srt_entries, assets, _audio_src, rough):
    fetch_name, artist, _, lrc, src_lrc, _, linfo = assets
    cs, ce, onset_abs, ref = rough
    scratch = os.path.dirname(out_dir)
    _ex_s, _ex_e = seg.get("cut_start_abs"), seg.get("cut_end_abs")
    _ref_info = None
    try:
        ref_artist = linfo.get("artist") or artist
        _ref_info = cache.run(
            "reference", [fetch_name, ref_artist],
            lambda: timeline_sync.match_ref(fetch_name, ref_artist, workdir, log=log),
            code=("timeline_sync", "lyrics_sync"), accept=lambda v: bool(v.get("ok")),
            references=lambda v: [v["ref"]])
    except Exception as exc:
        log("原曲匹配异常：" + str(exc))
    bounds_inputs = [media, cs, ce, onset_abs, _ex_s, _ex_e, seg["start"], seg["end"],
                     seg.get("orig_duration_s"), linfo.get("netease_duration_ms"),
                     stages.fingerprint((_ref_info or {}).get("ref")),
                     chunks.digest([srt_entries, src_lrc, lrc]), ENTRY3.version(), ENTRY3.load_params()]
    diagnostics = [os.path.join(out_dir, base + ext) for ext in (".entry_v3.json", ".entry_v3.txt")]
    cs, ce, onset_abs, _intro, _e3, _e3_ver, _ = cache.run(
        "bounds", bounds_inputs,
        lambda: _performance_bounds(ffmpeg, src, seg, scratch, srt_entries, out_dir, base,
                                    cs, ce, onset_abs, src_lrc, lrc, linfo, _ref_info),
        code=(_performance_bounds, lyric_time_span, "music_bounds", "intro_start",
              "entry_detector_v3", "onset_v2", "vocal_activity", "lyrics_sync"),
        packages=("numpy", "librosa", "scipy"),
        files=diagnostics if _ex_s is None and ENTRY3.version() != "legacy" else (),
        accept=lambda v: v[-1] and (not v[4] or v[4].get("ok")))
    # 2.5 原曲分析（默认执行）：全曲 DTW 速度比 + 局部互相关校正锚点。
    #     产出 ①精确伴奏结束点（尾部切点 = 乐句结束 + 余韵）②歌词时间轴。
    #     ⚠ 用 fetch_name + 抓取到的演唱版歌手下载原曲 —— 她唱的是哪版就对齐哪版；
    #       传原唱歌手会把原唱版伴奏下载来 DTW（编曲不同 → slope 跑飞 → 降级）。
    sync = cache.run(
        "sync", [media, stages.fingerprint((_ref_info or {}).get("ref")), onset_abs, cs, ce,
                 fetch_name, linfo.get("artist") or artist, chunks.digest(lrc)],
        lambda: timeline_sync.analyze(fetch_name, linfo.get("artist") or artist,
                                      ffmpeg, src, onset_abs, cs, ce, lrc or "",
                                      workdir, ref_info=_ref_info, log=log, tmp_dir=scratch),
        code=("timeline_sync", "lyrics_sync", "onset_v2"), packages=("numpy", "librosa"),
        accept=lambda v: bool(v.get("ok")))
    if sync.get("ok"):
        corr = ("，互相关校正 %+.3fs" % -sync["med"]) if sync.get("corrected") else ""
        log("  原曲分析: slope=%.5f 残差RMS=%.3fs%s，锚点=%.3f" % (
            sync["slope"], sync.get("rms", 0.0), corr, sync["onset_abs"]))
        new_ce = round(sync["song_end_abs"] + timeline_sync.TAIL_KEEP, 3)
        if _ex_e is not None:
            log("  尾部切点: 人工核定 %.2f（原曲结束点 %.2f 不采用）" % (ce, new_ce))
        elif not _audio_src and cs + MIN_SEC <= new_ce < ce - 0.5:
            _first, _last = lyric_time_span(srt_entries or [], src_lrc, cs, ce + 5)
            if _last and _last > new_ce + 1.5 and not REVIEW_CANDIDATE:
                raise PreRenderGateError("参考结束点会截断现场演唱，需复核加唱段")
            if _last and _last > new_ce + 1.5:
                log("  ⚠ 参考结束点会截断现场演唱，需复核加唱段（复核成片沿用现切点 %.2f）" % ce)
            else:
                log("  尾部切点: %.2f → %.2f（伴奏结束 + %.1fs 余韵）" % (
                    ce, new_ce, timeline_sync.TAIL_KEEP))
                ce = new_ce
        elif _audio_src:
            log("  尾部切点: 外部音轨接管，维持 %.2f（音轨时长另算）" % ce)
        else:
            log("  尾部切点: 维持波形精修 %.2f（原曲结束点不在合理区间）" % ce)
    else:
        log("  原曲分析: 不可用（%s）→ 尾部/时间轴走降级链" % sync.get("reason", "?"))

    # 2.7 落盘校验：源还在录制时，读取越过真实尾部会「静默截断 / 空文件」(rc=0)
    _sdur, _smargin = assert_src_covers(ffprobe, src, ce)
    if _smargin is not None and _smargin < LIVE_TAIL_MARGIN:
        log("  ⚠ 源文件疑似仍在录制：总长 %.1fs，切点距文件尾仅 %.1fs（<%.0fs）"
            % (_sdur, _smargin, LIVE_TAIL_MARGIN))

    return production.Performance(cs, ce, onset_abs, ref, _ref_info, _intro, _e3, _e3_ver, sync)


def _gate_and_snapshot(cache, media, ffmpeg, src, seg, date, disp, workdir,
                       out_mp3, out_mp4, dur, performance, axis, linfo):
    cs, ce = performance.start, performance.end
    _ex_s, _ex_e = seg.get("cut_start_abs"), seg.get("cut_end_abs")
    lrc, src_lrc, tl_src, _ = axis
    starts = _lrc_line_starts(lrc)
    if any(a > b for a, b in zip(starts, starts[1:])):
        raise PreRenderGateError("原始歌词时间逆序")
    # 3.85 歌词快照落盘：src=抓取原文（QC 参照），final=时间轴对齐后（渲染实际使用）
    lrc_snap = os.path.splitext(out_mp4)[0] + ".lrc"
    src_snap = os.path.splitext(out_mp4)[0] + ".src.lrc"
    try:
        io.open(src_snap, "w", encoding="utf-8", newline="").write(src_lrc)
        io.open(lrc_snap, "w", encoding="utf-8", newline="").write(lrc or "")
    except OSError as e:
        raise RuntimeError("歌词快照落盘失败") from e

    # 3.87 时间轴验收（2026-11-24 二次修订）：改用**固定网格滑窗 ASR** 复测。
    #   旧 audit_timeline 只吃 <=6s 的 SRT 短句（两首歌各只剩 11 个样本），长合并句
    #   全被跳过，于是 8 秒整体错位也拿到「命中率 100%」—— 这条假验收放过了一版废片。
    #   新判据独立于对齐算法：滑窗（1.5s 窗 / 0.75s 步长）逐窗识别，找每行歌词首次
    #   出现的时刻，算「歌词 vs 实际演唱」的偏差中位数与 P90（实测正解 P90≈1.6s，
    #   错版 P90≈2.9s）。
    _audit = {}
    if lrc and os.path.exists(out_mp3):
        try:
            _sv = cache.run(
                "audit", [chunks.digest(lrc), stages.fingerprint(out_mp3)],
                lambda: char_align.slide_verify(lrc, out_mp3, workdir, log=log),
                code=("char_align", "vocal_activity", "ctc_align"), packages=("numpy", "funasr"),
                accept=lambda v: bool(v.get("judged")))
            if _sv.get("judged"):
                log("  %s" % _sv.get("summary"))
                for _f in (_sv.get("fails") or [])[:5]:
                    if _f[1] is None:
                        log("      未匹配 @%.1fs「%s」（该时刻附近没有这句）" % (_f[0], _f[2]))
                    else:
                        log("      偏差 %+.2fs @%.1fs「%s」" % (_f[1], _f[0], _f[2]))
            _audit = {"slide": _sv, "rate": _sv.get("hit_rate")}
        except Exception as exc:
            raise PreRenderGateError("歌词验收异常：" + str(exc)) from exc

    # ── 3.9 渲染前闸门（快速失败）──────────────────────────────────────────
    # 4K60 单首渲染约 14 分钟。以下任一条件成立时，成片**必然**是废片或错片，
    # 与其渲完才发现（浪费 14 min + 35 GB 临时空间），不如在渲染前就拦下来。
    # 判据全部复用已有常量，不新增阈值；每条都给出可照做的修复动作。
    _gate_fail, _gate_warn = _pre_render_gate(
        dur=dur, lrc=lrc, linfo=linfo, tl_src=tl_src,
        cov=linfo.get("lyrics_coverage"), date=date, disp=disp, audit=_audit,
        src_lrc=src_lrc)
    duration_flags = [msg for msg in _gate_fail if msg.startswith("G3 ")]
    if duration_flags:
        if not (seg.get("duration_reviewed") is True and _ex_s is not None
                and _ex_e is not None and linfo.get("netease_duration_ms")):
            if review_mode():
                _gate_warn.extend(duration_flags)
                _gate_fail = [msg for msg in _gate_fail if msg not in duration_flags]
            else:
                raise PreRenderGateError("；".join(duration_flags))
        else:
            _gate_warn.extend(duration_flags)
            _gate_fail = [msg for msg in _gate_fail if msg not in duration_flags]
    # G7 出点体检（2026-12-10）：解码 cut 后 4s 判「是否踩在静音区」，渲前就能定死
    try:
        _tok, _tmsg = cache.run("tail", [media, cs, ce],
                                lambda: _tail_silence_probe(ffmpeg, src, cs, ce, log=log),
                                code=(_tail_silence_probe,), accept=lambda v: v[0])
        log("  " + _tmsg)
        if not _tok:
            _gate_fail.append(_tmsg)
    except Exception as _e:                                  # noqa: BLE001
        raise PreRenderGateError("出点体检异常：" + str(_e)) from _e
    if not _tok and "待复核" in _tmsg and not review_mode():
        raise PreRenderGateError(_tmsg)
    if _gate_fail and not (GATE_IGNORE or review_mode()):
        raise PreRenderGateError(
            "%s：渲染前闸门未通过 ——\n      %s\n    "
            "→ 修复后 --force 重渲；确认该片可接受时用 --ignore-gate 放行"
            % (disp, "\n      ".join(_gate_fail)))
    if _gate_fail and review_mode():
        log("  ⚠ 复核成片：渲前闸门未通过，仍产出供人工复核（不进入正式交付）：\n      "
            + "\n      ".join(_gate_fail))
    elif _gate_fail and GATE_IGNORE:
        log("  ⚠ --ignore-gate 已指定，闸门降级为警告（成片可能不符规格）")
    for _w in _gate_warn:
        log("  ⚠ " + _w)

    return lrc_snap, src_snap


def _visual_job(cache, media, src, seg, workdir, out_dir, out_mp4, out_mp3, base, date,
                assets, performance, axis, head_pad, lrc_snap, scheme_override):
    _, artist, tags, _, _, cover_path, _ = assets
    cs, ce, _, _, _ref_info, _, _e3, _, _ = performance
    lrc, _, tl_src, _ = axis
    _ex_s = seg.get("cut_start_abs")
    # 3.8 标题装饰方案自动匹配（音频节奏 + 歌词意象 + 封面色调，四维权衡；--scheme 可手动覆盖）
    dec = cache.run(
        "decor", [seg["title_guess"], artist, chunks.digest(lrc), stages.fingerprint(out_mp3),
                  memo.content_key(cover_path) if cover_path else None, scheme_override],
        lambda: decor_pick.pick(seg["title_guess"], artist, lrc or "", cover_path, out_mp3,
                                force=scheme_override),
        code=("decor_pick",), packages=("numpy", "Pillow"))
    log("  装饰方案: %d %s（%s）" % (dec["scheme"], dec["name"], dec["reason"]))

    # 4. 画面渲染（live 版式：主播画面 + 动态歌词）
    # ⚠ 中间产物不再落进 cuts/<date>/：与成片物理隔离，崩溃后一眼可辨、可整体清理
    render_tmp = os.path.join(os.path.dirname(out_dir),
                              os.path.basename(out_mp4) + ".render.mp4")
    # 左下角档案标签（专辑 / 发行年）：segments 手写 > 网易云原曲专辑 > 不显示
    _album, _album_year = resolve_album(
        workdir, seg["title_guess"], artist,
        (_ref_info or {}).get("sid") if (_ref_info or {}).get("ok") else None, seg)
    if NO_RENDER:
        # --no-render（调试切入点专用）：切点/轴/MP3/封面都已定稿，到此为止。
        # 用闸门异常退出，主流程按「本首不出片」处理并保留已有成片记录，
        # 不覆盖 cuts/ 下已渲好的视频，也不用等 3~4 分钟渲染。
        raise PreRenderGateError(
            "[--no-render] 切点/时间轴已定稿，跳过渲染：%.2f → %.2f（%.1fs），"
            "歌词轴 %s，%d 行\n"
            "   入口来源：%s\n"
            "   轴文件：%s\n"
            "   决定：%s"
            % (cs, ce, ce - cs, tl_src, len([x for x in (lrc or "").splitlines() if x.strip()]),
               ("v3 置信度 %.2f/%s%s" % (_e3["confidence"], _e3["level"],
                                         "（需人工复核）" if _e3.get("need_review") else ""))
               if (_e3 and _e3.get("ok")) else ("人工核定" if _ex_s is not None else "启发式链路"),
               os.path.basename(lrc_snap) if lrc_snap else "（未落盘）",
               base + ".entry_v3.txt" if _e3 else "（未启用 v3）"))
    job = {
        "audio": out_mp3,
        "title": seg["title_guess"],
        "artist": artist,   # artist 已在上方按「segments 显式标注 > 歌词站」取值
        "trackLabel": seg.get("track_label") or "",
        "romaji": seg.get("romaji") or "",
        "vocal": seg.get("vocal") or CFG.path("streamer", "name", default=""),   # 演唱者（档案行 VOCAL）
        "producer": seg.get("producer") or "",         # P 主（术力口曲必填，非术力口留空）
        "tags": tags,
        "note": seg.get("note") or "",              # 歌曲注释（segments JSON 的 note 字段）
        "album": _album,                            # 左下角档案标签：专辑名（可能 None）
        "albumYear": _album_year,                   # 左下角档案标签：发行年份（可能 None）
        "footerLeft": footer_left_text(),          # 左下角档案号（<前缀>·P.N）
        "footerRight": date,
        "badge": CFG.path("streamer", "badge", default="") or "",   # 刊眉带品牌签名
        "mark": CFG.path("streamer", "mark", default="") or "",      # 品牌短标记（题饰/封面占位）
        "sticker": CFG.expand(CFG.path("assets", "sticker", default="") or ""),
        "watermark": CFG.pick_watermark("%s|%s" % (date, seg.get("title") or seg.get("name") or "")),
        "lrc": lrc,
        "res": OUT_RES,                   # 1=1920×1080，2=3840×2160
        "bitrate": OUT_BITRATE,           # 成片视频码率(bps)
        "duration": round(ce - cs, 2),      # 渲染前磁盘预检要用（估算 mjpeg 峰值）
        # 片头补静音秒数：浏览器通路从「解码后的音频」取时长（已含 pad），GPU 通路只读
        # job.duration（= 切点跨度），必须显式补上 pad，否则成片短 head_pad，QC A02 报 BLOCK。
        "head_pad": round(head_pad, 3),
        "out": render_tmp,
    }
    # live 版式参数：源视频（画面层）、切点（源时间轴起点）、面部轨迹、译文。
    # job["lrc"] 是文件路径：这里先把时间轴落一份 .lrc 再传路径。
    _live_lrc = os.path.join(os.path.dirname(out_dir), "_live_axis.lrc")
    io.open(_live_lrc, "w", encoding="utf-8", newline="").write(lrc or "")
    job["lrc"] = _live_lrc
    job["source"] = src
    job["cutStart"] = round(cs, 3)
    track_inputs = [media, cs, ce]
    job["track"] = cache.run(
        "track", track_inputs,
        lambda: _live_track(src, cs, ce, workdir, key=chunks.digest(track_inputs)),
        code=(_live_track, "tools/face_track.py"), packages=("opencv-python-headless", "numpy"),
        accept=bool, references=lambda v: [v])
    job["trans"] = cache.run(
        "translation", [seg["title_guess"], chunks.digest(lrc)],
        lambda: _live_trans(seg["title_guess"], lrc, workdir),
        code=(_live_trans, "lyrics_trans"), accept=bool,
        references=lambda path: [path, path[:-7] + ".json"])
    job["nvencPreset"] = os.environ.get("SONGCUT_NVENC_PRESET") or "p6"
    job["cover_sec"] = float(os.environ.get("SONGCUT_COVER_SEC") or 3.0)
    job["tail_sec"] = float(os.environ.get("SONGCUT_TAIL_SEC") or TAIL_SEC)
    job["fade_sec"] = float(os.environ.get("SONGCUT_FADE_SEC") or FADE_SEC)
    job["title_zh"] = seg.get("title_zh") or ""
    log("  画面层：源 %s @ %.2fs｜轨迹 %s｜译文 %s"
        % (os.path.basename(src), cs,
           "有" if job["track"] else "无", "有" if job["trans"] else "无"))
    return job, dec, _album, _album_year


def produce_one(ffmpeg, ffprobe, src, seg, out_dir, disp, date, workdir, srt_entries=None,
                scheme_override=None, cache=None, source_key=None):
    """调度单次演唱的处理阶段，返回待验收的成片元数据。"""
    base = out_basename(date, sanitize(disp))   # 【演唱者】歌名【YYYYMMDD歌切】
    out_mp4 = os.path.join(out_dir, base + ".mp4")
    out_mp3 = os.path.join(out_dir, base + ".mp3")
    scratch = os.path.dirname(out_dir)
    # segments.audio_source：外部预拼接音轨（如現場断歌后人工对齐拼好的 MP3）。
    # 存在且可读时，第 3 步直接转它出 out_mp3，跳过从源视频切音轨；
    # 歌词/时间轴仍按 out_mp3 走完整对齐链（CTC/DTW 会以拼接后的实际音轨为准）。
    _audio_src = (seg.get("audio_source") or "").strip()
    if _audio_src and not os.path.isabs(_audio_src):
        _audio_src = os.path.join(workdir, _audio_src)
    if _audio_src and not os.path.exists(_audio_src):
        raise FileNotFoundError(_audio_src)
    if _audio_src:
        log("  外部音轨: %s（跳过源切音轨）" % _audio_src)

    cache = cache or stages.StageCache(workdir, log)
    source_key = source_key or stages.fingerprint(src)
    media = [source_key, cache.tool(ffmpeg)]
    _ex_s, _ex_e = seg.get("cut_start_abs"), seg.get("cut_end_abs")
    cs, ce, onset_abs, ref = cache.run(
        "rough", [media, seg["start"], seg["end"], _ex_s, _ex_e],
        lambda: _rough_cut(ffmpeg, src, seg, scratch),
        code=(_rough_cut, "wave_refine", "timeline_sync", "onset_v2"), packages=("numpy",))

    assets = _fetch_assets(seg, workdir, cs, ce, srt_entries, _audio_src, cache)
    performance = _analyze_performance(
        cache, media, ffmpeg, ffprobe, src, seg, workdir, out_dir, base,
        srt_entries, assets, _audio_src, (cs, ce, onset_abs, ref))
    cs, ce = performance.start, performance.end
    dur = ce - cs
    lrc, src_lrc = assets.lyrics, assets.source_lyrics
    sync, _intro, _ref_info = performance.sync, performance.intro, performance.reference
    dur, head_pad = cache.run(
        "audio", [stages.fingerprint(_audio_src) if _audio_src else source_key,
                  cache.tool(ffmpeg), cache.tool(ffprobe), seg["title_guess"],
                  None if _audio_src else (cs, dur), os.getenv("SONGCUT_HEAD_PAD")],
        lambda: _prepare_audio(ffmpeg, ffprobe, src, seg, cs, dur, _audio_src, out_mp3),
        code=(_prepare_audio, _ensure_head_silence), files=[out_mp3])
    override = _override_path(workdir, seg, disp)
    axis = cache.run(
        "axis", [media, stages.fingerprint(out_mp3), cs, ce, head_pad, base, date,
                 chunks.digest(srt_entries), chunks.digest([lrc, src_lrc]), sync, _intro,
                 stages.fingerprint((_ref_info or {}).get("ref")), override, stages.fingerprint(override)],
        lambda: _align_axis(ffmpeg, src, srt_entries, out_mp3, cs, ce, head_pad, workdir,
                            date, base, lrc, src_lrc, sync, _intro, _ref_info, override),
        code=(_align_axis, _pick_timeline, _shift_lrc, "ctc_align", "char_align",
              "intro_start", "lyric_align", "timeline_sync", "vocal_activity"),
        packages=("numpy", "funasr", "torch", "librosa"), accept=lambda v: bool(v[0]) and v[2] != "raw")

    axis = production.Axis(*axis)
    snapshots = _gate_and_snapshot(cache, media, ffmpeg, src, seg, date, disp, workdir,
                                   out_mp3, out_mp4, dur, performance, axis, assets.info)
    job, dec, album, year = _visual_job(cache, media, src, seg, workdir, out_dir, out_mp4,
                                       out_mp3, base, date, assets, performance, axis,
                                       head_pad, snapshots[0], scheme_override)
    _checkpoint_render(cache, job, workdir, ffmpeg, media)
    production.mux(ffmpeg, job, out_mp3, out_mp4, OUT_AUDIO_BR, run, log)
    return production.receipt(job, performance, assets, axis, snapshots, dec, album, year, log)


# ---------------- 清理 ----------------
def cleanup_outputs(manifest, seg_dir, keep_mp3=False):
    """视频成品验证通过后，删除对应 MP3 与本次流程的临时文件（LLM 原始回复等），
    仅保留最终视频。返回删除文件数。"""
    removed = 0
    for s in manifest["songs"]:
        mp3 = s.get("mp3")
        # 本轮「成品已存在，跳过」的条目不清 —— 它没参与渲染，其 mp3 路径上留着的
        # 是上一次的残留件，可能是另一个正在跑的进程的中间件（2026-11-19 踩过：
        # 并发两进程，跳过方删掉 mp3，渲染方 CTC 降级 + setup ENOENT 整首作废）
        if s.get("skipped"):
            continue
        if mp3 and os.path.exists(mp3) and s.get("specs_ok"):
            if keep_mp3:
                s["mp3_cleaned"] = False
                continue
            try:
                if not _rm_retry(mp3, log=log):
                    raise OSError("删除失败")
                s["mp3"] = None
                s["mp3_cleaned"] = True
                removed += 1
            except OSError as e:
                log("  MP3 删除失败（%s）：%s" % (mp3, e))
    # 残留渲染中间件（*.render.mp4）
    for s in manifest["songs"]:
        if s.get("skipped"):
            continue
        tmp = (s.get("mp4") or "") + ".render.mp4"
        if tmp.endswith(".render.mp4") and os.path.exists(tmp):
            try:
                if _rm_retry(tmp, log=log):
                    removed += 1
            except OSError:
                pass
    ymd = (manifest.get("date") or "").replace("-", "")
    if ymd:
        for f in glob.glob(os.path.join(seg_dir, "%s-*.json.raw.txt" % ymd)):
            try:
                if _rm_retry(f, log=log):
                    removed += 1
            except OSError:
                pass
    return removed


# ---------------- 主流程 ----------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True, help="直播日期 YYYY-MM-DD")
    # 同一自然日可能有两场（下午场 + 晚上场），find_video 默认取最长的一路——
    # 但「最长」不等于「有唱歌」（2026-11-26 实测：下午场 3h27m 在玩双人成行 0 首，
    # 晚上场 2h41m 唱了 2 首，默认选中下午场直接识别 0 首）。多场时必须显式点场。
    ap.add_argument("--src", default="",
                    help="指定单场录播，默认逐场匹配字幕")
    ap.add_argument("--workdir", default=DEFAULT_WORKDIR)
    ap.add_argument("--min-confidence", type=float, default=0.0)
    ap.add_argument("--limit", type=int, default=0, help="只切前 N 首（调试用）")
    ap.add_argument("--only", default="",
                    help="只重渲指定序号（1 起，逗号分隔，如 --only 2）。"
                         "与 --limit 不同：不受 --force 全场牵连，且保留 manifest 其余条目")
    ap.add_argument("--fast-copy", action="store_true", help="视频用流复制快速档（切点吸附关键帧）")
    ap.add_argument("--redetect", action="store_true", help="强制重跑 LLM 识别")
    ap.add_argument("--dry-run", action="store_true", help="只识别不切割")
    ap.add_argument("--refresh-kdocs", action="store_true", help="强制重拉在线歌单表（默认 12h 缓存）")
    ap.add_argument("--no-kdocs", action="store_true",
                    help="完全不读在线歌单表（全自动场景：歌名由转写 + 歌词联网核验自主判定）")
    ap.add_argument("--keep-mp3", action="store_true", help="保留 MP3（默认成品验证通过后自动删除）")
    ap.add_argument("--no-qc", action="store_true", help="仅调试，跳过自检的成片不发布")
    ap.add_argument("--qc-strict", dest="qc_strict", action="store_true", default=True,
                    help="自检不通过则以退出码 3 结束（默认开启）")
    ap.add_argument("--no-qc-strict", dest="qc_strict", action="store_false",
                    help="兼容旧参数，自检失败仍不交付")
    ap.add_argument("--qc-deep", action="store_true",
                    help="自检启用深度项（V06 全片帧节奏扫描，约 +60s/首）")
    ap.add_argument("--lrc-override", default="",
                    help="直接用指定 LRC 渲染，跳过 CTC/ASR 对齐链（人工核定时间轴时用）")
    ap.add_argument("--force", action="store_true",
                    help="成品已存在也强制重渲（默认跳过；修时间轴/切点后复渲时用）")
    ap.add_argument("--res", type=int, default=2, choices=(1, 2),
                    help="输出倍率：2=3840×2160（默认，4K60），1=1920×1080")
    ap.add_argument("--bitrate", type=int, default=18_000_000,
                    help="成片视频码率 bps（默认 18000000；B站真 4K 不二压区间 16000~18500 kbps）")
    ap.add_argument("--perf-no", type=int, default=None,
                    help="第 N 次演唱编号 → 左下角档案号写为 <前缀>·P.N（前缀见 config.json）")
    ap.add_argument("--raw-cut", action="store_true", help="旧档：直接切源视频画面（不做播放器渲染）")
    ap.add_argument("--no-render", action="store_true",
                    help="调试切入点专用：切点/歌词轴/MP3 定稿后停下，不渲染不覆盖已有成片")
    ap.add_argument("--ignore-gate", action="store_true",
                    help="渲染前闸门只警告不拦截（应急放行；成片可能不符规格）")
    ap.add_argument("--allow-no-lrc", action="store_true",
                    help="放行「未取到歌词」的片（默认按铁律直接拦下，不出无字幕片）")
    ap.add_argument("--scheme", type=int, default=None,
                    help="手动指定标题装饰方案 0~4（流光渐变/描边镂空/霓虹柔光/色块高亮/双色错位），"
                         "缺省则由歌曲意境自动匹配")
    ap.add_argument("--request-file", help="自动歌切生成的单场任务")
    args = ap.parse_args()

    args.workdir = os.path.abspath(args.workdir)
    if args.dry_run:
        with tempfile.TemporaryDirectory() as tmp:
            args.preview = tmp
            return _sessions(args)
    os.makedirs(args.workdir, exist_ok=True)
    with delivery.exclusive(os.path.join(args.workdir, ".delivery.lock")):
        try:
            return _sessions(args)
        finally:
            for handle in (log._fh, log._ev):
                if handle:
                    handle.close()
            log._fh = log._ev = None


def _sessions(args):
    if args.request_file or not (REC_ROOT or args.src):
        return _run(args)
    sources = find_video(args.date, all_sessions=True) if not args.src else [args.src]
    sources = [os.path.abspath(src) for src in sources]
    if len(sources) > 1 and (args.only or args.lrc_override):
        log("多场重制或手工轴需用 --src 指定场次")
        return 2
    srts = [os.path.abspath(os.path.join(SRT_DIR, f))
            for f in (os.listdir(SRT_DIR) if SRT_DIR and os.path.isdir(SRT_DIR) else [])
            if f.startswith(args.date.replace("-", "")) and f.lower().endswith(".srt")]
    pairs = pair_sessions(sources, srts)
    args.multiple = len(sources) > 1 or len(srts) > 1
    result = 0
    for src, paths in pairs.items():
        args.snapshot = None
        if args.only and not args.redetect:
            saved = os.path.join(args.workdir, "segments", "auto", args.date, session_tag(src) + ".json")
            if os.path.exists(saved):
                with open(saved, encoding="utf8") as f:
                    args.snapshot = json.load(f)
                if not same_path(args.snapshot.get("source"), src) or args.snapshot["date"] != args.date:
                    log("重制快照场次不匹配")
                    return 2
                paths = [args.snapshot["srt"]]
        if not paths:
            log("无唯一匹配字幕，跳过：" + src)
            result = 2
            continue
        args.src, args.session_srt = src, paths[0]
        try:
            result = max(result, _run(args))
        except Exception as exc:
            log("场次失败 %s：%s" % (src, exc))
            result = 3
    return result


def _save_review_candidate(workdir, date, pid, disp, reason, stage=None, seg=None, src=None):
    """把未通过自动验收的成片也直接存进 cuts/<date>/，与通过验收的成片同一个文件夹。

    不写 manifest.json；检查原因与路径写入 reports/review/<pid>.json 备查。
    已有通过验收的成片不会被覆盖。返回保存的成片路径；本次没有候选成片时返回 None。
    """
    base = out_basename(date, sanitize(disp))
    rdir = os.path.join(workdir, "cuts", date)
    os.makedirs(rdir, exist_ok=True)
    # 已通过验收的成片不能被未通过的候选覆盖（旧成片保护）。
    locked = set()
    mfj = os.path.join(rdir, "manifest.json")
    if os.path.isfile(mfj):
        try:
            with open(mfj, encoding="utf-8") as f:
                mf = json.load(f)
            locked = {os.path.normcase(os.path.abspath(e["mp4"]))
                      for e in mf.get("songs", []) if e.get("mp4")}
        except Exception:
            locked = set()
    kept = {}
    if stage:
        for ext, key in ((".mp4", "review_mp4"), (".lrc", "review_lrc"),
                         (".src.lrc", "review_src_lrc")):
            srcf = os.path.join(stage, base + ext)
            if not (os.path.isfile(srcf) and os.path.getsize(srcf) > 0):
                continue
            dest = os.path.join(rdir, base + ext)
            if os.path.normcase(os.path.abspath(dest)) in locked and os.path.isfile(dest):
                log("  ▶ 已有通过验收的成片，保留不覆盖：%s" % dest)
                continue
            tmp = dest + ".part"
            shutil.copyfile(srcf, tmp)
            os.replace(tmp, dest)
            kept[key] = dest
    rec = {
        "performance_id": pid, "source": src, "title": disp,
        "needs_review": True, "reason": str(reason),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        **kept, "segment": seg,
    }
    rj = os.path.join(workdir, "reports", "review", pid + ".json")
    delivery.atomic_json(rj, rec)
    if kept.get("review_mp4"):
        log("  ▶ 成片已保存：%s（自动检查未通过，原因见 reports/review/）" % kept["review_mp4"])
    else:
        log("  ▶ 检查记录已更新（本次无可保存成片）：%s" % rj)
    return kept.get("review_mp4")


def _accept_candidate(args, cache, ffmpeg, ffprobe, seg, disp, out_mp4, out_mp3, ref_extra, _skipped):
    specs = verify_specs(ffprobe, out_mp4)
    # 规格判据统一走 songcut/spec.py（分辨率集合 / 帧率集合 / 码率安全区）。
    ok, _spec_fails = SPEC.check(specs)
    if ref_extra.get("expected_frames") and specs.get("frames") != ref_extra["expected_frames"]:
        raise RuntimeError("混流后实际帧数与预期不符")
    for _f in _spec_fails:
        log("  ✗ " + _f)
    if "cut_start" in ref_extra and "cut_end" in ref_extra:
        # cover_sec 必须算进来：片头封面 3s 是**画面独有**的，成片时长 =
        # 切点跨度 + head_pad + cover_sec。漏了它每首都会误报「时长偏差超 1.5s」（§166.4）。
        # tail_sec 同理：结尾黑场也是画面独有的（§178）。
        want = (ref_extra["cut_end"] - ref_extra["cut_start"]
                + ref_extra.get("head_pad", 0) + ref_extra.get("cover_sec", 0)
                + ref_extra.get("tail_sec", 0))
        if abs(specs["duration"] - want) > 1.5:
            ok = False
            log("  ⚠ 成片时长 %.2fs 与音频 %.2fs 偏差超 1.5s" % (specs["duration"], want))
    log("  规格：%sx%s @%.2ffps %s %d kbps / %s %d kbps %.1fs %.0fMB %s" % (
        specs["width"], specs["height"], specs["fps"], specs["video_codec"],
        specs["video_bitrate_kbps"], specs["audio_codec"], specs["audio_bitrate_kbps"],
        specs["duration"], specs["size_mb"],
        "✓" if ok else "✗ 规格不符"))
    entry = {
        "title": disp, "title_guess": seg["title_guess"],
        "title_source": seg.get("title_source", "llm"),
        "start": seg["start_hms"], "end": seg["end_hms"],
        "confidence": seg["confidence"], "evidence": seg.get("evidence", []),
        "mp4": out_mp4, "mp3": out_mp3, "specs": specs, "specs_ok": ok,
        "renderer": ("raw-cut" if args.raw_cut
                     else ("player-4k60" if OUT_RES >= 2 else "player-1080p60")),
        "skipped": _skipped,
        **ref_extra,
    }
    entry.update(specs=specs, specs_ok=ok, duration_reviewed=bool(seg.get("duration_reviewed")))
    # ── 成片自检（判定化）：只解码成片，不重渲。失败项带帧号/时间码/行号 + 修复建议 ──
    if QC and not getattr(args, "no_qc", False):
        try:
            qc_inputs = _qc_inputs(out_mp4, entry, args.qc_deep, cache, ffmpeg)
            rep = cache.run(
                "qc", qc_inputs,
                lambda: QC.run_qc(out_mp4, entry=entry, ffmpeg=ffmpeg, deep=args.qc_deep),
                code=("qc", "spec", "vocal_activity", "verify_sync"),
                packages=("numpy", "opencc-python-reimplemented"),
                accept=lambda v: v["passed"], refresh=not _skipped)
            entry["qc"] = {"passed": rep["passed"], "elapsed_s": rep["elapsed_s"],
                           "n_block": len(rep["blockers"]), "n_warn": len(rep["warnings"]),
                           "blockers": [{"id": b["id"], "name": b["name"],
                                         "detail": b["detail"], "fix": b["fix"]}
                                        for b in rep["blockers"]]}
            entry["qc"]["highlight"] = next(
                (f for f in rep.get("findings", []) if f["id"] == "L10"), None)
            log("  自检：%s（%d BLOCK / %d WARN，%.0fs，未重渲）" % (
                "通过 ✓" if rep["passed"] else "不通过 ✗",
                len(rep["blockers"]), len(rep["warnings"]), rep["elapsed_s"]))
            for b in rep["blockers"]:
                log("    ✗ %s %s：%s" % (b["id"], b["name"], b["detail"][:150]))
                log("      修复：%s" % (b["fix"] or "")[:200])
            if not rep["passed"]:
                _bl = "；".join("%s %s" % (b["id"], b["detail"]) for b in rep["blockers"])
                raise RuntimeError("自检未通过：" + _bl[:300])
        except Exception as e:
            raise RuntimeError("自检失败：%s" % e) from e
    elif not QC:
        log("  自检：不可用（songcut.qc 导入失败：%s）" % str(_QC_IMPORT_ERR)[:120])
    # ── G8 歌词轴独立复测（2026-12-13 事故后新增）────────────────────
    # 为什么必须单独一道：L09 的锚点来自 vocal_activity（纯音频），而修羅場
    # 的轴正是「吸附到 vocal_activity 乐句起点」建出来的——两者同源，整轴
    # 晚 0.96s 时一起偏，QC 全绿放行，用户听到的却是「歌词慢了 1 秒」。
    # lrc_drift_check 走「窗口 ASR 文本 ↔ 歌词字符序列」的 LCS 反推，与轴
    # 不同源，能直接量出整轴常数偏移（本次实测 +0.96s，与听感吻合）。
    # 纯英文歌会报「没有可用歌词行」→ 记日志不拦（判据不适用）。
    if QC and not getattr(args, "no_qc", False):
        _lrc_side = os.path.splitext(out_mp4)[0] + ".lrc"
        if os.path.exists(_lrc_side):
            probe = subprocess.run(
                [sys.executable, os.path.join(ROOT, "tools", "lrc_drift_check.py"),
                 "--media", out_mp4, "--lrc", _lrc_side, "--delivery",
                 "--pad", "%.3f" % float(entry.get("cover_sec") or 0.0)],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=1800, env=dict(os.environ, PYTHONUTF8="1"))
            detail = (probe.stdout + probe.stderr)[-500:]
            log("G8 " + detail)
            entry["qc"]["G8"] = detail
            if probe.returncode:
                _hint = [ln.strip() for ln in (probe.stdout or "").splitlines()
                         if re.search(r"LCS 覆盖率|中位偏差|复测样本噪声过高|命中行数太少", ln)]
                raise PreRenderGateError("G8 轴复测失败或待复核 rc=%s%s" % (
                    probe.returncode, ("（%s）" % "；".join(_hint[-3:])) if _hint else ""))
    if args.no_qc or not QC or NO_RENDER or not delivery.delivered(entry):
        raise RuntimeError("未满足交付条件")
    return entry


def _run(args):

    global OUT_RES, OUT_BITRATE, PERF_NO, LRC_OVERRIDE
    global GATE_IGNORE, GATE_ALLOW_NO_LRC, NO_RENDER, REVIEW_CANDIDATE
    NO_RENDER = bool(getattr(args, "no_render", False))
    REVIEW_CANDIDATE = False
    log("[render] live 版式：主播画面（面部居中）+ 动态歌词，全显卡直算")
    GATE_IGNORE = bool(getattr(args, "ignore_gate", False))
    GATE_ALLOW_NO_LRC = bool(getattr(args, "allow_no_lrc", False))
    OUT_RES, OUT_BITRATE = args.res, args.bitrate
    LRC_OVERRIDE = getattr(args, "lrc_override", "") or ""
    PERF_NO = args.perf_no

    # ---- 前置检查：配置缺失时给出可照做的提示，而不是在深处抛底层异常 ----
    need = []
    if not SRT_DIR and not args.request_file and not getattr(args, "snapshot", None):
        need.append(("srt_dir", "上游转写 SRT 所在目录"))
    if not REC_ROOT and not args.src:
        need.append(("recording_root", "录播归档根目录（其下按日期建子目录）"))
    if need:
        print("配置不完整，无法开始：")
        for k, desc in need:
            print("  · %-16s %s" % (k, desc))
        print("")
        print("请复制 config.example.json 为 config.json 并填写上述项；")
        print("或用环境变量 SONGCUT_CONFIG 指向你的配置文件。")
        print(CFG.describe())
        return 2

    os.makedirs(args.workdir, exist_ok=True)
    if not (args.dry_run or NO_RENDER):
        open_log(args.workdir, args.date)
    request = getattr(args, "snapshot", None)
    if args.request_file:
        with open(args.request_file, encoding="utf8") as f:
            request = json.load(f)
        if request["date"] != args.date or not same_path(request.get("source"), args.src):
            raise ValueError("自动任务场次不匹配")
    if request:
        if not os.path.isfile(request["srt"]) or request["srt_sha256"] != memo.content_key(request["srt"]):
            raise ValueError("任务字幕已变更或缺失")
        args.no_kdocs = True
    log("=== 歌切任务开始：%s ===" % args.date)

    # 0. 在线歌单表（第3表）—— 权威歌名数据源
    if getattr(args, "no_kdocs", False) or getattr(args, "multiple", False):
        kdocs = None
        log("不使用全日歌单，按本场转写和歌词核验")
    else:
        kdocs = fetch_kdocs_songs(getattr(args, "preview", args.workdir), force=args.refresh_kdocs)
    expected_titles = kdocs_titles_for(kdocs, args.date) if kdocs and not getattr(args, "multiple", False) else []
    if expected_titles:
        log("统计表当日歌单（%d 首）：%s" % (len(expected_titles), "、".join(expected_titles)))
    elif kdocs:
        log("统计表中 %s 无唱歌记录 → 仅用转写识别" % args.date)
    else:
        log("歌单表不可用 → 回退原方案（本地歌单接地 + LLM 联网核对）")

    cfg = load_sum_cfg()
    _paths = cfg.get("paths") or {}
    ffmpeg = _paths.get("ffmpeg") or CFG.ffmpeg()
    ffprobe = _paths.get("ffprobe") or CFG.ffprobe()

    # 1. 找 SRT（当天可能多场，逐场处理）
    ymd = args.date.replace("-", "")
    srts = []
    if SRT_DIR and os.path.isdir(SRT_DIR):
        srts = [os.path.join(SRT_DIR, f) for f in os.listdir(SRT_DIR)
                if f.startswith(ymd) and f.lower().endswith(".srt")]
    if request:
        srts = [request["srt"]]
    if not srts:
        raise SystemExit(
            "找不到当天转写：%s\n"
            "  期望目录：%s\n"
            "  请确认 config.json 的 srt_dir 指向转写产物目录，"
            "且该目录下存在 %s*.srt（与视频 0 点对齐的整场时间轴）。"
            % (ymd, SRT_DIR or "（未配置）", ymd))
    srts.sort()
    log("找到 SRT %d 份：%s" % (len(srts), "；".join(os.path.basename(s) for s in srts)))

    seg_dir = os.path.join(args.workdir, "segments")
    if not args.dry_run:
        os.makedirs(seg_dir, exist_ok=True)
    out_dir = os.path.join(args.workdir, "cuts", args.date)
    if not args.dry_run:
        os.makedirs(out_dir, exist_ok=True)

    src = find_video(args.date, args.src)
    cache = stages.StageCache(getattr(args, "preview", args.workdir), log)
    source_key = stages.fingerprint(src)
    vinfo = cache.run("recording", [source_key, cache.tool(ffprobe)],
                      lambda: ffprobe_json(ffprobe, src), code=(ffprobe_json,))
    vdur = float(vinfo["format"]["duration"])
    if not request:
        srts = [args.session_srt]
    v = next(s for s in vinfo["streams"] if s["codec_type"] == "video")
    log("视频源：%s（%sx%s @%s，时长 %.0fs）" % (
        os.path.basename(src), v["width"], v["height"], v.get("avg_frame_rate"), vdur))

    qc_fail = completed = 0
    mf = os.path.join(out_dir, "manifest.json")
    old, previous = [], {}
    if os.path.exists(mf):
        with open(mf, encoding="utf8") as f:
            previous = json.load(f)
        old = previous["songs"]
        if previous.get("date", args.date) != args.date:
            raise ValueError("台账日期不匹配")
    manifest = {**previous, "date": args.date, "source": src,
                # 放行记录：谁在什么时候关掉了哪道闸门。空 = 本次没有任何豁免。
                "waivers": previous.get("waivers", []) + ([{"kind": "ignore-gate", "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                              "why": "--ignore-gate 指定，渲染前闸门降级为警告"}]
                            if GATE_IGNORE else []),
                "source_specs":
                {"width": v["width"], "height": v["height"], "fps": v.get("avg_frame_rate"),
                 "duration": round(vdur, 2)}, "songs": old}

    manifest.setdefault("sources", {})[src] = manifest["source_specs"]
    if previous.get("source") and not same_path(previous["source"], src):
        for row in old:
            row.setdefault("source", previous["source"])
        manifest["sources"].setdefault(previous["source"], previous.get("source_specs", {}))
    for si, srt_path in enumerate(srts, 1):
        tag = session_tag(srt_path)
        seg_json = os.path.join(seg_dir, "%s-%s.json" % (ymd, tag))
        # 单场兼容历史手工切点。多场不得猜测旧短标签的归属。
        if not getattr(args, "multiple", False) and not request and not os.path.exists(seg_json):
            legacy = os.path.splitext(os.path.basename(srt_path))[0][:14]
            hour = re.search(r"(\d{1,2})点场", os.path.basename(srt_path))
            if hour:
                legacy += "-%s点" % hour[1]
            path = os.path.join(seg_dir, "%s-%s.json" % (ymd, legacy))
            if os.path.exists(path):
                with open(path, encoding="utf8") as f:
                    cached = json.load(f)
                if same_path(cached.get("srt"), srt_path):
                    seg_json = path
        log("--- 场次：%s ---" % tag)
        if args.dry_run:
            preview = os.path.join(args.preview, os.path.basename(seg_json))
            if os.path.isfile(seg_json):
                shutil.copyfile(seg_json, preview)
            seg_json = preview
        data = request or detect_songs(cfg, args.date, srt_path, seg_json, force=args.redetect,
                                       expected_titles=expected_titles)
        if expected_titles and not request:
            generated = data.get("generated_digest") == chunks.digest(data["songs"])
            cross_validate_titles(data["songs"], expected_titles)
            if generated:
                data["generated_digest"] = chunks.digest(data["songs"])
            data["kdocs_expected"] = expected_titles
            delivery.atomic_json(seg_json, data)
        all_songs = [s for s in data["songs"] if s["confidence"] >= args.min_confidence]
        songs = all_songs[:args.limit] if args.limit else list(all_songs)
        # --only：按**原始序号**挑歌（不受 --limit 影响），便于只重渲某一首
        only_set = set()
        if getattr(args, "only", ""):
            try:
                only_set = {int(x) for x in str(args.only).replace("，", ",").split(",") if x.strip()}
            except ValueError:
                raise SystemExit("--only 只接受数字序号，如 --only 2 或 --only 1,3")
            _bad = {n for n in only_set if n < 1 or n > len(all_songs)}
            if _bad:
                raise SystemExit("--only 序号越界：本场共 %d 首，收到 %s"
                                 % (len(all_songs), sorted(_bad)))
            _keep = []
            for i, s_ in enumerate(all_songs, 1):
                if i in only_set:
                    _keep.append(s_)
            songs = _keep
            log("--only %s → 本场只处理第 %s 首（共 %d 首）"
                % (args.only, sorted(only_set), len(songs)))
        log("本场识别 %d 首（置信度≥%.2f）" % (len(all_songs), args.min_confidence))

        # ⚠ 整场 SRT 只在**本场开头**解析一次（原先写在逐首循环里，N 首就重复解析
        # N 次同一份 150 KB 文本）。produce_one 只按切点切片引用它，不修改。
        srt_entries = cache.run("transcript", [stages.fingerprint(srt_path), memo.content_key(str(srt_path) + ".transcript.json")],
                                lambda: parse_srt(srt_path), code=(parse_srt, hms_to_sec, "transcript"), accept=bool)
        if not srt_entries:
            raise ValueError("空字幕")
        log("转写索引：%d 条（本场共用，不逐首重读）" % len(srt_entries))

        selected = {id(seg) for seg in songs}
        for seg, pid, disp, prev in delivery.assign(data["songs"], args.date, src, old, sanitize):
            if id(seg) not in selected:
                continue
            log("%s %s~%s" % (disp, seg["start_hms"], seg["end_hms"]))
            if args.dry_run:
                continue
            review_only = bool(seg.get("needs_review"))
            if review_only:
                log("待人工确认（识别阶段标记，照常出片）：" + disp)
            seg = dict(seg, performance_id=pid)
            tmp = None
            stage = None
            base = out_basename(args.date, sanitize(disp))
            cache.pending_render = None
            review_rendered = False
            try:
                if not review_only and not args.force and not NO_RENDER and delivery.delivered(prev):
                    log("已交付，跳过渲染并复检：" + disp)
                    out_mp4 = prev["mp4"]
                    ref_extra = dict(prev)
                    _skipped = True
                    stage = None
                else:
                    _skipped = False
                    tmp = tempfile.mkdtemp(dir=render_tmp_dir(args.workdir, args.date))
                    stage = os.path.join(tmp, "candidate")
                    os.mkdir(stage)
                    out_mp4 = os.path.join(stage, base + ".mp4")
                    out_mp3 = os.path.join(stage, base + ".mp3")
                    ref_extra = {}
                    if args.raw_cut:
                        seg["date"] = args.date
                        cut_one(ffmpeg, src, seg, out_mp4, out_mp3, fast_copy=args.fast_copy)
                    else:
                        ref_extra = produce_one(ffmpeg, ffprobe, src, seg, stage, disp,
                                                args.date, args.workdir,
                                                srt_entries=srt_entries,
                                                scheme_override=args.scheme, cache=cache, source_key=source_key)
                if NO_RENDER:
                    raise PreRenderGateError("未渲染")
                if review_only:
                    # 识别阶段标记的也照常出片：直接存 cuts/<date>/，不进 manifest。
                    _save_review_candidate(args.workdir, args.date, pid, disp,
                                           "识别阶段标记待人工复核（时长/顺序/识别置信度）",
                                           stage=stage, seg=seg, src=src)
                    review_rendered = True
                else:
                    if _skipped:
                        out_mp3 = prev.get("mp3")
                    entry = _accept_candidate(args, cache, ffmpeg, ffprobe, seg, disp,
                                              out_mp4, out_mp3, ref_extra, _skipped)
                    entry.update(performance_id=pid, source=src, skipped=_skipped)
                    if not _skipped or not prev.get("performance_id"):
                        if _skipped:
                            delivery.atomic_json(mf, dict(manifest, songs=[
                                entry if e is prev else e for e in manifest["songs"]]))
                            prev.update(entry)
                        else:
                            delivery.publish(stage, mf, manifest, entry, prev, args.keep_mp3)
                    if not _skipped and not args.raw_cut:
                        cache.published()
                    completed += 1
            except Exception as exc:
                qc_fail += 1
                log("  ✗ %s：%s" % (disp, exc))
                if not NO_RENDER and not args.no_qc:
                    reason = str(exc)
                    try:
                        _mp4_stage = os.path.join(stage, base + ".mp4") if stage else ""
                        if _mp4_stage and os.path.isfile(_mp4_stage) and os.path.getsize(_mp4_stage) > 0:
                            # 已渲出的成片（QC/G8/发布前验收不过）也直接存进成片目录。
                            _save_review_candidate(args.workdir, args.date, pid, disp, reason,
                                                   stage=stage, seg=seg, src=src)
                        elif isinstance(exc, PreRenderGateError) and not args.raw_cut and stage:
                            # 渲前拦截：仍然先渲一版存进成片目录（不写正式台账）。
                            log("  ↻ 仍先产出一版成片（不写正式台账）")
                            REVIEW_CANDIDATE = True
                            try:
                                produce_one(ffmpeg, ffprobe, src, seg, stage, disp,
                                            args.date, args.workdir, srt_entries=srt_entries,
                                            scheme_override=args.scheme, cache=cache,
                                            source_key=source_key)
                            except Exception as exc2:
                                log("  ✗ 成片未产出：%s" % str(exc2)[:200])
                            finally:
                                REVIEW_CANDIDATE = False
                            _save_review_candidate(args.workdir, args.date, pid, disp, reason,
                                                   stage=stage, seg=seg, src=src)
                        elif isinstance(exc, PreRenderGateError):
                            _save_review_candidate(args.workdir, args.date, pid, disp, reason,
                                                   stage=None, seg=seg, src=src)
                    except Exception as exc2:
                        log("  ⚠ 成片保存失败：%s" % str(exc2)[:200])
            finally:
                if tmp and (NO_RENDER or args.no_qc):
                    log("调试文件保留于 " + tmp)
                elif tmp and not any(x.endswith(".render.mp4") for x in os.listdir(tmp)):
                    shutil.rmtree(tmp, ignore_errors=True)
            if review_rendered:
                qc_fail += 1
    if args.dry_run:
        log("预览结束，未交付")
        return 0
    log("自动验收通过 %d 首，未通过 %d 首（成片均已存入成片目录）" % (completed, qc_fail))
    return 0 if completed and not qc_fail else 3


if __name__ == "__main__":
    raise SystemExit(main())
