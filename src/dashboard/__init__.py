"""Dashboard package — FastAPI + HTMX web UI.

Bound exclusively to ``127.0.0.1`` per ``tech_constraints.md`` §7.
"""

from src.dashboard.position_routes import create_position_app


__all__: list[str] = ["create_position_app"]
