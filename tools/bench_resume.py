"""Real render checkpoint recovery, using the input produced by bench_live.py."""
from pathlib import Path
import sys
import shutil
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import song_cutter as sc


def run(folder, root):
    ffmpeg = shutil.which("ffmpeg")
    source = folder / "src.mp4"
    job = dict(source=str(source), lrc=str(folder / "axis.lrc"),
               title="晚风", artist="Test", duration=10, cover_sec=1, tail_sec=1,
               res=2, fps=60, bitrate=18000000, nvencPreset="p6")
    results = []
    for i in range(2):
        target = root / str(i) / "silent.mp4"
        target.parent.mkdir()
        job["out"] = str(target)
        cache = sc.stages.StageCache(root)
        start = time.perf_counter()
        media = [sc.stages.fingerprint(source), cache.tool(ffmpeg)]
        sc._checkpoint_render(cache, job, str(root), ffmpeg, media)
        elapsed = time.perf_counter() - start
        results.append(sc.stages.fingerprint(target))
        print("CHECKPOINT", i, elapsed, cache.hits, results[-1], flush=True)
        assert ("render" in cache.hits) == bool(i)
        target.unlink()
    assert results[0] == results[1]
    cache.published()
    assert not list(cache.root.glob("render/*/0"))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        run(Path(sys.argv[1]).resolve(), Path(tmp))
