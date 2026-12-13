#!/usr/bin/env python3
"""Fetch today's Kagi News AI clusters, optional RSS feeds, and curated Gmail newsletters.

Security & hygiene features:
- Deduplicates against data/history.json using 16-char SHA-256 hashes (never raw Gmail IDs)
- Scrubs email addresses, "Sent to ..." footers, unsubscribe lines, and tracking URLs
  from newsletter excerpts BEFORE writing the temporary /tmp bundle
- Supports automatic fallback to a cached data/kagi_ai_latest.json (e.g. updated by a
  GitHub Action) so Kagi News AI clusters still work when Turbo/outbound internet is OFF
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

EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
FOOTER_CUT_RE = re.compile(
    r"(?im)^.*(?:this email was sent to|you are receiving this email|you received this email|"
    r"manage your preferences|update your preferences|unsubscribe from|click here to unsubscribe|"
    r"view this email in your browser|change your email preferences).*$"
)
TRACKING_URL_RE = re.compile(
    r"https?://\S*(?:unsubscribe|manage|preferences|optout|opt-out|token=|email=|utm_|list-manage)\S*",
    re.IGNORECASE,
)


def hash_id(raw_id: str) -> str:
    return hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:16]


def load_history(history_path: Path) -> dict:
    if history_path.exists():
        return json.loads(history_path.read_text(encoding="utf-8"))
    return {"covered_newsletter_hashes": [], "covered_titles": [], "episodes": []}


def scrub_newsletter_text(text: str) -> str:
    """Remove invisible padding, tracking links, footers, and any email addresses."""
    cleaned = re.sub(r"[\u200c\u200b\u00ad\ufeff]+", "", text)
    cleaned = re.sub(r"-{4,}View image:\s*\([^)]+\)", "", cleaned)
    cleaned = re.sub(r"<https?://[^>]{60,}>", "", cleaned)
    cleaned = TRACKING_URL_RE.sub("", cleaned)
    cleaned = FOOTER_CUT_RE.sub("", cleaned)
    cleaned = EMAIL_RE.sub("[redacted-email]", cleaned)
    cleaned = re.sub(r"-{6,}", "", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned


def sanitize_from_display(raw_from: str) -> str:
    """Return display name without email address."""
    name = EMAIL_RE.sub("", raw_from)
    name = re.sub(r"[<>]", "", name).strip().strip('"').strip()
    return name or "Newsletter"


def parse_kite_clusters(clusters: list[dict], category_name: str, seen_titles: set[str]) -> list[dict]:
    stories: list[dict] = []
    for cl in clusters:
        title = (cl.get("title") or "").strip()
        if not title or title.lower() in seen_titles:
            continue
        outlets = list(dict.fromkeys(
            a.get("domain", "") for a in (cl.get("articles") or []) if isinstance(a, dict) and a.get("domain")
        ))
        if len(outlets) < 2 or not cl.get("short_summary"):
            continue
        stories.append({
            "source_type": "kite",
            "category": cl.get("category") or category_name,
            "title": title,
            "summary": cl.get("short_summary", ""),
            "talking_points": (cl.get("talking_points") or [])[:5],
            "perspectives": [p.get("text", "") for p in (cl.get("perspectives") or [])[:3] if isinstance(p, dict)],
            "outlets": outlets[:8],
            "links": [a.get("link", "") for a in (cl.get("articles") or [])[:3] if isinstance(a, dict) and a.get("link")],
        })
    return stories


def load_cached_kite(cache_path: Path, seen_titles: set[str], max_age_hours: int = 36) -> list[dict]:
    """Load Kagi News AI clusters from a repo-cached JSON file when live fetch is blocked."""
    if not cache_path.exists():
        return []
    try:
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        fetched_iso = cached.get("fetched_at_utc")
        if fetched_iso:
            ts = datetime.fromisoformat(fetched_iso.replace("Z", "+00:00"))
            age_hours = (datetime.now(timezone.utc) - ts).total_seconds() / 3600.0
            if age_hours > max_age_hours:
                print(f"Warning: Cached Kagi file {cache_path} is stale ({age_hours:.1f}h old); skipping.")
                return []
        clusters = cached.get("clusters", [])
        stories = parse_kite_clusters(clusters, cached.get("category", "AI"), seen_titles)
        if stories:
            print(f"Loaded {len(stories)} Kagi News clusters from local cache {cache_path}.")
        return stories
    except Exception as exc:
        print(f"Warning: Failed reading cached Kagi file {cache_path}: {exc}")
        return []


def fetch_kite(
    categories: list[str],
    seen_titles: set[str],
    cache_path: Path | None = None,
) -> list[dict]:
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
        print(f"Warning: Live Kagi News fetch unavailable ({exc}); checking local cache.")
        return load_cached_kite(cache_path, seen_titles) if cache_path else []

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
        stories.extend(parse_kite_clusters(data.get("clusters", []), cat["name"], seen_titles))

    if not stories and cache_path:
        return load_cached_kite(cache_path, seen_titles)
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
    """Fetch recent newsletters via the connected `gmail` CLI with PII scrubbing."""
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
        cleaned = scrub_newsletter_text(body_part)
        raw_id = raw_list[i - 1]["id"] if 0 < i <= len(raw_list) and isinstance(raw_list[i - 1], dict) else ""
        h_id = hash_id(raw_id) if raw_id else ""
        if raw_id and (raw_id in seen_ids or h_id in seen_ids):
            continue
        newsletters.append({
            "source_type": "gmail_newsletter",
            "newsletter_hash": h_id,
            "from": sanitize_from_display(meta.get("from", "")),
            "subject": EMAIL_RE.sub("[redacted-email]", meta.get("subject", "")),
            "date": meta.get("date", ""),
            "excerpt": cleaned[:4500],
        })
    return newsletters, new_hashes


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=Path("config/show.json"))
    parser.add_argument("--history", type=Path, default=Path("data/history.json"))
    parser.add_argument("--kagi-cache", type=Path, default=Path("data/kagi_ai_latest.json"))
    parser.add_argument("--out", type=Path, default=Path("/tmp/daily_ai_bundle.json"))
    parser.add_argument("--lookback", default=None, help="Override Gmail lookback e.g. 2d or 7d")
    args = parser.parse_args()

    cfg = json.loads(args.config.read_text(encoding="utf-8"))
    hist = load_history(args.history)
    seen_titles = {t.lower() for t in hist.get("covered_titles", [])}
    seen_ids = set(hist.get("covered_newsletter_hashes", [])) | set(hist.get("covered_gmail_ids", []))

    src = cfg.get("sources", {})
    kite = fetch_kite(src.get("kite_categories", []), seen_titles, cache_path=args.kagi_cache)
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
