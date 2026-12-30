"""The import of a price file on the Data page, through the real application."""

from __future__ import annotations

import os
import re
import sys
import time
from typing import TYPE_CHECKING

import pytest

from src.dashboard import data_routes
from src.dashboard.app import create_app
from src.data.historical.parquet_store import ParquetStore
from src.data.historical.providers import provider_root
from tests.unit.dashboard.test_data_pages import make_bars, snapshot, store_bars


if TYPE_CHECKING:
    from pathlib import Path

    import pandas as pd
    from fastapi.testclient import TestClient
    from httpx import Response

    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Settings


_GOOD = "Date,Open,High,Low,Close,Volume\n2026-03-02,10,11,9,10.5,100\n2026-03-03,10.5,12,10,11,200\n"
_FIELDS = {"symbol": "SPY", "provider": "yahoo", "currency": "usd", "bar_size": "1 day"}


def preview(
    client: TestClient,
    dashboard: Dashboard,
    content: str = _GOOD,
    name: str = "spy.csv",
    token: str | None = None,
    **fields: str,
) -> Response:
    return client.post(
        "/data/import",
        data={**_FIELDS, **fields},
        files={"file": (name, content.encode(), "text/csv")},
        headers={"X-Atlas-Token": dashboard.token if token is None else token, "HX-Request": "true"},
    )


def upload_id(response: Response) -> str:
    found = re.search(r'name="replaces" value="([0-9a-f]{32})"', response.text)
    assert found, response.text
    return found.group(1)


def save(client: TestClient, dashboard: Dashboard, record: str) -> Response:
    return client.post(f"/data/import/{record}", headers={"X-Atlas-Token": dashboard.token, "HX-Request": "true"})


def uploads(workspace: Path) -> list[Path]:
    folder = workspace / "data" / "uploads"
    return sorted(folder.iterdir()) if folder.is_dir() else []


def stored(workspace: Path, provider: str = "yahoo", symbol: str = "SPY") -> pd.DataFrame | None:
    return ParquetStore(provider_root(workspace / "data" / "historical", provider)).read(symbol, "STK", "1 day")


def field_error(response: Response, field: str) -> str:
    found = re.search(rf'id="error-{field}" class="field-error" hx-swap-oob="true">([^<]*)<', response.text)
    assert found, response.text
    return found.group(1)


def test_form_offers_stored_providers(client: TestClient, workspace: Path) -> None:
    store_bars(workspace, "SPY", make_bars([10]), provider="yahoo")

    text = client.get("/data/import").text

    assert '<option value="yahoo">' in text
    assert 'hx-encoding="multipart/form-data"' in text
    assert "<script>" not in text


def test_preview_writes_nothing_into_the_data_folder(client: TestClient, dashboard: Dashboard, workspace: Path) -> None:
    store_bars(workspace, "SPY", make_bars([10], ["2026-02-02"]), provider="yahoo")
    data = workspace / "data" / "historical"
    before = snapshot(data)

    response = preview(client, dashboard, overlap_policy="merge")

    assert response.status_code == 200
    assert "Import 2 bars" in response.text
    assert "2026-03-02 to 2026-03-03" in response.text
    assert "Already stored" in response.text
    assert snapshot(data) == before
    record = upload_id(response)
    bars = client.get(f"/data/import/{record}/bars").json()
    assert [bar["close"] for bar in bars["bars"]] == [10.5, 11.0]


def test_import_stores_what_the_preview_showed(client: TestClient, dashboard: Dashboard, workspace: Path) -> None:
    record = upload_id(preview(client, dashboard))

    response = save(client, dashboard, record)

    assert "Imported 2 bars of SPY from yahoo." in response.text
    assert "/data/series?provider=yahoo&amp;symbol=SPY" in response.text
    bars = stored(workspace)
    assert bars is not None
    assert list(bars["close"]) == [10.5, 11.0]
    assert stored(workspace, "ibkr") is None
    assert uploads(workspace) == []
    action = dashboard.database.recent_actions()[0]
    assert (action.action, action.status, action.target) == ("data.import", "done", "yahoo/SPY/1 day")


