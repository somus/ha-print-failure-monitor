"""A small on-device image model that scores frames between decision-model checks.

ConvNeXt-Atto distilled from the decision model's answers, run in plain numpy so it needs no extra
packages. It never decides a failure: a high score only asks for a decision-model check sooner.
Kept free of Home Assistant imports so it can be tested standalone.
"""

from __future__ import annotations

import io
from pathlib import Path

import numpy as np
from PIL import Image

WEIGHTS = Path(__file__).parent / "model" / "convnext_atto.npz"
SIZE = 256
MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)
DEPTHS = (2, 2, 6, 2)


def _layer_norm(x: np.ndarray, w: np.ndarray, b: np.ndarray) -> np.ndarray:
    mean = x.mean(-1, keepdims=True)
    var = ((x - mean) ** 2).mean(-1, keepdims=True)
    return (x - mean) / np.sqrt(var + 1e-6) * w + b


def _gelu(x: np.ndarray) -> np.ndarray:
    # tanh form: numpy has no erf, and the difference from exact GELU is far below what changes a score
    return 0.5 * x * (1 + np.tanh(0.7978845608 * (x + 0.044715 * x**3)))


def _patchify(x: np.ndarray, w: np.ndarray, b: np.ndarray, k: int) -> np.ndarray:
    """Non-overlapping k x k convolution with stride k, on (H, W, C) input; w is (out, in, k, k)."""
    h, wd, c = x.shape
    patches = x.reshape(h // k, k, wd // k, k, c).transpose(0, 2, 1, 3, 4).reshape(h // k, wd // k, k * k * c)
    return patches @ w.transpose(2, 3, 1, 0).reshape(k * k * c, -1) + b


def _depthwise7(x: np.ndarray, w: np.ndarray, b: np.ndarray) -> np.ndarray:
    """7 x 7 depthwise convolution with padding 3, on (H, W, C) input; w is (C, 1, 7, 7)."""
    h, wd, _ = x.shape
    padded = np.pad(x, ((3, 3), (3, 3), (0, 0)))
    out = np.broadcast_to(b, x.shape).copy()
    kernel = w[:, 0].transpose(1, 2, 0)
    for i in range(7):
        for j in range(7):
            out += padded[i : i + h, j : j + wd] * kernel[i, j]
    return out


class LocalModel:
    """Scores a frame with one probability per question it was trained on."""

    def __init__(self, path: Path = WEIGHTS) -> None:
        with np.load(path) as data:
            self.w = {k: data[k].astype(np.float32) for k in data.files if k not in ("questions", "temps")}
            self.questions = [str(q) for q in data["questions"]]
            self.temps = data["temps"].astype(np.float32)

    def features(self, x: np.ndarray) -> np.ndarray:
        w = self.w
        x = _layer_norm(_patchify(x, w["stem.0.weight"], w["stem.0.bias"], 4), w["stem.1.weight"], w["stem.1.bias"])
        for s, depth in enumerate(DEPTHS):
            p = f"stages.{s}."
            if s:
                x = _layer_norm(x, w[p + "downsample.0.weight"], w[p + "downsample.0.bias"])
                x = _patchify(x, w[p + "downsample.1.weight"], w[p + "downsample.1.bias"], 2)
            for i in range(depth):
                q = f"{p}blocks.{i}."
                y = _depthwise7(x, w[q + "conv_dw.weight"], w[q + "conv_dw.bias"])
                y = _layer_norm(y, w[q + "norm.weight"], w[q + "norm.bias"])
                y = _gelu(y @ w[q + "mlp.fc1.weight"][:, :, 0, 0].T + w[q + "mlp.fc1.bias"])
                y = y @ w[q + "mlp.fc2.weight"][:, :, 0, 0].T + w[q + "mlp.fc2.bias"]
                x = x + y * w[q + "gamma"]
        return _layer_norm(x.mean((0, 1)), w["head.norm.weight"], w["head.norm.bias"])

    def score(self, image: bytes, crop: list[float] | None = None) -> dict[str, float]:
        """Probability per question for one camera frame, cut to crop ([left, top, right, bottom] fractions).

        Blocking; run in an executor.
        """
        img = Image.open(io.BytesIO(image)).convert("RGB")
        if crop:
            left, top, right, bottom = crop
            w, h = img.size
            img = img.crop((round(left * w), round(top * h), round(right * w), round(bottom * h)))
        img = img.resize((SIZE, SIZE), Image.Resampling.BILINEAR)
        x = (np.asarray(img, dtype=np.float32) / 255 - MEAN) / STD
        logits = self.features(x) @ self.w["single.weight"].T + self.w["single.bias"]
        probs = 1 / (1 + np.exp(-logits / self.temps))
        return {q: float(p) for q, p in zip(self.questions, probs, strict=True)}
