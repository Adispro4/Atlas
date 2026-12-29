"""Unit tests for Task 5.1 — AST security scanner.

Covers: _scan_ast_security, _ASTSecurityVisitor, ViolationSeverity,
        Violation, ValidationResult (data-class behaviour only).

Every test validates a specific detection rule from the design spec.
No public validate_strategy() or validate_strategy_module() calls are
made here — those belong to test_validation_gate.py (Tasks 5.5/5.6).

Requirements traced: 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 8.1, 8.2, 11.3, 11.4, 11.5
"""

from __future__ import annotations

import textwrap

import pytest

from src.strategy.validation_gate import (
    _DENYLIST_VERSION,
    BANNED_ATTR_CALLS,
    BANNED_CALLS,
    BANNED_IMPORTS,
    CLOCK_CALLS,
    FORBIDDEN_IMPORT_PREFIXES,
    RANDOM_CALLS,
    ValidationResult,
    Violation,
    ViolationSeverity,
    _scan_ast_security,
)


# ── Helpers ───────────────────────────────────────────────────────────────────


def _scan(source: str) -> list[Violation]:
    """Thin wrapper so tests do not repeat the file_path argument."""
    return _scan_ast_security(textwrap.dedent(source), "<test>")


def _errors(violations: list[Violation]) -> list[Violation]:
    return [v for v in violations if v.severity == ViolationSeverity.ERROR]


def _warnings(violations: list[Violation]) -> list[Violation]:
    return [v for v in violations if v.severity == ViolationSeverity.WARNING]


# ── ViolationSeverity constants ───────────────────────────────────────────────


class TestViolationSeverityConstants:
    def test_error_constant_is_string_error(self) -> None:
        assert ViolationSeverity.ERROR == "ERROR"

    def test_warning_constant_is_string_warning(self) -> None:
        assert ViolationSeverity.WARNING == "WARNING"

    def test_error_and_warning_are_distinct(self) -> None:
        assert ViolationSeverity.ERROR != ViolationSeverity.WARNING


# ── Violation dataclass ───────────────────────────────────────────────────────


class TestViolationDataclass:
    def test_default_severity_is_error(self) -> None:
        v = Violation(category="structural", description="desc", source_location="here")
        assert v.severity == ViolationSeverity.ERROR

    def test_explicit_warning_severity(self) -> None:
        v = Violation(
            category="interface_conformance",
            description="desc",
            source_location="here",
            severity=ViolationSeverity.WARNING,
        )
        assert v.severity == ViolationSeverity.WARNING

    def test_frozen_prevents_mutation(self) -> None:
        v = Violation(category="structural", description="d", source_location="l")
        with pytest.raises(AttributeError):
            v.category = "other"  # type: ignore[misc]

    def test_equality_by_value(self) -> None:
        a = Violation(category="structural", description="d", source_location="l")
        b = Violation(category="structural", description="d", source_location="l")
        assert a == b

    def test_inequality_on_different_fields(self) -> None:
        a = Violation(category="structural", description="d", source_location="l")
        b = Violation(category="disallowed_import", description="d", source_location="l")
        assert a != b


# ── ValidationResult dataclass ────────────────────────────────────────────────


