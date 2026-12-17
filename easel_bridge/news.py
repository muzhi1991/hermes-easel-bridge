"""Digest snapshots are local. Interest ranking belongs in the cron prompt."""

import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor

import httpx

from .bridge import check


def topics(api, sources=None, limit=10):
    if not sources or "all" in sources:
        ids = [
            s["id"]
            for s in api.get("trends/sources")["sources"]
            if s.get("enabled", True)
        ]
        sources = [s for s in ids if s not in ("overseas-rss", "ithome-rss")]
        if "overseas-rss" in ids:
            sources.extend(["x", "reddit", "news"])
        if "ithome-rss" in ids:
            sources.append("ithome")
    sources = list(dict.fromkeys(sources))
    limit = max(1, min(15, limit))
    other = [s for s in sources if s not in ("x", "reddit", "news", "ithome")]
    calls = []
    if set(sources) & {"x", "reddit", "news"}:
        calls.append(("overseas-trends", {}))
    if "ithome" in sources:
        calls.append(("ithome-trends", {}))
    if other:
        calls.append(("trends", dict(platforms=",".join(other), limit=limit)))
    out = []

    def read(call):
        path, params = call
        try:
            return api.get(path, **params)
        except (httpx.HTTPError, ValueError):
            return {}

    with ThreadPoolExecutor(max_workers=3) as pool:
        for data in pool.map(read, calls):
            for group in data.get("groups", data.get("trends", [])):
                source = group.get("source") or group.get("platform")
                if source not in sources or group.get("stale") or data.get("stale"):
                    continue
                for item in group.get("items", [])[:limit]:
                    title = item.get("title", "").strip()[:220]
                    url = item.get("url") or ""
                    if not title or (
                        url and not url.startswith(("https://", "http://"))
                    ):
                        continue
                    ref = hashlib.sha256((url or title).encode()).hexdigest()[:16]
                    out.append(
                        dict(
                            ref=ref,
                            title=title,
                            url=url,
                            source=source,
                            summary=(item.get("summary") or "")[:170],
                        )
                    )
    recent = [
        item
        for d in api.db.rows(
            "SELECT items FROM digests WHERE created>? ORDER BY id DESC LIMIT 10",
            time.time() - 7 * 86400,
        )
        for item in json.loads(d["items"])
    ]
    seen = {r["ref"] for r in recent}
    missing = sorted(set(sources) - {r["source"] for r in out})
    candidates = {r["ref"]: r for r in out if r["ref"] not in seen}
    with api.db.db() as db:
        db.execute("DELETE FROM topics WHERE seen<?", (time.time() - 7 * 86400,))
        db.executemany(
            "INSERT OR REPLACE INTO topics VALUES (?,?,?)",
            [(r["ref"], json.dumps(r), time.time()) for r in candidates.values()],
        )
    return dict(
        items=list(candidates.values()),
        recent=[r["title"] for r in recent[:25]],
        no_fresh_items=missing,
    )


def digest(api, items):
    check(
        1 <= len(items) <= 5 and len({i["ref"] for i in items}) == len(items),
        "Select 1 to 5 distinct refs",
    )
    saved = []
    with api.db.db() as db:
        db.execute("BEGIN IMMEDIATE")
        recent = {
            i["ref"]
            for row in db.execute(
                "SELECT items FROM digests WHERE created>?", (time.time() - 7 * 86400,)
            )
            for i in json.loads(row[0])
        }
        for i in items:
            row = db.execute(
                "SELECT data FROM topics WHERE ref=? AND seen>?",
                (i["ref"], time.time() - 86400),
            ).fetchone()
            check(
                row and i["ref"] not in recent,
                "Unknown, expired or recently selected topic",
            )
            saved.append(dict(json.loads(row[0]), reason=i["reason"][:250]))
        num = db.execute(
            "INSERT INTO digests(items,created) VALUES(?,?)",
            (json.dumps(saved), time.time()),
        ).lastrowid
    return api.recall(num)
