"""Validated, content-addressed checkpoints. Callers own the production lock."""
import json
import inspect
import os
import platform
import shutil
import tempfile
from functools import lru_cache
from importlib import metadata
from pathlib import Path

from . import chunks, delivery, memo

ROOT = Path(__file__).resolve().parents[1]


def _json(value):
    if hasattr(value, "tolist"):
        return value.tolist()
    if isinstance(value, Path):
        return str(value)
    raise TypeError(type(value).__name__)


def normalize(value):
    return json.loads(json.dumps(value, default=_json, allow_nan=False))


@lru_cache(maxsize=32)
def package(name):
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return "absent"


def versions(*modules):
    values = {}
    for name in modules:
        if callable(name):
            values[name.__name__] = chunks.digest(inspect.getsource(name))
        else:
            path = name if name.endswith(".py") else "songcut/" + name + ".py"
            values[name] = memo.content_key(ROOT / path)
    return values


def fingerprint(path):
    if not path:
        return None
    digest = memo.content_key(path)
    if digest is None:
        raise FileNotFoundError(path)
    return digest


class StageCache:
    def __init__(self, workdir, log=print):
        self.root = Path(workdir) / "_cache" / "stages"
        self.log = log
        self.hits = []
        self.tools = {}
        self.pending_render = None

    def published(self):
        # Only an interrupted publication needs the large silent video.
        if self.pending_render:
            try:
                self.pending_render.unlink(missing_ok=True)
            except OSError as exc:
                self.log("渲染缓存暂未清理 " + str(exc))
            self.pending_render = None

    def tool(self, name):
        if name not in self.tools:
            path = shutil.which(name)
            self.tools[name] = memo.content_key(path) if path else str(name)
        return self.tools[name]

    def run(self, name, inputs, compute, *, code=(), packages=(), files=(),
            references=lambda v: (), accept=lambda v: True, refresh=False):
        """files are regenerated in staging. references are durable, guarded source files."""
        if not memo.enabled():
            return compute()
        meta = normalize(dict(stage=name, inputs=inputs, algorithm=versions(*code),
                              schema=1, python=platform.python_version(),
                              dependencies={pkg: package(pkg) for pkg in packages}))
        if "funasr" in packages or "torch" in packages:
            meta["model_revision"] = os.getenv("SONGCUT_MODEL_REV")
        key = chunks.digest(meta)
        folder = self.root / name / key
        record = folder / "status.json"
        if name == "render":
            self.pending_render = folder / "0"
        if not refresh:
            try:
                d = json.loads(record.read_bytes())
                value = d["result"]
                if (d["status"] == "complete" and d["meta"] == meta
                        and chunks.digest([value, d["outputs"], d["refs"]]) == d["checksum"]
                        and len(files) == len(d["outputs"]) and accept(value)
                        and all(fingerprint(p) == h for p, h in d["refs"].items())
                        and all(fingerprint(folder / str(i)) == h for i, h in enumerate(d["outputs"]))):
                    for i, dest in enumerate(files):
                        shutil.copyfile(folder / str(i), dest)
                    self.hits.append(name)
                    self.log("阶段复用 " + name)
                    return value
            except (OSError, ValueError, KeyError, TypeError, IndexError):
                pass
        try:
            delivery.atomic_json(record, dict(status="running", meta=meta))
        except OSError as exc:
            self.log("缓存不可写 %s %s" % (name, exc))
            return compute()
        try:
            value = compute()
        except BaseException:
            delivery.atomic_json(record, dict(status="failed", meta=meta))
            raise
        try:
            if not accept(value):
                delivery.atomic_json(record, dict(status="uncached", meta=meta))
                return value
            result = normalize(value)
            refs = {str(p): fingerprint(p) for p in references(value) if p}
            outputs = []
            for i, src in enumerate(files):
                if not Path(src).stat().st_size:
                    raise ValueError("empty artifact")
                with tempfile.TemporaryDirectory(dir=folder) as tmp:
                    path = Path(tmp) / "blob"
                    if name == "render":
                        # Immutable until mux, then unlinked. No in-place writers.
                        try:
                            os.link(src, path)
                        except OSError:
                            shutil.copyfile(src, path)
                    else:
                        shutil.copyfile(src, path)
                    outputs.append(fingerprint(path))
                    os.replace(path, folder / str(i))
            delivery.atomic_json(record, dict(status="complete", meta=meta, result=result,
                                              refs=refs, outputs=outputs,
                                              checksum=chunks.digest([result, outputs, refs])))
        except (OSError, ValueError, TypeError) as exc:
            self.log("阶段未缓存 %s %s" % (name, exc))
        return value
