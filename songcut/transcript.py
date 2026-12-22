"""Absolute, chunk-level speech events. SRT is an editable compatibility export."""
from dataclasses import asdict, dataclass
import json
import math
from pathlib import Path

from . import chunks, delivery, memo

MUSIC_PREFIX = "♫"


@dataclass(frozen=True)
class Cue:
    start: float
    end: float
    text: str
    chunk_id: int
    music_events: list
    confidence: float = None
    speaker: str = None
    timebase: str = "absolute"

    def entry(self):
        if not self.start < self.end or self.start < 0 or self.timebase != "absolute":
            raise ValueError("Invalid transcript coordinates")
        return self.start, self.end, (MUSIC_PREFIX if self.music_events else "") + self.text


def recognition(item):
    score = item.get("confidence", item.get("probability"))
    try:
        score = float(score)
    except (ValueError, TypeError):
        score = None
    speaker = item.get("speaker", item.get("spk"))
    return dict(raw=(item["text"] or "").strip(),
                confidence=score if score is not None and math.isfinite(score) and 0 <= score <= 1 else None,
                speaker=str(speaker) if speaker is not None else None)


def save(path, meta, cues, stats):
    payload = dict(schema=1, status="complete", meta=meta, srt_sha256=memo.content_key(path),
                   cues=[asdict(cue) for cue in cues], stats=stats)
    delivery.atomic_json(str(path) + ".transcript.json", dict(payload=payload, checksum=chunks.digest(payload)))


def load(path):
    try:
        record = json.loads(Path(str(path) + ".transcript.json").read_bytes())
        data = record["payload"]
        if (data["schema"] == 1 and data["status"] == "complete"
                and record["checksum"] == chunks.digest(data)
                and data["srt_sha256"] == memo.content_key(path)):
            rows = [Cue(**row) for row in data["cues"]]
            for cue in rows:
                cue.entry()
            return data, rows
    except (OSError, TypeError, ValueError, KeyError):
        pass
    return None, []
