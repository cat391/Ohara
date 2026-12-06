"""The index survives restarts and only re-embeds what changed while the app was closed."""

import os

from conftest import indexed_notes, spy_embeds
import llm.indexer


def key(path):
    return os.path.realpath(path)


def relaunch(make_indexer, ix, **kwargs):
    """Close `ix` and open a fresh indexer on the same Qdrant folder, like restarting the app.

    Returns (indexer, doc_ids embedded during its startup sync).
    """
    ix.close()
    new = make_indexer(sync=False, **kwargs)
    embedded = spy_embeds(new)
    new.sync_vault()
    return new, embedded


def test_first_launch_embeds_every_note(vault, make_indexer):
    (vault / "A.md").write_text("a")
    (vault / "B.md").write_text("b")
    ix = make_indexer(sync=False)
    embedded = spy_embeds(ix)

    ix.sync_vault()

    assert sorted(embedded) == sorted([key(vault / "A.md"), key(vault / "B.md")])


def test_relaunch_reuses_the_index_without_re_embedding(vault, make_indexer):
    # Regression: the index was only ever built in memory, so every launch
    # re-embedded the whole vault and the Qdrant folder stayed empty.
    (vault / "Pets.md").write_text("My dog is named Biscuit.")
    (vault / "sub").mkdir()
    (vault / "sub" / "Work.md").write_text("Standup is at 9.")
    ix = make_indexer()

    ix, embedded = relaunch(make_indexer, ix)

    assert embedded == []
    chunks = indexed_notes(ix)
    assert set(chunks) == {key(vault / "Pets.md"), key(vault / "sub" / "Work.md")}
    assert "Biscuit" in " ".join(chunks[key(vault / "Pets.md")])


def test_changes_made_while_closed_are_picked_up_on_launch(vault, make_indexer):
    for name in ["Edited", "Deleted", "Untouched"]:
        (vault / f"{name}.md").write_text(f"{name} v1")
    ix = make_indexer()
    ix.close()

    (vault / "Edited.md").write_text("Edited v2")
    (vault / "Deleted.md").unlink()
    (vault / "Added.md").write_text("Added v1")

    ix, embedded = relaunch(make_indexer, ix)

    assert sorted(embedded) == sorted([key(vault / "Edited.md"), key(vault / "Added.md")])
    chunks = indexed_notes(ix)
    assert set(chunks) == {key(vault / n) for n in ["Edited.md", "Untouched.md", "Added.md"]}
    assert "v2" in " ".join(chunks[key(vault / "Edited.md")])
    assert "v1" not in " ".join(chunks[key(vault / "Edited.md")])


def test_live_edits_persist_across_relaunch(vault, make_indexer):
    note = vault / "Pets.md"
    note.write_text("Biscuit")
    ix = make_indexer()
    note.write_text("Rex")
    ix.sync_path(note)

    ix, embedded = relaunch(make_indexer, ix)

    assert embedded == []
    assert "Rex" in " ".join(indexed_notes(ix)[key(note)])


def test_switching_vaults_drops_the_previous_vaults_notes(tmp_path, vault, make_indexer):
    (vault / "Old.md").write_text("old vault")
    other = tmp_path / "other-vault"
    other.mkdir()
    (other / "New.md").write_text("new vault")
    ix = make_indexer()

    ix, embedded = relaunch(make_indexer, ix, vault_path=other)

    assert embedded == [key(other / "New.md")]
    assert set(indexed_notes(ix)) == {key(other / "New.md")}


def test_index_format_change_re_embeds_everything(vault, make_indexer, monkeypatch):
    (vault / "A.md").write_text("a")
    ix = make_indexer()

    monkeypatch.setattr(llm.indexer, "INDEX_FORMAT", "test-bump")
    ix, embedded = relaunch(make_indexer, ix)

    assert embedded == [key(vault / "A.md")]
    assert list(indexed_notes(ix)) == [key(vault / "A.md")]


def test_empty_vault_searches_without_error(make_indexer):
    ix = make_indexer()

    assert ix.search("anything") == {"Data": "Not Found"}