def test_a_preview_can_be_imported_once(client: TestClient, dashboard: Dashboard) -> None:
    record = upload_id(preview(client, dashboard))
    save(client, dashboard, record)

    assert "no longer there" in save(client, dashboard, record).text
    assert client.get(f"/data/import/{record}/bars").status_code == 404


def test_a_changed_upload_is_refused(client: TestClient, dashboard: Dashboard, workspace: Path) -> None:
    record = upload_id(preview(client, dashboard))
    (uploads(workspace)[0] / "upload.csv").write_text(_GOOD.replace("10.5", "10.6"), encoding="utf-8")

    response = save(client, dashboard, record)

    assert "changed since the preview" in response.text
    assert stored(workspace) is None
    assert uploads(workspace) == []
    assert dashboard.database.recent_actions()[0].status == "refused"


def test_save_needs_the_token(client: TestClient, dashboard: Dashboard, workspace: Path) -> None:
    record = upload_id(preview(client, dashboard))

    assert client.post(f"/data/import/{record}").status_code == 403
    assert stored(workspace) is None


def test_upload_needs_the_token(client: TestClient, dashboard: Dashboard, workspace: Path) -> None:
    assert preview(client, dashboard, token="").status_code == 403
    assert preview(client, dashboard, token="x").status_code == 403  # noqa: S106 - a wrong token on purpose
    assert uploads(workspace) == []


@pytest.mark.parametrize("name", ["spy.exe", "spy", "spy.csv.sh", "..", ".csv"])
def test_wrong_extension(client: TestClient, dashboard: Dashboard, workspace: Path, name: str) -> None:
    response = preview(client, dashboard, name=name)

    assert "No preview" in response.text
    assert "Choose a file ending in" in field_error(response, "file")
    assert uploads(workspace) == []


@pytest.mark.parametrize("name", ["../../../evil.csv", "..\\..\\evil.CSV", "/etc/evil.csv"])
def test_path_in_the_file_name_is_only_shown(
    client: TestClient, dashboard: Dashboard, workspace: Path, name: str
) -> None:
    response = preview(client, dashboard, name=name)

    assert "Preview of evil." in response.text
    (folder,) = uploads(workspace)
    assert re.fullmatch("[0-9a-f]{32}", folder.name)
    assert (folder / "upload.csv").is_file()
    assert not list(workspace.parent.rglob("evil*"))


# Past the form's own allowance the request is refused unread, else while the file is written.
@pytest.mark.parametrize("overhead", [0, 1024 * 1024])
def test_too_large(
    client: TestClient, dashboard: Dashboard, workspace: Path, monkeypatch: pytest.MonkeyPatch, overhead: int
) -> None:
    monkeypatch.setattr(data_routes, "MAX_UPLOAD_BYTES", 20)
    monkeypatch.setattr(data_routes, "_FORM_OVERHEAD_BYTES", overhead)

    response = preview(client, dashboard)

    assert response.status_code == 413
    assert "at most" in response.text
    assert uploads(workspace) == []


def test_upload_without_a_length_is_refused(client: TestClient, dashboard: Dashboard, workspace: Path) -> None:
    response = client.post(
        "/data/import",
        content=iter([b"x"]),
        headers={"X-Atlas-Token": dashboard.token, "Content-Type": "multipart/form-data; boundary=b"},
    )

    assert response.status_code == 411
    assert uploads(workspace) == []


def test_no_file(client: TestClient, dashboard: Dashboard) -> None:
    response = client.post("/data/import", data=_FIELDS, headers={"X-Atlas-Token": dashboard.token})

    assert "Choose a file." in response.text


@pytest.mark.parametrize(
    ("fields", "field", "words"),
    [
        ({"symbol": ".."}, "symbol", "does not start or end with a dot"),
        ({"symbol": "A/B"}, "symbol", "unsafe characters"),
        ({"symbol": "TOOLONGSYMBOL"}, "symbol", "at most 10"),
        ({"symbol": ""}, "symbol", "at least 1"),
        ({"currency": "us"}, "currency", "at least 3"),
        ({"provider": "My Broker"}, "provider", "small letters"),
        ({"bar_size": "1 year"}, "bar_size", "not in VALID_BAR_SIZES"),
        ({"splits": "2026-03-03 ten"}, "splits", "is not a split"),
        ({"delimiter": "x"}, "delimiter", "Choose one"),
        ({"preset": "other"}, "preset", "Input should be"),
    ],
)
def test_wrong_option_is_named_at_its_field(
    client: TestClient, dashboard: Dashboard, workspace: Path, fields: dict[str, str], field: str, words: str
) -> None:
    response = preview(client, dashboard, **fields)

    assert words in field_error(response, field)
    assert uploads(workspace) == []


