from collection import CryptoCollection
from outputs import ReportOutput
from providers import CryptoDataSource


class NoDataForAnalysisError(Exception):
    """Raised when the provider returns no assets to analyze."""


class CryptoAnalysisService:
    def __init__(
        self,
        provider: CryptoDataSource,
        output: ReportOutput,
    ):
        self.provider = provider
        self.output = output

    def run(self, top: int):
        assets = self.provider.get_assets()
        if not assets:
            raise NoDataForAnalysisError(
                "Провайдер не вернул монеты для анализа"
            )

        collection = CryptoCollection(assets)

        self.output.generate(
            collection,
            top,
        )
