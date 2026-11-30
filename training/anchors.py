"""Add the anchor set to exported weights: features and teacher answers for training frames, half of them failures.

The integration mixes these into every on-device refit, so a printer that rarely fails can't teach the model
that everything is clean.

Usage: python anchors.py <datasets root> runs/<model> <weights.npz> [--per-side 400]
"""

import argparse
from pathlib import Path

import numpy as np
import torch
from torch.utils.data import DataLoader
from train import SINGLE, Frames, Net, load_rows, transforms

LEARNED = ["spaghetti", "detached", "nozzle_blob"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("root", type=Path)
    ap.add_argument("run", type=Path)
    ap.add_argument("weights", type=Path)
    ap.add_argument("--per-side", type=int, default=400)
    a = ap.parse_args()
    rows = [r for r in load_rows(a.root) if r["split"] == "train" and not r["earlier"]]
    failing = np.array([max(r["t"].get(q, 0) for q in LEARNED) > 0.5 for r in rows])
    rng = np.random.default_rng(0)
    pick = np.concatenate(
        [
            rng.choice(np.flatnonzero(failing), a.per_side, replace=False),
            rng.choice(np.flatnonzero(~failing), a.per_side, replace=False),
        ]
    )
    rows = [rows[i] for i in pick]

    ck = torch.load(a.run / "model.pt", map_location="cpu")
    net = Net(ck["model"])
    net.load_state_dict(ck["state"])
    net.eval()
    feats = []
    with torch.no_grad():
        for now, *_ in DataLoader(Frames(rows, a.root, transforms(ck["size"], False)), batch_size=64):
            feats.append(net.backbone(now).numpy())
    with np.load(a.weights) as data:
        weights = dict(data)
    weights["anchor_x"] = np.concatenate(feats).astype(np.float16)
    weights["anchor_t"] = np.array([[r["t"].get(q, np.nan) for q in SINGLE] for r in rows], np.float32)
    np.savez_compressed(a.weights, **weights)
    print(a.weights, a.weights.stat().st_size // 1024, "KB,", len(rows), "anchor frames")


if __name__ == "__main__":
    main()
