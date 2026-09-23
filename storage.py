import json
from abc import ABC, abstractmethod


class BaseStorage(ABC):
    @abstractmethod
    def save(self, results: dict) -> None:
        pass


class JsonStorage(BaseStorage):
    def __init__(self, file_path: str):
        self.file_path = file_path

    def save(self, results: dict) -> None:
        with open(
            self.file_path,
            "w",
            encoding="utf-8",
        ) as file:
            json.dump(
                results,
                file,
                indent=4,
                ensure_ascii=False,
            )
