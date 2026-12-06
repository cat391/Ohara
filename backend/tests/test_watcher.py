"""End-to-end: real watchdog observer on a real folder driving the indexer."""

import os
import time

import pytest

from conftest import indexed_notes
from llm.watcher import VaultWatcher

DEBOUNCE = 0.2
TIMEOUT = 10


def wait_until(predicate, timeout=TIMEOUT):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("condition not met before timeout")


def key(path):
    return os.path.realpath(path)


@pytest.fixture
def watched(vault, make_indexer):
    """Indexer over `vault` with a live watcher; yields (indexer, update_ref_doc calls)."""

    def start():
        ix = make_indexer()
        calls = []
        original = ix.index.update_ref_doc

        def spy(doc, **kw):
            calls.append(doc.doc_id)
            return original(doc, **kw)

        ix.index.update_ref_doc = spy
        watcher = VaultWatcher(vault_path=vault, indexer=ix, debounce_seconds=DEBOUNCE)
        watcher.start()
        # FSEvents can deliver events from just before the stream started; let them drain
        time.sleep(DEBOUNCE * 3)
        calls.clear()
        started.append(watcher)
        return ix, calls

    started = []
    yield start
    for w in started:
        w.stop()


def text_of(ix, path):
    return " ".join(indexed_notes(ix).get(key(path), []))


def test_edit_replaces_startup_note(vault, watched):
    note = vault / "Pets.md"
    note.write_text("My dog is named Biscuit.")
    ix, _ = watched()

    note.write_text("My dog is named Rex.")

    wait_until(lambda: "Rex" in text_of(ix, note))
    assert list(indexed_notes(ix)) == [key(note)]
    assert "Biscuit" not in text_of(ix, note)


def test_create_delete_and_rename(vault, watched):
    ix, _ = watched()

    note = vault / "Fresh.md"
    note.write_text("brand new")
    wait_until(lambda: key(note) in indexed_notes(ix))

    renamed = vault / "Renamed.md"
    note.rename(renamed)
    wait_until(lambda: list(indexed_notes(ix)) == [key(renamed)])

    renamed.unlink()
    wait_until(lambda: indexed_notes(ix) == {})


def test_burst_of_saves_is_indexed_once(vault, watched):
    note = vault / "Pets.md"
    note.write_text("v0")
    ix, calls = watched()

    for i in range(1, 6):
        note.write_text(f"v{i}")
        time.sleep(DEBOUNCE / 10)

    wait_until(lambda: "v5" in text_of(ix, note))
    time.sleep(DEBOUNCE * 3)  # give any stragglers a chance to show up
    assert calls == [key(note)]


def test_obsidian_config_writes_are_ignored(vault, watched):
    (vault / ".obsidian").mkdir()
    (vault / "Real.md").write_text("real")
    ix, calls = watched()

    for i in range(3):
        (vault / ".obsidian" / "workspace.json").write_text(f'{{"n": {i}}}')
    (vault / "image.png").write_bytes(b"\x89PNG")
    # A real note change afterwards proves the watcher was live the whole time
    (vault / "Real.md").write_text("real, edited")

    wait_until(lambda: "edited" in text_of(ix, vault / "Real.md"))
    assert set(indexed_notes(ix)) == {key(vault / "Real.md")}
    assert calls == [key(vault / "Real.md")]
