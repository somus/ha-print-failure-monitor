"""Normalise every downloaded dataset into JPEG frames and one manifest row per frame (or frame pair).

Usage: python -I build_manifest.py <datasets root>
Writes <root>/frames/<source>/*.jpg and <root>/manifest.csv.

Columns: id, path, earlier (pair rows only), source, printer, seq, split, and h_<question> human labels
(1, 0 or empty) taken from each source's own annotations. Teacher labels are added later by teacher.py.
Splits are by printer (test) and by print sequence (val), never by frame.
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
import sys
from pathlib import Path

import av
from PIL import Image

ROOT = Path(sys.argv[1])
OUT = ROOT / "frames"
MAX_SIDE = 768
PAIR_GAP = 20  # frames back for not_growing pairs; Bambu timelapses take one frame per layer
QUESTIONS = ("plate_visible", "spaghetti", "detached", "nozzle_blob", "warping", "not_growing", "any")
TEST_PRINTERS = {"ft3d-centauri", "snapmaker-u1", "creality-k1se", "bambu-borillion"}

rows: list[dict] = []


def save(img: Image.Image, source: str, key: str) -> str:
    img = img.convert("RGB")
    scale = min(1, MAX_SIDE / max(img.size))
    if scale < 1:
        img = img.resize((round(img.width * scale), round(img.height * scale)), Image.Resampling.LANCZOS)
    fid = hashlib.sha1(f"{source}/{key}".encode()).hexdigest()[:16]
    path = OUT / source / f"{fid}.jpg"
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        img.save(path, "JPEG", quality=90)
    return str(path.relative_to(ROOT))


def add(path: str, source: str, printer: str, seq: str, earlier: str = "", **labels) -> None:
    row = {
        "id": Path(path).stem + ("-pair" if earlier else ""),
        "path": path,
        "earlier": earlier,
        "source": source,
        "printer": printer,
        "seq": seq,
    }
    for q in QUESTIONS:
        v = labels.get(q)
        row[f"h_{q}"] = "" if v is None else int(v)
    rows.append(row)


def split_for(printer: str, seq: str) -> str:
    if printer in TEST_PRINTERS:
        return "test"
    return "val" if int(hashlib.sha1(seq.encode()).hexdigest(), 16) % 100 < 15 else "train"


class _Lazy:
    """Convert decoded frames to images only when used; most of each video is never sampled."""

    def __init__(self, raw):
        self.raw = raw

    def __getitem__(self, i):
        return self.raw[i].to_image()


def bambu() -> None:
    meta = list(csv.DictReader(open(ROOT / "hf/bambu/tl_meta.csv")))
    for m in meta:
        video = ROOT / "hf/bambu" / m["file_name"]
        if not video.exists():
            continue
        user = m["user"]
        try:
            with av.open(str(video)) as c:
                raw = list(c.decode(video=0))
        except av.error.FFmpegError:
            continue
        n = len(raw)
        if n == 0:
            continue
        frames = _Lazy(raw)
        seq = f"bambu/{user}/{video.stem}"
        printer = f"bambu-{user.lower()}"
        picks = sorted({round(i * (n - 1) / 11) for i in range(12)}) if n > 1 else [0]
        paths = {i: save(frames[i], "bambu", f"{seq}/{i}") for i in picks}
        for i in picks:
            add(paths[i], "bambu", printer, seq)
        # not_growing pairs: up to 4 per print, evenly spaced, the last one at the final frame
        if n > PAIR_GAP:
            ends = sorted({round(PAIR_GAP + k * (n - 1 - PAIR_GAP) / 3) for k in range(4)})
            for e in ends:
                p_now = save(frames[e], "bambu", f"{seq}/{e}")
                p_then = save(frames[e - PAIR_GAP], "bambu", f"{seq}/{e - PAIR_GAP}")
                add(p_now, "bambu", printer, seq, earlier=p_then)


def chekhov() -> None:
    base = next((ROOT / "kaggle").glob("chekhov1337*")) / "timelapse"
    for folder in sorted(base.glob("*/*")):
        view, cls = folder.parent.name, folder.name.lower()
        files = sorted(folder.glob("*.jpg"), key=lambda p: int(re.findall(r"\d+", p.stem)[-1]))
        seq = f"chekhov/{view}/{folder.name}"
        ok = " ok" in f" {cls}"
        labels = {"spaghetti": 0, "detached": 0, "any": 0} if ok else {}
        for i, f in enumerate(files):
            if i % 3:
                continue
            add(save(Image.open(f), "chekhov", seq + f"/{f.name}"), "chekhov", "chekhov", seq, **labels)
        if "extr" in cls:  # frozen-print sequences: pairs for not_growing
            for e in range(PAIR_GAP, len(files), max(PAIR_GAP, len(files) // 4)):
                add(
                    save(Image.open(files[e]), "chekhov", seq + f"/{files[e].name}"),
                    "chekhov",
                    "chekhov",
                    seq,
                    earlier=save(Image.open(files[e - PAIR_GAP]), "chekhov", seq + f"/{files[e - PAIR_GAP].name}"),
                )


def skz() -> None:
    base = ROOT / "hf/skz"
    for img in sorted((base / "images").glob("*/*")):
        lab = base / "labels" / img.parent.name / (img.stem + ".txt")
        classes = (
            {int(line.split()[0]) for line in lab.read_text().splitlines() if line.strip()} if lab.exists() else set()
        )
        m = re.search(r"__([0-9a-f]+)-frame", img.name)
        seq = f"skz/{m.group(1) if m else img.stem}"
        add(
            save(Image.open(img), "skz", img.name),
            "skz",
            "skz",
            seq,
            spaghetti=3 in classes,
            warping=6 in classes,
            plate_visible=1,
        )


def projelerim() -> None:
    base = ROOT / "rfdl/projelerim_v3"
    seen: set[str] = set()
    for sp in ("train", "valid", "test"):
        j = json.load(open(base / sp / "_annotations.coco.json"))
        cats = {c["id"]: c["name"] for c in j["categories"]}
        by_img: dict[int, set[str]] = {}
        for a in j["annotations"]:
            by_img.setdefault(a["image_id"], set()).add(cats[a["category_id"]])
        for im in j["images"]:
            orig = re.sub(r"_(png|jpg|jpeg)\.rf\.[0-9a-f]+\.jpg$", "", im["file_name"])
            if orig in seen:
                continue
            seen.add(orig)
            names = by_img.get(im["id"], set())
            m = re.match(r"(cam\d)_screenshot_(\d{4}-\d\d-\d\d)", orig)
            cam, day = m.groups() if m else ("nocam", orig.split("_")[1])  # screenshot_HH_MM_N: group by hour
            add(
                save(Image.open(base / sp / im["file_name"]), "projelerim", orig),
                "projelerim",
                "projelerim",
                f"projelerim/{cam}/{day}",
                spaghetti="Spaghetti" in names,
                detached="Not Sticked" in names,
                warping="Warping" in names,
            )


def hu() -> None:
    base = ROOT / "kaggle/hu/FDM-3D-Printing-Defect-Dataset/data"
    for cls, labels in (("Warping", {"warping": 1}), ("Off_platform", {"any": 1})):
        for f in sorted((base / cls).glob("*.jpg")):
            if f.stem.endswith(("_aug", "_original")):
                continue
            seq = f"hu/{cls}/{f.stem[:16]}"  # Image_YYYYMMDDHH: one session per hour
            add(save(Image.open(f), "hu", f.name), "hu", "hu-ender3", seq, **labels)


def ft3d() -> None:
    base = ROOT / "ft3d/FT3D_Dataset/dataset"
    for folder, bad in (("defective_69_samples", 1), ("nominal_71_samples", 0)):
        for f in sorted((base / folder).glob("*.png")):
            extra = {} if bad else {"spaghetti": 0, "detached": 0}
            add(save(Image.open(f), "ft3d", f.name), "ft3d", "ft3d-centauri", f"ft3d/{f.stem}", any=bad, **extra)


def cli3d() -> None:
    base = ROOT / "hf/3dcli"
    for line in open(base / "labels.jsonl"):
        r = json.loads(line)
        lab = r["label"]
        labels = {
            "healthy": {"spaghetti": 0, "detached": 0, "any": 0, "plate_visible": 1},
            "empty_bed": {"spaghetti": 0, "detached": 0, "any": 0, "plate_visible": 1, "nozzle_blob": 0},
            "spaghetti": {"spaghetti": 1, "any": 1},
            "part_detached": {"detached": 1, "any": 1},
        }[lab]
        printer = {"snapmaker-u1": "snapmaker-u1"}.get(r["printer"], "creality-k1se")
        add(save(Image.open(base / r["file"]), "3dcli", r["id"]), "3dcli", printer, f"3dcli/{r['group']}", **labels)


for build in (bambu, chekhov, skz, projelerim, hu, ft3d, cli3d):
    before = len(rows)
    build()
    print(f"{build.__name__}: {len(rows) - before} rows", flush=True)

for r in rows:
    r["split"] = split_for(r["printer"], r["seq"])
with open(ROOT / "manifest.csv", "w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=list(rows[0]))
    w.writeheader()
    w.writerows(rows)
print(len(rows), "rows")
