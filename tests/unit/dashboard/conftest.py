"""Fixtures of the dashboard tests. Everything is written under ``tmp_path``."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient

from src.dashboard.app import create_app
from src.dashboard.settings import Settings, load_settings
from tests.unit.dashboard.workspace import write_workspace


if TYPE_CHECKING:
    from pathlib import Path

    from fastapi import FastAPI

    from src.dashboard.rendering import Dashboard


BASE_URL = "http://127.0.0.1:8420"


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    write_workspace(tmp_path)
    return tmp_path


@pytest.fixture
def settings(workspace: Path) -> Settings:
    return load_settings(workspace / "config" / "dashboard.yaml")


@pytest.fixture
def app(settings: Settings) -> FastAPI:
    return create_app(settings)


@pytest.fixture
def dashboard(app: FastAPI) -> Dashboard:
    result: Dashboard = app.state.dashboard
    return result


@pytest.fixture
def client(app: FastAPI) -> TestClient:
    return TestClient(app, base_url=BASE_URL)
