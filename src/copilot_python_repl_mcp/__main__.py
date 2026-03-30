from __future__ import annotations

if __package__ in {None, ""}:
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from copilot_python_repl_mcp.server import main


if __name__ == "__main__":
    main()
