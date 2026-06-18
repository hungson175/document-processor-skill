"""Shared config: load .env, enable LangSmith tracing, build Qwen3-VL ChatOpenAI."""
from __future__ import annotations

import os
import random
import re
import time
from pathlib import Path

import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env", override=True)

# LangSmith tracing — override project to this one
os.environ["LANGCHAIN_TRACING_V2"] = "true"
os.environ["LANGCHAIN_PROJECT"] = os.environ.get(
    "DOCPROC_LS_PROJECT", "document-processor"
)
os.environ.setdefault("LANGCHAIN_ENDPOINT", "https://api.smith.langchain.com")

OPENROUTER_API_KEY = os.environ["OPENROUTER_API_KEY"]
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

# Model choices from vision-model benchmarking for RAG/PPTX ingestion
QWEN3_VL_FLAGSHIP = "qwen/qwen3-vl-235b-a22b-instruct"
QWEN3_VL_MEDIUM = "qwen/qwen3-vl-32b-instruct"
QWEN3_VL_SMALL = "qwen/qwen3-vl-8b-instruct"

SAMPLES = ROOT / "data" / "samples"
OUTPUTS = ROOT / "outputs"
OUTPUTS.mkdir(exist_ok=True)


# ---------------------------------------------------------------------------
# Env-driven path helpers (plan v2 §2)
# ---------------------------------------------------------------------------

def input_root() -> Path:
    """Where run_ingest.py walks for source files.

    Defaults to the pilot sample set so existing per-format scripts keep
    working. Override with `DOCPROC_INPUT_ROOT=data/raw/input` for full runs.
    """
    return Path(os.environ.get("DOCPROC_INPUT_ROOT", str(ROOT / "data" / "samples")))


def output_root() -> Path:
    """Where converted .md files are written.

    Defaults to the pilot `outputs/` dir. Override with
    `DOCPROC_OUTPUT_ROOT=data/raw/md` for full runs.
    """
    return Path(os.environ.get("DOCPROC_OUTPUT_ROOT", str(ROOT / "outputs")))


def log_root() -> Path:
    """Where per-format run logs (jsonl) are written.

    Defaults to `<output_root>/_logs` so logs travel with their outputs.
    Override with `DOCPROC_LOG_ROOT=...` for custom locations.
    """
    override = os.environ.get("DOCPROC_LOG_ROOT")
    if override:
        return Path(override)
    return output_root() / "_logs"


# ---------------------------------------------------------------------------
# Retry helper (plan v2 §4)
# ---------------------------------------------------------------------------

_TRANSIENT_HTTP_STATUSES = frozenset({
    429,
    500,
    502,
    503,
    504,
    520,
    521,
    522,
    523,
    524,
    525,
    526,
    527,
})

# Matches "'code': 502" / '"code": 502' / "code=502" in an exception's str().
# LangChain / openai SDK wraps OpenRouter upstream errors as ValueError whose
# str() is a python dict repr; see the 11:19 full-corpus abort post-mortem.
_WRAPPED_CODE_RE = re.compile(
    r"""['"]?code['"]?\s*[:=]\s*(\d{3})"""
)


def _extract_http_code(exc: BaseException) -> int | None:
    """Best-effort HTTP status extraction from various exception shapes.

    Order of precedence:
      1. httpx.HTTPStatusError — native, authoritative
      2. openai SDK exceptions with `status_code` attr — also authoritative
      3. Any exception whose `str()` contains a "'code': NNN" substring
         (covers LangChain's ValueError-wrapped openrouter errors)

    Returns None if no code can be extracted.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code
    code = getattr(exc, "status_code", None)
    if isinstance(code, int):
        return code
    m = _WRAPPED_CODE_RE.search(str(exc))
    if m:
        return int(m.group(1))
    return None


def _is_transient(exc: BaseException) -> bool:
    """True if `exc` represents a retryable upstream condition.

    Covers:
      - httpx transport failures (ConnectError, ReadTimeout, ...)
      - any exception carrying a transient HTTP status code (429, 5xx)
        via the native path OR a wrapped ValueError via regex extraction
      - openai SDK RateLimitError / APIConnectionError / APITimeoutError
        when the package is importable
    """
    if isinstance(exc, httpx.TransportError):
        # TransportError covers ConnectError, ReadTimeout, WriteTimeout,
        # ReadError, WriteError, NetworkError, etc.
        return True
    code = _extract_http_code(exc)
    if code is not None:
        return code in _TRANSIENT_HTTP_STATUSES
    # Best-effort: treat openai SDK transient errors as retryable if the
    # package is importable. Not a hard dependency for unit tests.
    try:
        import openai  # type: ignore
    except ImportError:
        return False
    return isinstance(
        exc,
        (
            getattr(openai, "RateLimitError", tuple()),
            getattr(openai, "APIConnectionError", tuple()),
            getattr(openai, "APITimeoutError", tuple()),
        ),
    )


def invoke_with_retry(
    llm,
    messages,
    *,
    max_attempts: int = 5,
    base_delay: float = 2.0,
):
    """Call `llm.invoke(messages)` with exponential backoff on transient errors.

    Retry schedule (jittered): ~base_delay, 2*base_delay, 4*base_delay, ...
    On a non-transient exception or after `max_attempts`, re-raise.
    Pitfalls §HTTP: keeps concurrency at 4 — this helper only adds
    per-call resilience, not extra parallelism.
    """
    last_exc: BaseException | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            return llm.invoke(messages)
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            is_last = attempt == max_attempts
            if is_last or not _is_transient(exc):
                raise
            delay = base_delay * (2 ** (attempt - 1)) + random.uniform(0, 1)
            print(
                f"  retry {attempt}/{max_attempts - 1} after {delay:.1f}s "
                f"({type(exc).__name__})"
            )
            time.sleep(delay)
    # Unreachable — the loop either returns or re-raises — but keep mypy happy.
    assert last_exc is not None
    raise last_exc


def build_qwen_vl(
    model: str = QWEN3_VL_MEDIUM,
    temperature: float = 0.0,
    *,
    timeout: float | None = None,
):
    """ChatOpenAI wired to OpenRouter + LangSmith-traced.

    timeout: per-request HTTP timeout in seconds (passed to the openai client so
    a single slow API call cannot hang forever). None keeps the SDK default.
    """
    from langchain_openai import ChatOpenAI

    return ChatOpenAI(
        model=model,
        temperature=temperature,
        api_key=OPENROUTER_API_KEY,
        base_url=OPENROUTER_BASE_URL,
        default_headers={
            "HTTP-Referer": "https://github.com/hungson175/document-processor-skill",
            "X-Title": "document-processor",
        },
        max_tokens=8192,
        timeout=timeout,
    )


def b64_png(path: Path) -> str:
    import base64
    return base64.b64encode(path.read_bytes()).decode()
