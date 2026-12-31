"""Unit tests for src/core/types.py — semantic type aliases."""

import inspect

from src.core import types as types_module
from src.core.types import OrderId, PermId, StrategyName, TickerId


class TestTypeAliasesExist:
    """Verify all four aliases exist and resolve to correct base types."""

    def test_ticker_id_resolves_to_int(self) -> None:
        assert TickerId.__value__ is int

    def test_order_id_resolves_to_int(self) -> None:
        assert OrderId.__value__ is int

    def test_perm_id_resolves_to_int(self) -> None:
        assert PermId.__value__ is int

    def test_strategy_name_resolves_to_str(self) -> None:
        assert StrategyName.__value__ is str


class TestAllExports:
    """Verify __all__ contains exactly the expected names in sorted order."""

    def test_all_contains_exactly_four_names(self) -> None:
        assert len(types_module.__all__) == 10

    def test_all_contains_expected_names(self) -> None:
        expected = [
            "AlertEvent",
            "NotifierProtocol",
            "OrderId",
            "OrderIdDispenserProtocol",
            "PermId",
            "RateLimiterProtocol",
            "Severity",
            "StrategyName",
            "SymbolPriceProvider",
            "TickerId",
        ]
        assert types_module.__all__ == expected

    def test_all_is_sorted(self) -> None:
        assert types_module.__all__ == sorted(types_module.__all__)


class TestZeroInternalImports:
    """Verify zero imports from src/ (inspect module source)."""

    def test_no_imports_from_src(self) -> None:
        source = inspect.getsource(types_module)
        # Check that no import statement references src/
        lines = source.splitlines()
        for line in lines:
            stripped = line.strip()
            if stripped.startswith(("import ", "from ")):
                assert "src." not in stripped and "src/" not in stripped, (
                    f"Found internal import in types.py: {stripped}"
                )
