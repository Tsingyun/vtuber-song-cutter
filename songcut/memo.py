# -*- coding: utf-8 -*-
"""memo.py —— 跨进程的极小结果缓存（只给「纯函数 + 输入可指纹」的耗时步骤用）

为什么需要：一次「改布局 → 重渲这一首」会把对齐链整段重算（HPSS 乐句 2×12s、
CTC 逐字 ~28s），而输入（成片 mp3 内容 + 歌词正文）一个字都没变。进程内缓存
（vocal_activity 里那套）救不了这种跨进程重跑。

设计原则（刻意保持最小）：
  * 一次缓存 = 一个 JSON 文件，放 `<repo>/_cache/<命名空间>/<key>.json`（已 gitignore）；
  * key = 输入内容指纹 + 参数 + **定义方模块的源码哈希** ——
    改了算法（哪怕只改一行阈值）源码哈希就变，旧缓存自动失效，不需要人工记版本号；
  * 读坏了/写不进 → 当作未命中，退回现算（绝不因为缓存把流程搞断）；
  * `SONGCUT_NO_MEMO=1` 全局关掉，用于排查「怀疑吃到旧结果」；
  * 只存小数据（坐标/文本/时间戳），不存音频和长数组。
"""
import hashlib
import inspect
import io
import json
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE_ROOT = os.path.join(ROOT, "_cache")
_FP_CACHE = {}
_SRC_CACHE = {}


def enabled():
    return os.environ.get("SONGCUT_NO_MEMO") != "1"


def content_key(path, edges=32768):
    """文件内容指纹：长度 + 首尾各 32KB 的 md5。

    不用 mtime —— 同一切点重渲会重新编码 mp3，mtime 每跑一次都变，
    按 mtime 做 key 等于永远不命中（实测同一首 mp3 曾因此堆了 5 份缓存）。
    libmp3lame 是确定性的：同输入必得同字节流，所以内容指纹稳定。
    """
    p = os.path.abspath(path)
    try:
        st = os.stat(p)
        k = (p, st.st_mtime_ns, st.st_size)
        if k in _FP_CACHE:
            return _FP_CACHE[k]
        with open(p, "rb") as f:
            head = f.read(edges)
            if st.st_size > edges:
                f.seek(max(0, st.st_size - edges))
                tail = f.read(edges)
            else:
                tail = b""
        h = hashlib.md5(head + b"|" + tail + b"|" + str(st.st_size).encode())
        v = h.hexdigest()[:16]
    except OSError:
        return None
    if len(_FP_CACHE) > 32:
        _FP_CACHE.clear()
    _FP_CACHE[k] = v
    return v


def mod_ver(mod):
    """模块源码哈希前 8 位：改了该模块的代码 → 缓存自动失效。"""
    name = getattr(mod, "__name__", str(mod))
    if name in _SRC_CACHE:
        return _SRC_CACHE[name]
    try:
        src = inspect.getsource(mod)
        v = hashlib.md5(src.encode("utf-8", "replace")).hexdigest()[:8]
    except Exception:
        v = "0"
    _SRC_CACHE[name] = v
    return v


def make_key(mod, parts):
    """→ 字符串 key（parts 里的浮点请先格式化成固定小数位）。"""
    raw = "|".join([mod_ver(mod)] + [str(x) for x in parts])
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:24]


def _path(ns, key):
    return os.path.join(CACHE_ROOT, ns, key + ".json")


def load(ns, key):
    if not enabled() or not key:
        return None
    p = _path(ns, key)
    try:
        with io.open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def save(ns, key, obj):
    if not enabled() or not key:
        return obj
    p = _path(ns, key)
    tmp = ""
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp%d" % os.getpid()
        with io.open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        os.replace(tmp, p)      # 原子写：中途崩了也不会留下半个 JSON
    except (OSError, TypeError, ValueError):
        try:
            if tmp and os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
    return obj
