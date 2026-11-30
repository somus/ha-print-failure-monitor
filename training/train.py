"""Distil the teacher into a small backbone with one logistic output per question, then calibrate and
measure how often the local model could answer without the teacher.

Usage: python -I train.py <datasets root> <timm model> [--epochs 8] [--size 256] [--batch 64]
Writes runs/<model>/{model.pt, metrics.json, test_preds.csv}.

Single frames train plate_visible, spaghetti, detached, nozzle_blob and warping. Pair rows train
not_growing through a small head over [now, earlier, |now - earlier|] features from the same backbone.
Targets are the teacher's probabilities (soft BCE). Metrics compare against the teacher on val and test
and against the sources' own human labels where they exist.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import time
from pathlib import Path

import numpy as np
import timm
import torch
import torch.nn as nn
import torch.nn.functional as F
from PIL import Image
from sklearn.metrics import roc_auc_score
from torch.utils.data import DataLoader, Dataset
from torchvision import tv_tensors
from torchvision.transforms import v2 as T

SINGLE = ["plate_visible", "spaghetti", "detached", "nozzle_blob", "warping"]
YES, NO = 0.7, 0.3  # the integration's default thresholds; outside them the local answer is used


def load_rows(root: Path):
    teacher = {}
    for line in open(root / "teacher.jsonl"):
        r = json.loads(line)
        if "answers" in r:  # blocked rows have none
            teacher[r["id"]] = r["answers"]
    rows = []
    for r in csv.DictReader(open(root / "manifest.csv")):
        if r["id"] in teacher:
            r["t"] = teacher[r["id"]]
            rows.append(r)
    return rows


class Frames(Dataset):
    def __init__(self, rows, root, tf):
        self.rows, self.root, self.tf = rows, root, tf

    def __len__(self):
        return len(self.rows)

    def __getitem__(self, i):
        r = self.rows[i]
        pair = bool(r["earlier"])
        now = Image.open(self.root / r["path"]).convert("RGB")
        if pair:
            then = Image.open(self.root / r["earlier"]).convert("RGB")
            # v2 transforms apply the same random crop and jitter to every input, so only real change differs
            x_now, x_then = self.tf(
                tv_tensors.Image(T.functional.pil_to_tensor(now)), tv_tensors.Image(T.functional.pil_to_tensor(then))
            )
            target = torch.full((len(SINGLE) + 1,), float("nan"))
            target[-1] = r["t"]["not_growing"]
        else:
            x_now = self.tf(T.functional.pil_to_tensor(now))
            x_then = torch.zeros_like(x_now)
            target = torch.tensor([r["t"].get(q, float("nan")) for q in SINGLE] + [float("nan")])
        return x_now, x_then, torch.tensor(pair), target, i


class Net(nn.Module):
    def __init__(self, name):
        super().__init__()
        self.backbone = timm.create_model(name, pretrained=True, num_classes=0)
        with torch.no_grad():  # num_features misses the extra head conv some models (MobileNetV4) pool into
            d = self.backbone.eval()(torch.zeros(1, 3, 64, 64)).shape[1]
        self.single = nn.Linear(d, len(SINGLE))
        self.pair = nn.Sequential(nn.Linear(3 * d, 256), nn.GELU(), nn.Linear(256, 1))

    def forward(self, now, then, is_pair):
        # one backbone call for both images: a lone earlier frame would break batch norm in MobileNetV4's head
        feats = self.backbone(torch.cat([now, then[is_pair]]))
        f, g = feats[: len(now)], feats[len(now) :]
        out = torch.cat([self.single(f), torch.zeros(len(f), 1, device=f.device)], 1)
        if is_pair.any():
            fp = f[is_pair]
            out[is_pair, -1] = self.pair(torch.cat([fp, g, (fp - g).abs()], 1)).squeeze(1)
        return out


def transforms(size, train):
    norm = [T.ToDtype(torch.float32, scale=True), T.Normalize([0.485, 0.456, 0.406], [0.229, 0.224, 0.225])]
    if train:
        return T.Compose(
            [
                T.RandomResizedCrop(size, scale=(0.6, 1), ratio=(0.75, 1.6), antialias=True),
                T.RandomHorizontalFlip(),
                T.ColorJitter(0.3, 0.3, 0.3, 0.03),
                *norm,
            ]
        )
    return T.Compose([T.Resize((size, size), antialias=True), *norm])


@torch.no_grad()
def predict(net, loader, dev):
    net.eval()
    logits = np.full((len(loader.dataset), len(SINGLE) + 1), np.nan, dtype=np.float32)
    for now, then, is_pair, _, idx in loader:
        out = net(now.to(dev), then.to(dev), is_pair.to(dev)).float().cpu().numpy()
        for j, i in enumerate(idx.numpy()):
            if is_pair[j]:
                logits[i, -1] = out[j, -1]
            else:
                logits[i, :-1] = out[j, :-1]
    return logits


def fit_temperature(logit, target):
    best, best_loss = 1.0, math.inf
    for t in np.linspace(0.3, 4, 75):
        p = 1 / (1 + np.exp(-logit / t))
        loss = -np.mean(target * np.log(p + 1e-7) + (1 - target) * np.log(1 - p + 1e-7))
        if loss < best_loss:
            best, best_loss = t, loss
    return float(best)


def scores(prob, teacher, human):
    """AUROC vs the teacher's decision and vs human labels; cascade coverage and agreement."""
    out = {"n": len(prob)}
    tdec = teacher > 0.5
    if 0 < tdec.sum() < len(tdec):
        out["auroc_teacher"] = round(float(roc_auc_score(tdec, prob)), 4)
    out["teacher_pos"] = int(tdec.sum())
    sure = (prob >= YES) | (prob <= NO)
    out["local_coverage"] = round(float(sure.mean()), 4)
    if sure.any():
        out["local_agree"] = round(float(((prob[sure] > 0.5) == tdec[sure]).mean()), 4)
    if tdec.any():
        # the costly cascade error: a failure the teacher sees that the local model confidently calls clean
        out["missed_pos"] = round(float((prob[tdec] <= NO).mean()), 4)
        out["caught_pos"] = round(float((prob[tdec] >= YES).mean()), 4)
    hm = ~np.isnan(human)
    if hm.sum() and 0 < human[hm].sum() < hm.sum():
        out["auroc_human"] = round(float(roc_auc_score(human[hm], prob[hm])), 4)
        out["teacher_auroc_human"] = round(float(roc_auc_score(human[hm], teacher[hm])), 4)
        out["human_n"] = int(hm.sum())
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("root", type=Path)
    ap.add_argument("model")
    ap.add_argument("--epochs", type=int, default=8)
    ap.add_argument("--size", type=int, default=256)
    ap.add_argument("--batch", type=int, default=64)
    a = ap.parse_args()
    dev = torch.device("mps" if torch.backends.mps.is_available() else "cpu")
    torch.manual_seed(0)
    rows = load_rows(a.root)
    split = {s: [r for r in rows if r["split"] == s] for s in ("train", "val", "test")}
    print({s: len(v) for s, v in split.items()}, flush=True)

    def mk(rs, train):
        return DataLoader(
            Frames(rs, a.root, transforms(a.size, train)),
            batch_size=a.batch,
            shuffle=train,
            num_workers=6,
            persistent_workers=True,
            drop_last=train,
        )

    train_dl, val_dl, test_dl = mk(split["train"], True), mk(split["val"], False), mk(split["test"], False)
    net = Net(a.model).to(dev)
    opt = torch.optim.AdamW(net.parameters(), lr=4e-4, weight_decay=0.05)
    steps = a.epochs * len(train_dl)
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, max_lr=4e-4, total_steps=steps, pct_start=0.1)
    t0 = time.time()
    for ep in range(a.epochs):
        net.train()
        total = 0.0
        for now, then, is_pair, target, _ in train_dl:
            now, then, is_pair, target = now.to(dev), then.to(dev), is_pair.to(dev), target.to(dev)
            out = net(now, then, is_pair)
            mask = ~torch.isnan(target)
            loss = F.binary_cross_entropy_with_logits(out[mask], target[mask])
            opt.zero_grad()
            loss.backward()
            opt.step()
            sched.step()
            total += loss.item()
        print(f"epoch {ep + 1}/{a.epochs} loss {total / len(train_dl):.4f} {time.time() - t0:.0f}s", flush=True)

    qs = [*SINGLE, "not_growing"]
    val_logits = predict(net, val_dl, dev)
    temps = {}
    for k, q in enumerate(qs):
        m = ~np.isnan(val_logits[:, k])
        tgt = np.array([r["t"].get(q, np.nan) for r in split["val"]])[m]
        temps[q] = fit_temperature(val_logits[m, k], tgt) if m.any() else 1.0

    run = Path(__file__).parent / "runs" / a.model
    run.mkdir(parents=True, exist_ok=True)
    metrics = {
        "model": a.model,
        "size": a.size,
        "epochs": a.epochs,
        "params_m": round(sum(p.numel() for p in net.parameters()) / 1e6, 2),
        "train_s": round(time.time() - t0),
        "temps": temps,
    }
    for name, dl, rs in (("val", val_dl, split["val"]), ("test", test_dl, split["test"])):
        logits = val_logits if name == "val" else predict(net, dl, dev)
        metrics[name] = {}
        for k, q in enumerate(qs):
            m = ~np.isnan(logits[:, k])
            if not m.any():
                continue
            prob = 1 / (1 + np.exp(-logits[m, k] / temps[q]))
            sub = [r for r, keep in zip(rs, m, strict=True) if keep]
            teacher = np.array([r["t"][q] for r in sub])
            human = np.array([float(r[f"h_{q}"]) if r[f"h_{q}"] != "" else np.nan for r in sub])
            metrics[name][q] = scores(prob, teacher, human)
            if name == "test":
                metrics[name][q]["by_source"] = {
                    s: scores(prob[src], teacher[src], human[src])
                    for s in sorted({r["source"] for r in sub})
                    if (src := np.array([r["source"] == s for r in sub])).sum() >= 20
                }
        if True:  # val predictions choose cascade thresholds; test predictions report them
            with open(run / f"{name}_preds.csv", "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["id", "source", *[f"p_{q}" for q in qs], *[f"t_{q}" for q in qs]])
                for r, lg in zip(rs, logits, strict=True):
                    p = [
                        ("" if np.isnan(v) else round(float(1 / (1 + np.exp(-v / temps[q]))), 4))
                        for v, q in zip(lg, qs, strict=True)
                    ]
                    w.writerow([r["id"], r["source"], *p, *[r["t"].get(q, "") for q in qs]])

    # CPU latency for one 256 px frame, the integration's deployment case
    net_cpu = net.to("cpu").eval()
    x = torch.randn(1, 3, a.size, a.size)
    with torch.no_grad():
        for _ in range(3):
            net_cpu.backbone(x)
        t = time.time()
        for _ in range(20):
            net_cpu.backbone(x)
    metrics["cpu_ms_per_frame"] = round((time.time() - t) / 20 * 1000, 1)
    torch.save({"state": net_cpu.state_dict(), "model": a.model, "size": a.size, "temps": temps}, run / "model.pt")
    (run / "metrics.json").write_text(json.dumps(metrics, indent=1))
    print(json.dumps({k: v for k, v in metrics.items() if k != "test"}, indent=1))
    print(json.dumps(metrics["test"], indent=1))


if __name__ == "__main__":
    main()
