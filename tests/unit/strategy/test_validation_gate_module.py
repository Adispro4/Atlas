"""Unit tests for Task 5.3 — validate_strategy_module() public API.

Tests the six-gate module-level validation:

    Gate 1: File existence
    Gate 2: Source read
    Gate 3: AST security scan
    Gate 4: Dynamic import
    Gate 5: Class discovery
    Gate 6: Per-class validation

Uses pytest tmp_path fixtures to write real .py files and validates them.

Requirements traced: 9.1-9.5, 12.3
"""

from __future__ import annotations

from pathlib import Path  # noqa: TC003  # used at runtime for tmp_path fixture calls

import pytest

from src.strategy.validation_gate import (
    ValidationResult,
    ViolationSeverity,
    validate_strategy_module,
)


# ── Shared source templates ───────────────────────────────────────────────────

_VALID_STRATEGY_SOURCE = """
from __future__ import annotations

import pandas as pd
from pydantic import BaseModel
from src.strategy.base import BaseStrategy


class ValidStrategy(BaseStrategy):
    class Parameters(BaseModel):
        period: int = 10

    @property
    def name(self) -> str:
        return "valid_strategy"

    @property
    def timeframe(self) -> str:
        return "5 mins"

    @property
    def min_warmup_bars(self) -> int:
        return 20

    def generate_signals(self, data: pd.DataFrame) -> dict:
        return {
            "signal": 0,
            "confidence": 0.0,
            "target_position_size": 0.0,
            "metadata": {"stop_loss_price": 1.0, "take_profit_price": 2.0},
        }

    def on_fill(self, fill_event: dict[str, object]) -> None:
        return None
"""

_SYNTAX_ERROR_SOURCE = """
def (broken:
    pass
"""

_BANNED_IMPORT_SOURCE = """
import subprocess
import pandas as pd
from pydantic import BaseModel
from src.strategy.base import BaseStrategy


class BannedStrategy(BaseStrategy):
    class Parameters(BaseModel):
        pass

    @property
    def name(self) -> str:
        return "banned_strategy"

    @property
    def timeframe(self) -> str:
        return "5 mins"

    @property
    def min_warmup_bars(self) -> int:
        return 1

    def generate_signals(self, data: pd.DataFrame) -> dict:
        return {}

    def on_fill(self, fill_event: dict[str, object]) -> None:
        return None
"""

_NO_STRATEGY_SOURCE = """
# A valid Python module with no BaseStrategy subclass.
x = 42

def helper() -> int:
    return x
"""

_IMPORT_ERROR_SOURCE = """
from this_module_definitely_does_not_exist_xyz import something

import pandas as pd
from pydantic import BaseModel
from src.strategy.base import BaseStrategy


class StrategyWithBadDep(BaseStrategy):
    class Parameters(BaseModel):
        pass

    @property
    def name(self) -> str:
        return "bad_dep"

    @property
    def timeframe(self) -> str:
        return "5 mins"

    @property
    def min_warmup_bars(self) -> int:
        return 1

    def generate_signals(self, data: pd.DataFrame) -> dict:
        return {}

    def on_fill(self, fill_event: dict[str, object]) -> None:
        return None
"""

_INVALID_NAME_STRATEGY_SOURCE = """
import pandas as pd
from pydantic import BaseModel
from src.strategy.base import BaseStrategy


class InvalidNameStrategy(BaseStrategy):
    class Parameters(BaseModel):
        pass

    @property
    def name(self) -> str:
        return "INVALID_NAME"   # uppercase — fails pattern

    @property
    def timeframe(self) -> str:
        return "5 mins"

    @property
    def min_warmup_bars(self) -> int:
        return 1

    def generate_signals(self, data: pd.DataFrame) -> dict:
        return {}

    def on_fill(self, fill_event: dict[str, object]) -> None:
        return None
"""


# ── Gate 1: File existence ────────────────────────────────────────────────────


class TestGate1FileExistence:
    def test_nonexistent_path_returns_is_valid_false(self, tmp_path: Path) -> None:
        missing = tmp_path / "does_not_exist.py"
        result = validate_strategy_module(missing)
        assert result.is_valid is False

    def test_nonexistent_path_produces_structural_error(self, tmp_path: Path) -> None:
        missing = tmp_path / "does_not_exist.py"
        result = validate_strategy_module(missing)
        assert len(result.violations) == 1
        v = result.violations[0]
        assert v.category == "structural"
        assert v.severity == ViolationSeverity.ERROR

    def test_nonexistent_path_violation_mentions_path(self, tmp_path: Path) -> None:
        missing = tmp_path / "does_not_exist.py"
        result = validate_strategy_module(missing)
        assert str(missing) in result.violations[0].description

    def test_nonexistent_path_does_not_raise(self, tmp_path: Path) -> None:
        missing = tmp_path / "does_not_exist.py"
        # Must return cleanly without exception
        result = validate_strategy_module(missing)
        assert isinstance(result, ValidationResult)

    def test_nonexistent_path_strategy_name_is_file_path(self, tmp_path: Path) -> None:
        missing = tmp_path / "does_not_exist.py"
        result = validate_strategy_module(missing)
        assert result.strategy_name == str(missing)


