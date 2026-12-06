#!/usr/bin/env python3
"""Fetch today's Kagi News AI clusters, optional RSS feeds, and curated Gmail newsletters.

Deduplicates against data/history.json so daily episodes never repeat already-covered
newsletter issues or news clusters.
"""

import argparse
import hashlib
import json
import re
import subprocess
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

try:
    import feedparser
except ImportError:
    feedparser = None


def hash_id(raw_id: str) -> str:
    return hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:16]


def load_history(history_path: Path) -> dict:
    if history_path.exists():
        return json.loads(history_path.read_text(encoding="utf-8"))
    return {"covered_newsletter_hashes": [], "covered_titles": [], "episodes": []}


def fetch_kite(categories: list[str], seen_titles: set[str]) -> list[dict]:
    if not categories:
        return []
    try:
        req = urllib.request.Request(
            "https://news.kagi.com/kite.json",
            headers={"User-Agent": "PersonalPodcast/1.0"},
        )
        with urllib.request.urlopen(req, timeout=20) as r:
            idx = json.loads(r.read())
    except Exception as exc:
        print(f"Warning: Kagi News fetch unavailable ({exc}); skipping Kite clusters.")
        return []

    wanted = {c.lower() for c in categories}
    stories: list[dict] = []
    for cat in idx.get("categories", []):
        if cat.get("name", "").lower() not in wanted:
            continue
        url = "https://news.kagi.com/" + cat["file"]
        try:
            req2 = urllib.request.Request(url, headers={"User-Agent": "PersonalPodcast/1.0"})
            with urllib.request.urlopen(req2, timeout=20) as r2:
                data = json.loads(r2.read())
        except Exception as exc:
            print(f"Warning: Kagi News category fetch failed for {url}: {exc}")
            continue
        for cl in data.get("clusters", []):
            title = cl.get("title", "").strip()
            if not title or title.lower() in seen_titles:
                continue
            outlets = list(dict.fromkeys(
                a.get("domain", "") for a in cl.get("articles", []) if a.get("domain")
            ))
            if len(outlets) < 2 or not cl.get("short_summary"):
                continue
            stories.append({
                "source_type": "kite",
                "category": cl.get("category") or cat["name"],
                "title": title,
                "summary": cl.get("short_summary", ""),
                "talking_points": cl.get("talking_points", [])[:5],
                "perspectives": [p.get("text", "") for p in cl.get("perspectives", [])[:3]],
                "outlets": outlets[:8],
                "links": [a.get("link", "") for a in cl.get("articles", [])[:3] if a.get("link")],
            })
    return stories


def fetch_rss(urls: list[str], seen_titles: set[str]) -> list[dict]:
    if not urls or feedparser is None:
        return []
    items: list[dict] = []
    for url in urls:
        try:
            feed = feedparser.parse(url)
            for entry in feed.entries[:10]:
                title = (entry.get("title") or "").strip()
                if not title or title.lower() in seen_titles:
                    continue
                items.append({
                    "source_type": "rss",
                    "feed": feed.feed.get("title", url),
                    "title": title,
                    "summary": re.sub(r"<[^>]+>", " ", entry.get("summary", ""))[:600].strip(),
                    "link": entry.get("link", ""),
                    "published": entry.get("published", ""),
                })
        except Exception as exc:
            print(f"Warning: RSS fetch failed for {url}: {exc}")
    return items


