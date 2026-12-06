import sys
from pathlib import Path

import pytest
from llama_index.core.embeddings import MockEmbedding

# Backend modules import each other as top-level packages (`from llm...`)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from llm.indexer import VectorIndexer  # noqa: E402


@pytest.fixture
def vault(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    return root


@pytest.fixture
def make_indexer(tmp_path, vault):
    """Open an indexer over a vault with a fast offline embedder.

    All indexers share one Qdrant folder unless `db_path` is given, so opening
    a second one (after closing the first) behaves like relaunching the app.
    With sync=False the caller runs `sync_vault()` itself, e.g. after spying.
    """
    opened = []

    def make(vault_path=None, db_path=None, sync=True):
        ix = VectorIndexer(
            vault_path=vault_path or vault,
            embed_dir=tmp_path / "unused-embed-dir",
            db_path=db_path or tmp_path / "qdrant_db",
            embed_model=MockEmbedding(embed_dim=8),
        )
        ix.open()
        opened.append(ix)
        if sync:
            ix.sync_vault()
        return ix

    yield make
    for ix in opened:
        ix.close()


def indexed_notes(ix):
    """Map of doc_id -> list of chunk texts currently in the index.

    MockEmbedding gives every text the same vector, so a large top_k returns
    every chunk; this reads the index through its public API, so it checks
    what is really stored rather than the indexer's own bookkeeping.
    """
    if not ix._client.collection_exists("user_notes"):
        return {}
    out = {}
    for n in ix.index.as_retriever(similarity_top_k=10_000).retrieve("anything"):
        out.setdefault(n.node.ref_doc_id, []).append(n.node.get_content())
    return out


def spy_embeds(ix):
    """Record the doc_ids of notes embedded into `ix` from now on (one entry per note per batch)."""
    embedded = []
    original = ix.index.insert_nodes

    def spy(nodes, **kwargs):
        embedded.extend(dict.fromkeys(n.ref_doc_id for n in nodes))
        return original(nodes, **kwargs)

    ix.index.insert_nodes = spy
    return embedded