# ── Gate 3: Syntax errors ─────────────────────────────────────────────────────


class TestGate3SyntaxErrors:
    def test_syntax_error_file_returns_is_valid_false(self, tmp_path: Path) -> None:
        f = tmp_path / "syntax_error.py"
        f.write_text(_SYNTAX_ERROR_SOURCE, encoding="utf-8")
        result = validate_strategy_module(f)
        assert result.is_valid is False

    def test_syntax_error_produces_structural_error_violation(self, tmp_path: Path) -> None:
        f = tmp_path / "syntax_error.py"
        f.write_text(_SYNTAX_ERROR_SOURCE, encoding="utf-8")
        result = validate_strategy_module(f)
        structural_errors = [v for v in result.violations if v.severity == ViolationSeverity.ERROR]
        assert len(structural_errors) >= 1

    def test_syntax_error_does_not_raise(self, tmp_path: Path) -> None:
        f = tmp_path / "syntax_error.py"
        f.write_text(_SYNTAX_ERROR_SOURCE, encoding="utf-8")
        result = validate_strategy_module(f)
        assert isinstance(result, ValidationResult)


# ── Gate 3: Banned imports ────────────────────────────────────────────────────


class TestGate3BannedImports:
    def test_banned_import_produces_error_violation(self, tmp_path: Path) -> None:
        f = tmp_path / "banned.py"
        f.write_text(_BANNED_IMPORT_SOURCE, encoding="utf-8")
        result = validate_strategy_module(f)
        banned_errors = [v for v in result.violations if "subprocess" in v.description]
        assert len(banned_errors) >= 1

    def test_banned_import_violation_has_line_number(self, tmp_path: Path) -> None:
        f = tmp_path / "banned.py"
        f.write_text(_BANNED_IMPORT_SOURCE, encoding="utf-8")
        result = validate_strategy_module(f)
        banned_errors = [v for v in result.violations if "subprocess" in v.description]
        # source_location must mention a line number
        assert any("line" in v.source_location for v in banned_errors)

    def test_file_with_only_banned_import_is_not_valid(self, tmp_path: Path) -> None:
        f = tmp_path / "banned.py"
        f.write_text(_BANNED_IMPORT_SOURCE, encoding="utf-8")
        result = validate_strategy_module(f)
        assert result.is_valid is False


# ── Gate 4: Import failures ───────────────────────────────────────────────────


class TestGate4ImportFailure:
    def test_import_error_returns_is_valid_false(self, tmp_path: Path) -> None:
        f = tmp_path / "import_error.py"
        f.write_text(_IMPORT_ERROR_SOURCE, encoding="utf-8")
        result = validate_strategy_module(f)
        assert result.is_valid is False

    def test_import_error_produces_structural_violation(self, tmp_path: Path) -> None:
        f = tmp_path / "import_error.py"
        f.write_text(_IMPORT_ERROR_SOURCE, encoding="utf-8")
        result = validate_strategy_module(f)
        import_errors = [
            v for v in result.violations if "import" in v.description.lower() or "ModuleNotFoundError" in v.description
        ]
        assert len(import_errors) >= 1

    def test_import_error_does_not_raise(self, tmp_path: Path) -> None:
        f = tmp_path / "import_error.py"
        f.write_text(_IMPORT_ERROR_SOURCE, encoding="utf-8")
        result = validate_strategy_module(f)
        assert isinstance(result, ValidationResult)


# ── Gate 5: No BaseStrategy subclass ─────────────────────────────────────────


class TestGate5NoStrategyClass:
    def test_no_strategy_class_returns_is_valid_false(self, tmp_path: Path) -> None:
        f = tmp_path / "no_strategy.py"
        f.write_text(_NO_STRATEGY_SOURCE, encoding="utf-8")
        result = validate_strategy_module(f)
        assert result.is_valid is False

    def test_no_strategy_class_produces_structural_error(self, tmp_path: Path) -> None:
        f = tmp_path / "no_strategy.py"
        f.write_text(_NO_STRATEGY_SOURCE, encoding="utf-8")
        result = validate_strategy_module(f)
        discovery_errors = [
            v for v in result.violations if "BaseStrategy" in v.description or "subclass" in v.description.lower()
        ]
        assert len(discovery_errors) >= 1

    def test_no_strategy_class_strategy_name_is_file_path(self, tmp_path: Path) -> None:
        f = tmp_path / "no_strategy.py"
        f.write_text(_NO_STRATEGY_SOURCE, encoding="utf-8")
        result = validate_strategy_module(f)
        assert result.strategy_name == str(f)


