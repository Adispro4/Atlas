"""The token by which only programs on this computer can send a trading process commands."""

from __future__ import annotations

import sys
from pathlib import Path  # noqa: TC003 — used at runtime

import pytest

from src.core.live_api import (
    CommandRefusedError,
    UnknownStrategyError,
    create_token,
    read_token,
    remove_token,
    token_file,
)


def test_the_file_is_beside_the_state_database(tmp_path: Path) -> None:
    path = token_file(tmp_path / "live_state.sqlite")
    assert path.parent == tmp_path
    assert path.name == ".live_state.sqlite.token"
    assert token_file(tmp_path / "paper_state.sqlite") != path, "each account has its own"


def test_each_start_makes_a_new_token(tmp_path: Path) -> None:
    db = tmp_path / "data" / "live_state.sqlite"  # the folder does not exist yet
    first = create_token(db)
    assert read_token(db) == first
    second = create_token(db)
    assert read_token(db) == second != first
    assert len(second) >= 32


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
@pytest.mark.parametrize("old_mode", [None, 0o644], ids=["no file", "readable by all"])
def test_only_the_user_can_read_the_file(tmp_path: Path, old_mode: int | None) -> None:
    db = tmp_path / "live_state.sqlite"
    if old_mode is not None:
        token_file(db).write_text("old", encoding="ascii")
        token_file(db).chmod(old_mode)
    token = create_token(db)
    assert token_file(db).stat().st_mode & 0o777 == 0o600
    assert read_token(db) == token


def test_a_folder_that_cannot_be_made_raises(tmp_path: Path) -> None:
    (tmp_path / "data").write_text("a file, not a folder", encoding="ascii")
    with pytest.raises(FileExistsError):
        create_token(tmp_path / "data" / "live_state.sqlite")


@pytest.mark.parametrize("content", [None, b"", b" \n", b"\xff\xfe"], ids=["missing", "empty", "blank", "not ascii"])
def test_there_is_no_token_to_read(tmp_path: Path, content: bytes | None) -> None:
    db = tmp_path / "live_state.sqlite"
    if content is not None:
        token_file(db).write_bytes(content)
    assert read_token(db) is None


def test_the_token_can_be_removed_twice(tmp_path: Path) -> None:
    db = tmp_path / "live_state.sqlite"
    create_token(db)
    remove_token(db)
    assert not token_file(db).exists()
    remove_token(db)
    assert read_token(db) is None


def test_an_unknown_strategy_is_a_refusal_too() -> None:
    assert issubclass(UnknownStrategyError, CommandRefusedError)
