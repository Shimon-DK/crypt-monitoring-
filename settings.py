import os
from enum import Enum

from dotenv import load_dotenv

load_dotenv()


class StorageType(Enum):
    JSON = "json"
    SQLITE = "sqlite"


class Settings:
    @property
    def storage(self) -> StorageType:
        return StorageType(os.getenv("STORAGE", "json"))

    @property
    def coinmarketcap_api_key(self) -> str | None:
        return os.getenv("COINMARKETCAP_API_KEY")


settings = Settings()