def fetch_gmail_newsletters(
    query: str,
    lookback: str,
    max_messages: int,
    seen_ids: set[str],
) -> tuple[list[dict], list[str]]:
    """Fetch recent newsletters via the connected `gmail` CLI."""
    if not query:
        return [], []
    full_query = f"newer_than:{lookback} {query}".strip()

    # 1. Get message IDs first so we can skip already-covered IDs
    search_cmd = ["gmail", "readonly", "search", full_query, "--max", str(max_messages), "--json"]
    try:
        res = subprocess.run(search_cmd, capture_output=True, text=True, check=True, timeout=30)
        raw_list = json.loads(res.stdout) if res.stdout.strip() else []
    except Exception as exc:
        print(f"Warning: Gmail search unavailable ({exc}); skipping Gmail newsletters.")
        return [], []

    new_hashes = []
    for m in raw_list:
        if isinstance(m, dict) and m.get("id"):
            raw_id = m["id"]
            h_id = hash_id(raw_id)
            if raw_id not in seen_ids and h_id not in seen_ids:
                new_hashes.append(h_id)
    if not new_hashes:
        return [], []

    # 2. Batch-read plain text bodies cleanly in one CLI call
    read_cmd = ["gmail", "readonly", "read", full_query, "--max", str(max_messages)]
    try:
        res_read = subprocess.run(read_cmd, capture_output=True, text=True, check=True, timeout=45)
        body_blob = res_read.stdout
    except Exception as exc:
        print(f"Warning: Gmail read failed ({exc}).")
        return [], []

    # Split cleanly on `--- Message N ---`
    raw_blocks = re.split(r"(?:^|\n)--- Message \d+ ---\n", body_blob)
    newsletters: list[dict] = []
    for i, blk in enumerate(raw_blocks):
        blk = blk.strip()
        if not blk:
            continue
        header_part, _, body_part = blk.partition("\n---\n")
        if not body_part:
            body_part = blk
            header_part = ""
        meta = {}
        for hline in header_part.splitlines():
            if ":" in hline:
                k, v = hline.split(":", 1)
                meta[k.strip().lower()] = v.strip()
        # Clean invisible zero-width padding, beehiiv View image lines, and noisy tracking URLs
        cleaned = re.sub(r"[\u200c\u200b\u00ad\ufeff]+", "", body_part)
        cleaned = re.sub(r"-{4,}View image:\s*\([^)]+\)", "", cleaned)
        cleaned = re.sub(r"<https?://[^>]{60,}>", "", cleaned)
        cleaned = re.sub(r"-{6,}", "", cleaned)
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
        raw_id = raw_list[i - 1]["id"] if 0 < i <= len(raw_list) and isinstance(raw_list[i - 1], dict) else ""
        h_id = hash_id(raw_id) if raw_id else ""
        if raw_id and (raw_id in seen_ids or h_id in seen_ids):
            continue
        newsletters.append({
            "source_type": "gmail_newsletter",
            "newsletter_hash": h_id,
            "from": meta.get("from", ""),
            "subject": meta.get("subject", ""),
            "date": meta.get("date", ""),
            "excerpt": cleaned[:4500],
        })
    return newsletters, new_hashes


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=Path("config/show.json"))
    parser.add_argument("--history", type=Path, default=Path("data/history.json"))
    parser.add_argument("--out", type=Path, default=Path("/tmp/daily_ai_bundle.json"))
    parser.add_argument("--lookback", default=None, help="Override Gmail lookback e.g. 2d or 7d")
    args = parser.parse_args()

    cfg = json.loads(args.config.read_text(encoding="utf-8"))
    hist = load_history(args.history)
    seen_titles = {t.lower() for t in hist.get("covered_titles", [])}
    seen_ids = set(hist.get("covered_newsletter_hashes", [])) | set(hist.get("covered_gmail_ids", []))

    src = cfg.get("sources", {})
    kite = fetch_kite(src.get("kite_categories", []), seen_titles)
    rss = fetch_rss(src.get("rss", []), seen_titles)
    newsletters, new_hashes = fetch_gmail_newsletters(
        src.get("gmail_query", ""),
        args.lookback or src.get("gmail_lookback", "2d"),
        int(src.get("gmail_max_messages", 12)),
        seen_ids,
    )

    bundle = {
        "fetched_at_utc": datetime.now(timezone.utc).isoformat(),
        "kite_count": len(kite),
        "rss_count": len(rss),
        "newsletter_blocks": len(newsletters),
        "new_newsletter_hashes": new_hashes,
        "kite_stories": kite,
        "rss_stories": rss,
        "gmail_newsletters": newsletters,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(bundle, indent=2, ensure_ascii=False), encoding="utf-8")
    print(
        f"Saved source bundle to {args.out}: "
        f"{len(kite)} Kite AI clusters, {len(rss)} RSS items, "
        f"{len(new_hashes)} new Gmail newsletters ({len(newsletters)} text blocks)."
    )


if __name__ == "__main__":
    main()
