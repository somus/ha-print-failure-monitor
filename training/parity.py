"""Compare local_model.py (numpy) with the PyTorch test predictions, and time it.

Usage: python -I parity.py <datasets root> runs/<model> [n]
"""

import csv
import importlib.util
import sys
import time
from pathlib import Path

import numpy as np

root, run = Path(sys.argv[1]), Path(sys.argv[2])
n = int(sys.argv[3]) if len(sys.argv) > 3 else 60
spec = importlib.util.spec_from_file_location(
    "lm", Path(__file__).resolve().parents[1] / "custom_components/print_failure_monitor/local_model.py"
)
lm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lm)
model = lm.LocalModel()
paths = {r["id"]: r["path"] for r in csv.DictReader(open(root / "manifest.csv"))}
rows = [r for r in csv.DictReader(open(run / "test_preds.csv")) if r["p_spaghetti"] != ""][::25][:n]
diffs, t = [], 0.0
for r in rows:
    data = (root / paths[r["id"]]).read_bytes()
    t0 = time.perf_counter()
    p = model.score(data)
    t += time.perf_counter() - t0
    diffs.append([abs(p[q] - float(r[f"p_{q}"])) for q in model.questions])
d = np.array(diffs)
print(
    "frames",
    len(rows),
    "max abs diff per question",
    dict(zip(model.questions, d.max(0).round(4), strict=True)),
    "mean",
    d.mean().round(4),
)
print(f"{t / len(rows) * 1000:.0f} ms per frame (numpy, incl. decode and resize)")
