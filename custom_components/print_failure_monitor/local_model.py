"""A small on-device image model that scores frames between decision-model checks.

ConvNeXt-Atto distilled from the decision model's answers, run in plain numpy so it needs no extra
packages. It never decides a failure: a high score only asks for a decision-model check sooner.

It keeps learning on the printer it watches: every decision-model check is a labelled frame from this
camera, and after each print the output layer is refit on them (the backbone stays fixed). A shipped
anchor set of failures from other printers is mixed into every refit, so a printer that rarely fails
can't teach it that everything is clean. Kept free of Home Assistant imports so it can be tested
standalone.
"""

from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path

import numpy as np
from PIL import Image

WEIGHTS = Path(__file__).parent / "model" / "convnext_atto.npz"
SIZE = 256
MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)
DEPTHS = (2, 2, 6, 2)

# Learning: the questions whose output layer is refit, the pull toward the shipped weights, the frames kept
LEARNED = ("spaghetti", "detached", "nozzle_blob")
PULL = 0.01
MIN_FRAMES = 100
MAX_FRAMES = 3000
MAX_FAILURES = 1000
# A printer's failures weigh up to this many times their share of its frames in a refit, and never more than its
# clean frames. Averaged per frame, a few dozen failures among thousands of clean frames barely counted.
FAILURE_WEIGHT = 5
FIRES_AT = 0.4
# Never trained on, only used to judge a refit: every 4th anchor failure, and every 5th clean frame from a
# scheduled check (an unbiased sample of this printer, unlike checks the model itself asked for)
ANCHOR_HELD_EVERY = 4
HELD_EVERY = 5
# A refit that fails those checks is tried again part of the way from the shipped outputs, largest step first
STEPS = (1.0, 0.75, 0.5, 0.25)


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


def _failing(questions: list[str], t: np.ndarray) -> np.ndarray:
    """Frames the decision model called a failure on any learned question."""
    cols = [questions.index(q) for q in LEARNED]
    return np.nan_to_num(t[:, cols], nan=0).max(1) > 0.5


def _sigmoid(z: np.ndarray) -> np.ndarray:
    return 0.5 * (1 + np.tanh(z / 2))  # the logistic function, without overflow for large |z|


def fit_output(parts: list[tuple[np.ndarray, np.ndarray, float]], w0: np.ndarray, b0: float, pull: float = PULL):
    """Logistic refit of one output from (features, teacher probability, weight) sets, by Newton steps.

    Each set's loss is averaged on its own and scaled by its weight, so the anchor set counts as much as this
    printer's clean frames however many there are, and pull * |w - w0|^2 keeps the result near the shipped output.
    """
    parts = [(np.hstack([x, np.ones((len(x), 1), np.float32)]), t, wt) for x, t, wt in parts if len(x)]
    v0 = np.append(w0, b0).astype(np.float64)
    v = v0.copy()
    for _ in range(20):
        grad = 2 * pull * (v - v0)
        hess = 2 * pull * np.eye(len(v))
        for x, t, wt in parts:
            p = _sigmoid(x @ v)
            grad += wt * x.T @ (p - t) / len(x)
            hess += wt * (x.T * (p * (1 - p) / len(x))) @ x
        step = np.linalg.solve(hess, grad)
        v -= step
        if np.abs(step).max() < 1e-6:
            break
    return v[:-1].astype(np.float32), float(v[-1])


