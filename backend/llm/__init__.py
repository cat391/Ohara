# Submodules are imported directly (e.g. `from llm.indexer import VectorIndexer`)
# so that using one doesn't load the others' heavy native deps (llama_cpp, torch).
