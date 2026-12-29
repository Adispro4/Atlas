"""Public API surface for the src.data package.

Exposes the Research Connection Client as the primary interface consumed
by research.py and downstream data pipeline modules.

ResearchClient is imported lazily (not at package level) because it depends
on ibapi which may not be installed in all environments (e.g., sweep-only
machines without TWS API). Consumers that need it import directly:
    from src.data.research_client import ResearchClient
"""

__all__: list[str] = ["ResearchClient"]


def __getattr__(name: str) -> type:
    """Lazy import for ResearchClient — avoids ibapi dependency at package load."""
    if name == "ResearchClient":
        from src.data.research_client import ResearchClient

        return ResearchClient
    msg = f"module 'src.data' has no attribute {name!r}"
    raise AttributeError(msg)
