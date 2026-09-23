from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import requests
from typer.testing import CliRunner

import cli
from service import NoDataForAnalysisError
from storage import BaseStorage, JsonStorage, SqliteStorage


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def cli_dependencies():
    storage = Mock(spec=BaseStorage)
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
    results = Mock(name="results")
    service.run.return_value = results

    with (
        patch.dict(cli.PROVIDERS, providers, clear=True),
        patch("cli.ConsoleOutput", return_value=output) as console_output_factory,
        patch("cli.create_json_output", return_value=output) as json_output_factory,
        patch("cli.create_csv_output", return_value=output) as csv_output_factory,
        patch("cli.CryptoAnalysisService", return_value=service) as service_class,
    ):
        app = cli.create_app(storage)
        yield SimpleNamespace(
            app=app,
            storage=storage,
            provider=provider,
            provider_factory=provider_factory,
            providers=providers,
            output=output,
            service=service,
            results=results,
            service_class=service_class,
            output_factories={
                "cli.ConsoleOutput": console_output_factory,
                "cli.create_json_output": json_output_factory,
                "cli.create_csv_output": csv_output_factory,
            },
        )


@pytest.fixture
def sqlite_cli_dependencies(sqlite_connection):
    storage = SqliteStorage(sqlite_connection)
    provider_factory = Mock(name="provider_factory")
    with (
        patch.dict(cli.PROVIDERS, {"coingecko": provider_factory}, clear=True),
        patch("cli.CryptoAnalysisService") as service_class,
    ):
        yield SimpleNamespace(
            app=cli.create_app(storage),
            storage=storage,
            provider_factory=provider_factory,
            service_class=service_class,
        )


def test_run_uses_selected_dependencies_and_passes_top(runner, cli_dependencies):
    calls = []
    cli_dependencies.storage.save.side_effect = lambda results: calls.append(
        "storage"
    )
    cli_dependencies.output.generate.side_effect = lambda results, top: calls.append(
        "output"
    )

    result = runner.invoke(
        cli_dependencies.app,
        ["--source", "coingecko", "--output", "json", "--top", "7"],
    )

    assert result.exit_code == 0
    cli_dependencies.provider_factory.assert_called_once_with()
    cli_dependencies.output_factories[
        "cli.create_json_output"
    ].assert_called_once_with()
    cli_dependencies.service_class.assert_called_once_with(
        provider=cli_dependencies.provider,
    )
    cli_dependencies.service.run.assert_called_once_with(7)
    cli_dependencies.storage.save.assert_called_once_with(cli_dependencies.results)
    cli_dependencies.output.generate.assert_called_once_with(
        cli_dependencies.results,
        7,
    )
    assert cli_dependencies.storage.save.call_args.args[0] is cli_dependencies.results
    assert cli_dependencies.output.generate.call_args.args[0] is cli_dependencies.results
    assert calls == ["storage", "output"]


@pytest.mark.parametrize("source", ["coingecko", "coinmarketcap"])
def test_run_selects_source(runner, cli_dependencies, source):
    providers = cli_dependencies.providers
    selected_provider = Mock(name=f"{source}_provider")
    providers[source].return_value = selected_provider

    result = runner.invoke(cli_dependencies.app, ["--source", source])

    assert result.exit_code == 0
    providers[source].assert_called_once_with()
    for other_source, factory in providers.items():
        if other_source != source:
            factory.assert_not_called()
    cli_dependencies.service_class.assert_called_once_with(
        provider=selected_provider,
    )
    cli_dependencies.service.run.assert_called_once_with(3)
    cli_dependencies.storage.save.assert_called_once_with(cli_dependencies.results)
    cli_dependencies.output.generate.assert_called_once_with(
        cli_dependencies.results,
        3,
    )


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

    result = runner.invoke(cli_dependencies.app, ["--output", output_name])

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
    )
    cli_dependencies.service.run.assert_called_once_with(3)
    cli_dependencies.storage.save.assert_called_once_with(cli_dependencies.results)
    cli_dependencies.output.generate.assert_called_once_with(
        cli_dependencies.results,
        3,
    )


def test_run_uses_default_top(runner, cli_dependencies):
    result = runner.invoke(cli_dependencies.app)

    assert result.exit_code == 0
    cli_dependencies.service.run.assert_called_once_with(3)
    cli_dependencies.storage.save.assert_called_once_with(cli_dependencies.results)
    cli_dependencies.output.generate.assert_called_once_with(
        cli_dependencies.results,
        3,
    )


def test_json_export_uses_separate_path_from_persistent_storage():
    persistent_storage = JsonStorage("crypto_snapshots.json")
    json_output = cli.create_json_output()

    assert json_output.storage.file_path == "crypto_report.json"
    assert json_output.storage.file_path != persistent_storage.file_path


@pytest.mark.parametrize(
    ("arguments", "message_fragment"),
    [
        (["--source", "unknown"], "source"),
        (["--output", "unknown"], "output"),
        (["--top", "0"], "top"),
        (["--top", "-1"], "top"),
    ],
)
def test_invalid_arguments_do_not_start_service(
    runner,
    cli_dependencies,
    arguments,
    message_fragment,
):
    result = runner.invoke(cli_dependencies.app, arguments)

    assert result.exit_code != 0
    assert message_fragment in result.output.lower()
    cli_dependencies.service_class.assert_not_called()
    cli_dependencies.storage.save.assert_not_called()


