"""Compare chunk context on a local audio sample, with zero production writes."""
from pathlib import Path
import sys
import tempfile
import time
import difflib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from songcut import asr_auto as asr  # noqa: E402


def compare(source, reference, step=30):
    with tempfile.TemporaryDirectory() as tmp:
        wav = str(Path(tmp) / "test.wav")
        asr.decode_wav(source, wav)
        x = asr._read_wav(wav)
        model = asr._model()
        for overlap in (0, 1, 2):
            parts = []
            for start in range(0, len(x), step*16000):
                sample = x[start:start+(step+overlap)*16000]
                if len(sample) < 16000:
                    break
                asr._write_wav(wav, sample)
                result = model.generate(input=wav, cache={}, language="zh", use_itn=True,
                                        batch_size_s=30, merge_vad=False, merge_length_s=5)
                text = asr.TAG_RE.sub("", result[0]["text"])
                parts.append(asr.PUNCT_ONLY.sub("", text))
            raw = "".join(parts)
            joined = parts[0]
            for part in parts[1:]:
                n = next((k for k in range(min(len(joined), len(part), 10 * overlap), 1, -1)
                          if joined.endswith(part[:k])), 0) if overlap else 0
                joined += part[n:]
            scores = [difflib.SequenceMatcher(None, reference, v, autojunk=False).ratio()
                      for v in (raw, joined)]
            print("CONTEXT", overlap, len(parts), len(raw), len(joined), scores, flush=True)
        for _ in range(2):
            start = time.perf_counter()
            stats = asr.transcribe_to_srt(source, str(Path(tmp)/"out.srt"))
            print("ASR", stats.get("reused", False), time.perf_counter()-start, flush=True)


if __name__ == "__main__":
    compare(sys.argv[1], Path(sys.argv[2]).read_text(encoding="utf-8-sig").strip())