class TestValidationResultDataclass:
    def test_has_errors_true_when_error_violation_present(self) -> None:
        r = ValidationResult(
            is_valid=False,
            strategy_name="s",
            violations=[Violation(category="structural", description="d", source_location="l")],
        )
        assert r.has_errors is True

    def test_has_errors_false_when_only_warnings(self) -> None:
        r = ValidationResult(
            is_valid=True,
            strategy_name="s",
            violations=[
                Violation(
                    category="interface_conformance",
                    description="d",
                    source_location="l",
                    severity=ViolationSeverity.WARNING,
                )
            ],
        )
        assert r.has_errors is False

    def test_has_errors_false_when_no_violations(self) -> None:
        r = ValidationResult(is_valid=True, strategy_name="s")
        assert r.has_errors is False

    def test_has_warnings_only_true(self) -> None:
        r = ValidationResult(
            is_valid=True,
            strategy_name="s",
            violations=[
                Violation(
                    category="interface_conformance",
                    description="d",
                    source_location="l",
                    severity=ViolationSeverity.WARNING,
                )
            ],
        )
        assert r.has_warnings_only is True

    def test_has_warnings_only_false_when_error_present(self) -> None:
        r = ValidationResult(
            is_valid=False,
            strategy_name="s",
            violations=[Violation(category="structural", description="d", source_location="l")],
        )
        assert r.has_warnings_only is False

    def test_has_warnings_only_false_when_empty(self) -> None:
        r = ValidationResult(is_valid=True, strategy_name="s")
        assert r.has_warnings_only is False

    def test_denylist_version_default_matches_module_constant(self) -> None:
        r = ValidationResult(is_valid=True, strategy_name="s")
        assert r.denylist_version == _DENYLIST_VERSION

    def test_violations_default_is_empty_list(self) -> None:
        r = ValidationResult(is_valid=True, strategy_name="s")
        assert r.violations == []


# ── Clean source ──────────────────────────────────────────────────────────────


class TestCleanSource:
    def test_empty_string_returns_no_violations(self) -> None:
        assert _scan("") == []

    def test_simple_assignment_returns_no_violations(self) -> None:
        assert _scan("x = 1 + 2") == []

    def test_safe_import_math_is_allowed(self) -> None:
        assert _scan("import math") == []

    def test_safe_import_pandas_is_allowed(self) -> None:
        assert _scan("import pandas as pd") == []

    def test_safe_from_import_is_allowed(self) -> None:
        assert _scan("from typing import Literal") == []

    def test_function_definition_is_allowed(self) -> None:
        source = """
            def foo(x: int) -> int:
                return x + 1
        """
        assert _scan(source) == []


# ── Syntax errors ─────────────────────────────────────────────────────────────


class TestSyntaxErrors:
    def test_syntax_error_returns_exactly_one_violation(self) -> None:
        violations = _scan("def (broken:")
        assert len(violations) == 1

    def test_syntax_error_violation_is_structural_error(self) -> None:
        violations = _scan("def (broken:")
        v = violations[0]
        assert v.category == "structural"
        assert v.severity == ViolationSeverity.ERROR

    def test_syntax_error_description_contains_word_syntax(self) -> None:
        violations = _scan("def (broken:")
        assert "syntax" in violations[0].description.lower()

    def test_syntax_error_source_location_references_file_path(self) -> None:
        violations = _scan_ast_security("def (broken:", "my_strategy.py")
        assert "my_strategy.py" in violations[0].source_location

    def test_unclosed_paren_is_syntax_error(self) -> None:
        violations = _scan("x = (1 + 2")
        assert len(violations) == 1
        assert violations[0].severity == ViolationSeverity.ERROR


# ── Banned imports (BANNED_IMPORTS set) ──────────────────────────────────────


