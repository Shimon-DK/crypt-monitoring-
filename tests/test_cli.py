from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import requests
from typer.testing import CliRunner

import cli
from service import NoDataForAnalysisError


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def cli_dependencies():
    provider = Mock(name="provider")
    provider_factory = Mock(return_value=provider)
    providers = {
        "coingecko": provider_factory,
        "coinmarketcap": Mock(
            name="coinmarketcap_factory",
            return_value=Mock(name="coinmarketcap_provider"),
        ),
    }
    output = Mock(name="output")
    service = Mock(name="service")

    with (
        patch.dict(cli.PROVIDERS, providers, clear=True),
        patch("cli.ConsoleOutput", return_value=output) as console_output_factory,
        patch("cli.create_json_output", return_value=output) as json_output_factory,
        patch("cli.create_csv_output", return_value=output) as csv_output_factory,
        patch("cli.CryptoAnalysisService", return_value=service) as service_class,
    ):
        yield SimpleNamespace(
            provider=provider,
            provider_factory=provider_factory,
            providers=providers,
            output=output,
            service=service,
            service_class=service_class,
            output_factories={
                "cli.ConsoleOutput": console_output_factory,
                "cli.create_json_output": json_output_factory,
                "cli.create_csv_output": csv_output_factory,
            },
        )


def test_run_uses_selected_dependencies_and_passes_top(runner, cli_dependencies):
    result = runner.invoke(
        cli.app,
        ["--source", "coingecko", "--output", "json", "--top", "7"],
    )

    assert result.exit_code == 0
    cli_dependencies.provider_factory.assert_called_once_with()
    cli_dependencies.output_factories[
        "cli.create_json_output"
    ].assert_called_once_with()
    cli_dependencies.service_class.assert_called_once_with(
        provider=cli_dependencies.provider,
        output=cli_dependencies.output,
    )
    cli_dependencies.service.run.assert_called_once_with(7)


@pytest.mark.parametrize("source", ["coingecko", "coinmarketcap"])
def test_run_selects_source(runner, cli_dependencies, source):
    providers = cli_dependencies.providers
    selected_provider = Mock(name=f"{source}_provider")
    providers[source].return_value = selected_provider

    result = runner.invoke(cli.app, ["--source", source])

    assert result.exit_code == 0
    providers[source].assert_called_once_with()
    for other_source, factory in providers.items():
        if other_source != source:
            factory.assert_not_called()
    cli_dependencies.service_class.assert_called_once_with(
        provider=selected_provider,
        output=cli_dependencies.output,
    )
    cli_dependencies.service.run.assert_called_once_with(3)


@pytest.mark.parametrize(
    ("output_name", "factory_target", "receives_console"),
    [
        ("console", "cli.ConsoleOutput", True),
        ("json", "cli.create_json_output", False),
        ("csv", "cli.create_csv_output", False),
    ],
)
def test_run_selects_output(
    runner,
    cli_dependencies,
    output_name,
    factory_target,
    receives_console,
):
    output_factory = cli_dependencies.output_factories[factory_target]

    result = runner.invoke(cli.app, ["--output", output_name])

    assert result.exit_code == 0
    if receives_console:
        output_factory.assert_called_once()
        assert isinstance(output_factory.call_args.args[0], cli.Console)
    else:
        output_factory.assert_called_once_with()
    for other_target, factory in cli_dependencies.output_factories.items():
        if other_target != factory_target:
            factory.assert_not_called()
    cli_dependencies.service_class.assert_called_once_with(
        provider=cli_dependencies.provider,
        output=cli_dependencies.output,
    )
    cli_dependencies.service.run.assert_called_once_with(3)


def test_run_uses_default_top(runner, cli_dependencies):
    result = runner.invoke(cli.app)

    assert result.exit_code == 0
    cli_dependencies.service.run.assert_called_once_with(3)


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


def test_request_exception_is_logged_and_shown_without_traceback(
    runner,
    cli_dependencies,
):
    cli_dependencies.service.run.side_effect = requests.exceptions.RequestException(
        "API unavailable"
    )

    with patch("cli.logger.exception") as log_exception:
        result = runner.invoke(cli.app)

    assert result.exit_code == 1
    assert "Не удалось получить данные. Попробуйте позже." in result.output
    assert "Traceback" not in result.output
    assert not isinstance(result.exception, requests.exceptions.RequestException)
    log_exception.assert_called_once_with(
        "Не удалось получить данные из источника %s",
        "coingecko",
    )


def test_no_data_error_is_logged_and_shown_without_traceback(
    runner,
    cli_dependencies,
):
    cli_dependencies.service.run.side_effect = NoDataForAnalysisError

    with patch("cli.logger.error") as log_error:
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
