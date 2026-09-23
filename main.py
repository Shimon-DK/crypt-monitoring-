from cli import create_app
from storage import JsonStorage

storage = JsonStorage("crypto_snapshots.json")
app = create_app(storage)

if __name__ == "__main__":
    app()
