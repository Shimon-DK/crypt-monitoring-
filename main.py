from contextlib import closing, nullcontext

from cli import create_app
from settings import settings
from storage import SqliteStorage
from storage_factory import create_storage


def main() -> None:
    storage = create_storage(settings.storage)
    manager = (
        closing(storage) if isinstance(storage, SqliteStorage) else nullcontext(storage)
    )
    with manager:
        create_app(storage)()


if __name__ == "__main__":
    main()
