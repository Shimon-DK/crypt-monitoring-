from unittest.mock import Mock

import pytest
import requests

from collection import CryptoCollection
from outputs import ReportOutput
from providers import CryptoDataSource
from service import CryptoAnalysisService, NoDataForAnalysisError


def test_service_passes_provider_assets_to_output(assets):
    provider = Mock(spec=CryptoDataSource)
    output = Mock(spec=ReportOutput)
    provider.get_assets.return_value = assets
    service = CryptoAnalysisService(provider=provider, output=output)

    service.run(top=2)

    provider.get_assets.assert_called_once_with()
    output.generate.assert_called_once()
    generated_collection, generated_top = output.generate.call_args.args
    assert isinstance(generated_collection, CryptoCollection)
    assert generated_collection.assets is assets
    assert generated_top == 2


def test_service_raises_when_provider_returns_no_assets():
    provider = Mock(spec=CryptoDataSource)
    output = Mock(spec=ReportOutput)
    provider.get_assets.return_value = []
    service = CryptoAnalysisService(provider=provider, output=output)

    with pytest.raises(NoDataForAnalysisError):
        service.run(top=3)

    provider.get_assets.assert_called_once_with()
    output.generate.assert_not_called()


def test_service_propagates_provider_request_exception():
    provider = Mock(spec=CryptoDataSource)
    output = Mock(spec=ReportOutput)
    request_error = requests.exceptions.RequestException("API unavailable")
    provider.get_assets.side_effect = request_error
    service = CryptoAnalysisService(provider=provider, output=output)

    with pytest.raises(requests.exceptions.RequestException) as raised:
        service.run(top=3)

    assert raised.value is request_error
    provider.get_assets.assert_called_once_with()
    output.generate.assert_not_called()