def test_request_exception_is_logged_and_shown_without_traceback(
    runner,
    cli_dependencies,
):
    cli_dependencies.service.run.side_effect = requests.exceptions.RequestException(
        "API unavailable"
    )

    with patch("cli.logger.exception") as log_exception:
        result = runner.invoke(cli_dependencies.app)

    assert result.exit_code == 1
    assert "Не удалось получить данные. Попробуйте позже." in result.output
    assert "Traceback" not in result.output
    assert not isinstance(result.exception, requests.exceptions.RequestException)
    cli_dependencies.storage.save.assert_not_called()
    cli_dependencies.output.generate.assert_not_called()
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
        result = runner.invoke(cli_dependencies.app)

    assert result.exit_code == 1
    assert "Источник не вернул данные для анализа." in result.output
    assert "Traceback" not in result.output
    assert not isinstance(result.exception, NoDataForAnalysisError)
    cli_dependencies.storage.save.assert_not_called()
    cli_dependencies.output.generate.assert_not_called()
    log_error.assert_called_once_with(
        "Источник %s не вернул данные для анализа",
        "coingecko",
    )


def test_coinmarketcap_without_api_key_does_not_start_service(runner, monkeypatch):
    monkeypatch.delenv("COINMARKETCAP_API_KEY", raising=False)
    storage = Mock(spec=BaseStorage)
    app = cli.create_app(storage)

    with (
        patch("cli.CoinMarketCapProvider") as provider_class,
        patch("cli.CryptoAnalysisService") as service_class,
    ):
        result = runner.invoke(app, ["--source", "coinmarketcap"])

    assert result.exit_code != 0
    assert "COINMARKETCAP_API_KEY" in result.output
    assert ".env" in result.output
    provider_class.assert_not_called()
    service_class.assert_not_called()
    storage.save.assert_not_called()


def test_coinmarketcap_provider_uses_api_key_from_environment(monkeypatch):
    monkeypatch.setenv("COINMARKETCAP_API_KEY", "test-api-key")

    with patch("cli.CoinMarketCapProvider") as provider_class:
        provider = cli.create_coinmarketcap_provider()

    provider_class.assert_called_once_with("test-api-key")
    assert provider is provider_class.return_value


def test_list_snapshots_shows_saved_ids_without_fetching_api(
    runner, sqlite_cli_dependencies, report_results
):
    deps = sqlite_cli_dependencies
    deps.storage.save(report_results)

    with patch.object(
        deps.storage, "list_snapshots", wraps=deps.storage.list_snapshots
    ) as list_method:
        result = runner.invoke(deps.app, ["list-snapshots"])

    assert result.exit_code == 0
    list_method.assert_called_once_with()
    snapshot = deps.storage.list_snapshots()[0]
    assert f"{snapshot['id']}  {snapshot['created_at']}" in result.output
    deps.provider_factory.assert_not_called()
    deps.service_class.assert_not_called()


def test_compare_snapshots_shows_sql_comparison_without_fetching_api(
    runner, sqlite_cli_dependencies, report_results
):
    deps = sqlite_cli_dependencies
    deps.storage.save(report_results)
    later_results = {
        **report_results,
        "generated_at": "2026-09-21 13:00:00",
        "coins": [
            {**coin, "price": coin["price"] + 5}
            for coin in report_results["coins"]
        ],
    }
    deps.storage.save(later_results)
    first, second = deps.storage.list_snapshots()

    with patch.object(
        deps.storage, "compare_snapshots", wraps=deps.storage.compare_snapshots
    ) as compare_method:
        result = runner.invoke(
            deps.app,
            ["compare-snapshots", str(first["id"]), str(second["id"])],
        )

    assert result.exit_code == 0
    compare_method.assert_called_once_with(first["id"], second["id"])
    assert "Биткоин (BTC)" in result.output
    assert "100.0" in result.output
    assert "105.0" in result.output
    assert "+5" in result.output
    deps.provider_factory.assert_not_called()
    deps.service_class.assert_not_called()


def test_compare_snapshots_shows_missing_prices_without_crashing(
    runner, sqlite_cli_dependencies, report_results
):
    deps = sqlite_cli_dependencies
    first = {
        **report_results,
        "coins": [report_results["coins"][0], report_results["coins"][1]],
    }
    second = {
        **report_results,
        "generated_at": "2026-09-21 13:00:00",
        "coins": [
            {**report_results["coins"][0], "price": 0.0},
            report_results["coins"][2],
        ],
    }
    deps.storage.save(first)
    deps.storage.save(second)
    first_id, second_id = [row["id"] for row in deps.storage.list_snapshots()]

    result = runner.invoke(
        deps.app, ["compare-snapshots", str(first_id), str(second_id)]
    )

    assert result.exit_code == 0
    assert "Биткоин (BTC): 100.0 → 0.0 (-100)" in result.output
    assert "Ethereum (ETH): 80.0 → нет данных (нет данных)" in result.output
    assert "Solana (SOL): нет данных → 60.0 (нет данных)" in result.output
    deps.provider_factory.assert_not_called()
    deps.service_class.assert_not_called()


@pytest.mark.parametrize(
    "command",
    [["list-snapshots"], ["compare-snapshots", "1", "2"]],
)
def test_sqlite_commands_reject_json_storage(runner, cli_dependencies, command):
    deps = cli_dependencies

    result = runner.invoke(deps.app, command)

    assert result.exit_code == 1
    assert "STORAGE=sqlite" in result.output
    deps.provider_factory.assert_not_called()
    deps.service_class.assert_not_called()
    deps.storage.save.assert_not_called()
