"""Dashboard package — FastAPI + HTMX web UI.

Bound exclusively to ``127.0.0.1`` per ``tech_constraints.md`` §7.
"""

from src.dashboard.live_api import create_live_api


__all__: list[str] = ["create_live_api"]
