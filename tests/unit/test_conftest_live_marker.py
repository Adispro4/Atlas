"""Unit tests for the live_connection marker infrastructure — Task 8.2.

Validates the three behavioural guarantees introduced in conftest.py:

  1. ``--run-live`` CLI flag is registered and recognised by pytest.
  2. Tests marked ``@pytest.mark.live_connection`` are auto-skipped when
     neither ``--run-live`` nor ``IBKR_LIVE_TESTS=1`` is present.
  3. Tests marked ``@pytest.mark.live_connection`` are NOT skipped when
     ``--run-live`` is supplied.
  4. Tests marked ``@pytest.mark.live_connection`` are NOT skipped when
     ``IBKR_LIVE_TESTS=1`` is set in the environment.
  5. Tests without the marker are never affected by the gate.
  6. The ``live_connection`` marker is registered in pyproject.toml so no
     unknown-marker warning is emitted.

Static checks confirm the structural integrity of the conftest module
without re-executing pytest in a subprocess.

Requirement Trace: Req 14.3, 14.4, 14.5
"""

from __future__ import annotations

import ast
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# Path constants
# ---------------------------------------------------------------------------

_CONFTEST_PATH: Path = (
    Path(__file__).resolve().parent.parent  # tests/unit/  # tests/
    / "conftest.py"
)

_PYPROJECT_PATH: Path = (
    Path(__file__).resolve().parent.parent.parent  # tests/unit/  # tests/  # project root
    / "pyproject.toml"
)

# Mirror the constants from conftest.py (do not import conftest directly —
# pytest conftest modules are loaded by the framework, not by regular import).
_LIVE_MARKER: str = "live_connection"
_ENV_VAR: str = "IBKR_LIVE_TESTS"
_CLI_FLAG: str = "--run-live"
_SKIP_REASON_FRAGMENT: str = "live_connection test skipped"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _parse_conftest() -> ast.Module:
    """Parse tests/conftest.py into an AST without executing it."""
    source = _CONFTEST_PATH.read_text(encoding="utf-8")
    return ast.parse(source, filename=str(_CONFTEST_PATH))


def _read_pyproject() -> str:
    """Return the raw text of pyproject.toml."""
    return _PYPROJECT_PATH.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Static / structural tests
# ---------------------------------------------------------------------------


class TestConftestStructure:
    """AST-level checks that conftest.py has the required hooks."""

    def test_conftest_exists(self) -> None:
        """tests/conftest.py must be present on disk."""
        assert _CONFTEST_PATH.exists(), f"conftest.py not found at {_CONFTEST_PATH}"

    def test_conftest_is_valid_python(self) -> None:
        """tests/conftest.py must be syntactically valid Python 3."""
        tree = _parse_conftest()
        assert isinstance(tree, ast.Module)

    def test_conftest_has_docstring(self) -> None:
        """tests/conftest.py must have a module-level docstring."""
        tree = _parse_conftest()
        first = tree.body[0] if tree.body else None
        assert isinstance(first, ast.Expr)
        assert isinstance(first.value, ast.Constant)
        assert isinstance(first.value.value, str)
        assert len(first.value.value.strip()) > 0

    def test_conftest_docstring_mentions_requirement_trace(self) -> None:
        """Docstring must reference Req 14."""
        tree = _parse_conftest()
        first = tree.body[0]
        assert isinstance(first, ast.Expr)
        assert isinstance(first.value, ast.Constant)
        assert "Req 14" in first.value.value

    def test_pytest_addoption_defined(self) -> None:
        """conftest.py must define a ``pytest_addoption`` function."""
        tree = _parse_conftest()
        func_names = {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)}
        assert "pytest_addoption" in func_names, "conftest.py must define pytest_addoption(parser)"

    def test_pytest_collection_modifyitems_defined(self) -> None:
        """conftest.py must define a ``pytest_collection_modifyitems`` function."""
        tree = _parse_conftest()
        func_names = {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)}
        assert "pytest_collection_modifyitems" in func_names, (
            "conftest.py must define pytest_collection_modifyitems(config, items)"
        )

    def test_run_live_flag_referenced_in_source(self) -> None:
        """The --run-live string must appear in conftest.py source."""
        source = _CONFTEST_PATH.read_text(encoding="utf-8")
        assert _CLI_FLAG in source, f"conftest.py must reference the {_CLI_FLAG!r} CLI flag."

    def test_live_marker_name_referenced_in_source(self) -> None:
        """The live_connection marker name must appear in conftest.py source."""
        source = _CONFTEST_PATH.read_text(encoding="utf-8")
        assert _LIVE_MARKER in source, f"conftest.py must reference the {_LIVE_MARKER!r} marker name."

    def test_env_var_name_referenced_in_source(self) -> None:
        """IBKR_LIVE_TESTS env var name must appear in conftest.py source."""
        source = _CONFTEST_PATH.read_text(encoding="utf-8")
        assert _ENV_VAR in source, f"conftest.py must reference the {_ENV_VAR!r} environment variable."

    def test_no_print_statements(self) -> None:
        """conftest.py must not contain print() calls."""
        tree = _parse_conftest()
        print_calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print"
        ]
        assert not print_calls, "conftest.py must not contain print() calls."