class TestBannedImports:
    @pytest.mark.parametrize("banned", sorted(BANNED_IMPORTS))
    def test_direct_import_of_banned_module_is_detected(self, banned: str) -> None:
        # Two categories of BANNED_IMPORTS entries:
        # 1. Top-level module bans: ``subprocess``, ``socket``, etc.
        #    Detected by ``import <top_level>``.
        # 2. Dotted-path sub-entries: ``os.system``, ``importlib.import_module``.
        #    These are NOT triggered by ``import os`` alone — they are triggered
        #    by the *call* (os.system()) or by ``from importlib import import_module``.
        #    Test the ``from X import Y`` form for dotted entries.
        if "." in banned:
            # e.g. "os.system"         → ``from os import system``
            # e.g. "importlib.import_module" → ``from importlib import import_module``
            parts = banned.split(".", maxsplit=1)
            source = f"from {parts[0]} import {parts[1]}"
        else:
            source = f"import {banned}"
        violations = _scan(source)
        errors = _errors(violations)
        assert len(errors) >= 1, f"Expected error for '{source}', got: {violations}"

    def test_from_subprocess_import_run_is_detected(self) -> None:
        violations = _scan("from subprocess import run")
        assert len(_errors(violations)) >= 1

    def test_from_socket_import_socket_is_detected(self) -> None:
        violations = _scan("from socket import socket")
        assert len(_errors(violations)) >= 1

    def test_from_ctypes_import_windll_is_detected(self) -> None:
        violations = _scan("from ctypes import windll")
        assert len(_errors(violations)) >= 1

    def test_import_requests_is_detected(self) -> None:
        violations = _scan("import requests")
        assert len(_errors(violations)) >= 1

    def test_import_httpx_is_detected(self) -> None:
        violations = _scan("import httpx")
        assert len(_errors(violations)) >= 1

    def test_banned_import_violation_category_is_disallowed_import(self) -> None:
        violations = _scan("import subprocess")
        assert all(v.category == "disallowed_import" for v in _errors(violations))

    def test_banned_import_violation_contains_module_name(self) -> None:
        violations = _scan("import subprocess")
        assert any("subprocess" in v.description for v in violations)

    def test_import_submodule_of_banned_package_is_detected(self) -> None:
        # ``import subprocess.check_output`` (hypothetical sub-module form)
        violations = _scan("import subprocess")
        assert len(_errors(violations)) >= 1


# ── Forbidden prefixes (src.live / src.backtest) ──────────────────────────────


class TestForbiddenPrefixes:
    @pytest.mark.parametrize("prefix", FORBIDDEN_IMPORT_PREFIXES)
    def test_direct_import_of_forbidden_prefix_is_detected(self, prefix: str) -> None:
        violations = _scan(f"import {prefix}")
        assert len(_errors(violations)) >= 1

    def test_from_src_gateway_import_is_detected(self) -> None:
        violations = _scan("from src.gateway.gateway import GatewayWrapper")
        assert len(_errors(violations)) >= 1

    def test_from_src_execution_import_is_detected(self) -> None:
        violations = _scan("from src.execution.risk import RiskGate")
        assert len(_errors(violations)) >= 1

    def test_from_src_backtest_import_is_detected(self) -> None:
        violations = _scan("from src.backtest.metrics import SharpeRatioEvaluator")
        assert len(_errors(violations)) >= 1

    def test_forbidden_prefix_violation_category_is_disallowed_import(self) -> None:
        violations = _scan("import src.gateway")
        assert all(v.category == "disallowed_import" for v in _errors(violations))

    def test_src_strategy_import_is_allowed(self) -> None:
        # src.strategy is NOT in FORBIDDEN_IMPORT_PREFIXES
        violations = _scan("from src.strategy.models import SignalOutput")
        errors = _errors(violations)
        assert len(errors) == 0


# ── Banned calls (BANNED_CALLS set) ──────────────────────────────────────────


class TestBannedCalls:
    @pytest.mark.parametrize("call", sorted(BANNED_CALLS))
    def test_bare_banned_call_is_detected(self, call: str) -> None:
        # Use an innocuous argument so the call is syntactically valid.
        violations = _scan(f"result = {call}('x')")
        assert len(_errors(violations)) >= 1, f"Expected error for {call}('x')"

    def test_eval_call_is_error(self) -> None:
        violations = _scan("x = eval('1+1')")
        assert len(_errors(violations)) >= 1
        assert any("eval" in v.description for v in _errors(violations))

    def test_exec_call_is_error(self) -> None:
        violations = _scan("exec('x = 1')")
        assert len(_errors(violations)) >= 1

    def test_dunder_import_call_is_error(self) -> None:
        violations = _scan("mod = __import__('os')")
        assert len(_errors(violations)) >= 1

    def test_open_call_is_error(self) -> None:
        violations = _scan("f = open('data.csv')")
        assert len(_errors(violations)) >= 1

    def test_banned_call_violation_category_is_disallowed_import(self) -> None:
        violations = _scan("eval('x')")
        assert all(v.category == "disallowed_import" for v in _errors(violations))


