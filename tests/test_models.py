import pytest

from models import CryptoAsset


def test_crypto_asset_stores_fields():
    asset = CryptoAsset(
        name="Bitcoin",
        symbol="BTC",
        change_24h=3.25,
        total_volume=1_000,
        market_cap=10_000,
        price=100.0,
    )

    assert asset.name == "Bitcoin"
    assert asset.symbol == "BTC"
    assert asset.change_24h == 3.25
    assert asset.total_volume == 1_000
    assert asset.market_cap == 10_000
    assert asset.price == 100.0


def test_assets_with_equal_fields_are_equal(asset_factory):
    assert asset_factory() == asset_factory()


def test_crypto_asset_formats_as_string(asset_factory):
    asset = asset_factory(change_24h=3.256)

    assert str(asset) == "Bitcoin (BTC): 3.26%"


@pytest.mark.parametrize(
    ("left_change", "right_change", "expected_lt", "expected_gt"),
    [
        (-5.0, 2.0, True, False),
        (5.0, 2.0, False, True),
        (2.0, 2.0, False, False),
    ],
)
def test_crypto_asset_comparisons(
    asset_factory,
    left_change,
    right_change,
    expected_lt,
    expected_gt,
):
    left = asset_factory(change_24h=left_change)
    right = asset_factory(symbol="ETH", change_24h=right_change)

    assert (left < right) is expected_lt
    assert (left > right) is expected_gt


def test_negative_change_is_allowed(asset_factory):
    asset = asset_factory(change_24h=-12.5)

    assert asset.change_24h == -12.5


def test_zero_integer_price_is_allowed(asset_factory):
    asset = asset_factory(price=0)

    assert asset.price == 0


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("name", ""),
        ("name", "   "),
        ("symbol", ""),
        ("symbol", "   "),
    ],
)
def test_empty_text_fields_are_rejected(asset_factory, field_name, value):
    with pytest.raises(ValueError):
        asset_factory(**{field_name: value})


@pytest.mark.parametrize("field_name", ["name", "symbol"])
@pytest.mark.parametrize("value", [123, None])
def test_text_fields_reject_wrong_types(asset_factory, field_name, value):
    with pytest.raises(TypeError):
        asset_factory(**{field_name: value})


@pytest.mark.parametrize(
    "field_name", ["change_24h", "total_volume", "market_cap", "price"]
)
@pytest.mark.parametrize("invalid_value", ["100", True])
def test_numeric_fields_reject_wrong_types(asset_factory, field_name, invalid_value):
    with pytest.raises(TypeError):
        asset_factory(**{field_name: invalid_value})


@pytest.mark.parametrize("field_name", ["total_volume", "market_cap", "price"])
def test_non_negative_fields_reject_negative_values(asset_factory, field_name):
    with pytest.raises(ValueError):
        asset_factory(**{field_name: -1})


@pytest.mark.parametrize("missing_field", ["market_cap", "price"])
def test_missing_required_argument_is_rejected(missing_field):
    values = {
        "name": "Bitcoin",
        "symbol": "BTC",
        "change_24h": 1.0,
        "total_volume": 1_000,
        "market_cap": 10_000,
        "price": 100.0,
    }
    del values[missing_field]

    with pytest.raises(TypeError, match=missing_field):
        # Намеренно передаем неполный набор аргументов и проверяем runtime-ошибку.
        CryptoAsset(**values)  # type: ignore[arg-type]
