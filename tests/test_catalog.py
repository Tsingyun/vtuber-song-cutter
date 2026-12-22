import pytest
from songcut import catalog, lyric_locate as loc


@pytest.mark.parametrize("line", ["春风带来星光和早晨的太阳山间清泉流过长夜灯火阑珊又见云海",
                                  "青空の向こうに見える美しい星たちと静かな海辺を歩き続けて",
                                  "dream of a quiet place where every little river flows through the valley of a thousand flowers"])
def test_recall_and_rebuild(tmp_path, line):
    db = tmp_path / "catalog"
    library = [dict(id=1, song_name="星", artist="甲", lrc="[00:01]" + line,
                    aliases=["星光"], title_en="Star", title_ja="ほし", duration_s=151)]
    idx = loc.window_index([(1, 5, line)])

    def search():
        return catalog.search(db, library, tmp_path, idx, None, .30, 12)
    hits, changed = search()
    assert changed == 1 and hits[0]["score"] == loc.fast_screen(idx, library[0]["lrc"])[0]
    assert search()[1] == 0
    library.append(dict(library[0], artist="乙"))
    library.append(dict(library[0], version="Live"))
    hits, changed = search()
    assert changed == 2 and len({h["catalog_id"] for h in hits}) == 3
    for alias in ["ほし", "star", "星光"]:
        assert len(catalog.lookup(db, alias)) == 3
    library[0]["lrc"] = "[00:01]短句"
    assert len(search()[0]) == 2
    db.write_bytes(b"damaged")
    assert len(search()[0]) == 2
    library.clear()
    assert search() == ([], 0)


def test_lyric_search_retry(tmp_path, monkeypatch):
    import auto_cut as ac
    calls = []
    def search(line, limit):
        calls.append(line)
        return [] if len(calls) == 1 else [dict(name="A", artist="B", id=1, bad=False)]
    monkeypatch.setattr(loc, "search_by_lyric", search)
    for _ in range(3):
        ac.build_candidates([], [(10, 80, ["a phrase", "another phrase"])], tmp_path)
    assert calls == ["a phrase", "another phrase", "a phrase"]


def test_local_search_requires_unique_verified_version(tmp_path, monkeypatch):
    import auto_cut as ac
    lines = ["今晚星光落满窗台", "远方传来你的声音", "清晨我们就要出发"]
    hit = dict(catalog_id="one", lrc="\n".join("[00:01]" + t for t in lines))
    windows = [(0, 100, lines)]
    item = dict(rough_start=0, rough_end=100, orig_duration_src="netease")
    monkeypatch.setattr(ac, "verify_candidate", lambda *args: (item, True))
    assert ac._local_windows([], windows, [hit], tmp_path) == ([item], [])
    assert ac._local_windows([], windows, [hit, dict(hit, catalog_id="two")], tmp_path) == ([], windows)
    assert ac._local_windows([], windows, [dict(hit, duration=150)], tmp_path) == ([], windows)
    item["needs_review"] = True
    assert ac._local_windows([], windows, [hit], tmp_path) == ([], windows)


def test_recognition_recovery_and_human_edits(tmp_path, monkeypatch):
    import auto_cut as ac
    sc = ac.SC
    srt = tmp_path / "clip.srt"
    srt.write_text("1\n00:00:00,000 --> 00:03:00,000\nline\n")
    output = tmp_path / "segments.json"
    calls = []
    def model(*args):
        calls.append(1)
        return '{"songs":[{"start":2,"end":150,"title_guess":"demo"}]}'
    monkeypatch.setattr(sc, "call_llm", model)
    monkeypatch.setattr(sc, "load_song_library", lambda: "demo")
    def run(name):
        return sc.detect_songs({"summarize": {"model": name}}, "2026-01-02", str(srt), str(output))
    run("v1")
    output.unlink()
    run("v1")
    assert len(calls) == 1
    result = run("v2")
    assert len(calls) == 2
    result["songs"][0]["title_guess"] = "human"
    sc.delivery.atomic_json(output, result)
    assert run("v3")["songs"][0]["title_guess"] == "human"
    assert len(calls) == 2
