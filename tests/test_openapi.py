import json
from copy import deepcopy
from io import StringIO
from unittest.mock import Mock

import pytest
from django.core.management import call_command
from drf_spectacular.validation import validate_schema
from openapi_schema_validator import OAS30ReadValidator, OAS30WriteValidator
from referencing import Registry
from rest_framework.test import APIClient


@pytest.fixture
def schema_document(monkeypatch, settings):
    settings.SECRET_KEY = "schema-test-secret-do-not-publish"
    settings.COINMARKETCAP_API_KEY = "schema-test-provider-key-do-not-publish"
    forbidden = Mock(
        side_effect=AssertionError("Документация не выполняет операции API")
    )
    monkeypatch.setattr("crypto.views.create_exchange_provider", forbidden)
    monkeypatch.setattr("crypto.views.collect_snapshot.apply_async", forbidden)
    monkeypatch.setattr("crypto.views.AsyncResult", forbidden)

    response = APIClient().get(
        "/api/v1/schema/", HTTP_ACCEPT="application/vnd.oai.openapi+json"
    )

    assert response.status_code == 200
    document = response.json()
    validate_schema(document)
    text = json.dumps(document)
    assert bool(settings.SECRET_KEY not in text)
    assert bool(settings.COINMARKETCAP_API_KEY not in text)
    forbidden.assert_not_called()
    return document


def component(document, schema):
    if "$ref" in schema:
        return document["components"]["schemas"][schema["$ref"].rsplit("/", 1)[-1]]
    return schema


def documented_examples(document):
    """Yield emitted examples with their schema and validation direction."""
    for path, operations in document["paths"].items():
        for method, operation in operations.items():
            request = operation.get("requestBody", {})
            containers = [("request", request)] + [
                (status, response)
                for status, response in operation["responses"].items()
            ]
            containers.extend(
                ("request", parameter) for parameter in operation.get("parameters", [])
            )
            for direction, container in containers:
                for media in container.get(
                    "content", {"parameter": container}
                ).values():
                    examples = list(media.get("examples", {}).values())
                    if "example" in media:
                        examples.append({"value": media["example"]})
                    for example in examples:
                        # Never retrieve externalValue or remote references.
                        assert "value" in example, (path, method, direction)
                        yield direction, media["schema"], example["value"]


def validate_documented_examples(document):
    # Root the resolver in the complete document for #/components/schemas refs.
    # An empty registry refuses external retrieval; tests never contact APIs.
    validators = {
        direction: cls(document, registry=Registry(), format_checker=cls.FORMAT_CHECKER)
        for direction, cls in (
            ("request", OAS30WriteValidator),
            ("response", OAS30ReadValidator),
        )
    }
    checked = {"request": 0, "response": 0}
    for direction, schema, value in documented_examples(document):
        direction = "request" if direction == "request" else "response"
        errors = list(validators[direction].evolve(schema=schema).iter_errors(value))
        assert not errors, (
            f"OpenAPI example does not match {direction} schema: {errors}"
        )
        checked[direction] += 1
    assert all(checked.values()), "Both request and response examples must be checked"


def test_all_published_examples_match_their_openapi_30_schemas(schema_document):
    validate_documented_examples(schema_document)


@pytest.mark.parametrize(
    "fault", ["request_type", "response_type", "required", "format"]
)
def test_example_validation_rejects_invalid_published_values(schema_document, fault):
    document = deepcopy(schema_document)
    if fault == "request_type":
        media = document["paths"]["/api/v1/tasks/snapshots/"]["post"]["requestBody"][
            "content"
        ]["application/json"]
        value = next(iter(media["examples"].values()))["value"]
        value["top"] = "not-an-integer"
    else:
        media = document["paths"]["/api/v1/snapshots/{id}/"]["get"]["responses"]["200"][
            "content"
        ]["application/json"]
        value = next(iter(media["examples"].values()))["value"]
        if fault == "response_type":
            value["prices"][0]["id"] = "not-an-integer"
        elif fault == "required":
            media = document["paths"]["/api/v1/snapshots/{id}/"]["get"]["responses"][
                "500"
            ]["content"]["application/json"]
            value = next(iter(media["examples"].values()))["value"]
            del value["code"]
        else:
            value["created_at"] = "not-a-timestamp"
    with pytest.raises(AssertionError, match="OpenAPI example does not match"):
        validate_documented_examples(document)


