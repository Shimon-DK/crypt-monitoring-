import pytest

from collection import CryptoCollection


@pytest.mark.parametrize(
    ("method_name", "expected_symbols"),
    [
        ("top_gainers", ["BTC", "SOL", "ETH"]),
        ("top_losers", ["DOGE", "ETH", "SOL"]),
    ],
)
def test_top_assets_are_ordered(collection, method_name, expected_symbols):
    result = getattr(collection, method_name)(3)

    assert [asset.symbol for asset in result] == expected_symbols


@pytest.mark.parametrize(
    ("method_name", "expected_symbol"),
    [
        ("top_gainers", "BTC"),
        ("top_losers", "DOGE"),
    ],
)
def test_top_assets_support_limit_one(collection, method_name, expected_symbol):
    result = getattr(collection, method_name)(1)

    assert [asset.symbol for asset in result] == [expected_symbol]


@pytest.mark.parametrize(
    ("method_name", "expected_symbols"),
    [
        ("top_gainers", ["BTC", "SOL", "ETH", "DOGE"]),
        ("top_losers", ["DOGE", "ETH", "SOL", "BTC"]),
    ],
)
def test_limit_larger_than_collection_returns_all_assets(
    collection,
    method_name,
    expected_symbols,
):
    result = getattr(collection, method_name)(100)

    assert [asset.symbol for asset in result] == expected_symbols


def test_sorting_does_not_change_original_assets(collection, assets):
    original_order = list(assets)

    collection.top_gainers()
    collection.top_losers()

    assert assets == original_order


def test_highest_volume(collection):
    assert collection.highest_volume().symbol == "ETH"


def test_total_market_cap(collection):
    assert collection.total_market_cap() == 25_000


def test_collection_is_iterable(collection, assets):
    assert list(collection) == assets


def test_collection_supports_integer_index(collection, assets):
    assert collection[0] is assets[0]


def test_collection_supports_slices(collection, assets):
    assert collection[1:3] == assets[1:3]


def test_collection_supports_symbol_lookup(collection):
    assert collection["BTC"].name == "Bitcoin"


@pytest.mark.parametrize("symbol", ["UNKNOWN", "btc"])
def test_collection_raises_key_error_for_unknown_symbol(collection, symbol):
    with pytest.raises(KeyError, match=symbol):
        collection[symbol]


@pytest.mark.parametrize("method_name", ["top_gainers", "top_losers"])
@pytest.mark.parametrize("limit", [0, -1, -10])
def test_top_assets_reject_invalid_limits(collection, method_name, limit):
    with pytest.raises(ValueError):
        getattr(collection, method_name)(limit)


@pytest.mark.parametrize("method_name", ["top_gainers", "top_losers"])
def test_top_assets_return_empty_list_for_empty_collection(method_name):
    collection = CryptoCollection([])

    assert getattr(collection, method_name)() == []


def test_empty_collection_has_zero_total_market_cap():
    assert CryptoCollection([]).total_market_cap() == 0


def test_highest_volume_raises_for_empty_collection():
    with pytest.raises(ValueError):
        CryptoCollection([]).highest_volume()
