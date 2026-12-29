"""Research CLI entry point — offline data management, backtesting, AI generation.

Thin wrapper that delegates to src.cli.research.commands.main().
"""

from src.cli.research.commands import main


if __name__ == "__main__":
    main()
