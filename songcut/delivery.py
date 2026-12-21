"""Performance identity and serialized, checked publication."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
from contextlib import contextmanager


def atomic_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w",
                                     encoding="utf8") as f:
        tmp = Path(f.name)
        try:
            json.dump(data, f, ensure_ascii=False, indent=2, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            tmp.unlink()
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def exclusive(path):
    # OS releases the lock even after an unclean exit.
    if os.name == "nt":
        # Windows 的字节锁是强制锁：持锁期间别的句柄连 open("a+b") 都会
        # PermissionError，所以 open 和加锁都要在同一重试循环里等。
        import msvcrt
        deadline = time.monotonic() + 14400
        while True:
            try:
                f = open(path, "a+b")
                break
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.1)
        try:
            f.seek(0)
            while True:
                try:
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except PermissionError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(.1)
            yield
        finally:
            f.close()
    else:
        with open(path, "a+b") as f:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX)
            yield


def _path_norm(p):
    try:
        return os.path.normcase(os.path.abspath(str(p)))
    except (TypeError, ValueError):
        return str(p)


def identity(date, src, start):
    key = [date, re.sub("_compressed$", "", Path(src).stem.casefold()), round(float(start), 3)]
    return hashlib.sha256(json.dumps(key).encode()).hexdigest()[:24]


def assign(songs, date, src, old, sanitize):
    reserved = {sanitize(s["title"]).casefold(): s for s in old}
    seen = set()
    for s in songs:
        pid = identity(date, src, s.get("identity_start", s["start"]))
        if s.get("performance_id", pid) != pid:
            raise ValueError("演唱 ID 与场次或原始坐标不匹配")
        if pid in seen:
            raise ValueError("重复演唱坐标 " + pid)
        seen.add(pid)
        prev = next((e for e in old if e.get("performance_id") == pid), None)
        title = s["title_guess"]
        if prev and prev.get("title_guess", title) != title:
            raise ValueError("相同演唱坐标对应不同歌名，需复核：" + title)
        disp = prev["title"] if prev else title
        n = 1
        while not prev and sanitize(disp).casefold() in reserved:
            e = reserved[sanitize(disp).casefold()]
            if (e and not e.get("performance_id") and e.get("start") == s["start_hms"]
                    and _path_norm(e.get("source", src)) == _path_norm(src)):
                prev = e
                break
            n += 1
            disp = "%s(%d)" % (title, n)
        reserved[sanitize(disp).casefold()] = None
        yield s, pid, disp, prev


def delivered(e):
    return bool(e and e.get("specs_ok") is True and (e.get("qc") or {}).get("passed") is True
                and not e.get("needs_review") and not e.get("gate_blocked") and e.get("mp4")
                and Path(e["mp4"]).is_file() and Path(e["mp4"]).stat().st_size > 0)


def publish(stage, mf, manifest, entry, prev, keep_mp3):
    """Install sidecars and video, then commit ledger. Roll back on I/O failure."""
    target = Path(mf).parent
    songs = [entry if e is prev else e for e in manifest["songs"]]
    if prev is None:
        songs.append(entry)
    files = [p for p in Path(stage).iterdir() if p.is_file()
             and (keep_mp3 or p.suffix != ".mp3")]
    for key in ("mp4", "mp3", "lrc_path", "lrc_src_path"):
        if entry.get(key):
            entry[key] = str(target / Path(entry[key]).name)
    if not keep_mp3:
        entry["mp3"] = None
    backups = Path(stage) / "previous"
    backups.mkdir()
    installed = []
    try:
        for p in sorted(files, key=lambda p: p.suffix == ".mp4"):
            dest = target / p.name
            backup = backups / p.name
            if dest.exists():
                try:
                    os.link(dest, backup)
                except OSError:
                    shutil.copy2(dest, backup)
            os.replace(p, dest)
            installed.append((dest, backup))
        atomic_json(mf, dict(manifest, songs=songs))
        manifest["songs"] = songs
    except BaseException:
        for dest, backup in reversed(installed):
            if backup.exists():
                os.replace(backup, dest)
            else:
                dest.unlink()
        raise
