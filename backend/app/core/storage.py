"""Image upload storage - dev placeholder.

Saves to local disk under app/static/uploads/ and returns a URL under /static/, standing in
for the Cloudflare R2 presigned-PUT flow described in docs/ARCHITECTURE.md #3 until that's
wired up. Swapping to R2 later only means changing save_image_upload/delete_image_upload -
callers just deal with a URL string either way.

Uploads without an alpha channel (plain RGB - e.g. any JPEG, or a PNG/WEBP with no transparency)
get their background stripped via app.core.bg_removal before saving, so every stored logo/photo
ends up on a transparent background either way. Whenever that runs, the original upload is also
kept alongside the result under bg_removal_dataset/ - a training set for fine-tuning a
purpose-built background remover later, per the pair (original RGB, cutout RGBA) it produces.
"""
import asyncio
import io
import uuid
from pathlib import Path

from fastapi import UploadFile
from PIL import Image

from app.core.bg_removal import remove_background

APP_DIR = Path(__file__).parent.parent
STATIC_DIR = APP_DIR / "static"
UPLOADS_DIR = STATIC_DIR / "uploads"
BG_REMOVAL_DATASET_DIR = APP_DIR.parent / "bg_removal_dataset"

MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5MB
_ALLOWED_CONTENT_TYPES = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
}


class InvalidImageUpload(Exception):
    pass


def _has_alpha(image: Image.Image) -> bool:
    if image.mode in ("RGBA", "LA"):
        return True
    return image.mode == "P" and "transparency" in image.info


def _save_training_pair(subdir: str, uid: str, original_bytes: bytes, original_ext: str, result_bytes: bytes) -> None:
    """Best-effort - a failure here shouldn't break the upload itself."""
    try:
        dest_dir = BG_REMOVAL_DATASET_DIR / subdir
        dest_dir.mkdir(parents=True, exist_ok=True)
        (dest_dir / f"{uid}_original.{original_ext}").write_bytes(original_bytes)
        (dest_dir / f"{uid}_result.png").write_bytes(result_bytes)
    except OSError:
        pass


async def save_image_upload(file: UploadFile, subdir: str) -> str:
    """Validates and saves an uploaded image, returning its public URL (e.g.
    "/static/uploads/robots/<uuid>.png"). Raises InvalidImageUpload on a bad content type, an
    over-size file, or a file that isn't actually a readable image."""
    ext = _ALLOWED_CONTENT_TYPES.get(file.content_type)
    if ext is None:
        raise InvalidImageUpload(f"Unsupported file type: {file.content_type}")

    contents = await file.read()
    if len(contents) > MAX_UPLOAD_BYTES:
        raise InvalidImageUpload("File too large (max 5MB)")

    try:
        image = Image.open(io.BytesIO(contents))
        image.load()
    except Exception as e:
        raise InvalidImageUpload("Not a readable image") from e

    uid = uuid.uuid4().hex
    out_bytes, out_ext = contents, ext
    if not _has_alpha(image):
        out_bytes = await asyncio.to_thread(remove_background, contents)
        out_ext = "png"
        _save_training_pair(subdir, uid, contents, ext, out_bytes)

    dest_dir = UPLOADS_DIR / subdir
    dest_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{uid}.{out_ext}"
    (dest_dir / filename).write_bytes(out_bytes)

    return f"/static/uploads/{subdir}/{filename}"


def delete_image_upload(url: str | None) -> None:
    """Best-effort cleanup of a previously-uploaded file when it's being replaced. No-ops for
    anything that isn't one of our own /static/uploads/ URLs. Doesn't touch bg_removal_dataset/
    - that's kept permanently as training data regardless of what happens to the live asset."""
    if not url or not url.startswith("/static/uploads/"):
        return
    path = STATIC_DIR / url.removeprefix("/static/")
    path.unlink(missing_ok=True)