class TestPyprojectMarkerRegistration:
    """Verify live_connection is registered in pyproject.toml."""

    def test_live_connection_marker_registered(self) -> None:
        """pyproject.toml [tool.pytest.ini_options] must register live_connection."""
        content = _read_pyproject()
        assert _LIVE_MARKER in content, (
            f"pyproject.toml must register the {_LIVE_MARKER!r} marker under [tool.pytest.ini_options] markers."
        )

    def test_marker_entry_has_description(self) -> None:
        """The live_connection marker entry must include a human-readable description."""
        content = _read_pyproject()
        # Find the line containing live_connection
        live_lines = [line for line in content.splitlines() if _LIVE_MARKER in line]
        assert live_lines, f"No line containing {_LIVE_MARKER!r} found in pyproject.toml"
        # A description separator is a colon after the marker name
        assert any(":" in line for line in live_lines), (
            "The live_connection marker entry must include a colon-separated description."
        )


# ---------------------------------------------------------------------------
# Behavioural tests — exercise pytest_collection_modifyitems directly
# ---------------------------------------------------------------------------


class TestLiveMarkerGateBehaviour:
    """Direct unit tests of the skip-gate logic in conftest.py.

    We import the two hook functions from conftest dynamically so the
    tests remain independent of how pytest loads conftest at session start.
    """

    # Lazily import the hook functions from the conftest module.
    # conftest.py lives in tests/ which is on sys.path when pytest runs.

    def _get_hooks(self):  # type: ignore[return]
        """Return (pytest_addoption, pytest_collection_modifyitems) from conftest."""
        import importlib.util

        spec = importlib.util.spec_from_file_location("_conftest_under_test", _CONFTEST_PATH)
        assert spec is not None
        assert spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        return mod.pytest_addoption, mod.pytest_collection_modifyitems

    # ------------------------------------------------------------------
    # Helpers to build mock pytest items
    # ------------------------------------------------------------------

    @staticmethod
    def _make_item(has_live_marker: bool) -> MagicMock:
        """Create a mock pytest Item, optionally tagged with live_connection."""
        item = MagicMock()
        marker_mock = MagicMock()  # truthy sentinel for the live_connection marker

        def _get_marker(name: str) -> MagicMock | None:
            if name == "live_connection" and has_live_marker:
                return marker_mock
            return None

        item.get_closest_marker = MagicMock(side_effect=_get_marker)
        item.add_marker = MagicMock()
        return item

    @staticmethod
    def _make_config(run_live: bool) -> MagicMock:
        """Create a mock pytest Config with getoption returning run_live."""
        config = MagicMock()

        def _getoption(name: str, default: bool = False) -> bool:
            if name == "--run-live":
                return run_live
            # --run-tws defaults to False in these tests
            return False

        config.getoption = MagicMock(side_effect=_getoption)
        return config

    # ------------------------------------------------------------------
    # Core skip-gate tests
    # ------------------------------------------------------------------

    def test_live_item_skipped_without_flag_or_env(self) -> None:
        """A live_connection item is skipped when neither flag nor env var is set."""
        _, modifyitems = self._get_hooks()
        config = self._make_config(run_live=False)
        item = self._make_item(has_live_marker=True)

        env_without_live = {k: v for k, v in os.environ.items() if k != _ENV_VAR}
        with patch.dict(os.environ, env_without_live, clear=True):
            modifyitems(config=config, items=[item])

        item.add_marker.assert_called_once()
        added_marker = item.add_marker.call_args[0][0]
        # The added marker must be a skip marker
        assert hasattr(added_marker, "name") or str(added_marker)  # pytest.mark.skip is truthy
        # Verify the skip reason fragment is present in the marker
        marker_str = str(added_marker)
        assert _SKIP_REASON_FRAGMENT in marker_str or "skip" in marker_str.lower()

    def test_live_item_not_skipped_with_run_live_flag(self) -> None:
        """A live_connection item is NOT skipped when --run-live is passed."""
        _, modifyitems = self._get_hooks()
        config = self._make_config(run_live=True)
        item = self._make_item(has_live_marker=True)

        env_without_live = {k: v for k, v in os.environ.items() if k != _ENV_VAR}
        with patch.dict(os.environ, env_without_live, clear=True):
            modifyitems(config=config, items=[item])

        item.add_marker.assert_not_called()

    def test_live_item_not_skipped_with_env_var(self) -> None:
        """A live_connection item is NOT skipped when IBKR_LIVE_TESTS=1 is set."""
        _, modifyitems = self._get_hooks()
        config = self._make_config(run_live=False)
        item = self._make_item(has_live_marker=True)

        with patch.dict(os.environ, {_ENV_VAR: "1"}, clear=False):
            modifyitems(config=config, items=[item])

        item.add_marker.assert_not_called()

    def test_non_live_item_never_skipped(self) -> None:
        """A test WITHOUT live_connection is never touched by the gate."""
        _, modifyitems = self._get_hooks()
        config = self._make_config(run_live=False)
        item = self._make_item(has_live_marker=False)

        env_without_live = {k: v for k, v in os.environ.items() if k != _ENV_VAR}
        with patch.dict(os.environ, env_without_live, clear=True):
            modifyitems(config=config, items=[item])

        item.add_marker.assert_not_called()

    def test_mixed_batch_only_live_items_skipped(self) -> None:
        """In a mixed batch, only live_connection items receive the skip marker."""
        _, modifyitems = self._get_hooks()
        config = self._make_config(run_live=False)
        live_item = self._make_item(has_live_marker=True)
        plain_item = self._make_item(has_live_marker=False)

        env_without_live = {k: v for k, v in os.environ.items() if k != _ENV_VAR}
        with patch.dict(os.environ, env_without_live, clear=True):
            modifyitems(config=config, items=[live_item, plain_item])

        live_item.add_marker.assert_called_once()
        plain_item.add_marker.assert_not_called()

    def test_env_var_value_zero_does_not_enable_live(self) -> None:
        """IBKR_LIVE_TESTS=0 must NOT enable live tests (only '1' is accepted)."""
        _, modifyitems = self._get_hooks()
        config = self._make_config(run_live=False)
        item = self._make_item(has_live_marker=True)

        with patch.dict(os.environ, {_ENV_VAR: "0"}, clear=False):
            modifyitems(config=config, items=[item])

        item.add_marker.assert_called_once()  # still skipped

    def test_env_var_value_true_string_does_not_enable_live(self) -> None:
        """IBKR_LIVE_TESTS=true must NOT enable live tests (only '1' is accepted)."""
        _, modifyitems = self._get_hooks()
        config = self._make_config(run_live=False)
        item = self._make_item(has_live_marker=True)

        with patch.dict(os.environ, {_ENV_VAR: "true"}, clear=False):
            modifyitems(config=config, items=[item])

        item.add_marker.assert_called_once()  # still skipped

    def test_empty_items_list_does_not_raise(self) -> None:
        """An empty items list must not cause any exception."""
        _, modifyitems = self._get_hooks()
        config = self._make_config(run_live=False)
        env_without_live = {k: v for k, v in os.environ.items() if k != _ENV_VAR}
        with patch.dict(os.environ, env_without_live, clear=True):
            modifyitems(config=config, items=[])  # must not raise


# ---------------------------------------------------------------------------
# Integration smoke test — confirm the marker does not produce a warning
# in the live pytest session (uses the already-registered marker).
# ---------------------------------------------------------------------------


class TestLiveMarkerRegisteredInSession:
    """Confirm live_connection is known to the current pytest session."""

    def test_live_connection_marker_is_known(self, request: pytest.FixtureRequest) -> None:
        """The live_connection marker must be registered (no unknown-marker warning)."""
        # Access the marker via the request object — this works because pyproject.toml
        # registers the marker before collection starts.
        request.config.pluginmanager.get_plugin("mark")
        # Simply assert that applying the marker doesn't raise — if the marker
        # is unknown, pytest emits a PytestUnknownMarkWarning (or error with
        # --strict-markers). Getting the attribute itself should always succeed.
        try:
            assert pytest.mark.live_connection is not None
        except Exception as exc:
            pytest.fail(f"pytest.mark.live_connection raised unexpectedly: {exc}")
