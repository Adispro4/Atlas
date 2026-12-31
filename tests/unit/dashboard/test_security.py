"""Every rule of the security checks, both ways."""

from __future__ import annotations

import logging
import re
import sqlite3
import sys
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient

from src.dashboard import trading_routes
from src.dashboard.app import create_app
from src.dashboard.security import CONTENT_SECURITY_POLICY
from src.dashboard.settings import Account, Settings, load_settings
from tests.unit.dashboard.conftest import BASE_URL
from tests.unit.dashboard.workspace import account_config, make_databases, write_yaml


if TYPE_CHECKING:
    from pathlib import Path

    from src.dashboard.rendering import Dashboard


_INJECTION = "<img src=x onerror=alert(1)>"


@pytest.mark.parametrize("host", ["127.0.0.1:8420", "localhost:8420", "LOCALHOST:8420"])
def test_own_host_is_served(client: TestClient, host: str) -> None:
    assert client.get("/", headers={"Host": host}).status_code == 200


@pytest.mark.parametrize(
    "host",
    ["evil.example", "evil.example:8420", "127.0.0.1", "127.0.0.1:9999", "127.0.0.1.evil.example:8420", "[::1]:8420"],
)
def test_foreign_host_is_refused_and_told_nothing(client: TestClient, dashboard: Dashboard, host: str) -> None:
    response = client.get("/", headers={"Host": host})

    assert response.status_code == 400
    assert "Wrong address" in response.text
    assert dashboard.token not in response.text
    assert "atlas-token" not in response.text
    assert "PAPER" not in response.text


@pytest.mark.parametrize("origin", [BASE_URL, "http://localhost:8420"])
def test_own_origin_is_served(client: TestClient, origin: str) -> None:
    assert client.get("/", headers={"Origin": origin}).status_code == 200


@pytest.mark.parametrize(
    "origin", ["http://evil.example", "null", "https://127.0.0.1:8420", "http://127.0.0.1:9999", ""]
)
def test_foreign_origin_is_refused_on_every_method(client: TestClient, dashboard: Dashboard, origin: str) -> None:
    headers = {"Origin": origin, "X-Atlas-Token": dashboard.token}

    assert client.get("/", headers=headers).status_code == 403
    assert client.post("/settings/currency", data={"value": "USD"}, headers=headers).status_code == 403
    assert dashboard.database.get_setting("currency") is None


