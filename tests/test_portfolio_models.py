from decimal import Decimal

import pytest
from django.db import IntegrityError, connection, models, transaction
from django.utils import timezone

from crypto.models import SYMBOL_MAX_LENGTH, Balance, Portfolio

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def require_postgresql():
    assert connection.vendor == "postgresql"


@pytest.fixture
def user(django_user_model):
    return django_user_model.objects.create_user(username="portfolio_user")


@pytest.fixture
def other_user(django_user_model):
    return django_user_model.objects.create_user(username="portfolio_other_user")


def test_balance_creation_default_and_decimal_round_trip(user):
    balance = Balance.objects.create(user=user)
    balance.refresh_from_db()

    assert balance.amount == Decimal("0")
    assert balance.user == user
    assert Balance._meta.get_field("amount").max_digits == 60
    assert Balance._meta.get_field("amount").decimal_places == 30

    precise_amount = Decimal("9876543210.123456789012345678901234567890")
    balance.amount = precise_amount
    balance.save(update_fields=["amount"])
    balance.refresh_from_db()

    assert balance.amount == precise_amount


def test_balance_is_unique_per_user(user):
    original = Balance.objects.create(user=user)

    with pytest.raises(IntegrityError), transaction.atomic():
        Balance.objects.create(user=user)

    assert list(Balance.objects.filter(user=user)) == [original]


def test_balance_does_not_get_created_automatically(django_user_model):
    user = django_user_model.objects.create_user(username="without_balance")

    assert not Balance.objects.filter(user=user).exists()


def test_balance_belongs_to_user_and_has_one_to_one_relation(user):
    balance = Balance.objects.create(user=user, amount=Decimal("12.5"))

    assert user.balance == balance
    assert Balance._meta.get_field("user").remote_field.related_name == "balance"


def test_portfolio_creation_and_decimal_round_trip(user):
    amount = Decimal("123456789012.123456789012345678")
    buy_price = Decimal("123456789012345678.123456789012")
    position = Portfolio.objects.create(
        user=user,
        symbol="BTC",
        amount=amount,
        buy_price=buy_price,
    )
    position.refresh_from_db()

    assert position.user == user
    assert position.symbol == "BTC"
    assert position.amount == amount
    assert position.buy_price == buy_price
    assert position.bought_at <= timezone.now()
    assert Portfolio._meta.get_field("symbol").max_length == SYMBOL_MAX_LENGTH
    assert Portfolio._meta.get_field("amount").max_digits == 30
    assert Portfolio._meta.get_field("amount").decimal_places == 18
    assert Portfolio._meta.get_field("buy_price").max_digits == 30
    assert Portfolio._meta.get_field("buy_price").decimal_places == 12


def test_portfolio_positions_are_scoped_by_user_and_allow_repeated_symbol(
    user, other_user
):
    first = Portfolio.objects.create(
        user=user,
        symbol="BTC",
        amount=Decimal("1"),
        buy_price=Decimal("10"),
    )
    second = Portfolio.objects.create(
        user=user,
        symbol="BTC",
        amount=Decimal("2"),
        buy_price=Decimal("20"),
    )
    other = Portfolio.objects.create(
        user=other_user,
        symbol="BTC",
        amount=Decimal("3"),
        buy_price=Decimal("30"),
    )

    assert first.pk != second.pk
    assert set(user.portfolio_positions.values_list("pk", flat=True)) == {
        first.pk,
        second.pk,
    }
    assert list(other_user.portfolio_positions.values_list("pk", flat=True)) == [
        other.pk
    ]


@pytest.mark.parametrize(
    ("field", "value", "constraint"),
    [
        ("amount", Decimal("0"), "crypto_portfolio_amount_positive"),
        ("amount", Decimal("-1"), "crypto_portfolio_amount_positive"),
        ("buy_price", Decimal("0"), "crypto_portfolio_buy_price_positive"),
        ("buy_price", Decimal("-1"), "crypto_portfolio_buy_price_positive"),
        ("symbol", "", "crypto_portfolio_symbol_nonempty"),
        ("symbol", "btc", "crypto_portfolio_symbol_uppercase"),
    ],
)
def test_portfolio_database_constraints_reject_invalid_values(
    user, field, value, constraint
):
    values = {
        "user": user,
        "symbol": "BTC",
        "amount": Decimal("1"),
        "buy_price": Decimal("1"),
    }
    values[field] = value

    with pytest.raises(IntegrityError) as error, transaction.atomic():
        Portfolio.objects.create(**values)

    cause = error.value.__cause__
    assert cause is not None
    assert getattr(getattr(cause, "diag", None), "constraint_name", None) == constraint


@pytest.mark.parametrize("amount", [Decimal("-0.01"), Decimal("-1")])
def test_balance_database_constraint_rejects_negative_amount(user, amount):
    with pytest.raises(IntegrityError) as error, transaction.atomic():
        Balance.objects.create(user=user, amount=amount)

    cause = error.value.__cause__
    assert cause is not None
    assert (
        getattr(getattr(cause, "diag", None), "constraint_name", None)
        == "crypto_balance_amount_nonnegative"
    )


def test_deleting_user_cascades_only_own_balance_and_positions(user, other_user):
    own_balance = Balance.objects.create(user=user)
    own_position = Portfolio.objects.create(
        user=user,
        symbol="BTC",
        amount=Decimal("1"),
        buy_price=Decimal("10"),
    )
    retained_balance = Balance.objects.create(user=other_user)
    retained_position = Portfolio.objects.create(
        user=other_user,
        symbol="BTC",
        amount=Decimal("2"),
        buy_price=Decimal("20"),
    )

    user.delete()

    assert not Balance.objects.filter(pk=own_balance.pk).exists()
    assert not Portfolio.objects.filter(pk=own_position.pk).exists()
    assert Balance.objects.get(pk=retained_balance.pk).user == other_user
    assert Portfolio.objects.get(pk=retained_position.pk).user == other_user


def test_models_are_independent_of_existing_models():
    assert {field.name for field in Balance._meta.fields} == {
        "id",
        "user",
        "amount",
    }
    assert {field.name for field in Portfolio._meta.fields} == {
        "id",
        "user",
        "symbol",
        "amount",
        "buy_price",
        "bought_at",
    }
    assert isinstance(Balance._meta.pk, models.BigAutoField)
    assert isinstance(Portfolio._meta.pk, models.BigAutoField)
