"""Example: Running Cognee fully locally using Ollama.

Demonstrates local graph extraction and search using a recommended Ollama setup:
- LLM Provider: Ollama (Llama 3.1 8B)
- Embeddings: Ollama (nomic-embed-text)
- Local embedded database stack (Ladybug, LanceDB, SQLite)

Requires `ollama serve` running and the following models pulled locally:
- `ollama pull llama3.1:8b`
- `ollama pull nomic-embed-text`
"""

import os
import asyncio
import tempfile
from pathlib import Path

# Setup temp directory to keep this example self-contained
_DATA_DIR = tempfile.mkdtemp(prefix="cognee_ollama_example_")
os.environ["ENABLE_BACKEND_ACCESS_CONTROL"] = "false"
os.environ["CACHING"] = "false"

# Configure Ollama environment settings
os.environ["LLM_PROVIDER"] = "ollama"
os.environ["LLM_MODEL"] = "llama3.1:8b"
os.environ["LLM_ENDPOINT"] = "http://localhost:11434/v1"
os.environ["LLM_API_KEY"] = "ollama"
os.environ["LLM_TEMPERATURE"] = "0.0"

os.environ["EMBEDDING_PROVIDER"] = "ollama"
os.environ["EMBEDDING_MODEL"] = "nomic-embed-text"
os.environ["EMBEDDING_ENDPOINT"] = "http://localhost:11434/api/embed"
os.environ["EMBEDDING_DIMENSIONS"] = "768"
os.environ["HUGGINGFACE_TOKENIZER"] = "nomic-ai/nomic-embed-text-v1.5"

import cognee  # noqa: E402
from cognee.context_global_variables import graph_db_config, vector_db_config  # noqa: E402
from cognee.infrastructure.databases.graph.get_graph_engine import (  # noqa: E402
    _create_graph_engine,
)
from cognee.infrastructure.databases.relational import get_relational_config  # noqa: E402
from cognee.infrastructure.databases.relational.create_relational_engine import (  # noqa: E402
    create_relational_engine,
)
from cognee.infrastructure.databases.vector.create_vector_engine import (  # noqa: E402
    _create_vector_engine,
)
from cognee.infrastructure.databases.vector.config import get_vectordb_config  # noqa: E402
from cognee.infrastructure.databases.graph.config import get_graph_config  # noqa: E402
from cognee.modules.search.types import SearchType  # noqa: E402
from cognee.infrastructure.llm.config import get_llm_config  # noqa: E402

# Force local embedded stack configuration
getattr(_create_graph_engine, "cache_clear")()
getattr(_create_vector_engine, "cache_clear")()
create_relational_engine.cache_clear()
graph_db_config.set(None)
vector_db_config.set(None)
cognee.config.set_graph_database_provider("kuzu")
cognee.config.set_vector_db_config(
    {
        "vector_db_provider": "lancedb",
        "vector_dataset_database_handler": "lancedb",
    }
)
cognee.config.set_relational_db_config({"db_provider": "sqlite"})
cognee.config.set_migration_db_config({"migration_db_provider": "sqlite"})
cognee.config.data_root_directory(str(Path(_DATA_DIR) / "data"))
cognee.config.system_root_directory(str(Path(_DATA_DIR) / "system"))
cognee.config.set_vector_db_url(str(Path(_DATA_DIR) / "system" / "databases" / "cognee.lancedb"))


def assert_isolated_storage() -> None:
    """Fail closed before either prune call if this example is not fully local."""
    providers = {
        "relational": get_relational_config().db_provider,
        "graph": get_graph_config().graph_database_provider,
        "vector": get_vectordb_config().vector_db_provider,
    }
    expected = {"relational": "sqlite", "graph": "kuzu", "vector": "lancedb"}
    if providers != expected:
        raise RuntimeError(
            "Refusing to prune because local_ollama_example storage is not isolated: "
            f"expected {expected}, got {providers}"
        )


SAMPLE_TEXT = """\
Cognee is an open-source library that helps developers turn documents into AI memory.
It builds semantic graphs, indexes entities, and stores vectors to enable structured retrieval.
Cognee supports local execution via Ollama as well as hosted cloud providers.
"""


def banner(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


async def main() -> None:
    # Start from a clean slate in isolated directory
    assert_isolated_storage()
    await cognee.prune.prune_data()
    # The example does not own the process-wide session cache. Never prune it here:
    # CACHE_ROOT_DIRECTORY / CACHE_BACKEND may still point at a live deployment.
    await cognee.prune.prune_system(metadata=True, cache=False)

    banner("LOCAL PIPELINE: ADD & COGNIFY USING OLLAMA")
    llm_config = get_llm_config()
    print(f"Using LLM: {llm_config.llm_model}")
    print(f"Using Embeddings: {os.environ.get('EMBEDDING_MODEL')}")

    # Add sample text to dataset
    await cognee.add(SAMPLE_TEXT, dataset_name="ollama_local_demo")

    # Process dataset (this will trigger warning if an unvalidated model is used)
    await cognee.cognify(datasets=["ollama_local_demo"])
    print("Local knowledge graph built successfully.")

    banner("LOCAL SEARCH")
    query = "What does Cognee help developers do?"
    results = await cognee.search(
        query_text=query,
        query_type=SearchType.GRAPH_COMPLETION,
        datasets=["ollama_local_demo"],
    )
    print(f"Query: {query}")
    print("Search Results:")
    print(results[0] if results else "<no results>")


if __name__ == "__main__":
    asyncio.run(main())
