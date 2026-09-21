from unittest.mock import Mock, patch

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
    def fetch_assets():
        return []

    wrapped = retry()(fetch_assets)

    assert wrapped.__name__ == "fetch_assets"
