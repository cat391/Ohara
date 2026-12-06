from llama_index.core import VectorStoreIndex, Settings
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

_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")


def _clean_markdown(text):
    """Keep the visible text of markdown images and links, drop their URLs."""
    text = _IMAGE_RE.sub(r"\1", text)
    return _LINK_RE.sub(r"\1", text)


class VectorIndexer:
    """Vector index over a vault's notes, keyed by each note's absolute path.

    Startup indexing and live updates both go through `_build_document`, so a
    note always has the same doc_id (its resolved path). That is what lets an
    edit replace the note's old vectors instead of adding a second copy.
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
        # doc_id -> sha256 of the indexed text; doubles as the set of indexed notes
        self._indexed = {}
        # Watcher thread writes while request threads search
        self._lock = threading.RLock()

    def initialize_index(self):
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

        # Connect to on-disk Qdrant (fully local/offline — writes to backend/qdrant_db/)
        client = QdrantClient(path=str(self.db_path))

        # Check if collection already exists so we can skip re-indexing on subsequent boots
        try:
            client.get_collection("user_notes")
            collection_exists = True
        except Exception:
            collection_exists = False

        vector_store = QdrantVectorStore(client=client, collection_name="user_notes")

        with self._lock:
            if collection_exists:
                # Load existing index from disk — no re-embedding needed
                self.index = VectorStoreIndex.from_vector_store(vector_store)
                print("Loaded existing index from disk.")
                return

            # First run: embed and index all vault documents
            documents = []
            for path in self._iter_notes(self.vault_path):
                doc = self._build_document(path)
                if doc is not None:
                    documents.append(doc)
                    self._indexed[doc.doc_id] = doc.metadata["content_hash"]

            # Builds the vector store index
            self.index = VectorStoreIndex.from_documents(documents, vector_store=vector_store)
            print(f"Index initialized successfully ({len(documents)} notes).")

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
        return Document(
            text=text,
            doc_id=str(path),
            metadata={
                "file_name": path.name,
                "note_name": path.stem,
                "folder_path": str(path.parent),
                "file_path": str(path),
                "content_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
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
        if self.index is None:
            return
        path = self._canonical(path)

        with self._lock:
            if path.is_dir():
                on_disk = set(self._iter_notes(path))
                for doc_id in self._indexed_under(path):
                    if Path(doc_id) not in on_disk:
                        self._remove(doc_id)
                for note in on_disk:
                    self._upsert(note)
            elif path.is_file() and self.is_note_path(path):
                self._upsert(path)
            else:
                # Deleted, moved away, or no longer a note: drop it and, if it
                # was a folder, everything that was indexed beneath it
                for doc_id in self._indexed_under(path):
                    self._remove(doc_id)

    def _indexed_under(self, path):
        prefix = str(path) + os.sep
        return [d for d in self._indexed if d == str(path) or d.startswith(prefix)]

    def _upsert(self, path):
        doc = self._build_document(path)
        if doc is None:
            self._remove(str(path))
            return
        content_hash = doc.metadata["content_hash"]
        # Obsidian fires modify events without content changes; skip re-embedding those
        if self._indexed.get(doc.doc_id) == content_hash:
            return
        # Delete-then-insert (a no-op delete for new notes), so correctness never
        # depends on _indexed being complete
        self.index.update_ref_doc(doc)
        self._indexed[doc.doc_id] = content_hash
        print(f"Indexed document: {doc.doc_id}")

    def _remove(self, doc_id):
        self._indexed.pop(doc_id, None)
        self.index.delete_ref_doc(doc_id, delete_from_docstore=True)
        print(f"Deleted document: {doc_id}")

    # Searches the index for the top three chunks of the query.
    def search(self, query):
        if self.index is None:
            return {"Error": "Index not initialized."}

        with self._lock:
            retriever = self.index.as_retriever(similarity_top_k=3)
            top_nodes = retriever.retrieve(query)

        if top_nodes:
            return top_nodes

        # Returns the top nodes or a "Not Found" message if no results are found.
        return {"Data": "Not Found"}
