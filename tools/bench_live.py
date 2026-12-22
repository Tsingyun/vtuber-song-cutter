"""Local repeatable NVDEC/GL/NVENC benchmark. Requires psutil and nvidia-smi."""
import argparse
import collections
import hashlib
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import threading
import time

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from renderer.live_render import LiveRenderer


class Timed:
    def __init__(self, obj, method, times, key):
        self.obj = obj
        setattr(self, method, lambda *a, **kw: timed(times, key, getattr(obj, method), *a, **kw))

    def __getattr__(self, name):
        return getattr(self.obj, name)


def timed(times, key, fn, *a, **kw):
    t = time.perf_counter()
    value = fn(*a, **kw)
    times[key] += time.perf_counter() - t
    return value


class Profile(LiveRenderer):
    def _open_pipes(self):
        self.times = collections.Counter()
        self.fbo = Timed(self.fbo, "read_into", self.times, "readback")
        super()._open_pipes()
        self.enc.stdin = Timed(self.enc.stdin, "write", self.times, "write")
        self.start = time.perf_counter()

    def _exchange(self, q, *send):
        if threading.current_thread() is threading.main_thread():
            name = "decoder_wait" if q is self._decoded else "free_wait" if q is self._free else "send_wait"
            return timed(self.times, name, super()._exchange, q, *send)
        return super()._exchange(q, *send)

    def _finish(self, frames):
        self.render_s = time.perf_counter() - self.start
        super()._finish(frames)


def monitor(stop, samples):
    root = psutil.Process()
    children = {}
    while not stop.wait(.2):
        cpu, ram = 0, 0
        for proc in [root] + root.children(recursive=True):
            try:
                obj = children.setdefault(proc.pid, proc)
                cpu += obj.cpu_percent() / psutil.cpu_count()
                ram += obj.memory_info().rss
            except psutil.Error:
                pass
        samples.append((cpu, ram / 2**20, psutil.virtual_memory().used / 2**30))


def bench(folder, label, i):
    out = folder / ("%s-%d.mp4" % (label, i))
    job = dict(source=str(folder / "src.mp4"), lrc=str(folder / "axis.lrc"),
               title="晚风", artist="Test", duration=10, cover_sec=1, tail_sec=1,
               res=2, fps=60, bitrate=18000000, nvencPreset="p6")
    r = Profile(job, str(out))
    fields = "utilization.gpu,utilization.encoder,utilization.decoder,memory.used"
    gpu = subprocess.Popen(["nvidia-smi", "-i", "0", "--query-gpu=" + fields,
                            "--format=csv,noheader,nounits", "-lms", "200"], stdout=subprocess.PIPE)
    stop, samples = threading.Event(), []
    thread = threading.Thread(target=monitor, args=(stop, samples))
    thread.start()
    start = time.perf_counter()
    try:
        elapsed = r.run()
        wall = time.perf_counter() - start
    finally:
        stop.set()
        thread.join()
        gpu.terminate()
        data = gpu.communicate(timeout=10)[0].decode()
    vals = [list(map(float, row.split(","))) for row in data.splitlines() if row.count(",") == 3]
    cpu, rss, used = zip(*samples[1:])
    util, enc, dec, vram = zip(*vals)
    result = dict(wall_s=wall, fps=r.written/elapsed, wall_fps=r.written/wall, frames=r.written,
                  cpu_pct=statistics.mean(cpu), rss_mib=max(rss), system_gib=max(used),
                  gpu_pct=statistics.mean(util), enc_pct=statistics.mean(enc),
                  dec_pct=statistics.mean(dec), vram_mib=max(vram),
                  frame_ms={k: 1000*v/r.written for k, v in r.times.items()},
                  sha256=hashlib.sha256(out.read_bytes()).hexdigest(), bytes=out.stat().st_size)
    print(json.dumps(result), flush=True)
    return result


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("directory", type=Path)
    ap.add_argument("label")
    ap.add_argument("--runs", type=int, default=3)
    args = ap.parse_args()
    d = args.directory
    d.mkdir(exist_ok=True, parents=True)
    if not (d / "src.mp4").exists():
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "testsrc2=size=1920x1080:rate=60:duration=12", "-c:v", "libx264",
                        "-preset", "ultrafast", str(d / "src.mp4")], check=True)
    (d / "axis.lrc").write_text("\n".join("[00:%02d.00]星光落在水面上" % t
                                         for t in range(0, 10, 2)), encoding="utf8")
    results = [bench(d, args.label, i) for i in range(args.runs)]
    (d / (args.label + ".json")).write_text(json.dumps(results, indent=2))
