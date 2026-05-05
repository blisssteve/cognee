from cognee.modules.users.models.DatasetDatabase import DatasetDatabase


def get_vector_dataset_database_handler(dataset_database: DatasetDatabase) -> dict:
    from cognee.infrastructure.databases.dataset_database_handler.supported_dataset_database_handlers import (
        supported_dataset_database_handlers,
    )

    # Register optional community handlers before lookup. Importing these in
    # engine factories is too late for backend-access-control context setup,
    # because this function runs before vector/graph engines are constructed.
    try:
        import cognee_community_hybrid_adapter_falkor.register  # noqa: F401
    except Exception:
        pass

    handler = supported_dataset_database_handlers[dataset_database.vector_dataset_database_handler]
    return handler