@pytest.mark.parametrize(
    "headers",
    [
        {"Sec-Fetch-Site": "same-origin"},
        {"Sec-Fetch-Site": "none"},
        {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"},
        {"Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "navigate"},
    ],
)
def test_fetch_from_the_page_or_a_link_is_served(client: TestClient, headers: dict[str, str]) -> None:
    assert client.get("/", headers=headers).status_code == 200


@pytest.mark.parametrize(
    "headers",
    [
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "cors"},
        {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Dest": "script"},
        {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe"},
    ],
)
def test_fetch_by_another_site_is_refused(client: TestClient, headers: dict[str, str]) -> None:
    assert client.get("/", headers=headers).status_code == 403


def test_navigation_by_another_site_cannot_change_anything(client: TestClient, dashboard: Dashboard) -> None:
    headers = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "X-Atlas-Token": dashboard.token}

    assert client.post("/settings/currency", data={"value": "USD"}, headers=headers).status_code == 403
    assert dashboard.database.get_setting("currency") is None


def test_change_with_the_token_of_the_page_is_made(client: TestClient, dashboard: Dashboard) -> None:
    token = re.search(r'<meta name="atlas-token" content="([^"]+)">', client.get("/").text)
    assert token is not None

    response = client.post("/settings/currency", data={"value": "USD"}, headers={"X-Atlas-Token": token.group(1)})

    assert response.status_code == 204
    assert dashboard.database.get_setting("currency") == "USD"


@pytest.mark.parametrize("given", [None, "", "wrong", "\u00ff"])
def test_change_without_the_right_token_is_refused(client: TestClient, dashboard: Dashboard, given: str | None) -> None:
    headers = {} if given is None else {"X-Atlas-Token": given.encode("latin-1")}

    response = client.post("/settings/currency", data={"value": "USD"}, headers=headers)

    assert response.status_code == 403
    assert dashboard.database.get_setting("currency") is None
    assert dashboard.database.recent_actions() == []


def test_plain_form_post_fails_even_with_the_token_in_the_form(client: TestClient, dashboard: Dashboard) -> None:
    response = client.post("/settings/theme", data={"value": "dark", "X-Atlas-Token": dashboard.token})

    assert response.status_code == 403
    assert dashboard.database.get_setting("theme") is None


@pytest.mark.parametrize("method", ["PUT", "DELETE", "PATCH", "OPTIONS"])
def test_other_methods_need_the_token(client: TestClient, method: str) -> None:
    assert client.request(method, "/").status_code == 403


def test_each_start_has_its_own_token(settings: Settings) -> None:
    first = create_app(settings).state.dashboard.token
    second = create_app(settings).state.dashboard.token

    assert first != second
    assert len(first) >= 32


@pytest.mark.parametrize(
    ("path", "headers", "status"),
    [
        ("/", {}, 200),
        ("/nothing", {}, 404),
        ("/", {"Host": "evil.example"}, 400),
        ("/", {"Origin": "http://evil.example"}, 403),
        ("/static/nothing.js?v=1", {}, 404),
    ],
)
def test_security_headers_on_every_answer(client: TestClient, path: str, headers: dict[str, str], status: int) -> None:
    response = client.get(path, headers=headers)

    assert response.status_code == status
    assert response.headers["Content-Security-Policy"] == CONTENT_SECURITY_POLICY
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["Cache-Control"] == "no-store"


def test_static_files_are_cached_only_with_a_version(client: TestClient) -> None:
    page = client.get("/").text
    addresses = re.findall(r'(?:src|href)="(/static/[^"]+)"', page)
    assert len(addresses) == 6  # the Overview also loads the scripts and styles of its curves

    for address in addresses:
        response = client.get(address)
        assert response.status_code == 200
        assert "immutable" in response.headers["Cache-Control"]
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert client.get(address.split("?")[0]).headers["Cache-Control"] == "no-store"


def test_scripts_are_served_as_javascript(client: TestClient) -> None:
    for name in ("htmx-2.0.11.min.js", "lightweight-charts-5.4.0.min.js", "plotly.min.js"):
        response = client.get(f"/static/vendor/{name}")
        assert response.status_code == 200
        assert response.headers["Content-Type"].startswith("text/javascript")


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/static/../settings.py"])
def test_nothing_else_is_served(client: TestClient, path: str) -> None:
    assert client.get(path).status_code == 404


@pytest.mark.parametrize("path", ["/", "/system", "/nothing"])
def test_pages_have_no_inline_script(client: TestClient, path: str) -> None:
    text = client.get(path).text

    assert not re.search(r"<script(?![^>]*\ssrc=)", text)
    assert not re.search(r"<[^>]*\son[a-z]+\s*=", text)
    assert "javascript:" not in text


def test_htmx_is_told_not_to_evaluate_text(client: TestClient) -> None:
    text = client.get("/").text

    assert '"allowEval": false' in text
    assert '"includeIndicatorStyles": false' in text
    assert '"selfRequestsOnly": true' in text


def test_text_from_a_database_is_shown_escaped(client: TestClient, dashboard: Dashboard, settings: Settings) -> None:
    account = settings.accounts[0]
    make_databases(account.state_db, account.audit_db)
    action = dashboard.database.start_action(
        who=_INJECTION, from_address="x", action=_INJECTION, target="x", details={"value": _INJECTION}
    )
    dashboard.database.finish_action(action, "done", _INJECTION)
    with sqlite3.connect(account.audit_db) as connection:
        connection.execute("UPDATE portfolio_equity SET session_date = ?", (_INJECTION,))
    connection.close()

    for path in ("/", "/system", "/parts/overview"):
        text = client.get(path).text
        assert "<img" not in text
        assert "&lt;img src=x" in text


@pytest.mark.skipif(sys.platform == "win32", reason="Windows allows no < in a file name")
def test_text_from_a_config_path_is_shown_escaped(workspace: Path) -> None:
    write_yaml(workspace / "config" / f"{_INJECTION}.yaml", account_config("paper", 8421))
    path = write_yaml(workspace / "config" / "d.yaml", {"accounts": [f"config/{_INJECTION}.yaml"]})
    client = TestClient(create_app(load_settings(path)), base_url=BASE_URL)

    for address in ("/", "/system"):
        text = client.get(address).text
        assert "<img" not in text
        assert "&lt;img src=x onerror=alert(1)&gt;.yaml" in text


def _break(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(account: Account, currency: str) -> None:
        msg = "secret detail DU1234567"
        raise RuntimeError(msg)

    monkeypatch.setattr(trading_routes, "read_account", fail)


def test_error_shows_only_a_reference_that_the_log_explains(
    client: TestClient, dashboard: Dashboard, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _break(monkeypatch)

    with caplog.at_level(logging.ERROR):
        response = client.get("/")

    assert response.status_code == 500
    assert "Something went wrong" in response.text
    for hidden in ("secret detail", "Traceback", "RuntimeError", "DU1234567", dashboard.token):
        assert hidden not in response.text
    assert response.headers["Content-Security-Policy"] == CONTENT_SECURITY_POLICY
    reference = re.search(r"reference ([0-9a-f]{8})", response.text)
    assert reference is not None
    record = next(r for r in caplog.records if reference.group(1) in r.getMessage())
    assert record.exc_info is not None
    assert "secret detail" in str(record.exc_info[1])


def test_htmx_gets_a_fragment_for_an_error(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _break(monkeypatch)

    failed = client.get("/parts/overview", headers={"HX-Request": "true"})
    missing = client.get("/nothing", headers={"HX-Request": "true"})
    refused = client.post("/settings/theme", headers={"HX-Request": "true"})

    assert (failed.status_code, missing.status_code, refused.status_code) == (500, 404, 403)
    for response in (failed, missing, refused):
        assert "<html" not in response.text
        assert 'class="notice notice-bad"' in response.text


def test_error_pages_are_in_the_layout(client: TestClient) -> None:
    response = client.get("/nothing")

    assert response.status_code == 404
    assert "Page not found" in response.text
    assert 'aria-label="Pages"' in response.text


def test_invalid_form_is_refused_in_plain_words(client: TestClient, dashboard: Dashboard) -> None:
    token = {"X-Atlas-Token": dashboard.token}

    missing = client.post("/settings/currency", headers=token)
    wrong = client.post("/settings/currency", data={"value": "EUR"}, headers=token)

    assert (missing.status_code, wrong.status_code) == (400, 400)
    assert "The currency is GBP or USD." in wrong.text
    assert dashboard.database.get_setting("currency") is None
    assert [a.status for a in dashboard.database.recent_actions()] == ["refused"]