class LocalModel:
    """Scores a frame with one probability per question it was trained on."""

    def __init__(self, path: Path = WEIGHTS) -> None:
        self.version = hashlib.sha256(path.read_bytes()).hexdigest()[:16]  # learned frames belong to one version
        with np.load(path) as data:
            meta = ("questions", "temps", "anchor_x", "anchor_t")
            self.w = {k: data[k].astype(np.float32) for k in data.files if k not in meta}
            self.questions = [str(q) for q in data["questions"]]
            temps = data["temps"].astype(np.float32)
            self.anchor_x = data["anchor_x"].astype(np.float32)
            self.anchor_t = data["anchor_t"].astype(np.float32)
        self.anchor_held = np.zeros(len(self.anchor_t), bool)
        self.anchor_held[np.flatnonzero(_failing(self.questions, self.anchor_t))[::ANCHOR_HELD_EVERY]] = True
        # The output layer with temperatures folded in. Never changed: each printer's Learner keeps its own copy
        # with the LEARNED rows refit, so one LocalModel can serve every printer.
        self.shipped = (self.w["single.weight"] / temps[:, None], self.w["single.bias"] / temps)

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

    def embed(self, image: bytes, crop: list[float] | None = None) -> np.ndarray:
        """The output layer's input for one camera frame, cut to crop ([left, top, right, bottom] fractions)."""
        img = Image.open(io.BytesIO(image)).convert("RGB")
        if crop:
            left, top, right, bottom = crop
            w, h = img.size
            img = img.crop((round(left * w), round(top * h), round(right * w), round(bottom * h)))
        img = img.resize((SIZE, SIZE), Image.Resampling.BILINEAR)
        return self.features((np.asarray(img, dtype=np.float32) / 255 - MEAN) / STD)

    def probs(self, feats: np.ndarray, out: tuple[np.ndarray, np.ndarray] | None = None) -> np.ndarray:
        """Probabilities for features of shape (..., features), one column per question."""
        w, b = out or self.shipped
        return _sigmoid(feats @ w.T + b)

    def score(
        self, image: bytes, crop: list[float] | None = None, out: tuple[np.ndarray, np.ndarray] | None = None
    ) -> dict[str, float]:
        """Probability per question for one camera frame, with a printer's output layer or the shipped one.

        Blocking; run in an executor.
        """
        probs = self.probs(self.embed(image, crop), out)
        return {q: float(p) for q, p in zip(self.questions, probs, strict=True)}


