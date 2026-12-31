"""The answers to prompts of the drift check, through the API and the real state database (R101, R103)."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from src.core.drift import Level
from src.core.live_api import TOKEN_HEADER
from src.dashboard.live_api import create_live_api
from src.execution.state.drift_records import DriftRecords
from tests.unit.execution.test_operator_control import _Atlas, _with


if TYPE_CHECKING:
    from pathlib import Path


_TOKEN = "secret"  # noqa: S105
_PAUSED_BY_CHECK = "drift check: fall of 5.0%, limit 3.9%"


def _ask(atlas: _Atlas) -> int:
    records = DriftRecords(atlas.state.get_connection())
    with atlas.state.get_connection():
        records.ask("trend", "r1", date(2026, 12, 29), Level.LOOK, "it fell", None)
    prompt = records.open_prompt("trend")
    assert prompt is not None
    return prompt


def _saved(atlas: _Atlas) -> list[tuple[Any, ...]]:
    return atlas.state.get_connection().execute("SELECT answer, note FROM drift_prompts ORDER BY id").fetchall()


async def _answer(
    atlas: _Atlas, prompt_id: object, answer: str, note: str | None = None, *, token: str = _TOKEN
) -> tuple[int, str]:
    app = create_live_api(None, atlas.control, _TOKEN)  # type: ignore[arg-type]
    body = {"prompt_id": prompt_id, "answer": answer} | ({} if note is None else {"note": note})
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/api/strategy/trend/drift-answer", json=body, headers={TOKEN_HEADER: token})
    content = response.json()
    return response.status_code, str(content.get("message", content.get("detail")))


def _paused_by_check(atlas: _Atlas) -> int:
    atlas.start()
    atlas.state.transition_state("trend", "paused", reason=_PAUSED_BY_CHECK)
    return _ask(atlas)


@pytest.mark.parametrize("note", [None, "", "  \n "], ids=["none", "empty", "blank"])
def test_keeping_it_needs_a_note(tmp_path: Path, note: str | None) -> None:
    async def body(atlas: _Atlas) -> None:
        prompt = _paused_by_check(atlas)
        status, text = await _answer(atlas, prompt, "keep", note)
        assert status == 409
        assert "Write down why" in text
        assert atlas.record()[0] == "paused"
        assert _saved(atlas) == [(None, None)]

    _with(tmp_path, body)


@pytest.mark.parametrize("which", ["never asked", "replaced", "answered"])
def test_only_the_open_prompt_is_answered(tmp_path: Path, which: str) -> None:
    async def body(atlas: _Atlas) -> None:
        atlas.start()
        old = _ask(atlas)
        if which == "replaced":
            _ask(atlas)
        elif which == "answered":
            assert (await _answer(atlas, old, "change"))[0] == 200
        else:
            old = 999
        before = _saved(atlas)

        status, text = await _answer(atlas, old, "pause")

        assert status == 409
        assert "no longer open" in text
        assert atlas.record()[0] == "active"
        assert _saved(atlas) == before

    _with(tmp_path, body)


@pytest.mark.parametrize(
    ("prompt_id", "answer", "note"),
    [(1, "resume", None), (1, "", None), (1, "replaced", None), ("x", "keep", "n"), (1, "keep", "n" * 2001)],
)
def test_a_wrong_body_changes_nothing(tmp_path: Path, prompt_id: object, answer: str, note: str | None) -> None:
    async def body(atlas: _Atlas) -> None:
        _paused_by_check(atlas)
        assert (await _answer(atlas, prompt_id, answer, note))[0] == 422
        assert _saved(atlas) == [(None, None)]

    _with(tmp_path, body)


def test_a_wrong_token_changes_nothing(tmp_path: Path) -> None:
    async def body(atlas: _Atlas) -> None:
        prompt = _paused_by_check(atlas)
        assert (await _answer(atlas, prompt, "keep", "why", token="wrong"))[0] == 403  # noqa: S106
        assert atlas.record()[0] == "paused"
        assert _saved(atlas) == [(None, None)]

    _with(tmp_path, body)


def test_pause_pauses_and_cancels_entries(tmp_path: Path) -> None:
    async def body(atlas: _Atlas) -> None:
        atlas.start()
        status, text = await _answer(atlas, _ask(atlas), "pause")
        assert status == 200
        assert "'trend' is paused" in text
        assert atlas.record() == ("paused", "paused by the operator")
        assert atlas.execution.withdrawn == ["trend"]
        assert _saved(atlas) == [("pause", None)]

    _with(tmp_path, body)


@pytest.mark.parametrize(("paused", "words"), [(False, "It goes on trading as it is"), (True, "in the builder")])
def test_change_changes_nothing_by_itself(tmp_path: Path, paused: bool, words: str) -> None:
    async def body(atlas: _Atlas) -> None:
        atlas.start()
        if paused:
            atlas.state.transition_state("trend", "paused", reason=_PAUSED_BY_CHECK)
        before = atlas.record()

        status, text = await _answer(atlas, _ask(atlas), "change")

        assert status == 200
        assert words in text
        assert ("It goes on trading" in text) is not paused
        assert atlas.record() == before
        assert _saved(atlas) == [("change", None)]

    _with(tmp_path, body)


def test_keep_resumes_one_that_the_check_paused(tmp_path: Path) -> None:
    async def body(atlas: _Atlas) -> None:
        prompt = _paused_by_check(atlas)

        status, text = await _answer(atlas, prompt, "keep", "  the news is over ")

        assert status == 200
        assert "From now on it is measured anew" in text
        assert atlas.record()[0] == "active"
        assert _saved(atlas) == [("keep", "the news is over")]
        query = "SELECT measuring_since IS NOT NULL FROM strategy_state"
        assert atlas.state.get_connection().execute(query).fetchall() == [(1,)]

    _with(tmp_path, body)


@pytest.mark.parametrize(
    ("reason", "words"),
    [(None, "'trend' goes on as before"), ("paused by the operator", "is still paused: paused by the operator")],
)
def test_keep_does_not_resume_what_the_check_did_not_pause(tmp_path: Path, reason: str | None, words: str) -> None:
    async def body(atlas: _Atlas) -> None:
        atlas.start()
        if reason is not None:
            atlas.state.transition_state("trend", "paused", reason=reason)
        before = atlas.record()

        status, text = await _answer(atlas, _ask(atlas), "keep", "why")

        assert status == 200
        assert words in text
        assert atlas.record() == before
        assert _saved(atlas) == [("keep", "why")]

    _with(tmp_path, body)


def test_an_answer_that_cannot_be_carried_out_leaves_the_prompt_open(tmp_path: Path) -> None:
    async def body(atlas: _Atlas) -> None:
        prompt = _paused_by_check(atlas)
        atlas.runner.running.clear()
        atlas.connection.connected = False

        status, text = await _answer(atlas, prompt, "keep", "why")

        assert status == 409
        assert "connected to IBKR" in text
        assert _saved(atlas) == [(None, None)]

    _with(tmp_path, body)
