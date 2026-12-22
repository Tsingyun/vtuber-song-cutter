"""Checkpoint successful chunks independently. Never reuse partial responses."""
import hashlib
import json
from pathlib import Path

from .delivery import atomic_json


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def checkpoint(folder, key, compute, force=False, index=None):
    if not folder:
        return compute()
    prefix = "%05d-" % index if index is not None else ""
    path = Path(folder) / (prefix + digest(key) + ".json")
    if not force:
        try:
            record = json.loads(path.read_bytes())
            if record["status"] == "complete" and digest(record["result"]) == record.get("output_sha256"):
                return record["result"]
        except (OSError, ValueError, TypeError, KeyError):
            pass
    atomic_json(path, {"status": "running"})
    try:
        value = compute()
    except Exception as exc:
        atomic_json(path, {"status": "failed", "error": str(exc)[:200]})
        raise
    atomic_json(path, {"status": "complete", "input_sha256": digest(key), "result": value,
                       "output_sha256": digest(value), "index": index})
    return value
