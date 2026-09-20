from unittest.mock import Mock, patch

import pytest
import requests
from typer.testing import CliRunner

import cli
from service import NoDataForAnalysisError


@pytest.fixture
def runner():
    return CliRunner()


def test_run_uses_selected_dependencies_and_passes_top(runner):
    provider = Mock(name="provider")
    provider_factory = Mock(return_value=provider)
    output = Mock(name="json_output")
    service = Mock(name="service")

    with (
        patch.dict(cli.PROVIDERS, {"coingecko": provider_factory}, clear=True),
        patch("cli.create_json_output", return_value=output) as output_factory,
        patch("cli.CryptoAnalysisService", return_value=service) as service_class,
    ):
        result = runner.invoke(
            cli.app,
            ["--source", "coingecko", "--output", "json", "--top", "7"],
        )

    assert result.exit_code == 0
    provider_factory.assert_called_once_with()
    output_factory.assert_called_once_with()
    service_class.assert_called_once_with(provider=provider, output=output)
    service.run.assert_called_once_with(7)


@pytest.mark.parametrize("source", ["coingecko", "coinmarketcap"])
def test_run_selects_source(runner, source):
    providers = {
        "coingecko": Mock(name="coingecko_factory"),
        "coinmarketcap": Mock(name="coinmarketcap_factory"),
    }
    selected_provider = Mock(name=f"{source}_provider")
    providers[source].return_value = selected_provider
    output = Mock(name="console_output")
    service = Mock(name="service")

    with (
        patch.dict(cli.PROVIDERS, providers, clear=True),
        patch("cli.ConsoleOutput", return_value=output),
        patch("cli.CryptoAnalysisService", return_value=service) as service_class,
    ):
        result = runner.invoke(cli.app, ["--source", source])

    assert result.exit_code == 0
    providers[source].assert_called_once_with()
    for other_source, factory in providers.items():
        if other_source != source:
            factory.assert_not_called()
    service_class.assert_called_once_with(provider=selected_provider, output=output)
    service.run.assert_called_once_with(3)


@pytest.mark.parametrize(
    ("output_name", "factory_target", "receives_console"),
    [
        ("console", "cli.ConsoleOutput", True),
        ("json", "cli.create_json_output", False),
        ("csv", "cli.create_csv_output", False),
    ],
)
def test_run_selects_output(runner, output_name, factory_target, receives_console):
    provider = Mock(name="provider")
    output = Mock(name=f"{output_name}_output")
    service = Mock(name="service")

    with (
        patch.dict(cli.PROVIDERS, {"coingecko": Mock(return_value=provider)}, clear=True),
        patch(factory_target, return_value=output) as output_factory,
        patch("cli.CryptoAnalysisService", return_value=service) as service_class,
    ):
        result = runner.invoke(cli.app, ["--output", output_name])

    assert result.exit_code == 0
    if receives_console:
        output_factory.assert_called_once()
        assert isinstance(output_factory.call_args.args[0], cli.Console)
    else:
        output_factory.assert_called_once_with()
    service_class.assert_called_once_with(provider=provider, output=output)
    service.run.assert_called_once_with(3)


def test_run_uses_default_top(runner):
    provider = Mock(name="provider")
    service = Mock(name="service")

    with (
        patch.dict(cli.PROVIDERS, {"coingecko": Mock(return_value=provider)}, clear=True),
        patch("cli.ConsoleOutput", return_value=Mock(name="console_output")),
        patch("cli.CryptoAnalysisService", return_value=service),
    ):
        result = runner.invoke(cli.app)

    assert result.exit_code == 0
    service.run.assert_called_once_with(3)


@pytest.mark.parametrize(
    ("arguments", "message_fragment"),
    [
        (["--source", "unknown"], "source"),
        (["--output", "unknown"], "output"),
        (["--top", "0"], "top"),
        (["--top", "-1"], "top"),
    ],
)
def test_invalid_arguments_do_not_start_service(runner, arguments, message_fragment):
    with patch("cli.CryptoAnalysisService") as service_class:
        result = runner.invoke(cli.app, arguments)

    assert result.exit_code != 0
    assert message_fragment in result.output.lower()
    service_class.assert_not_called()


def test_request_exception_is_logged_and_shown_without_traceback(runner):
    provider = Mock(name="provider")
    service = Mock(name="service")
    service.run.side_effect = requests.exceptions.RequestException("API unavailable")

    with (
        patch.dict(cli.PROVIDERS, {"coingecko": Mock(return_value=provider)}, clear=True),
        patch("cli.ConsoleOutput", return_value=Mock(name="console_output")),
        patch("cli.CryptoAnalysisService", return_value=service),
        patch("cli.logger.exception") as log_exception,
    ):
        result = runner.invoke(cli.app)

    assert result.exit_code == 1
    assert "Не удалось получить данные. Попробуйте позже." in result.output
    assert "Traceback" not in result.output
    assert not isinstance(result.exception, requests.exceptions.RequestException)
    log_exception.assert_called_once_with(
        "Не удалось получить данные из источника %s",
        "coingecko",
    )


def test_no_data_error_is_logged_and_shown_without_traceback(runner):
    provider = Mock(name="provider")
    service = Mock(name="service")
    service.run.side_effect = NoDataForAnalysisError

    with (
        patch.dict(cli.PROVIDERS, {"coingecko": Mock(return_value=provider)}, clear=True),
        patch("cli.ConsoleOutput", return_value=Mock(name="console_output")),
        patch("cli.CryptoAnalysisService", return_value=service),
        patch("cli.logger.error") as log_error,
    ):
        result = runner.invoke(cli.app)

    assert result.exit_code == 1
    assert "Источник не вернул данные для анализа." in result.output
    assert "Traceback" not in result.output
    assert not isinstance(result.exception, NoDataForAnalysisError)
    log_error.assert_called_once_with(
        "Источник %s не вернул данные для анализа",
        "coingecko",
    )


def test_coinmarketcap_without_api_key_does_not_start_service(runner, monkeypatch):
    monkeypatch.delenv("COINMARKETCAP_API_KEY", raising=False)

    with (
        patch("cli.CoinMarketCapProvider") as provider_class,
        patch("cli.CryptoAnalysisService") as service_class,
    ):
        result = runner.invoke(cli.app, ["--source", "coinmarketcap"])

    assert result.exit_code != 0
    assert "COINMARKETCAP_API_KEY" in result.output
    assert ".env" in result.output
    provider_class.assert_not_called()
    service_class.assert_not_called()