@pytest.mark.parametrize(
    ("content", "fields", "field", "words"),
    [
        (
            "Date,Open,High,Low,Close,Volume\n01/02/2026,10,11,9,10,1\n03/02/2026,10,11,9,10,1\n",
            {},
            "date_order",
            "Date order",
        ),
        (
            "Date,Symbol,Open,High,Low,Close,Volume\n2026-03-02,SPY,10,11,9,10,1\n2026-03-02,QQQ,10,11,9,10,1\n",
            {},
            "file_symbol",
            "Symbol in the file",
        ),
        (_GOOD, {"currency": ""}, "currency", "Currency"),
        (_GOOD, {"provider": ""}, "provider", "Provider"),
        (_GOOD, {"provider": "ibkr"}, "provider", "come from the download only"),
        ("a,b\n1,2\n", {}, "columns", "Cannot resolve columns"),
    ],
)
def test_a_file_that_cannot_be_imported(
    client: TestClient,
    dashboard: Dashboard,
    workspace: Path,
    content: str,
    fields: dict[str, str],
    field: str,
    words: str,
) -> None:
    response = preview(client, dashboard, content, **fields)

    assert "cannot be imported as it is" in response.text
    assert words in field_error(response, field)
    assert "--" not in response.text
    assert "button-primary" not in response.text
    # Also a request that the page does not offer stores nothing.
    assert "Not imported" in save(client, dashboard, upload_id(response)).text
    assert stored(workspace) is None
    assert uploads(workspace) == []


def test_stored_bars_stop_the_import_unless_replaced(client: TestClient, dashboard: Dashboard, workspace: Path) -> None:
    store_bars(workspace, "SPY", make_bars([10]), provider="yahoo")

    refused = preview(client, dashboard)
    replacing = preview(client, dashboard, overlap_policy="overwrite", replaces=upload_id(refused))

    assert "Data already exists" in field_error(refused, "overlap_policy")
    assert "Replace stored bars and import 2 bars" in replacing.text
    assert len(uploads(workspace)) == 1
    save(client, dashboard, upload_id(replacing))
    bars = stored(workspace)
    assert bars is not None
    assert len(bars) == 2


def test_a_new_preview_replaces_the_upload(client: TestClient, dashboard: Dashboard, workspace: Path) -> None:
    first = upload_id(preview(client, dashboard))

    second = upload_id(preview(client, dashboard, replaces=first))

    assert len(uploads(workspace)) == 1
    assert "no longer there" in save(client, dashboard, first).text
    assert "Imported" in save(client, dashboard, second).text


def test_a_file_that_is_not_what_its_name_says(client: TestClient, dashboard: Dashboard, workspace: Path) -> None:
    response = preview(client, dashboard, "not parquet", name="spy.parquet")

    assert response.status_code == 200
    assert "Invalid Parquet file" in response.text
    assert stored(workspace) is None


def test_old_uploads_are_removed_at_start(settings: Settings, workspace: Path) -> None:
    folder = workspace / "data" / "uploads"
    old, recent, other = folder / ("a" * 32), folder / ("b" * 32), folder / "keep-me"
    outside = workspace / "outside"
    for path in (old, recent, other, outside):
        path.mkdir(parents=True)
    if sys.platform != "win32":  # Windows lets only some users make links
        (folder / ("c" * 32)).symlink_to(outside, target_is_directory=True)
    long_ago = time.time() - 2 * 86_400
    for path in (old, other, outside):
        os.utime(path, (long_ago, long_ago))

    app = create_app(settings)

    assert not old.exists()
    assert recent.exists()
    assert other.exists()
    assert outside.exists()
    app.state.data_pages.delete_folder(outside)
    app.state.data_pages.delete_folder(folder)
    assert outside.exists()
    assert folder.exists()
