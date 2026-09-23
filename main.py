from cli import create_app
from settings import settings
from storage_factory import create_storage

storage = create_storage(settings.storage)
app = create_app(storage)

if __name__ == "__main__":
    app()
