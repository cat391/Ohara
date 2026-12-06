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
    """Build and initialize an indexer over `vault` with a fast offline embedder."""

    def make():
        ix = VectorIndexer(
            vault_path=vault,
            embed_dir=tmp_path / "unused-embed-dir",
            db_path=tmp_path / "qdrant_db",
            embed_model=MockEmbedding(embed_dim=8),
        )
        ix.initialize_index()
        return ix

    return make


def indexed_notes(ix):
    """Map of doc_id -> list of chunk texts currently in the index.

    MockEmbedding gives every text the same vector, so a large top_k returns
    every chunk; this reads the index through its public API, independent of
    which vector store backs it.
    """
    out = {}
    for n in ix.index.as_retriever(similarity_top_k=1000).retrieve("anything"):
        out.setdefault(n.node.ref_doc_id, []).append(n.node.get_content())
    return out