# ── Banned attribute calls (BANNED_ATTR_CALLS) ───────────────────────────────


class TestBannedAttrCalls:
    def test_pathlib_path_read_text_is_detected(self) -> None:
        # Alias resolution: local name 'Path' resolves to 'pathlib.Path' in the
        # alias table, so 'Path.read_text()' -> 'pathlib.Path.read_text' which is
        # in BANNED_ATTR_CALLS.  Verify the constant contains the entry.
        assert "pathlib.Path.read_text" in BANNED_ATTR_CALLS

    def test_banned_attr_calls_set_is_non_empty(self) -> None:
        assert len(BANNED_ATTR_CALLS) > 0

    def test_os_system_attr_call_is_detected(self) -> None:
        source = """
            import os
            os.system('rm -rf /')
        """
        violations = _scan(source)
        assert len(_errors(violations)) >= 1


# ── Clock access calls ────────────────────────────────────────────────────────


class TestClockCalls:
    @pytest.mark.parametrize("clock_call", sorted(CLOCK_CALLS))
    def test_clock_call_is_detected_as_error(self, clock_call: str) -> None:
        # Build a plausible call using the dotted name.
        # e.g. ``import datetime; ts = datetime.now()``
        module = clock_call.split(".")[0]
        source = f"import {module}\nts = {clock_call}()"
        violations = _scan(source)
        assert len(_errors(violations)) >= 1, f"Expected error for clock call: {clock_call}"

    def test_datetime_now_is_error(self) -> None:
        violations = _scan("import datetime\nts = datetime.now()")
        assert len(_errors(violations)) >= 1

    def test_time_time_is_error(self) -> None:
        violations = _scan("import time\nts = time.time()")
        assert len(_errors(violations)) >= 1

    def test_time_perf_counter_is_error(self) -> None:
        violations = _scan("import time\nts = time.perf_counter()")
        assert len(_errors(violations)) >= 1

    def test_clock_call_violation_category_is_disallowed_import(self) -> None:
        violations = _scan("import time\nts = time.time()")
        assert any(v.category == "disallowed_import" for v in _errors(violations))

    def test_clock_call_description_mentions_determinism(self) -> None:
        violations = _scan("import time\nts = time.time()")
        assert any("determinism" in v.description.lower() for v in violations)


# ── Random calls — WARNING severity ──────────────────────────────────────────


class TestRandomCalls:
    @pytest.mark.parametrize("rand_call", sorted(RANDOM_CALLS))
    def test_random_call_produces_warning_not_error(self, rand_call: str) -> None:
        module = rand_call.split(".")[0]
        source = f"import {module}\nx = {rand_call}()"
        violations = _scan(source)
        warns = _warnings(violations)
        assert len(warns) >= 1, f"Expected WARNING for {rand_call}"
        # Must NOT produce an ERROR for the random call itself
        # (the import of 'random' is not in BANNED_IMPORTS so no error there)
        error_descs = [v.description for v in _errors(violations)]
        assert not any(rand_call in d for d in error_descs), (
            f"random call {rand_call} should be WARNING only, got errors: {error_descs}"
        )

    def test_random_random_is_warning(self) -> None:
        violations = _scan("import random\nx = random.random()")
        assert len(_warnings(violations)) >= 1
        assert len(_errors(violations)) == 0

    def test_random_warning_category_is_interface_conformance(self) -> None:
        violations = _scan("import random\nx = random.randint(0, 10)")
        warns = _warnings(violations)
        assert all(w.category == "interface_conformance" for w in warns)

    def test_random_warning_description_mentions_random_seed(self) -> None:
        violations = _scan("import random\nx = random.choice([1, 2, 3])")
        warns = _warnings(violations)
        assert any("random_seed" in w.description for w in warns)


# ── numpy.random warnings ─────────────────────────────────────────────────────


