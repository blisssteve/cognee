from .dataset_database_handler_interface import DatasetDatabaseHandlerInterface
from .supported_dataset_database_handlers import supported_dataset_database_handlers
from .use_dataset_database_handler import use_dataset_database_handler

# Community adapters can add dataset handlers (for example legacy FalkorDB rows
# use falkor_graph_local/falkor_vector_local). Importing here — after both
# supported_dataset_database_handlers and use_dataset_database_handler are bound
# on the package — avoids circular imports on direct submodule lookups while
# registering handlers before backend-access-control context resolution runs.
try:
    import cognee_community_hybrid_adapter_falkor.register  # type: ignore[import-not-found]
except Exception:  # noqa: BLE001, S110
    pass
