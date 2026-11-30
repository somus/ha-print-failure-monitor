"""Export a trained run's backbone and single-frame head as fp16 numpy weights for local_model.py.

Usage: python export_numpy.py runs/<model> <out.npz>
"""

import sys
from pathlib import Path

import numpy as np
import torch
from train import SINGLE

run, out = Path(sys.argv[1]), Path(sys.argv[2])
ck = torch.load(run / "model.pt", map_location="cpu")
weights = {
    k.removeprefix("backbone."): v.numpy().astype(np.float16)
    for k, v in ck["state"].items()
    if not k.startswith("pair.")
}
out.parent.mkdir(parents=True, exist_ok=True)
np.savez_compressed(out, **weights, questions=np.array(SINGLE), temps=np.array([ck["temps"][q] for q in SINGLE]))
print(out, out.stat().st_size // 1024, "KB")
