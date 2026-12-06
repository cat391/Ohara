from llama_index.core import VectorStoreIndex, Settings
from llama_index.core.ingestion import run_transformations
from qdrant_client import QdrantClient
from llama_index.embeddings.huggingface import HuggingFaceEmbedding
from llama_index.vector_stores.qdrant import QdrantVectorStore
from llama_index.core import Document
from pathlib import Path
import hashlib
import os
import re
import threading

NOTE_SUFFIX = ".md"
COLLECTION = "user_notes"

# Mixed into every note's content hash. Bump it whenever the indexed text or
# chunking changes, so the next launch re-embeds everything in the new format.
INDEX_FORMAT = "1"

_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")


def _clean_markdown(text):
    """Keep the visible text of markdown images and links, drop their URLs."""
    text = _IMAGE_RE.sub(r"\1", text)
    return _LINK_RE.sub(r"\1", text)


class VectorIndexer:
    """Persistent vector index over a vault's notes, keyed by absolute path.

    The index lives in an on-disk Qdrant collection. Every chunk carries its
    note's path (doc_id) and a hash of the note's indexed text, so on launch
    `sync_vault` can tell which notes changed while the app was closed and
    embed only those. Live edits go through `sync_path`, which uses the same
    document builder, so a note always has the same doc_id and an edit
    replaces its old vectors instead of adding a second copy.

    Lifecycle: `open()`, then `sync_vault()`, then `sync_path()` per change;
    `close()` on shutdown.
    """

    def __init__(self, vault_path, embed_dir, db_path, embed_model=None):
        # Resolve once so every path we key on shares the same canonical prefix
        self.vault_path = Path(os.path.realpath(vault_path))
        self.index = None
        # Paths are injected (resolved by model_fetch) — a frozen binary can't
        # use __file__-relative paths for models or the writable qdrant dir.
        self.embed_dir = Path(embed_dir)
        self.db_path = Path(db_path)
        self._embed_model = embed_model
        self._client = None
        # doc_id -> content hash of every note in the collection (None = unknown,
        # forces a re-embed). Loaded from Qdrant on open, kept in step after.
        self._indexed = {}
        # Watcher thread writes while request threads search
        self._lock = threading.RLock()

    def open(self):
        """Load the embedding model and attach to the persisted index. Fast: embeds nothing."""
        if self._embed_model is None:
            if not self.embed_dir.exists():
                raise RuntimeError(f"Embedding model folder not found: {self.embed_dir}")
            self._embed_model = HuggingFaceEmbedding(
                model_name=str(self.embed_dir),
                cache_folder=str(self.embed_dir),
                local_files_only=True,
            )

        Settings.embed_model = self._embed_model
        Settings.llm = None

        with self._lock:
            self.db_path.mkdir(parents=True, exist_ok=True)
            self._client = QdrantClient(path=str(self.db_path))
            vector_store = QdrantVectorStore(client=self._client, collection_name=COLLECTION)
            # Writes go straight to the Qdrant collection on disk
            self.index = VectorStoreIndex.from_vector_store(vector_store)
            self._indexed = self._load_indexed()
            print(f"Opened index with {len(self._indexed)} notes.")

    def close(self):
        with self._lock:
            if self._client is not None:
                self._client.close()
            self._client = None
            self.index = None
            self._indexed = {}

    def _load_indexed(self):
        """Read doc_id -> content hash for every note already in the collection."""
        if not self._client.collection_exists(COLLECTION):
            return {}
        indexed = {}
        offset = None
        while True:
            points, offset = self._client.scroll(
                COLLECTION,
                limit=1000,
                offset=offset,
                with_payload=["doc_id", "content_hash"],
                with_vectors=False,
            )
            for p in points:
                doc_id = p.payload.get("doc_id")
                content_hash = p.payload.get("content_hash")
                # Chunks of one note share a hash; disagreement means a write was
                # interrupted, so mark it unknown and let the sync re-embed it
                if doc_id in indexed and indexed[doc_id] != content_hash:
                    content_hash = None
                indexed[doc_id] = content_hash
            if offset is None:
                return indexed

    def sync_vault(self):
        """Make the index match the vault, embedding only what changed since last run.

        Notes that were edited or added while the app was closed are
        (re-)embedded; notes that were deleted, and notes from a previously
        selected vault, are removed. Unchanged notes cost one file read each.
        """
        with self._lock:
            if self.index is None:
                return
            on_disk = set(self._iter_notes(self.vault_path))
            on_disk_ids = {str(p) for p in on_disk}
            for doc_id in list(self._indexed):
                if doc_id not in on_disk_ids:
                    self._remove(doc_id)
            embedded = self._upsert_many(on_disk)
            print(f"Index in sync: {len(on_disk)} notes, {len(embedded)} embedded.")

    def _canonical(self, path):
        return Path(os.path.realpath(path))

    def is_visible_path(self, path):
        """True for a path inside the vault with no hidden component (e.g. .obsidian/).

        Purely lexical, so it also works for paths that were just deleted.
        """
        try:
            rel = self._canonical(path).relative_to(self.vault_path)
        except ValueError:
            return False
        return not any(part.startswith(".") for part in rel.parts)

    def is_note_path(self, path):
        """True for a .md file path that `is_visible_path`."""
        return self.is_visible_path(path) and Path(path).suffix.lower() == NOTE_SUFFIX

    def _iter_notes(self, root):
        """Yield every note under root, skipping hidden folders and symlinked dirs."""
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for name in filenames:
                path = Path(dirpath) / name
                if self.is_note_path(path):
                    yield self._canonical(path)

    def _build_document(self, path):
        """Read a note into a Document whose doc_id is its absolute path.

        Returns None if the file vanished or can't be read.
        """
        path = self._canonical(path)
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                raw = f.read()
        except (FileNotFoundError, IsADirectoryError, PermissionError):
            return None

        # Prepend note title for better retrieval (helps match queries to document names)
        text = f"Document: {path.stem}\n\n{_clean_markdown(raw)}"
        content_hash = hashlib.sha256(f"{INDEX_FORMAT}\n{text}".encode("utf-8")).hexdigest()
        return Document(
            text=text,
            doc_id=str(path),
            metadata={
                "file_name": path.name,
                "note_name": path.stem,
                "folder_path": str(path.parent),
                "file_path": str(path),
                "content_hash": content_hash,
            },
            # Paths and the hash are bookkeeping; keep them out of the embedded and LLM text
            excluded_embed_metadata_keys=["folder_path", "file_path", "content_hash"],
            excluded_llm_metadata_keys=["folder_path", "file_path", "content_hash"],
        )

    def sync_path(self, path):
        """Bring the index in line with what is on disk at `path` right now.

        `path` may be a note, a folder, or something that no longer exists.
        Called by the watcher for every changed path (both ends of a move), so
        creates, edits, deletes and renames all reduce to this one operation.
        """
        path = self._canonical(path)

        with self._lock:
            if self.index is None:
                return
            if path.is_dir():
                on_disk = set(self._iter_notes(path))
                for doc_id in self._indexed_under(path):
                    if Path(doc_id) not in on_disk:
                        self._remove(doc_id)
                embedded = self._upsert_many(on_disk)
            elif path.is_file() and self.is_note_path(path):
                embedded = self._upsert_many([path])
            else:
                embedded = []
                # Deleted, moved away, or no longer a note: drop it and, if it
                # was a folder, everything that was indexed beneath it
                for doc_id in self._indexed_under(path):
                    self._remove(doc_id)
            for doc_id in embedded:
                print(f"Indexed document: {doc_id}")

    def _indexed_under(self, path):
        prefix = str(path) + os.sep
        return [d for d in self._indexed if d == str(path) or d.startswith(prefix)]

    def _upsert_many(self, paths):
        """(Re-)embed the notes at `paths` whose content changed. Returns their doc_ids."""
        changed = []
        for path in paths:
            doc = self._build_document(path)
            if doc is None:
                self._remove(str(path))
            # Unchanged content (Obsidian fires modify events without edits) is skipped
            elif self._indexed.get(doc.doc_id, "") != doc.metadata["content_hash"]:
                changed.append(doc)
        if not changed:
            return []

        for doc in changed:
            if doc.doc_id in self._indexed:
                self.index.delete_ref_doc(doc.doc_id)
        # One batch for all notes, so a big first-run index embeds efficiently
        self.index.insert_nodes(run_transformations(changed, Settings.transformations))
        for doc in changed:
            self._indexed[doc.doc_id] = doc.metadata["content_hash"]
        return [doc.doc_id for doc in changed]

    def _remove(self, doc_id):
        if doc_id not in self._indexed:
            return
        self.index.delete_ref_doc(doc_id)
        del self._indexed[doc_id]
        print(f"Deleted document: {doc_id}")

    # Searches the index for the top three chunks of the query.
    def search(self, query):
        with self._lock:
            if self.index is None:
                return {"Error": "Index not initialized."}
            # Nothing indexed yet (empty vault): the collection may not even exist
            if not self._indexed:
                return {"Data": "Not Found"}
            retriever = self.index.as_retriever(similarity_top_k=3)
            top_nodes = retriever.retrieve(query)

        if top_nodes:
            return top_nodes

        # Returns the top nodes or a "Not Found" message if no results are found.
        return {"Data": "Not Found"}
