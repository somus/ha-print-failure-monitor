"""Label manifest rows with the teacher (gemini-decision-1), using the integration's own questions.

Usage: python -I teacher.py <datasets root> <api key file> [--limit N] [--sources a,b] [--concurrency 8]
Appends one JSON line per row to <root>/teacher.jsonl and skips rows already there, so it can be rerun
after a quota stop. Single frames get the built-in questions plus warping; pair rows get not_growing.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import csv
import importlib.util
import json
import random
from pathlib import Path

import aiohttp

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("q", REPO / "custom_components/print_failure_monitor/questions.py")
Q = importlib.util.module_from_spec(spec)
spec.loader.exec_module(Q)

SINGLE = {**Q.BUILTIN, **Q.OPTIONAL}
PAIR = dict(Q.COMPARE)
URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
MODEL = "gemini-decision-1"
# Held-out printers and the core Bambu domain first, so a quota stop leaves the most useful labels done.
ORDER = {"3dcli": 0, "ft3d": 0, "bambu": 1, "skz": 2, "projelerim": 2, "chekhov": 3, "hu": 4}


class QuotaExhausted(RuntimeError):
    pass


def body(row: dict, root: Path) -> dict:
    pair = bool(row["earlier"])
    images = [root / row["earlier"], root / row["path"]] if pair else [root / row["path"]]
    questions = PAIR if pair else SINGLE
    text = Q.state_text(Q.DEFAULT_CAMERA_DESCRIPTION, 20 if pair else None)
    return {
        "model": MODEL,
        "input": [{"type": "text", "text": text}]
        + [
            {"type": "image", "data": base64.b64encode(p.read_bytes()).decode(), "mime_type": "image/jpeg"}
            for p in images
        ],
        "questions": {
            qid: {
                "type": "noul",
                "instructions": q["instructions"],
                "criteria": {"true_description": q["yes_means"], "false_description": q["no_means"]},
            }
            for qid, q in questions.items()
        },
    }


class Pacer:
    """Space request starts evenly to stay under a per-minute rate."""

    def __init__(self, per_minute: float):
        self.gap = 60 / per_minute if per_minute else 0
        self.next = 0.0
        self.lock = asyncio.Lock()

    async def wait(self):
        async with self.lock:
            now = asyncio.get_running_loop().time()
            self.next = max(self.next, now)
            delay, self.next = self.next - now, self.next + self.gap
        await asyncio.sleep(delay)


async def label(session, key, row, root, out, sem, stats, pacer):
    async with sem:
        for attempt in range(6):
            await pacer.wait()
            try:
                async with session.post(
                    URL, json=body(row, root), headers={"x-goog-api-key": key}, timeout=aiohttp.ClientTimeout(total=60)
                ) as resp:
                    status, text = resp.status, await resp.text()
            except (TimeoutError, aiohttp.ClientError) as e:
                stats["retry_net"] = stats.get("retry_net", 0) + 1
                stats["last_retry"] = repr(e)[:300]
                await asyncio.sleep(10 * 2**attempt)
                continue
            if status == 200:
                data = json.loads(text)
                answers = {qid: float(a["noul"]) for qid, a in data["answers"].items()}
                out.write(json.dumps({"id": row["id"], "answers": answers, "usage": data.get("usage") or {}}) + "\n")
                out.flush()
                stats["ok"] += 1
                return
            if status == 429 and ("PerDay" in text or "per day" in text.lower()):
                raise QuotaExhausted(text[:200])
            if status in (429, 500, 502, 503, 504):
                stats["retry_" + str(status)] = stats.get("retry_" + str(status), 0) + 1
                stats["last_retry"] = text[:300]
                await asyncio.sleep(2**attempt + random.random())
                continue
            if status == 400 and "Input blocked" in text:  # permanent: record it so reruns skip the row
                out.write(json.dumps({"id": row["id"], "blocked": True}) + "\n")
                out.flush()
                stats["blocked"] = stats.get("blocked", 0) + 1
                return
            stats["err"] += 1
            stats.setdefault("last", f"{status}: {text[:200]}")
            return
        stats["err"] += 1


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("root", type=Path)
    ap.add_argument("keyfile", type=Path)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--sources", default="")
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--rpm", type=float, default=0, help="requests per minute; free tier fits about 26")
    a = ap.parse_args()
    key = a.keyfile.read_text().strip()
    out_path = a.root / "teacher.jsonl"
    done = {json.loads(line)["id"] for line in open(out_path)} if out_path.exists() else set()
    rows = [r for r in csv.DictReader(open(a.root / "manifest.csv")) if r["id"] not in done]
    if a.sources:
        rows = [r for r in rows if r["source"] in a.sources.split(",")]
    random.Random(0).shuffle(rows)
    rows.sort(key=lambda r: ORDER[r["source"]])
    if a.limit:
        rows = rows[: a.limit]
    stats = {"ok": 0, "err": 0}
    sem = asyncio.Semaphore(a.concurrency)
    pacer = Pacer(a.rpm)
    with open(out_path, "a") as out:
        async with aiohttp.ClientSession() as session:
            tasks = [asyncio.create_task(label(session, key, r, a.root, out, sem, stats, pacer)) for r in rows]
            try:
                for i, t in enumerate(asyncio.as_completed(tasks), 1):
                    await t
                    if i % 500 == 0:
                        print(f"{i}/{len(rows)} ok={stats['ok']} err={stats['err']}", flush=True)
            except QuotaExhausted as e:
                for t in tasks:
                    t.cancel()
                print("daily quota reached:", e)
    print(f"done ok={stats['ok']} err={stats['err']} remaining={len(rows) - stats['ok']}", stats.get("last", ""))
    print({k: v for k, v in stats.items() if k.startswith("retry")}, stats.get("last_retry", ""))


asyncio.run(main())
