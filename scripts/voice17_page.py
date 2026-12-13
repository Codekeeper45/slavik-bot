"""Render only complete matched scenes into one private, offline blind exam."""

import hashlib
import json
import os
import random
import tempfile
from pathlib import Path


def build(directory, out, *, originals=None):
    archived = json.loads(Path(originals).read_text()) if originals else {}
    directory, out = Path(directory), Path(out)
    run = json.loads((directory / "run.json").read_text())
    carry = run.get("carry", {})
    data = []
    for path in sorted(directory.glob("[0-9]*.json"), key=lambda x: int(x.stem)):
        row = json.loads(path.read_text())
        if set(row["answers"]) != set(run["variants"]):
            continue
        if row.get("errors") or not all(
            x["text"].strip() for x in row["answers"].values()
        ):
            continue
        if str(row["id"]) != path.stem:
            raise ValueError("incorrect scene id")
        order = sorted(run["variants"])
        seed = carry.get(path.stem, run["stamp"])
        random.Random(seed + path.stem).shuffle(order)
        data.append(
            {
                "id": row["id"],
                "group": row["group"].replace("_", " "),
                "history": row["history"],
                "original": archived.get(path.stem, ""),
                "notes": {
                    k: {"hint": c["hint"], "ms": c["latency_ms"]}
                    for k, c in row.get("coaches", {}).items()
                    if isinstance(c, dict) and c.get("hint") and "latency_ms" in c
                },
                "timing": {k: a.get("ms") for k, a in row["answers"].items()},
                "reply": row["reply"],
                "trigger": row["trigger"],
                "answers": [[k, row["answers"][k]["text"]] for k in order],
            }
        )
    if not data:
        raise ValueError("No completed comparisons yet")
    # Interleave categories. Preserve the same answer placement on later refreshes.
    for r in data:
        r["rank"] = hashlib.sha256((run["stamp"] + str(r["id"])).encode()).hexdigest()
    data.sort(key=lambda r: r.pop("rank"))
    buckets = {}
    for r in data:
        buckets.setdefault(r["group"], []).append(r)
    ordered = [
        a[i]
        for i in range(max(map(len, buckets.values())))
        for a in buckets.values()
        if i < len(a)
    ]
    payload = json.dumps(
        {
            "stamp": run["stamp"],
            "variants": run["variants"],
            "target": run["n"],
            "rows": ordered,
            "carry": carry,
        },
        ensure_ascii=False,
    )
    page = (
        Path(__file__)
        .with_name("voice17.html")
        .read_text()
        .replace("__PAYLOAD__", payload.replace("<", "\\u003c"))
    )
    out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", dir=out.parent, delete=False, encoding="utf-8"
    ) as temp:
        temp.write(page)
    os.replace(temp.name, out)
    print(f"Ready {len(ordered)}/{run['n']}")
    return len(ordered)
