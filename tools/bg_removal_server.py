"""
Tiny local HTTP server exposing the same ONNX/U2Net background-removal model used for league/
team/robot image uploads (see backend/app/core/bg_removal.py), so sprite_extractor.html - a
plain static HTML page with no Python runtime of its own - can offer it as an option.

Run from the backend venv (it already has onnxruntime/Pillow/fastapi/uvicorn installed):

    cd backend && source venv/bin/activate && python ../tools/bg_removal_server.py

Then in the sprite extractor page, tick "Use ML background removal" - it POSTs each crop's PNG
bytes to http://localhost:8765/remove-bg and uses the returned (already-transparent) PNG in
place of the raw crop, before any chroma key is applied on top.
"""
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent / "backend"
sys.path.insert(0, str(BACKEND_DIR))

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response

from app.core.bg_removal import remove_background

app = FastAPI()

# The tool is opened as a local file:// page (or a plain static server on some other port), so
# its fetch() calls carry an Origin the browser won't let a same-origin-only server answer -
# wide open here is fine since this only ever listens on localhost for one developer's own use.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["POST"],
    allow_headers=["*"],
)


@app.post("/remove-bg")
async def remove_bg(request: Request) -> Response:
    image_bytes = await request.body()
    result = remove_background(image_bytes)
    return Response(content=result, media_type="image/png")


if __name__ == "__main__":
    import uvicorn

    print("Background removal server running at http://127.0.0.1:8765/remove-bg")
    uvicorn.run(app, host="127.0.0.1", port=8765)
