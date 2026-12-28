from decimal import Decimal

import pytest
from django.contrib import admin
from django.test import RequestFactory
from django.urls import reverse

from crypto.admin import BalanceAdmin, PortfolioAdmin
from crypto.models import Balance, Portfolio

pytestmark = pytest.mark.django_db


@pytest.fixture
def user(django_user_model):
    return django_user_model.objects.create_user(username="admin_portfolio_user")


def test_balance_admin_allows_creation_with_initial_amount(admin_client, user):
    response = admin_client.get(reverse("admin:crypto_balance_add"))
    assert response.status_code == 200

    response = admin_client.post(
        reverse("admin:crypto_balance_add"),
        {
            "user": str(user.pk),
            "amount": "123.450000000000000000000000000000",
            "_save": "Save",
        },
    )

    assert response.status_code == 302
    assert Balance.objects.get(user=user).amount == Decimal(
        "123.450000000000000000000000000000"
    )


def test_balance_admin_allows_view_but_blocks_existing_balance_mutations(
    admin_client, user
):
    balance = Balance.objects.create(user=user, amount=Decimal("50"))
    change_url = reverse("admin:crypto_balance_change", args=[balance.pk])
    delete_url = reverse("admin:crypto_balance_delete", args=[balance.pk])

    assert (
        admin_client.get(reverse("admin:crypto_balance_changelist")).status_code == 200
    )
    assert admin_client.get(change_url).status_code == 200
    assert admin_client.post(change_url, {"amount": "1"}).status_code == 403
    assert admin_client.post(delete_url, {"post": "yes"}).status_code == 403

    balance.refresh_from_db()
    assert balance.amount == Decimal("50")
    assert Balance.objects.filter(pk=balance.pk).exists()


def test_balance_admin_disables_bulk_deletion(admin_client, user):
    balance = Balance.objects.create(user=user, amount=Decimal("75"))
    model_admin = admin.site._registry[Balance]
    assert type(model_admin) is BalanceAdmin
    assert model_admin.actions is None
    assert not model_admin.get_actions(RequestFactory().get("/"))

    response = admin_client.post(
        reverse("admin:crypto_balance_changelist"),
        {
            "action": "delete_selected",
            "_selected_action": [str(balance.pk)],
            "post": "yes",
        },
    )

    assert response.status_code == 200
    assert Balance.objects.filter(pk=balance.pk).exists()


def test_portfolio_admin_is_read_only(admin_client, user):
    position = Portfolio.objects.create(
        user=user,
        symbol="BTC",
        amount=Decimal("1.25"),
        buy_price=Decimal("100"),
    )
    add_url = reverse("admin:crypto_portfolio_add")
    change_url = reverse("admin:crypto_portfolio_change", args=[position.pk])
    delete_url = reverse("admin:crypto_portfolio_delete", args=[position.pk])

    assert (
        admin_client.get(reverse("admin:crypto_portfolio_changelist")).status_code
        == 200
    )
    assert admin_client.get(add_url).status_code == 403
    assert admin_client.get(change_url).status_code == 200
    assert admin_client.post(change_url, {"amount": "2"}).status_code == 403
    assert admin_client.post(delete_url, {"post": "yes"}).status_code == 403

    position.refresh_from_db()
    assert position.amount == Decimal("1.25")
    assert Portfolio.objects.filter(pk=position.pk).exists()


def test_portfolio_admin_disables_all_actions():
    model_admin = admin.site._registry[Portfolio]
    assert type(model_admin) is PortfolioAdmin
    assert model_admin.actions is None