class Learner:
    """This printer's labelled frames, and the output layer refit on them.

    Blocking file and numpy work; run in an executor. Frames and answers only carry over while their source
    stays the same (the camera view and the decision model that answered), so a new source starts over.
    """

    def __init__(self, model: LocalModel, path: Path, source: str) -> None:
        self.model, self.path = model, path
        self.start_over(source)

    def start_over(self, source: str) -> None:
        """Forget every frame and go back to the shipped output layer."""
        self.source = source
        self.x = np.zeros((0, self.model.anchor_x.shape[1]), np.float32)
        self.t = np.zeros((0, len(self.model.questions)), np.float32)
        self.scheduled = np.zeros(0, bool)  # from a scheduled check, not one asked for early or by hand
        self.held = np.zeros(0, bool)  # kept out of training to judge refits
        self.count = 0  # frames ever added, for picking held-out ones
        self.fitted_on = 0  # frames the current output layer was fitted on; 0 means the shipped one
        self.step = 0.0  # how far from the shipped outputs toward that fit the current ones are
        self.added = 0  # frames added since the last fit
        self.out = (self.model.shipped[0].copy(), self.model.shipped[1].copy())  # this printer's output layer

    def load(self) -> None:
        try:
            with np.load(self.path) as data:
                if str(data["source"]) != self.source or str(data["model"]) != self.model.version:
                    return
                self.x, self.t = data["x"].astype(np.float32), data["t"]
                self.scheduled, self.held, self.count = data["scheduled"], data["held"], int(data["count"])
                self.fitted_on, self.step = int(data["fitted_on"]), float(data["step"])
                if self.fitted_on:
                    self.out = (data["out_w"], data["out_b"])
        except OSError, KeyError, ValueError:  # missing or unreadable: start over
            return

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp.npz")
        np.savez(
            tmp,
            source=self.source,
            model=self.model.version,
            x=self.x.astype(np.float16),
            t=self.t,
            scheduled=self.scheduled,
            held=self.held,
            count=self.count,
            fitted_on=self.fitted_on,
            step=self.step,
            out_w=self.out[0],
            out_b=self.out[1],
        )
        os.replace(tmp, self.path)

    def add(self, feats: np.ndarray, answers: dict[str, float], scheduled: bool) -> None:
        """Keep one frame with the decision model's answers; questions it wasn't asked stay unknown."""
        t = np.array([answers.get(q, np.nan) for q in self.model.questions], np.float32)
        failing = bool(_failing(self.model.questions, t[None])[0])
        self.x = np.vstack([self.x, feats[None].astype(np.float32)])
        self.t = np.vstack([self.t, t[None]])
        self.scheduled = np.append(self.scheduled, scheduled)
        self.held = np.append(self.held, scheduled and not failing and self.count % HELD_EVERY == 0)
        self.count += 1
        self.added += 1
        if len(self.x) > MAX_FRAMES:
            # drop the oldest clean frame, or the oldest failure once there are plenty of those
            failing = _failing(self.model.questions, self.t)
            drop = np.flatnonzero(failing if failing.sum() > MAX_FAILURES else ~failing)[0]
            self.x, self.t = np.delete(self.x, drop, 0), np.delete(self.t, drop, 0)
            self.scheduled, self.held = np.delete(self.scheduled, drop), np.delete(self.held, drop)

    def fit(self) -> bool:
        """Refit the learned outputs from the shipped ones and keep the largest step toward the refit that passes
        _better_than_shipped. Returns whether the outputs changed.
        """
        if len(self.x) < MIN_FRAMES or not self.added:
            return False
        self.added = 0
        model, train, anchors = self.model, ~self.held, ~self.model.anchor_held
        refit = (model.shipped[0].copy(), model.shipped[1].copy())
        for k in [model.questions.index(q) for q in LEARNED]:
            x, t = self.x[train], self.t[train, k]
            known = ~np.isnan(t)
            x, t = x[known], t[known]
            failing = t > 0.5
            anchor_t = model.anchor_t[anchors, k]
            anchor_known = ~np.isnan(anchor_t)
            parts = [
                (model.anchor_x[anchors][anchor_known], anchor_t[anchor_known], 1.0),
                (x[~failing], t[~failing], 1.0),
                (x[failing], t[failing], min(1.0, FAILURE_WEIGHT * failing.sum() / max(1, (~failing).sum()))),
            ]
            refit[0][k], refit[1][k] = fit_output(parts, model.shipped[0][k], model.shipped[1][k])
        for step in STEPS:
            out = tuple(s + step * (r - s) for s, r in zip(model.shipped, refit, strict=True))
            if self._better_than_shipped(out):
                self.out = out
                self.fitted_on, self.step = len(self.x), step
                return True
        return False

    def _better_than_shipped(self, out: tuple[np.ndarray, np.ndarray]) -> bool:
        """Against the shipped outputs, on frames not trained on (plus local failures, too few to hold out):
        each learned question fires on at least as many failures, and together they fire on no more of this
        printer's clean frames.
        """
        model = self.model
        cols = [model.questions.index(q) for q in LEARNED]

        def fires(x: np.ndarray, o: tuple[np.ndarray, np.ndarray], k: int | list[int]) -> int:
            p = model.probs(x, o)[:, k]
            return int(((p.max(1) if p.ndim == 2 else p) >= FIRES_AT).sum())

        for k in cols:
            failures = np.vstack(
                [
                    model.anchor_x[model.anchor_held & (np.nan_to_num(model.anchor_t[:, k]) > 0.5)],
                    self.x[~self.held & (np.nan_to_num(self.t[:, k]) > 0.5)],
                ]
            )
            if fires(failures, out, k) < fires(failures, model.shipped, k):
                return False
        return fires(self.x[self.held], out, cols) <= fires(self.x[self.held], model.shipped, cols)

    def stats(self) -> dict:
        return {
            "frames": len(self.x),
            "failures": int(_failing(self.model.questions, self.t).sum()),
            "scheduled": int(self.scheduled.sum()),
            "held_out": int(self.held.sum()),
            "fitted_on": self.fitted_on,
            "step": self.step,
        }
