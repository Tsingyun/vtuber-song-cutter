"""Incremental song catalog. Exact postings match lyric_locate.fast_screen tokens."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import uuid

from . import chunks, lyric_locate as locate, lyrics_fetch, memo, stages


def identity(row):
    return chunks.digest([row.get("song_id", row.get("id")), row["song_name"].strip(),
                          row.get("artist") or "", row.get("version") or ""])


def terms(lrc):
    lines = locate.lrc_lines(lrc)
    body = "\n".join(t for _, t in lines)
    if locate.latin_ratio(body) >= locate.LATIN_BODY_TH:
        words = {w for _, text in lines for w in locate.latin_words(text)}
        return "latin", words if len(words) >= locate.LATIN_MIN_WORDS else set()
    grams = locate.grams(body)
    return "cjk", grams if len(grams) >= 20 else set()


def _token(mode, value):
    # Mixed-language windows can contain English word pairs as well as strings.
    return mode + (json.dumps(value) if isinstance(value, tuple) else value)


def _init(db):
    db.executescript("""
        PRAGMA cache_size=-32768;
        CREATE TABLE IF NOT EXISTS songs(
          id TEXT PRIMARY KEY, stamp TEXT, name TEXT, artist TEXT, version TEXT,
          duration REAL, aliases TEXT, lrc TEXT, mode TEXT, count INTEGER,
          original_id TEXT, primary_row INTEGER);
        CREATE TABLE IF NOT EXISTS titles(title TEXT, song TEXT, PRIMARY KEY(title,song)) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS title_by_song ON titles(song);
        CREATE TABLE IF NOT EXISTS postings(token TEXT, song TEXT,
          PRIMARY KEY(token,song)) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS by_song ON postings(song);
        CREATE TEMP TABLE query(token TEXT PRIMARY KEY) WITHOUT ROWID;
    """)


def _remove(db, sid):
    db.execute("DELETE FROM titles WHERE song=?", (sid,))
    db.execute("DELETE FROM postings WHERE song=?", (sid,))
    db.execute("DELETE FROM songs WHERE id=?", (sid,))


def _sync(db, library, workdir, resolve):
    old = dict(db.execute("SELECT id,stamp FROM songs"))
    seen, names = set(), set()
    version = stages.versions("catalog", "lyric_locate", "lyrics_fetch")
    changed = 0
    for row in library:
        name = (row.get("song_name") or "").strip()
        if not name:
            continue
        sid = identity(row)
        if sid in seen:
            continue
        seen.add(sid)
        primary = name not in names
        pos = len(names)
        names.add(name)
        artist = (row.get("artist") or "").strip()
        ver = str(row.get("version") or "")
        title = name if not ver or ver.casefold() in name.casefold() else f"{name} ({ver})"
        file = Path(workdir) / "_media_cache" / ("_lrc_%s.json" % lyrics_fetch.cache_key(title))
        embedded = row.get("lrc") or row.get("lyrics")
        if embedded and (not isinstance(embedded, str) or not locate.lrc_lines(embedded)):
            embedded = None
        signature = [version, row, primary]
        stamp = chunks.digest([signature, None if embedded else memo.content_key(file)])
        if old.get(sid) == stamp:
            continue
        if sid in old:
            _remove(db, sid)
        info = {}
        if embedded:
            lrc = embedded
        else:
            lrc, info = resolve(title, artist, pos)
            if not lrc:
                continue  # a temporary failure must remain retryable
            stamp = chunks.digest([signature, memo.content_key(file)])
        duration = row.get("duration_s") or row.get("orig_duration_s") or (
            (row.get("duration_ms") or info.get("netease_duration_ms") or 0) / 1000 or None)
        aliases = row.get("aliases") or row.get("alias") or []
        if isinstance(aliases, str):
            aliases = [aliases]
        aliases = list(aliases) + [row[k] for k in ("title_zh", "title_ja", "title_en",
                   "name_zh", "name_ja", "name_en") if row.get(k)]
        mode, tokens = terms(lrc)
        db.execute("INSERT INTO songs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                   (sid, stamp, title, artist, ver, duration, json.dumps(aliases, ensure_ascii=False),
                    lrc, mode, len(tokens), row.get("song_id", row.get("id")), primary))
        db.executemany("INSERT OR IGNORE INTO titles VALUES(?,?)",
                       ((alias.casefold(), sid) for alias in [title, name, *aliases]))
        db.executemany("INSERT INTO postings VALUES(?,?)", ((_token(mode, t), sid) for t in tokens))
        changed += 1
    for sid in old.keys() - seen:
        _remove(db, sid)
    return changed


def _search(db, windows, minimum, limit):
    # The union score bounds every window from above. Always recompute actual window recall.
    query = {_token(mode, t) for _, grams, words in windows
             for mode, group in (("cjk", grams), ("latin", words)) for t in group}
    db.executemany("INSERT OR IGNORE INTO query VALUES(?)", ((t,) for t in query))
    rows = db.execute("""
        SELECT s.id,s.name,s.artist,s.version,s.duration,s.lrc,s.primary_row
          FROM songs s JOIN (
            SELECT p.song, count(*) AS hits FROM query q CROSS JOIN postings p
              WHERE p.token=q.token GROUP BY p.song
          ) m ON s.id=m.song WHERE 1.0*m.hits/s.count >= ?
    """, (minimum,))
    hits = []
    for sid, name, artist, version, duration, lrc, primary in rows:
        score, start, _ = locate.fast_screen(windows, lrc)
        if score >= minimum:
            hits.append(dict(name=name, artist=artist, version=version, duration=duration,
                             catalog_id=sid, score=score, window=start, primary=primary,
                             src="library-scan", lrc=lrc))
    hits.sort(key=lambda h: (h["score"], h["name"], h["catalog_id"]), reverse=True)
    # Extra versions must not displace the previous scanner's shortlist.
    chosen = [h for h in hits if h["primary"]][:limit]
    ids = {h["catalog_id"] for h in chosen}
    chosen.extend(h for h in hits[:limit] if h["catalog_id"] not in ids)
    return chosen


def search(path, library, workdir, windows, resolve, minimum, limit):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(2):
        try:
            with closing(sqlite3.connect(path, timeout=15)) as db, db:
                _init(db)
                changed = _sync(db, library, workdir, resolve)
                return _search(db, windows, minimum, limit), changed
        except sqlite3.DatabaseError as exc:
            if attempt or isinstance(exc, sqlite3.OperationalError):
                raise
            # Only quarantine this derived index. Never touch the source catalog.
            os.replace(path, path.with_suffix(".corrupt-" + uuid.uuid4().hex))


def lookup(path, name):
    """Exact multilingual alias search, including one-character CJK titles."""
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute(
            "SELECT s.* FROM titles t JOIN songs s ON s.id=t.song WHERE t.title=?", (name.casefold(),))]