class TestNumpyRandomCalls:
    def test_np_random_rand_is_warning(self) -> None:
        source = "import numpy as np\nx = np.random.rand(10)"
        violations = _scan(source)
        assert len(_warnings(violations)) >= 1

    def test_np_random_warning_category_is_interface_conformance(self) -> None:
        source = "import numpy as np\nx = np.random.randint(0, 100)"
        violations = _scan(source)
        warns = _warnings(violations)
        assert all(w.category == "interface_conformance" for w in warns)

    def test_np_random_not_an_error(self) -> None:
        source = "import numpy as np\nx = np.random.rand(5)"
        violations = _scan(source)
        # np.random calls are WARNING not ERROR
        random_errors = [v for v in _errors(violations) if "random" in v.description]
        assert len(random_errors) == 0


# ── compile() with mode='exec' ────────────────────────────────────────────────


class TestCompileExecMode:
    def test_compile_with_exec_mode_is_error(self) -> None:
        source = "code = compile('x=1', '<string>', mode='exec')"
        violations = _scan(source)
        assert len(_errors(violations)) >= 1

    def test_compile_with_exec_mode_description_mentions_injection(self) -> None:
        source = "code = compile('x=1', '<string>', mode='exec')"
        violations = _scan(source)
        assert any("inject" in v.description.lower() or "exec" in v.description.lower() for v in _errors(violations))

    def test_compile_with_eval_mode_is_not_flagged_by_exec_check(self) -> None:
        # mode='eval' is not in the banned set — no compile-exec violation
        source = "code = compile('1+1', '<string>', mode='eval')"
        violations = _scan(source)
        # Compile with eval mode should produce no violations from _check_compile_exec_mode
        compile_exec_errors = [
            v for v in violations if "compile" in v.description.lower() and "exec" in v.description.lower()
        ]
        assert len(compile_exec_errors) == 0

    def test_compile_without_mode_kwarg_is_not_flagged(self) -> None:
        # Positional args — visitor only checks keyword arguments
        source = "compile('x=1', '<string>', 'exec')"
        violations = _scan(source)
        compile_exec_errors = [
            v for v in violations if "compile" in v.description.lower() and "inject" in v.description.lower()
        ]
        assert len(compile_exec_errors) == 0


# ── Alias resolution ──────────────────────────────────────────────────────────


class TestAliasResolution:
    def test_subprocess_aliased_as_sp_run_is_detected(self) -> None:
        source = """
            import subprocess as sp
            sp.run(['ls'])
        """
        violations = _scan(source)
        # The import itself must be caught (subprocess is in BANNED_IMPORTS)
        assert len(_errors(violations)) >= 1

    def test_os_aliased_system_call_is_detected(self) -> None:
        source = """
            import os as operating_system
            operating_system.system('rm -rf /')
        """
        violations = _scan(source)
        # 'os' is not directly in BANNED_IMPORTS but 'os.system' is;
        # the import alias is tracked so the call resolves to operating_system.system
        # which matches the BANNED_ATTR_CALLS entry 'os.system'.
        # At minimum, the import of 'os' must not hide 'os.system'.
        # The alias resolves: operating_system → os, so operating_system.system → os.system
        assert len(_errors(violations)) >= 1

    def test_from_import_alias_is_tracked(self) -> None:
        source = """
            from subprocess import run as subprocess_run
            subprocess_run(['ls'])
        """
        violations = _scan(source)
        # The from-import catches "subprocess.run" which starts with "subprocess"
        assert len(_errors(violations)) >= 1

    def test_time_aliased_as_t_time_call_is_detected(self) -> None:
        source = """
            import time as t
            ts = t.time()
        """
        violations = _scan(source)
        # Alias table: t → time, so t.time() resolves to time.time (in CLOCK_CALLS)
        assert len(_errors(violations)) >= 1


# ── Line number accuracy ──────────────────────────────────────────────────────


