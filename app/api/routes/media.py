from __future__ import annotations

from pathlib import Path, PurePosixPath

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import FileResponse, StreamingResponse

from app.api.deps import get_scope_roots, get_settings

router = APIRouter()

_SAFE_MEDIA_MIME_TYPES = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".m4a": "audio/mp4",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".json": "application/json",
    ".ass": "text/plain; charset=utf-8",
}


def _guess_media_type(path: Path) -> str:
    return _SAFE_MEDIA_MIME_TYPES.get(path.suffix.lower(), "application/octet-stream")


def _parse_range_header(range_header: str, file_size: int) -> tuple[int, int] | None:
    """Parse an HTTP Range header (bytes=start-end) for a known file size."""
    if not range_header.lower().startswith("bytes="):
        return None
    spec = range_header[6:].strip()
    if "," in spec or "-" not in spec:
        return None
    start_str, end_str = spec.split("-", 1)
    start_str = start_str.strip()
    end_str = end_str.strip()

    if file_size <= 0:
        return None

    try:
        if not start_str:
            if not end_str:
                return None
            suffix_len = int(end_str)
            if suffix_len <= 0:
                return None
            start = max(0, file_size - suffix_len)
            end = file_size - 1
        else:
            start = int(start_str)
            end = int(end_str) if end_str else file_size - 1
    except ValueError:
        return None

    end = min(end, file_size - 1)
    if start < 0 or start >= file_size or end < start:
        return None
    return start, end


def _iter_file_range(path: Path, start: int, end: int, chunk_size: int = 65536):
    remaining = end - start + 1
    with path.open("rb") as handle:
        handle.seek(start)
        while remaining > 0:
            data = handle.read(min(chunk_size, remaining))
            if not data:
                break
            remaining -= len(data)
            yield data


@router.get("/media/{scope}/{relpath:path}")
def serve_media(scope: str, relpath: str, request: Request) -> Response:
    """Serve media files from allowlisted scopes with traversal protection and HTTP Range support."""
    settings = get_settings(request)
    roots = get_scope_roots(settings)
    if scope not in roots:
        raise HTTPException(status_code=404, detail="Unknown media scope")

    if not relpath or relpath.startswith("/") or "\\" in relpath:
        raise HTTPException(status_code=403, detail="Invalid media path")

    posix_parts = PurePosixPath(relpath).parts
    if any(part in ("..", "") for part in posix_parts):
        raise HTTPException(status_code=403, detail="Path traversal forbidden")

    root_resolved = roots[scope].resolve()
    target = (root_resolved / relpath).resolve()
    if not target.is_relative_to(root_resolved) or target == root_resolved:
        raise HTTPException(status_code=403, detail="Path traversal forbidden")

    if not target.is_file():
        raise HTTPException(status_code=404, detail="Media file not found")

    media_type = _guess_media_type(target)
    file_size = target.stat().st_size
    range_header = request.headers.get("range")

    if range_header:
        parsed = _parse_range_header(range_header, file_size)
        if parsed is None:
            return Response(
                status_code=416,
                headers={"Content-Range": f"bytes */{file_size}", "Accept-Ranges": "bytes"},
            )
        start, end = parsed
        content_length = end - start + 1
        return StreamingResponse(
            _iter_file_range(target, start, end),
            status_code=206,
            media_type=media_type,
            headers={
                "Content-Range": f"bytes {start}-{end}/{file_size}",
                "Content-Length": str(content_length),
                "Accept-Ranges": "bytes",
                "X-Content-Type-Options": "nosniff",
            },
        )

    return FileResponse(
        path=target,
        media_type=media_type,
        headers={
            "Accept-Ranges": "bytes",
            "X-Content-Type-Options": "nosniff",
        },
    )
