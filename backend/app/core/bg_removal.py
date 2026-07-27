"""Background removal for RGB image uploads (see app.core.storage) - runs the U2Net saliency
model directly via onnxruntime, reimplementing just the plain (non-alpha-matted) cutout path
that the `rembg` package itself does by default.

Not using the `rembg` package: it unconditionally imports `pymatting` at module load (for its
optional alpha-matting edge refinement, which is off by default and which we don't use), and
pymatting depends on numba -> llvmlite, which has no prebuilt wheel for macOS x86_64 on Python
3.12 - only a from-source build against a precisely matched local LLVM. onnxruntime, numpy and
Pillow all have working wheels here, and are all this plain cutout path actually needs. The
model file and preprocessing/postprocessing below are the same ones rembg's own U2netSession
uses, so results should match its default (non-matted) output.
"""
import io
from pathlib import Path
from urllib.request import urlretrieve

import numpy as np
import onnxruntime as ort
from PIL import Image

MODEL_DIR = Path(__file__).parent / "bg_removal_models"
MODEL_PATH = MODEL_DIR / "u2net.onnx"
MODEL_URL = "https://github.com/danielgatis/rembg/releases/download/v0.0.0/u2net.onnx"

_MEAN = (0.485, 0.456, 0.406)
_STD = (0.229, 0.224, 0.225)
_INPUT_SIZE = (320, 320)

_session: ort.InferenceSession | None = None


def _ensure_model() -> Path:
    if not MODEL_PATH.exists():
        MODEL_DIR.mkdir(parents=True, exist_ok=True)
        tmp_path = MODEL_PATH.with_suffix(".onnx.part")
        urlretrieve(MODEL_URL, tmp_path)
        tmp_path.rename(MODEL_PATH)
    return MODEL_PATH


def _get_session() -> ort.InferenceSession:
    global _session
    if _session is None:
        _session = ort.InferenceSession(str(_ensure_model()), providers=["CPUExecutionProvider"])
    return _session


def _predict_mask(img: Image.Image) -> Image.Image:
    """Runs U2Net saliency detection, returning a grayscale mask the same size as `img`."""
    resized = img.resize(_INPUT_SIZE, Image.Resampling.LANCZOS)
    arr = np.array(resized).astype(np.float32)
    arr = arr / max(float(arr.max()), 1e-6)
    normalized = np.zeros((*_INPUT_SIZE, 3), dtype=np.float32)
    for c in range(3):
        normalized[:, :, c] = (arr[:, :, c] - _MEAN[c]) / _STD[c]
    tensor = np.expand_dims(normalized.transpose(2, 0, 1), 0).astype(np.float32)

    session = _get_session()
    outputs = session.run(None, {session.get_inputs()[0].name: tensor})
    pred = outputs[0][:, 0, :, :]
    pred = (pred - pred.min()) / (pred.max() - pred.min())
    mask = Image.fromarray((np.squeeze(pred).clip(0, 1) * 255).astype("uint8"), mode="L")
    return mask.resize(img.size, Image.Resampling.LANCZOS)


def remove_background(image_bytes: bytes) -> bytes:
    """Takes raw image bytes (any Pillow-readable format) and returns PNG bytes with the
    background replaced by transparency. Runs synchronously/CPU-bound - callers should offload
    to a thread (see storage.save_image_upload)."""
    img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    mask = _predict_mask(img)
    rgba = img.convert("RGBA")
    empty = Image.new("RGBA", img.size, (0, 0, 0, 0))
    cutout = Image.composite(rgba, empty, mask)
    out = io.BytesIO()
    cutout.save(out, format="PNG")
    return out.getvalue()