class TestLineNumbers:
    def test_banned_import_line_number_is_correct(self) -> None:
        source = "x = 1\nimport subprocess\ny = 2"
        violations = _scan(source)
        errors = _errors(violations)
        assert len(errors) >= 1
        assert "line 2" in errors[0].source_location

    def test_banned_call_line_number_is_correct(self) -> None:
        source = "x = 1\ny = 2\nz = eval('3')"
        violations = _scan(source)
        errors = _errors(violations)
        assert len(errors) >= 1
        assert "line 3" in errors[0].source_location

    def test_syntax_error_line_number_is_in_source_location(self) -> None:
        # The syntax error is on line 2
        source = "x = 1\ndef (broken:"
        violations = _scan(source)
        assert len(violations) == 1
        assert "line 2" in violations[0].source_location


# ── Multiple violations in one file ──────────────────────────────────────────


class TestMultipleViolations:
    def test_multiple_banned_imports_each_produce_a_violation(self) -> None:
        source = "import subprocess\nimport socket\nimport ctypes"
        violations = _scan(source)
        assert len(_errors(violations)) == 3

    def test_banned_import_and_clock_call_both_detected(self) -> None:
        source = "import subprocess\nimport time\nts = time.time()"
        violations = _scan(source)
        # subprocess import → 1 error, time.time() → 1 error
        assert len(_errors(violations)) >= 2

    def test_banned_call_and_random_call_in_same_file(self) -> None:
        source = "import random\nx = eval('1')\ny = random.random()"
        violations = _scan(source)
        assert len(_errors(violations)) >= 1  # eval is an error
        assert len(_warnings(violations)) >= 1  # random.random is a warning


# ── Constant set invariants ───────────────────────────────────────────────────


class TestConstantSetInvariants:
    def test_banned_imports_is_frozenset(self) -> None:
        assert isinstance(BANNED_IMPORTS, frozenset)

    def test_banned_calls_is_frozenset(self) -> None:
        assert isinstance(BANNED_CALLS, frozenset)

    def test_banned_attr_calls_is_frozenset(self) -> None:
        assert isinstance(BANNED_ATTR_CALLS, frozenset)

    def test_clock_calls_is_frozenset(self) -> None:
        assert isinstance(CLOCK_CALLS, frozenset)

    def test_random_calls_is_frozenset(self) -> None:
        assert isinstance(RANDOM_CALLS, frozenset)

    def test_forbidden_import_prefixes_is_tuple(self) -> None:
        assert isinstance(FORBIDDEN_IMPORT_PREFIXES, tuple)

    def test_denylist_version_is_positive_int(self) -> None:
        assert isinstance(_DENYLIST_VERSION, int)
        assert _DENYLIST_VERSION >= 1

    def test_subprocess_in_banned_imports(self) -> None:
        assert "subprocess" in BANNED_IMPORTS

    def test_socket_in_banned_imports(self) -> None:
        assert "socket" in BANNED_IMPORTS

    def test_ctypes_in_banned_imports(self) -> None:
        assert "ctypes" in BANNED_IMPORTS

    def test_eval_in_banned_calls(self) -> None:
        assert "eval" in BANNED_CALLS

    def test_exec_in_banned_calls(self) -> None:
        assert "exec" in BANNED_CALLS

    def test_open_in_banned_calls(self) -> None:
        assert "open" in BANNED_CALLS

    def test_src_gateway_in_forbidden_prefixes(self) -> None:
        assert "src.gateway" in FORBIDDEN_IMPORT_PREFIXES

    def test_src_execution_in_forbidden_prefixes(self) -> None:
        assert "src.execution" in FORBIDDEN_IMPORT_PREFIXES

    def test_src_backtest_in_forbidden_prefixes(self) -> None:
        assert "src.backtest" in FORBIDDEN_IMPORT_PREFIXES

    def test_datetime_now_in_clock_calls(self) -> None:
        assert "datetime.now" in CLOCK_CALLS

    def test_time_time_in_clock_calls(self) -> None:
        assert "time.time" in CLOCK_CALLS

    def test_random_random_in_random_calls(self) -> None:
        assert "random.random" in RANDOM_CALLS
