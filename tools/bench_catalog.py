"""Offline replay comparing the old coarse scan with incremental lookup."""
import json
from pathlib import Path
import random
import statistics
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import auto_cut as auto


def run(root):
    rnd = random.Random(41)
    lib = []
    entries = []
    folder = root / "_media_cache"
    folder.mkdir()
    for i in range(1200):
        name = "曲目%d" % i
        lib.append(dict(song_name=name, artist="test"))
        lines = ["".join(chr(0x4e00 + rnd.randrange(1800)) for _ in range(15)) for _ in range(20)]
        lrc = "\n".join("[00:%02d]%s" % (j, line) for j, line in enumerate(lines))
        path = folder / ("_lrc_%s.json" % auto.lyrics_fetch.cache_key(name))
        path.write_text(json.dumps(dict(lrc=lrc, info=dict(artist="test"))), encoding="utf8")
        if i % 100 == 0:
            for j, line in enumerate(lines[:15]):
                t = i * 4 + j * 4
                entries.append((t, t + 3, line))
    libpath = root / "lib.json"
    libpath.write_text(json.dumps(lib), encoding="utf8")
    auto.SC.SONG_LIB_JSON = str(libpath)
    truth = {"曲目%d" % i for i in range(0, 1200, 100)}
    for fn, count in [(auto._scan_library, 3), (auto.library_fallback, 4)]:
        times = []
        for _ in range(count):
            t = time.perf_counter()
            found = {h["name"] for h in fn(entries, str(root), log=lambda _: None)}
            times.append(time.perf_counter() - t)
            assert found == truth, found
        print(fn.__name__, times, "mean of last three", statistics.mean(times[-3:]), "hits", len(found))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as d:
        run(Path(d))
