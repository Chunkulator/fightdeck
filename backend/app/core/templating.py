from pathlib import Path

from fastapi.templating import Jinja2Templates

from app.services.simulation import synthetic_entrant_photo_url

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

# Registered here (see synthetic_entrant_photo_url's own docstring) so weight_class_simulate.html
# can call it directly without every render call site in stage_design.py needing to thread it
# through the template context - same reasoning as static_url above.
templates.env.globals["synthetic_entrant_photo_url"] = synthetic_entrant_photo_url
