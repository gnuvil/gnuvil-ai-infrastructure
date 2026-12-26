"""Shared Studio backend path setup and missing-dependency guard for unit tests."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

DEPENDENCIES = frozenset({
    "aiohttp",
    "PIL",
    "fastapi",
    "pydantic",
    "starlette",
    "multipart",
    "python_multipart",
    "httpx",
})


def backend_on_path() -> None:
    """Put Studio's backend and repository scripts on sys.path (idempotent)."""
    for entry in (ROOT / "services/studio/app/backend", ROOT / "scripts"):
        path = str(entry)
        if path not in sys.path:
            sys.path.insert(0, path)


def is_missing_studio_dependency(error: BaseException) -> bool:
    """Return True only when ``error`` stems from an uninstalled Studio dependency."""
    if isinstance(error, ModuleNotFoundError):
        top = (error.name or "").split(".", 1)[0]
        return top in DEPENDENCIES
    # FastAPI raises RuntimeError('Form data requires "python-multipart" to be installed...')
    # when routes declare Form()/File() without python-multipart installed.
    return isinstance(error, RuntimeError) and "python-multipart" in str(error)