def test_schema_covers_only_v1_routes(schema_document):
    assert schema_document["openapi"] == "3.0.3"
    expected = {
        "/api/v1/snapshots/": {"get"},
        "/api/v1/snapshots/{id}/": {"get"},
        "/api/v1/coins/": {"get"},
        "/api/v1/watchlist/": {"get", "post"},
        "/api/v1/watchlist/{id}/": {"delete"},
        "/api/v1/portfolio/": {"get"},
        "/api/v1/portfolio/buy/": {"post"},
        "/api/v1/portfolio/sell/": {"post"},
        "/api/v1/portfolio/summary/": {"get"},
        "/api/v1/tasks/snapshots/": {"post"},
        "/api/v1/tasks/{task_id}/": {"get"},
        "/api/v1/analytics/market-stats/": {"get"},
        "/api/v1/analytics/top-movers/": {"get"},
        "/api/v1/analytics/volume-leaders/": {"get"},
        "/api/v1/token/": {"post"},
        "/api/v1/token/refresh/": {"post"},
    }
    assert {
        path: set(operations) for path, operations in schema_document["paths"].items()
    } == expected


def test_schema_generation_command_validates_without_warnings(schema_document):
    output, errors = StringIO(), StringIO()
    call_command(
        "spectacular",
        format="openapi-json",
        api_version="v1",
        validate=True,
        fail_on_warn=True,
        stdout=output,
        stderr=errors,
    )
    document = json.loads(output.getvalue())
    validate_schema(document)
    assert set(document["paths"]) == set(schema_document["paths"])
    assert not errors.getvalue()


def test_schema_json_query_format():
    response = APIClient().get("/api/v1/schema/?format=json")

    assert response.status_code == 200
    assert "json" in response["Content-Type"]
    validate_schema(response.json())


def test_swagger_ui_is_public_and_points_to_schema():
    response = APIClient().get("/api/v1/docs/")

    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/html")
    html = response.content.decode()
    assert "SwaggerUIBundle" in html
    assert "/api/v1/schema/" in html
    assert '"persistAuthorization": false' in html


def test_jwt_bearer_security_matches_permissions(schema_document):
    scheme = schema_document["components"]["securitySchemes"]["jwtAuth"]
    assert scheme["type"] == "http"
    assert scheme["scheme"] == "bearer"
    assert scheme["bearerFormat"] == "JWT"
    for path, method in [
        ("/api/v1/watchlist/", "get"),
        ("/api/v1/watchlist/", "post"),
        ("/api/v1/watchlist/{id}/", "delete"),
        ("/api/v1/portfolio/", "get"),
        ("/api/v1/portfolio/buy/", "post"),
        ("/api/v1/portfolio/sell/", "post"),
        ("/api/v1/portfolio/summary/", "get"),
        ("/api/v1/tasks/snapshots/", "post"),
        ("/api/v1/tasks/{task_id}/", "get"),
    ]:
        assert schema_document["paths"][path][method]["security"] == [{"jwtAuth": []}]
    assert {} in schema_document["paths"]["/api/v1/snapshots/"]["get"]["security"]
    assert {} in schema_document["paths"]["/api/v1/coins/"]["get"]["security"]


def test_snapshots_and_history_describe_existing_fields_and_parameters(schema_document):
    paths = schema_document["paths"]
    detail = paths["/api/v1/snapshots/{id}/"]["get"]
    response = detail["responses"]["200"]["content"]["application/json"]
    assert set(component(schema_document, response["schema"])["properties"]) == {
        "id",
        "created_at",
        "prices",
    }
    history = paths["/api/v1/coins/"]["get"]
    assert {parameter["name"] for parameter in history["parameters"]} == {
        "symbol",
        "min_price",
        "max_price",
        "cursor",
        "search",
    }
    for operation in [detail, history, paths["/api/v1/snapshots/"]["get"]]:
        assert operation["description"]
        assert operation["responses"]["200"]["content"]["application/json"]["examples"]


