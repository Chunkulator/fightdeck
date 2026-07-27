from pathlib import Path

from fastapi.templating import Jinja2Templates

STATIC_DIR = Path(__file__).parent.parent / "static"

templates = Jinja2Templates(directory=Path(__file__).parent.parent / "templates")


def static_url(path: str) -> str:
    """/static/<path> with a cache-busting ?v=<mtime> - Starlette's StaticFiles sends no
    Cache-Control header, so browsers fall back to heuristic caching and can serve a stale
    live.js/style.css even on a normal reload. Keying the query string off the file's own
    mtime means the URL only changes when the file actually does, so unrelated requests still
    benefit from the browser's cache."""
    full_path = STATIC_DIR / path
    try:
        version = int(full_path.stat().st_mtime)
    except OSError:
        version = 0
    return f"/static/{path}?v={version}"


templates.env.globals["static_url"] = static_url
