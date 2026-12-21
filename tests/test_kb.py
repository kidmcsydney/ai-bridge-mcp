from conftest import make_settings

from ai_bridge.kb import chunk_markdown, index_all


def test_chunks_keep_heading_path_and_offsets():
    text = (
        "# Title\n\nintro\n\n## Part A\n\n"
        + ("alpha beta gamma. " * 400)
        + "\n\n```\n# not a heading\n```\n\n### Sub\n\nend\n"
    )
    chunks = chunk_markdown(text)
    for heading, start, body in chunks:
        assert text[start : start + len(body)] == body
    headings = [h for h, _, _ in chunks]
    assert headings[0] == "Title"
    assert "Title > Part A" in headings
    assert headings[-1] == "Title > Part A > Sub"
    assert not any("not a heading" in h for h in headings)
    assert (
        len([h for h in headings if h == "Title > Part A"]) >= 2
    )  # long section was split


def test_index_is_incremental_and_tracks_removals(home, kb, store):
    settings = make_settings(home, "claude-code")
    first = index_all(store, settings)[0]
    assert (first.added, first.updated, first.unchanged, first.removed) == (3, 0, 0, 0)
    second = index_all(store, settings)[0]
    assert (second.added, second.updated, second.unchanged) == (0, 0, 3)
    (kb / "deal.md").write_text(
        "# Deal notes\n\nSynthetic. Changed.\n", encoding="utf-8"
    )
    third = index_all(store, settings)[0]
    assert (third.updated, third.unchanged) == (1, 2)
    (kb / "open.md").unlink()
    fourth = index_all(store, settings)[0]
    assert fourth.removed == 1
    assert store.list_documents("confidential")["total"] == 2


def test_sensitivity_rules(home, store):
    index_all(store, make_settings(home, "claude-code"))
    docs = {
        d["rel_path"]: d["sensitivity"]
        for d in store.list_documents("confidential")["documents"]
    }
    assert docs == {
        "deal.md": "confidential",
        "open.md": "normal",
        "secret/skill.md": "confidential",
    }
    visible = [d["rel_path"] for d in store.list_documents("normal")["documents"]]
    assert visible == ["open.md"]


def test_search_finds_document_chunk(home, store):
    index_all(store, make_settings(home, "claude-code"))
    result = store.search(
        "claude-code", "confidential", "zebra cap", kinds=("documents",)
    )
    top = result["results"][0]
    assert (
        top["kind"] == "document"
        and "Terms" in top["location"]
        and "[cap]" in top["snippet"]
    )
    assert (
        store.search("muse", "normal", "zebra cap", kinds=("documents",))["results"]
        == []
    )


def test_missing_root_keeps_existing_documents(home, kb, store):
    settings = make_settings(home, "claude-code")
    index_all(store, settings)
    kb.rename(kb.parent / "kb-moved")
    report = index_all(store, settings)[0]
    assert report.missing_roots and report.removed == 0
    assert store.list_documents("confidential")["total"] == 3