def test_watchlist_schema_has_separate_input_and_output(schema_document):
    operation = schema_document["paths"]["/api/v1/watchlist/"]["post"]
    request = operation["requestBody"]["content"]["application/json"]
    response = operation["responses"]["201"]["content"]["application/json"]
    assert set(component(schema_document, request["schema"])["properties"]) == {
        "symbol"
    }
    assert (
        component(schema_document, request["schema"])["properties"]["symbol"]["type"]
        == "string"
    )
    assert set(component(schema_document, response["schema"])["properties"]) == {
        "id",
        "symbol",
    }
    assert request["examples"]
    assert response["examples"]
    assert {"400", "401", "409", "429", "503"} <= set(operation["responses"])


def test_portfolio_schema_documents_requests_responses_and_decimal_strings(
    schema_document,
):
    paths = schema_document["paths"]
    buy = paths["/api/v1/portfolio/buy/"]["post"]
    buy_request = component(
        schema_document,
        buy["requestBody"]["content"]["application/json"]["schema"],
    )
    buy_response = component(
        schema_document,
        buy["responses"]["201"]["content"]["application/json"]["schema"],
    )
    assert set(buy_request["properties"]) == {"symbol", "amount"}
    assert buy_request["properties"]["amount"]["type"] == "string"
    assert set(buy_response["properties"]) == {"position", "price", "spent", "balance"}
    assert buy_response["properties"]["spent"]["type"] == "string"
    assert {"400", "401", "409", "429", "500"} <= set(buy["responses"])

    sell = paths["/api/v1/portfolio/sell/"]["post"]
    sell_request = component(
        schema_document,
        sell["requestBody"]["content"]["application/json"]["schema"],
    )
    sell_response = component(
        schema_document,
        sell["responses"]["200"]["content"]["application/json"]["schema"],
    )
    assert set(sell_request["properties"]) == {"position_id", "amount"}
    assert set(sell_response["properties"]) == {
        "position_id",
        "amount_sold",
        "price",
        "proceeds",
        "remaining_amount",
        "balance",
    }
    assert sell_response["properties"]["remaining_amount"]["nullable"] is True

    position_page = paths["/api/v1/portfolio/"]["get"]
    page_schema = component(
        schema_document,
        position_page["responses"]["200"]["content"]["application/json"]["schema"],
    )
    properties = page_schema["properties"]
    position = component(schema_document, properties["results"]["items"])
    assert set(properties) == {"count", "next", "previous", "results"}
    assert set(position["properties"]) == {
        "id",
        "symbol",
        "amount",
        "buy_price",
        "bought_at",
        "current_price",
        "current_value",
        "unrealized_profit_loss",
    }
    assert position["properties"]["current_value"]["nullable"] is True

    summary = paths["/api/v1/portfolio/summary/"]["get"]
    summary_schema = component(
        schema_document,
        summary["responses"]["200"]["content"]["application/json"]["schema"],
    )
    assert set(summary_schema["properties"]) == {
        "cash_balance",
        "cost_basis",
        "holdings_value",
        "total_value",
        "unrealized_profit_loss",
        "unpriced_positions",
    }
    assert summary_schema["properties"]["holdings_value"]["nullable"] is True


