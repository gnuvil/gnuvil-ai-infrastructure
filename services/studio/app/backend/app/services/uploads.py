"""Upload intake shared by the Studio image endpoints.

A caller-chosen file name is used both for the local copy under UPLOADS_DIR and for the ComfyUI
upload, so it has to stay a single path component. Shortening with `Path(...).name` is not enough on
its own: `Path("..").name` is still "..", which would write outside the folder. The byte cap keeps one
request from filling the state volume — the API itself has no limit, only the gateway caps the body.
"""

from pathlib import Path

from fastapi import HTTPException, UploadFile

from app.core.config import UPLOADS_DIR

MAX_UPLOAD_BYTES = 25 * 1024 * 1024
_MAX_UPLOAD_MB = MAX_UPLOAD_BYTES // (1024 * 1024)
_BAD_NAME = HTTPException(status_code=400, detail="업로드 파일 이름을 사용할 수 없습니다.")


def safe_name(filename: str | None, default: str) -> str:
    """A single usable path component from a caller-chosen name.

    Directory parts are dropped (`../app.db` becomes `app.db`). Only a name that is itself `.` or
    `..` survives `.name` and would still escape the folder, so that one case is refused.
    """
    name = Path(filename or default).name
    if not name or name in {".", ".."}:
        raise _BAD_NAME
    return name


async def read_upload(file: UploadFile, default: str) -> tuple[str, bytes]:
    """Read one upload, cap its size and reduce its name to a safe single component."""
    name = safe_name(file.filename, default)
    content = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f"업로드 이미지가 너무 큽니다 (최대 {_MAX_UPLOAD_MB}MB).")
    return name, content


def save_upload(name: str, content: bytes) -> Path:
    """Write an upload under UPLOADS_DIR, refusing a name that would leave the folder."""
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    base = UPLOADS_DIR.resolve()
    path = (base / name).resolve()
    if base not in path.parents:
        raise _BAD_NAME
    path.write_bytes(content)
    return path
