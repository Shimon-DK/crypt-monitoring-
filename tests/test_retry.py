from inspect import signature, unwrap
from unittest.mock import Mock, call, patch

import pytest
import requests

from providers import retry


def test_retry_returns_result_on_first_attempt():
    operation = Mock(return_value="success")

    @retry()
    def execute():
        return operation()

    with patch("providers.time.sleep") as mock_sleep:
        result = execute()

    assert result == "success"
    operation.assert_called_once_with()
    mock_sleep.assert_not_called()


def test_retry_succeeds_after_two_errors():
    error = requests.exceptions.RequestException("temporary failure")
    operation = Mock(side_effect=[error, error, "success"])

    @retry()
    def execute():
        return operation()

    with patch("providers.time.sleep") as mock_sleep:
        result = execute()

    assert result == "success"
    assert operation.call_count == 3
    assert mock_sleep.call_count == 2


def test_retry_reraises_after_all_attempts_fail():
    error = requests.exceptions.RequestException("persistent failure")
    operation = Mock(side_effect=error)

    @retry()
    def execute():
        return operation()

    with (
        patch("providers.time.sleep") as mock_sleep,
        pytest.raises(requests.exceptions.RequestException) as raised,
    ):
        execute()

    assert raised.value is error
    assert operation.call_count == 3
    assert mock_sleep.call_count == 2


def test_retry_does_not_catch_unconfigured_exception():
    operation = Mock(side_effect=ValueError("invalid value"))

    @retry()
    def execute():
        return operation()

    with (
        patch("providers.time.sleep") as mock_sleep,
        pytest.raises(ValueError),
    ):
        execute()

    operation.assert_called_once_with()
    mock_sleep.assert_not_called()


def test_retry_uses_custom_attempts_and_delay():
    error = requests.exceptions.RequestException("persistent failure")
    operation = Mock(side_effect=error)

    @retry(attempts=2, delay=0.25)
    def execute():
        return operation()

    with (
        patch("providers.time.sleep") as mock_sleep,
        pytest.raises(requests.exceptions.RequestException),
    ):
        execute()

    assert operation.call_count == 2
    mock_sleep.assert_called_once_with(0.25)


def test_retry_preserves_wrapped_function_name():
    def fetch_assets(symbol: str, *, limit: int) -> tuple[str, int]:
        """Возвращает переданные параметры запроса."""
        return symbol, limit

    wrapped = retry()(fetch_assets)

    assert wrapped.__name__ == "fetch_assets"
    assert wrapped.__doc__ == fetch_assets.__doc__
    assert wrapped.__annotations__ == fetch_assets.__annotations__
    assert signature(wrapped) == signature(fetch_assets)
    assert unwrap(wrapped) is fetch_assets
    assert wrapped("BTC", limit=2) == ("BTC", 2)


@pytest.mark.parametrize("attempts", [-2, -1, 0])
def test_retry_without_positive_attempts_does_not_call_operation(attempts: int):
    operation = Mock()

    @retry(attempts=attempts)
    def execute() -> None:
        operation()

    with patch("providers.time.sleep") as mock_sleep:
        assert execute() is None

    operation.assert_not_called()
    mock_sleep.assert_not_called()


@pytest.mark.parametrize("attempts", [None, 0.0, -1.0, "2"])
def test_retry_rejects_invalid_attempts_before_operation(attempts: object):
    operation = Mock()

    # Проверяем прежнее отклонение аргументов неподходящего типа в range().
    @retry(attempts=attempts)  # type: ignore[arg-type]
    def execute() -> None:
        operation()

    with (
        patch("providers.time.sleep") as mock_sleep,
        pytest.raises(TypeError),
    ):
        execute()

    operation.assert_not_called()
    mock_sleep.assert_not_called()


@pytest.mark.parametrize("attempts", [False, True])
def test_retry_preserves_boolean_attempts(attempts: bool):
    operation = Mock()

    @retry(attempts=attempts)
    def execute() -> str:
        operation()
        return "success"

    with patch("providers.time.sleep") as mock_sleep:
        assert execute() == ("success" if attempts else None)

    assert operation.call_count == int(attempts)
    mock_sleep.assert_not_called()


def test_retry_single_attempt_returns_result_without_sleep():
    operation = Mock()

    @retry(attempts=1)
    def execute() -> str:
        operation()
        return "success"

    with patch("providers.time.sleep") as mock_sleep:
        assert execute() == "success"

    operation.assert_called_once_with()
    mock_sleep.assert_not_called()


def test_retry_preserves_none_result_without_repeating_operation():
    operation = Mock()

    @retry()
    def execute() -> None:
        operation()

    with patch("providers.time.sleep") as mock_sleep:
        assert execute() is None

    operation.assert_called_once_with()
    mock_sleep.assert_not_called()


def test_retry_single_attempt_reraises_without_sleep():
    error = requests.exceptions.RequestException("persistent failure")
    operation = Mock(side_effect=error)

    @retry(attempts=1)
    def execute() -> None:
        operation()

    with (
        patch("providers.time.sleep") as mock_sleep,
        pytest.raises(requests.exceptions.RequestException) as raised,
    ):
        execute()

    assert raised.value is error
    operation.assert_called_once_with()
    mock_sleep.assert_not_called()


def test_retry_succeeds_on_last_custom_attempt():
    operation = Mock(side_effect=[ValueError("temporary failure"), None])

    @retry(attempts=2, delay=0.25, exceptions=(ValueError,))
    def execute() -> str:
        operation()
        return "success"

    with patch("providers.time.sleep") as mock_sleep:
        assert execute() == "success"

    assert operation.call_count == 2
    mock_sleep.assert_called_once_with(0.25)


def test_retry_reraises_last_custom_exception():
    first_error = ValueError("first failure")
    last_error = ValueError("last failure")
    operation = Mock(side_effect=[first_error, last_error])

    @retry(attempts=2, exceptions=(ValueError,))
    def execute() -> None:
        operation()

    with (
        patch("providers.time.sleep") as mock_sleep,
        pytest.raises(ValueError) as raised,
    ):
        execute()

    assert raised.value is last_error
    assert operation.call_count == 2
    mock_sleep.assert_called_once_with(2)


def test_retry_invalid_exception_class_is_checked_on_last_attempt():
    error = requests.exceptions.RequestException("Ошибка запроса")
    operation = Mock(side_effect=error)

    # Намеренно передаем неверный класс для проверки прежней ошибки except.
    @retry(attempts=1, exceptions=(42,))  # type: ignore[arg-type]
    def execute() -> None:
        operation()

    with (
        patch("providers.time.sleep") as mock_sleep,
        pytest.raises(TypeError),
    ):
        execute()

    operation.assert_called_once_with()
    mock_sleep.assert_not_called()


def test_retry_preserves_overridden_attempts_arithmetic():
    class AttemptCount(int):
        def __sub__(self, other: int) -> int:
            return 999

    operation = Mock(side_effect=requests.exceptions.RequestException("Ошибка запроса"))

    @retry(attempts=AttemptCount(2), delay=0.25)
    def execute() -> None:
        operation()

    with patch("providers.time.sleep") as mock_sleep:
        assert execute() is None

    assert operation.call_count == 2
    assert mock_sleep.call_args_list == [call(0.25), call(0.25)]