@pytest.mark.parametrize(
    "path, parameters, response_fields",
    [
        (
            "/api/v1/coins/",
            {"symbol", "min_price", "max_price", "search", "cursor"},
            {"next", "previous", "results"},
        ),
        (
            "/api/v1/snapshots/",
            {"page", "ordering"},
            {"count", "next", "previous", "results"},
        ),
        (
            "/api/v1/watchlist/",
            {"page"},
            {"count", "next", "previous", "results"},
        ),
        (
            "/api/v1/portfolio/",
            {"page"},
            {"count", "next", "previous", "results"},
        ),
    ],
)
def test_schema_describes_pagination_without_duplicate_filters(
    schema_document, path, parameters, response_fields
):
    operation = schema_document["paths"][path]["get"]
    names = [parameter["name"] for parameter in operation["parameters"]]
    assert set(names) == parameters
    assert len(names) == len(set(names))
    response = operation["responses"]["200"]["content"]["application/json"]
    assert set(component(schema_document, response["schema"])["properties"]) == (
        response_fields
    )
    assert "10" in operation["description"]
    if path == "/api/v1/snapshots/":
        ordering = next(
            item for item in operation["parameters"] if item["name"] == "ordering"
        )
        assert "created_at" in ordering["description"]
        assert "total_market_cap" in ordering["description"]


def test_task_schema_documents_async_request_and_status_response(schema_document):
    paths = schema_document["paths"]
    create = paths["/api/v1/tasks/snapshots/"]["post"]
    request = create["requestBody"]["content"]["application/json"]
    assert set(component(schema_document, request["schema"])["properties"]) == {
        "source",
        "top",
    }
    response = create["responses"]["202"]["content"]["application/json"]
    assert set(component(schema_document, response["schema"])["properties"]) == {
        "task_id"
    }
    assert {"400", "401", "403", "429", "503"} <= set(create["responses"])
    assert request["examples"] and response["examples"]

    status = paths["/api/v1/tasks/{task_id}/"]["get"]
    assert "requestBody" not in status
    task_id = next(
        parameter
        for parameter in status["parameters"]
        if parameter["name"] == "task_id"
    )
    assert task_id["in"] == "path" and task_id["required"]
    assert task_id["schema"]["format"] == "uuid"
    response = status["responses"]["200"]["content"]["application/json"]
    properties = component(schema_document, response["schema"])["properties"]
    assert {"task_id", "state", "result", "detail", "code"} == set(properties)
    assert {"401", "403", "429", "502", "503"} <= set(status["responses"])
    examples = [example["value"] for example in response["examples"].values()]
    assert {"PENDING", "SUCCESS", "RETRY", "FAILURE"} <= {
        example["state"] for example in examples
    }


@pytest.mark.parametrize("path", ["/api/v1/docs/", "/api/v1/schema/"])
def test_documentation_keeps_existing_anonymous_throttling(path):
    client = APIClient()
    for _ in range(5):
        assert client.get(path).status_code == 200
    assert client.get(path).status_code == 429


def test_schema_describes_uniform_error_envelopes(schema_document):
    for operations in schema_document["paths"].values():
        for operation in operations.values():
            assert "500" in operation["responses"]
            for status, response in operation["responses"].items():
                if int(status) < 400:
                    continue
                error = response["content"]["application/json"]["schema"]
                error = component(schema_document, error)
                assert set(error["properties"]) == {"error", "code"}
                assert set(error["required"]) == {"error", "code"}
                assert all(
                    field["type"] == "string" for field in error["properties"].values()
                )


@pytest.mark.parametrize(
    "path, fields",
    [
        ("/api/v1/token/", {"access", "refresh"}),
        ("/api/v1/token/refresh/", {"access"}),
    ],
)
def test_jwt_schema_keeps_success_fields_and_describes_errors(
    schema_document, path, fields
):
    responses = schema_document["paths"][path]["post"]["responses"]
    assert {"200", "400", "401", "429", "500"} <= set(responses)
    schema = responses["200"]["content"]["application/json"]["schema"]
    assert set(component(schema_document, schema)["properties"]) == fields


def test_refresh_schema_keeps_write_only_input(schema_document):
    operation = schema_document["paths"]["/api/v1/token/refresh/"]["post"]
    request = operation["requestBody"]["content"]["application/json"]["schema"]
    schema = component(schema_document, request)
    assert set(schema["properties"]) == {"refresh"}
    assert schema["properties"]["refresh"]["writeOnly"] is True
    assert schema["required"] == ["refresh"]
