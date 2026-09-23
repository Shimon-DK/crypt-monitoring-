from settings import StorageType
from storage import BaseStorage, JsonStorage


def create_storage(storage_type: StorageType) -> BaseStorage:
    if storage_type is StorageType.JSON:
        return JsonStorage("crypto_snapshots.json")

    if storage_type is StorageType.SQLITE:
        raise NotImplementedError("SQLite storage будет реализован на следующем шаге")

    raise ValueError(f"Неподдерживаемый тип storage: {storage_type}")
