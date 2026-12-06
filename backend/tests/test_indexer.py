import os
import shutil
from pathlib import Path

from conftest import indexed_notes


def key(path):
    return os.path.realpath(path)


def test_startup_notes_are_keyed_by_path(vault, make_indexer):
    (vault / "Pets.md").write_text("My dog is named Biscuit.")
    (vault / "sub").mkdir()
    (vault / "sub" / "Work.md").write_text("Standup is at 9.")

    ix = make_indexer()

    assert set(indexed_notes(ix)) == {key(vault / "Pets.md"), key(vault / "sub" / "Work.md")}


def test_editing_a_startup_note_replaces_its_old_text(vault, make_indexer):
    # Regression: startup notes used to get random ids, so an edit could not
    # find the old vectors and the index ended up holding both versions.
    note = vault / "Pets.md"
    note.write_text("My dog is named Biscuit.")
    ix = make_indexer()

    note.write_text("My dog is named Rex.")
    ix.sync_path(note)

    chunks = indexed_notes(ix)
    assert list(chunks) == [key(note)]
    text = " ".join(chunks[key(note)])
    assert "Rex" in text
    assert "Biscuit" not in text


def test_deleting_a_startup_note_removes_it(vault, make_indexer):
    note = vault / "Pets.md"
    note.write_text("My dog is named Biscuit.")
    (vault / "Keep.md").write_text("Keep me.")
    ix = make_indexer()

    note.unlink()
    ix.sync_path(note)

    assert set(indexed_notes(ix)) == {key(vault / "Keep.md")}


def test_renaming_a_note_moves_it_to_the_new_path(vault, make_indexer):
    old = vault / "Old.md"
    old.write_text("Renamed note body.")
    ix = make_indexer()

    new = vault / "New.md"
    old.rename(new)
    ix.sync_path(old)
    ix.sync_path(new)

    chunks = indexed_notes(ix)
    assert list(chunks) == [key(new)]
    assert "Document: New" in chunks[key(new)][0]


def test_new_note_is_added(vault, make_indexer):
    ix = make_indexer()

    note = vault / "Fresh.md"
    note.write_text("Brand new.")
    ix.sync_path(note)

    assert list(indexed_notes(ix)) == [key(note)]


def test_hidden_folders_and_non_markdown_files_are_ignored(vault, make_indexer):
    (vault / ".obsidian").mkdir()
    (vault / ".obsidian" / "workspace.json").write_text('{"x": 1}')
    (vault / ".obsidian" / "Hidden.md").write_text("hidden")
    (vault / "image.png").write_bytes(b"\x89PNG")
    (vault / ".DS_Store").write_bytes(b"\0")
    (vault / "Real.md").write_text("real")
    ix = make_indexer()

    assert set(indexed_notes(ix)) == {key(vault / "Real.md")}

    # Live changes to the same files are ignored too
    (vault / ".obsidian" / "workspace.json").write_text('{"x": 2}')
    ix.sync_path(vault / ".obsidian" / "workspace.json")
    ix.sync_path(vault / ".obsidian")
    ix.sync_path(vault / "image.png")
    assert set(indexed_notes(ix)) == {key(vault / "Real.md")}


def test_renaming_a_note_to_non_markdown_removes_it(vault, make_indexer):
    note = vault / "Draft.md"
    note.write_text("draft")
    ix = make_indexer()

    txt = vault / "Draft.txt"
    note.rename(txt)
    ix.sync_path(note)
    ix.sync_path(txt)

    assert indexed_notes(ix) == {}


def test_moving_a_folder_moves_its_notes(vault, make_indexer):
    (vault / "a").mkdir()
    (vault / "a" / "One.md").write_text("one")
    (vault / "a" / "Two.md").write_text("two")
    ix = make_indexer()

    shutil.move(vault / "a", vault / "b")
    ix.sync_path(vault / "a")
    ix.sync_path(vault / "b")

    assert set(indexed_notes(ix)) == {key(vault / "b" / "One.md"), key(vault / "b" / "Two.md")}


def test_deleting_a_folder_removes_its_notes(vault, make_indexer):
    (vault / "a").mkdir()
    (vault / "a" / "One.md").write_text("one")
    (vault / "Keep.md").write_text("keep")
    ix = make_indexer()

    shutil.rmtree(vault / "a")
    ix.sync_path(vault / "a")

    assert set(indexed_notes(ix)) == {key(vault / "Keep.md")}


def test_unchanged_content_is_not_re_embedded(vault, make_indexer, monkeypatch):
    note = vault / "Pets.md"
    note.write_text("same")
    ix = make_indexer()

    calls = []
    original = ix.index.update_ref_doc
    monkeypatch.setattr(ix.index, "update_ref_doc", lambda doc: (calls.append(doc.doc_id), original(doc)))

    os.utime(note)  # touch without changing content
    ix.sync_path(note)
    assert calls == []

    note.write_text("different")
    ix.sync_path(note)
    assert calls == [key(note)]


def test_vault_given_through_a_symlink_uses_the_real_path(tmp_path, vault, make_indexer):
    # macOS /tmp -> /private/tmp style: events arrive on the real path, so ids must too
    note = vault / "Pets.md"
    note.write_text("Biscuit")
    link = tmp_path / "vault-link"
    link.symlink_to(vault)

    from llm.indexer import VectorIndexer
    from llama_index.core.embeddings import MockEmbedding

    ix = VectorIndexer(link, tmp_path / "x", tmp_path / "db2", embed_model=MockEmbedding(embed_dim=8))
    ix.initialize_index()
    note.write_text("Rex")
    ix.sync_path(Path(link) / "Pets.md")

    chunks = indexed_notes(ix)
    assert list(chunks) == [key(note)]
    assert "Rex" in chunks[key(note)][0]
