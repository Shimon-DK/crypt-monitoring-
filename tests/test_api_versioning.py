import pytest
from django.urls import resolve, reverse
from rest_framework.settings import api_settings
from rest_framework.test import APIClient
from rest_framework.versioning import URLPathVersioning

TASK_ID = "11111111-1111-4111-8111-111111111111"
ROUTES = [
    ("api-root", "", {}),
    ("token_obtain_pair", "token/", {}),
    ("token_refresh", "token/refresh/", {}),
    ("snapshot-list", "snapshots/", {}),
    ("snapshot-detail", "snapshots/42/", {"pk": 42}),
    ("coin-history-list", "coins/", {}),
    ("watchlist-list", "watchlist/", {}),
    ("watchlist-detail", "watchlist/42/", {"pk": 42}),
    ("portfolio-list", "portfolio/", {}),
    ("portfolio-buy", "portfolio/buy/", {}),
    ("portfolio-sell", "portfolio/sell/", {}),
    ("portfolio-summary", "portfolio/summary/", {}),
    ("market-stats", "analytics/market-stats/", {}),
    ("top-movers", "analytics/top-movers/", {}),
    ("volume-leaders", "analytics/volume-leaders/", {}),
    ("snapshot-task-create", "tasks/snapshots/", {}),
    ("task-status", f"tasks/{TASK_ID}/", {"task_id": TASK_ID}),
    ("schema", "schema/", {}),
    ("swagger-ui", "docs/", {}),
]


def test_global_versioning_allows_only_v1():
    assert api_settings.DEFAULT_VERSIONING_CLASS is URLPathVersioning
    assert api_settings.DEFAULT_VERSION == "v1"
    assert api_settings.ALLOWED_VERSIONS == ("v1",)
    assert api_settings.VERSION_PARAM == "version"


def test_shared_api_url_resolves_version_and_route_parameters(api_url):
    assert api_url("coin-history-list") == "/api/v1/coins/"
    assert api_url("portfolio-list") == "/api/v1/portfolio/"
    assert api_url("portfolio-buy") == "/api/v1/portfolio/buy/"
    assert api_url("snapshot-detail", pk=42) == "/api/v1/snapshots/42/"
    assert api_url("task-status", task_id=TASK_ID) == f"/api/v1/tasks/{TASK_ID}/"


@pytest.mark.parametrize("name,suffix,kwargs", ROUTES)
def test_named_routes_reverse_and_resolve_with_v1(name, suffix, kwargs):
    url = reverse(name, kwargs={"version": "v1", **kwargs})

    assert url == f"/api/v1/{suffix}"
    match = resolve(url)
    assert match.view_name == name
    assert match.kwargs["version"] == "v1"


@pytest.mark.parametrize("method", ["get", "post", "head", "options"])
@pytest.mark.parametrize("name,suffix,kwargs", ROUTES)
@pytest.mark.django_db
def test_unversioned_routes_return_404_without_redirect(name, suffix, kwargs, method):
    response = getattr(APIClient(), method)(f"/api/{suffix}")

    assert response.status_code == 404
    assert "Location" not in response


@pytest.mark.parametrize("version", ["v0", "v2", "v01", "V1"])
@pytest.mark.parametrize("suffix", ["", "token/", "coins/", "schema/", "docs/"])
def test_unsupported_versions_return_404(version, suffix):
    assert APIClient().get(f"/api/{version}/{suffix}").status_code == 404


@pytest.mark.django_db
@pytest.mark.parametrize(
    "method,suffix,status",
    [
        ("get", "", 200),
        ("post", "token/", 400),
        ("post", "token/refresh/", 400),
        ("get", "snapshots/", 200),
        ("get", "coins/", 200),
        ("get", "watchlist/", 401),
        ("get", "portfolio/", 401),
        ("post", "portfolio/buy/", 401),
        ("post", "portfolio/sell/", 401),
        ("get", "portfolio/summary/", 401),
        ("get", "analytics/market-stats/", 200),
        ("get", "analytics/top-movers/", 200),
        ("get", "analytics/volume-leaders/", 200),
        ("post", "tasks/snapshots/", 401),
        ("get", f"tasks/{TASK_ID}/", 401),
        ("get", "schema/?format=json", 200),
        ("get", "docs/", 200),
    ],
)
def test_all_api_views_determine_request_version(method, suffix, status):
    response = getattr(APIClient(), method)(f"/api/v1/{suffix}")

    assert response.status_code == status
    request = getattr(response, "renderer_context")["request"]
    assert request.version == "v1"
    assert isinstance(request.versioning_scheme, URLPathVersioning)


@pytest.mark.django_db
def test_version_query_and_headers_do_not_override_url():
    response = APIClient().get(
        "/api/v1/coins/?version=v2",
        HTTP_ACCEPT="application/json; version=v2",
    )

    assert response.status_code == 200
    assert getattr(response, "renderer_context")["request"].version == "v1"