# ── Gate 6: Valid strategy file ───────────────────────────────────────────────


class TestGate6ValidStrategy:
    def test_valid_strategy_file_returns_is_valid_true(self, tmp_path: Path) -> None:
        f = tmp_path / "valid_strategy.py"
        f.write_text(_VALID_STRATEGY_SOURCE, encoding="utf-8")
        result = validate_strategy_module(f)
        assert result.is_valid is True

    def test_valid_strategy_file_has_no_error_violations(self, tmp_path: Path) -> None:
        f = tmp_path / "valid_strategy.py"
        f.write_text(_VALID_STRATEGY_SOURCE, encoding="utf-8")
        result = validate_strategy_module(f)
        error_violations = [v for v in result.violations if v.severity == ViolationSeverity.ERROR]
        assert error_violations == []

    def test_valid_strategy_file_strategy_name_is_class_name(self, tmp_path: Path) -> None:
        f = tmp_path / "valid_strategy.py"
        f.write_text(_VALID_STRATEGY_SOURCE, encoding="utf-8")
        result = validate_strategy_module(f)
        assert result.strategy_name == "ValidStrategy"

    def test_valid_strategy_file_result_is_validation_result(self, tmp_path: Path) -> None:
        f = tmp_path / "valid_strategy.py"
        f.write_text(_VALID_STRATEGY_SOURCE, encoding="utf-8")
        result = validate_strategy_module(f)
        assert isinstance(result, ValidationResult)


# ── Gate 6: Invalid strategy inside valid file ────────────────────────────────


class TestGate6InvalidStrategyClass:
    def test_invalid_name_in_file_returns_is_valid_false(self, tmp_path: Path) -> None:
        f = tmp_path / "invalid_name.py"
        f.write_text(_INVALID_NAME_STRATEGY_SOURCE, encoding="utf-8")
        result = validate_strategy_module(f)
        assert result.is_valid is False

    def test_invalid_name_produces_property_violation(self, tmp_path: Path) -> None:
        f = tmp_path / "invalid_name.py"
        f.write_text(_INVALID_NAME_STRATEGY_SOURCE, encoding="utf-8")
        result = validate_strategy_module(f)
        name_errors = [v for v in result.violations if "name" in v.description.lower()]
        assert len(name_errors) >= 1


# ── Return type guarantees ────────────────────────────────────────────────────


class TestReturnTypeGuarantees:
    @pytest.mark.parametrize(
        ("source", "filename"),
        [
            (_VALID_STRATEGY_SOURCE, "valid.py"),
            (_SYNTAX_ERROR_SOURCE, "syntax.py"),
            (_BANNED_IMPORT_SOURCE, "banned.py"),
            (_NO_STRATEGY_SOURCE, "empty.py"),
            (_IMPORT_ERROR_SOURCE, "bad_dep.py"),
            (_INVALID_NAME_STRATEGY_SOURCE, "bad_name.py"),
        ],
    )
    def test_always_returns_validation_result(self, source: str, filename: str, tmp_path: Path) -> None:
        f = tmp_path / filename
        f.write_text(source, encoding="utf-8")
        result = validate_strategy_module(f)
        assert isinstance(result, ValidationResult)

    @pytest.mark.parametrize(
        ("source", "filename"),
        [
            (_VALID_STRATEGY_SOURCE, "valid.py"),
            (_SYNTAX_ERROR_SOURCE, "syntax.py"),
            (_BANNED_IMPORT_SOURCE, "banned.py"),
            (_NO_STRATEGY_SOURCE, "empty.py"),
            (_IMPORT_ERROR_SOURCE, "bad_dep.py"),
            (_INVALID_NAME_STRATEGY_SOURCE, "bad_name.py"),
        ],
    )
    def test_never_raises(self, source: str, filename: str, tmp_path: Path) -> None:
        f = tmp_path / filename
        f.write_text(source, encoding="utf-8")
        # Must not raise under any circumstance
        validate_strategy_module(f)

    def test_nonexistent_path_never_raises(self, tmp_path: Path) -> None:
        validate_strategy_module(tmp_path / "ghost.py")
