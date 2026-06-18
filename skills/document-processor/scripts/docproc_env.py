"""Self-contained environment bootstrap for the document-processor skill.

Makes the vendored converters importable and wires the OpenRouter key + disables
LangSmith tracing — WITHOUT depending on any external project (everything the
converters need is vendored alongside this file).

Import this FIRST in any entry-point script:
    from docproc_env import bootstrap; bootstrap()
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent


def _load_openrouter_key() -> None:
    if os.environ.get("OPENROUTER_API_KEY"):
        return
    # Look in common credential locations; harmless if none exist.
    candidates = [Path.home() / "dev" / ".env", Path.cwd() / ".env", SCRIPTS_DIR.parent / ".env"]
    for env_file in candidates:
        if not env_file.exists():
            continue
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("OPENROUTER_API_KEY="):
                val = line.split("=", 1)[1].strip().strip('"').strip("'")
                if val:
                    os.environ["OPENROUTER_API_KEY"] = val
                    return


def bootstrap() -> None:
    """Put the vendored scripts on sys.path, load the key, disable tracing."""
    _load_openrouter_key()
    if not os.environ.get("OPENROUTER_API_KEY"):
        # Allow import (for --help / unit logic) but the VLM calls will fail clearly.
        os.environ.setdefault("OPENROUTER_API_KEY", "MISSING-set-OPENROUTER_API_KEY")
    p = str(SCRIPTS_DIR)
    if p not in sys.path:
        sys.path.insert(0, p)
    import common  # noqa: F401  (vendored; sets LANGCHAIN_TRACING_V2=true at import)
    os.environ["LANGCHAIN_TRACING_V2"] = "false"  # no LangSmith key in skill context
