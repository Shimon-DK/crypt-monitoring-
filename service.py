from collection import CryptoCollection
from outputs import ReportOutput
from providers import CryptoDataSource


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
        collection = CryptoCollection(assets)

        self.output.generate(
            collection,
            top,
        )
