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
    def identify(lines):
        calls.append(1)
        return [] if len(calls) == 1 else [{"name": "A"}]
    monkeypatch.setattr(loc, "identify_by_lines", identify)
    for _ in range(3):
        ac.build_candidates([], [(10, 80, ["a phrase"])], tmp_path)
    assert len(calls) == 2
