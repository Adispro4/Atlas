"""Unit tests for src/data/__init__.py — Task 5.1.

Validates the package init structure: __all__ declaration, module docstring,
and that the import path is correctly declared.

NOTE: The ResearchClient import inside src/data/__init__.py is intentionally
deferred until Task 6.1 creates src/data/research_client.py. These tests
validate only the structural / static properties of the package init that
can be confirmed WITHOUT importing the live module.

Requirement Trace: Req 8.4
"""

import ast
from pathlib import Path

import pytest


# Absolute path to the module under test — avoids triggering the import of
# research_client.py which does not exist yet (Task 6.1).
_DATA_INIT_PATH: Path = Path(__file__).resolve().parent.parent.parent.parent / "src" / "data" / "__init__.py"


def _parse_init_module() -> ast.Module:
    """Parse src/data/__init__.py into an AST without executing it."""
    source = _DATA_INIT_PATH.read_text(encoding="utf-8")
    return ast.parse(source, filename=str(_DATA_INIT_PATH))


class TestDataPackageInitStructure:
    """Static structure tests for src/data/__init__.py."""

    def test_file_exists(self) -> None:
        """src/data/__init__.py must exist on disk."""
        assert _DATA_INIT_PATH.exists(), f"src/data/__init__.py not found at: {_DATA_INIT_PATH}"

    def test_file_is_valid_python(self) -> None:
        """src/data/__init__.py must be syntactically valid Python."""
        # If _parse_init_module raises SyntaxError the test fails with context.
        tree = _parse_init_module()
        assert isinstance(tree, ast.Module)

    def test_module_has_docstring(self) -> None:
        """src/data/__init__.py must have a module-level docstring."""
        tree = _parse_init_module()
        first_stmt = tree.body[0] if tree.body else None
        assert isinstance(first_stmt, ast.Expr), (
            "First statement of src/data/__init__.py must be a docstring expression."
        )
        assert isinstance(first_stmt.value, ast.Constant), "First expression must be a string constant (docstring)."
        assert isinstance(first_stmt.value.value, str), "Docstring value must be a str."
        assert len(first_stmt.value.value.strip()) > 0, "Module docstring must not be empty."

    def test_all_declaration_exists(self) -> None:
        """src/data/__init__.py must declare __all__."""
        tree = _parse_init_module()
        all_assignments = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "__all__" for target in node.targets)
        ]
        # Also accept annotated assignment: __all__: list[str] = [...]
        annotated_assignments = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "__all__"
        ]
        assert all_assignments or annotated_assignments, "src/data/__init__.py must declare __all__."

    def test_all_contains_exactly_research_client(self) -> None:
        """__all__ must contain exactly ['ResearchClient']."""
        tree = _parse_init_module()

        # Collect the value node of the __all__ assignment.
        all_value_node = None
        for node in ast.walk(tree):
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "__all__":
                all_value_node = node.value
                break
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "__all__":
                        all_value_node = node.value
                        break

        assert all_value_node is not None, "__all__ assignment value could not be found."
        assert isinstance(all_value_node, ast.List), "__all__ must be assigned a list literal."

        exported_names: list[str] = []
        for elt in all_value_node.elts:
            assert isinstance(elt, ast.Constant) and isinstance(elt.value, str), (
                "Each element of __all__ must be a string constant."
            )
            exported_names.append(elt.value)

        assert exported_names == ["ResearchClient"], (
            f"__all__ must be exactly ['ResearchClient'], got {exported_names!r}"
        )

    def test_research_client_import_is_declared(self) -> None:
        """src/data/__init__.py must attempt to import ResearchClient from research_client."""
        tree = _parse_init_module()

        # Look for: from src.data.research_client import ResearchClient
        import_nodes = [node for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]

        found = any(
            node.module == "src.data.research_client" and any(alias.name == "ResearchClient" for alias in node.names)
            for node in import_nodes
        )
        assert found, "src/data/__init__.py must contain: 'from src.data.research_client import ResearchClient'"

    def test_no_logic_in_init(self) -> None:
        """src/data/__init__.py must contain no business logic.

        Only imports, ``__all__``, and the PEP 562 ``__getattr__`` lazy-import
        shim are permitted. The shim is a deliberate architectural decision
        documented in the module itself: ``ResearchClient`` pulls in ``ibapi``,
        so importing it at package level would make ``ibapi`` a hard
        dependency of every ``import src.data.historical.*`` — including the
        research/backtest path, which never touches the broker API. The
        top-level statements are asserted separately below; this test confirms
        no logic construct appears anywhere *other than* inside that shim.
        """
        tree = _parse_init_module()

        forbidden_node_types = (
            ast.AsyncFunctionDef,
            ast.ClassDef,
            ast.For,
            ast.While,
            ast.With,
            ast.Try,
        )

        for node in ast.walk(tree):
            assert not isinstance(node, forbidden_node_types), (
                f"src/data/__init__.py must not contain {type(node).__name__} nodes — "
                "only imports, __all__, and the __getattr__ lazy-import shim are allowed."
            )

        # The only function permitted is the PEP 562 module-level __getattr__.
        functions = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)]
        function_names = sorted(fn.name for fn in functions)
        assert function_names in ([], ["__getattr__"]), (
            f"src/data/__init__.py may only define the __getattr__ lazy-import shim, found: {function_names}"
        )

        # Any `if` must live inside that shim (its name dispatch), never at module scope.
        shim_if_nodes = {id(n) for fn in functions for n in ast.walk(fn) if isinstance(n, ast.If)}
        module_level_ifs = [
            node for node in ast.walk(tree) if isinstance(node, ast.If) and id(node) not in shim_if_nodes
        ]
        assert not module_level_ifs, (
            "src/data/__init__.py must not contain module-level `if` statements — "
            "conditional logic is only permitted inside the __getattr__ shim."
        )

    def test_top_level_statements_are_docstring_all_and_getattr_only(self) -> None:
        """The module body itself contains nothing but the three permitted forms.

        Walking the AST alone cannot distinguish "logic nested in the shim"
        from "logic at import time", so this pins the module body explicitly:
        a docstring, the ``__all__`` assignment, imports, and the
        ``__getattr__`` definition. Anything else executing at package import
        would be a real regression.
        """
        tree = _parse_init_module()

        for index, node in enumerate(tree.body):
            if index == 0 and isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
                continue  # module docstring
            if isinstance(node, ast.AnnAssign | ast.Assign):
                targets = [node.target] if isinstance(node, ast.AnnAssign) else list(node.targets)
                names = {t.id for t in targets if isinstance(t, ast.Name)}
                assert names == {"__all__"}, f"unexpected module-level assignment to {sorted(names)}"
                continue
            if isinstance(node, ast.Import | ast.ImportFrom):
                continue
            if isinstance(node, ast.FunctionDef) and node.name == "__getattr__":
                continue
            raise AssertionError(
                f"unexpected top-level {type(node).__name__} in src/data/__init__.py at body index {index}"
            )

    def test_getattr_shim_raises_attribute_error_for_unknown_name(self) -> None:
        """The lazy-import shim must fail loudly for names it does not provide.

        Guards the fail-fast contract: a typo'd import surfaces as
        AttributeError rather than silently returning None.
        """
        import src.data

        with pytest.raises(AttributeError, match="no attribute"):
            _ = src.data.NotARealExportedName

    def test_no_print_statements(self) -> None:
        """src/data/__init__.py must not contain any print() calls."""
        tree = _parse_init_module()
        print_calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print"
        ]
        assert not print_calls, "src/data/__init__.py must not contain print() calls."

    def test_lazy_import_returns_research_client_class(self) -> None:
        """Accessing src.data.ResearchClient must return the actual class."""
        import src.data
        from src.data.research_client import ResearchClient

        assert src.data.ResearchClient is ResearchClient
