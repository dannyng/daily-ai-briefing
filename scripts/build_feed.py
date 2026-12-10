#!/usr/bin/env python3
"""Build an Apple Podcasts / Pocket Casts compliant RSS 2.0 feed.xml and static web player for GitHub Pages.

Features:
- Per-episode custom artwork (<itunes:image> on RSS <item> + thumbnail on web player card)
- Native Podcasting 2.0 <podcast:transcript> + clickable transcript link in RSS show notes
- Collapsible speaker-tagged transcript drawer on every episode card in docs/index.html
- Automatic 30-day MP3 retention pruning
"""

import argparse
import html
import json
import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from xml.sax.saxutils import escape as xml_esc


def probe_duration_seconds(mp3_path: Path) -> int:
    if shutil.which("ffprobe"):
        cmd = [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(mp3_path),
        ]
        out = subprocess.check_output(cmd, text=True).strip()
        return max(1, int(round(float(out))))
    import av
    with av.open(str(mp3_path)) as container:
        dur_us = container.duration or 0
        return max(1, int(round(dur_us / 1_000_000.0)))


def format_itunes_duration(seconds: int) -> str:
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def parse_vtt_transcript(vtt_path: Path) -> list[dict]:
    """Parse a WebVTT file with `<v Speaker>text` cues into clean display rows."""
    if not vtt_path.exists():
        return []
    rows: list[dict] = []
    lines = vtt_path.read_text(encoding="utf-8").splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if "-->" in line:
            start_raw = line.split("-->", 1)[0].strip()
            # Normalize HH:MM:SS.mmm -> MM:SS (or H:MM:SS if >= 1h)
            parts = start_raw.split(".")[0].split(":")
            if len(parts) == 3 and parts[0] == "00":
                ts = f"{parts[1]}:{parts[2]}"
            else:
                ts = start_raw.split(".")[0]
            i += 1
            text_lines: list[str] = []
            while i < len(lines) and lines[i].strip():
                text_lines.append(lines[i].strip())
                i += 1
            cue = " ".join(text_lines).strip()
            if cue:
                m = re.match(r"^<v\s+([^>]+)>(.+)$", cue)
                if m:
                    speaker = m.group(1).strip()
                    body = m.group(2).strip()
                else:
                    speaker = ""
                    body = re.sub(r"<[^>]+>", "", cue).strip()
                rows.append({"ts": ts, "speaker": speaker, "text": body})
        else:
            i += 1
    return rows


def render_transcript_html(ep_dir: Path, vtt_name: str | None, rel_vtt: str | None) -> str:
    if not vtt_name:
        return ""
    rows = parse_vtt_transcript(ep_dir / vtt_name)
    if not rows:
        return ""
    items: list[str] = []
    for r in rows:
        spk = r["speaker"]
        spk_cls = "spk-elena" if spk.lower() == "elena" else ("spk-marcus" if spk.lower() == "marcus" else "spk-other")
        spk_html = f'<span class="tx-spk {spk_cls}">{html.escape(spk)}</span> ' if spk else ""
        items.append(
            f'<div class="tx-row"><span class="tx-ts">{html.escape(r["ts"])}</span>'
            f'<div class="tx-text">{spk_html}{html.escape(r["text"])}</div></div>'
        )
    vtt_link = (
        f'<a class="tx-dl" href="{html.escape(rel_vtt)}" target="_blank" rel="noopener">Open raw .vtt</a>'
        if rel_vtt else ""
    )
    return (
        f'      <details class="tx">\n'
        f'        <summary>Transcript ({len(rows)} turns)</summary>\n'
        f'        <div class="tx-bar">{vtt_link}</div>\n'
        f'        <div class="tx-body">\n'
        + "\n".join(f"          {row}" for row in items)
        + "\n        </div>\n"
        f"      </details>"
    )


def prune_old_episodes(docs_dir: Path, retention_days: int) -> list[str]:
    """Delete episode MP3s older than retention_days so GitHub Pages stays compact."""
    if retention_days <= 0:
        return []
    cutoff = datetime.now(timezone.utc).date() - timedelta(days=retention_days)
    removed: list[str] = []
    ep_root = docs_dir / "episodes"
    if not ep_root.exists():
        return removed
    for meta_file in sorted(ep_root.glob("*/metadata.json")):
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            ep_date = datetime.strptime(meta["date"], "%Y-%m-%d").date()
            if ep_date < cutoff:
                mp3 = meta_file.parent / meta["mp3_filename"]
                if mp3.exists():
                    mp3.unlink()
                    removed.append(meta["date"])
        except Exception:
            continue
    return removed


def build_feed_and_site(config_path: Path, docs_dir: Path) -> None:
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    base_url = cfg["base_url"].rstrip("/") + "/"
    retention_days = int(cfg.get("retention_days", 30))

    pruned = prune_old_episodes(docs_dir, retention_days)
    if pruned:
        print(f"Pruned audio older than {retention_days} days: {', '.join(pruned)}")

    # Collect all published episodes that have an MP3 present
    episodes: list[dict] = []
    ep_root = docs_dir / "episodes"
    if ep_root.exists():
        for meta_file in sorted(ep_root.glob("*/metadata.json"), reverse=True):
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            mp3_path = meta_file.parent / meta["mp3_filename"]
            if not mp3_path.exists():
                continue
            meta["_mp3_path"] = mp3_path
            meta["_dir_name"] = meta_file.parent.name
            meta["_size_bytes"] = mp3_path.stat().st_size
            meta["_duration_sec"] = meta.get("duration_seconds") or probe_duration_seconds(mp3_path)
            episodes.append(meta)

    episodes.sort(key=lambda e: e.get("pub_iso", e["date"]), reverse=True)
    now_rfc = format_datetime(datetime.now(timezone.utc))
    show_cover_file = cfg.get("cover_image", "cover.jpg")
    cover_url = base_url + show_cover_file

    cat_xml = "\n".join(
        f'    <itunes:category text="{xml_esc(cat)}"/>'
        for cat in cfg.get("categories", ["Technology"])
    )

    items_xml: list[str] = []
    cards_html: list[str] = []

    for ep in episodes:
        ep_dir = ep["_mp3_path"].parent
        ep_url_base = f"{base_url}episodes/{ep['_dir_name']}/"
        mp3_url = ep_url_base + ep["mp3_filename"]
        pub_dt = datetime.fromisoformat(ep.get("pub_iso", ep["date"] + "T13:00:00+00:00"))
        if pub_dt.tzinfo is None:
            pub_dt = pub_dt.replace(tzinfo=timezone.utc)
        pub_rfc = format_datetime(pub_dt)
        dur_str = format_itunes_duration(ep["_duration_sec"])
        guid = ep.get("guid") or f"{cfg['slug']}-{ep['date']}"
        desc_text = ep.get("description", "")
        notes_html = ep.get("show_notes_html") or f"<p>{html.escape(desc_text)}</p>"

        extra_tags: list[str] = []

        # Per-episode custom artwork (RSS <itunes:image> + web player card)
        ep_cover_name = ep.get("cover_filename") or ("cover.jpg" if (ep_dir / "cover.jpg").exists() else None)
        ep_cover_rel = show_cover_file
        if ep_cover_name and (ep_dir / ep_cover_name).exists():
            extra_tags.append(f'      <itunes:image href="{xml_esc(ep_url_base + ep_cover_name)}"/>')
            ep_cover_rel = f"episodes/{ep['_dir_name']}/{ep_cover_name}"

        vtt_name = ep.get("vtt_filename")
        rel_vtt = None
        if vtt_name and (ep_dir / vtt_name).exists():
            vtt_url = ep_url_base + vtt_name
            rel_vtt = f"episodes/{ep['_dir_name']}/{vtt_name}"
            extra_tags.append(
                f'      <podcast:transcript url="{xml_esc(vtt_url)}" type="text/vtt"/>'
            )
            if vtt_name not in notes_html:
                notes_html += (
                    f'<p><a href="{html.escape(vtt_url)}">Full Episode Transcript (WebVTT)</a></p>'
                )

        chap_name = ep.get("chapters_filename")
        if chap_name and (ep_dir / chap_name).exists():
            extra_tags.append(
                f'      <podcast:chapters url="{xml_esc(ep_url_base + chap_name)}" type="application/json+chapters"/>'
            )

        extra_block = ("\n" + "\n".join(extra_tags)) if extra_tags else ""

        items_xml.append(f"""    <item>
      <title>{xml_esc(ep["title"])}</title>
      <guid isPermaLink="false">{xml_esc(guid)}</guid>
      <pubDate>{pub_rfc}</pubDate>
      <description><![CDATA[{notes_html}]]></description>
      <itunes:summary>{xml_esc(desc_text)}</itunes:summary>
      <itunes:duration>{dur_str}</itunes:duration>
      <itunes:explicit>{"true" if cfg.get("explicit") else "false"}</itunes:explicit>
      <enclosure url="{xml_esc(mp3_url)}" length="{ep["_size_bytes"]}" type="audio/mpeg"/>{extra_block}
    </item>""")

        rel_mp3 = f"episodes/{ep['_dir_name']}/{ep['mp3_filename']}"
        tx_html = render_transcript_html(ep_dir, vtt_name, rel_vtt)
        cards_html.append(f"""    <article class="ep">
      <div class="ep-head">
        <img class="ep-art" src="{html.escape(ep_cover_rel)}" alt="Episode artwork" loading="lazy"/>
        <div class="ep-head-text">
          <div class="ep-meta">{html.escape(ep["date"])} · {dur_str}</div>
          <h2>{html.escape(ep["title"])}</h2>
        </div>
      </div>
      <p>{html.escape(desc_text)}</p>
      <audio controls preload="none" src="{html.escape(rel_mp3)}"></audio>
{tx_html}
    </article>""")

    owner_email = (cfg.get("email") or "").strip()
    owner_xml = (
        f"""    <itunes:owner>
      <itunes:name>{xml_esc(cfg.get("author", cfg["title"]))}</itunes:name>
      <itunes:email>{xml_esc(owner_email)}</itunes:email>
    </itunes:owner>\n"""
        if owner_email else ""
    )

    feed_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"
     xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"
     xmlns:podcast="https://podcastindex.org/namespace/1.0"
     xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>{xml_esc(cfg["title"])}</title>
    <link>{xml_esc(base_url)}</link>
    <atom:link href="{xml_esc(base_url + 'feed.xml')}" rel="self" type="application/rss+xml"/>
    <description>{xml_esc(cfg["description"])}</description>
    <language>{xml_esc(cfg.get("language", "en-us"))}</language>
    <lastBuildDate>{now_rfc}</lastBuildDate>
    <itunes:author>{xml_esc(cfg.get("author", cfg["title"]))}</itunes:author>
    <itunes:subtitle>{xml_esc(cfg.get("subtitle", ""))}</itunes:subtitle>
    <itunes:summary>{xml_esc(cfg["description"])}</itunes:summary>
    <itunes:explicit>{"true" if cfg.get("explicit") else "false"}</itunes:explicit>
    <itunes:image href="{xml_esc(cover_url)}"/>
    <image>
      <url>{xml_esc(cover_url)}</url>
      <title>{xml_esc(cfg["title"])}</title>
      <link>{xml_esc(base_url)}</link>
    </image>
{owner_xml}{cat_xml}
{chr(10).join(items_xml)}
  </channel>
</rss>
"""

    docs_dir.mkdir(parents=True, exist_ok=True)
    (docs_dir / "feed.xml").write_text(feed_xml, encoding="utf-8")
    (docs_dir / ".nojekyll").write_text("", encoding="utf-8")

    index_html = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8"/>
  <meta name="viewport" content="width=device-width, initial-scale=1"/>
  <title>{html.escape(cfg["title"])}</title>
  <link rel="alternate" type="application/rss+xml" title="{html.escape(cfg["title"])}" href="feed.xml"/>
  <style>
    :root {{ color-scheme: dark; }}
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #121622; color: #eceff8; margin: 0; padding: 2rem 1rem; }}
    main {{ max-width: 760px; margin: 0 auto; }}
    header {{ display: flex; gap: 1.25rem; align-items: center; margin-bottom: 2rem; flex-wrap: wrap; }}
    header img {{ width: 120px; height: 120px; border-radius: 16px; box-shadow: 0 8px 24px rgba(0,0,0,.45); }}
    h1 {{ margin: 0 0 .35rem; font-size: 1.8rem; color: #f7f9ff; }}
    .sub {{ margin: 0 0 .75rem; color: #b5bfd8; line-height: 1.45; }}
    .rss-btn {{ display: inline-block; background: #a8b7f5; color: #121622; font-weight: 600; text-decoration: none; padding: .5rem .95rem; border-radius: 999px; font-size: .9rem; }}
    .ep {{ background: #1b2133; border: 1px solid #2d3652; border-radius: 14px; padding: 1.2rem 1.3rem; margin-bottom: 1.1rem; }}
    .ep-head {{ display: flex; gap: 1rem; align-items: center; margin-bottom: .75rem; }}
    .ep-art {{ width: 84px; height: 84px; border-radius: 12px; flex-shrink: 0; object-fit: cover; box-shadow: 0 4px 14px rgba(0,0,0,.35); }}
    .ep-head-text {{ flex: 1; min-width: 0; }}
    .ep-meta {{ font-size: .8rem; color: #e8cdb0; font-weight: 600; text-transform: uppercase; letter-spacing: .04em; }}
    .ep h2 {{ margin: .3rem 0 0; font-size: 1.12rem; color: #f7f9ff; line-height: 1.35; }}
    .ep p {{ margin: 0 0 .85rem; color: #cdd4e6; line-height: 1.5; font-size: .95rem; }}
    audio {{ width: 100%; }}
    .tx {{ margin-top: .85rem; border-top: 1px solid #2d3652; padding-top: .7rem; }}
    .tx summary {{ cursor: pointer; font-size: .88rem; font-weight: 600; color: #a8b7f5; user-select: none; }}
    .tx-bar {{ display: flex; justify-content: flex-end; margin: .45rem 0 .35rem; }}
    .tx-dl {{ font-size: .8rem; color: #e8cdb0; text-decoration: none; }}
    .tx-dl:hover {{ text-decoration: underline; }}
    .tx-body {{ max-height: 360px; overflow-y: auto; padding-right: .4rem; font-size: .88rem; line-height: 1.5; color: #d7ddf0; }}
    .tx-row {{ display: flex; gap: .65rem; margin-bottom: .55rem; }}
    .tx-ts {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: .76rem; color: #8c98b8; flex-shrink: 0; padding-top: .15rem; }}
    .tx-spk {{ font-weight: 700; margin-right: .25rem; }}
    .spk-elena {{ color: #a8b7f5; }}
    .spk-marcus {{ color: #e8cdb0; }}
    .spk-other {{ color: #f7f9ff; }}
  </style>
</head>
<body>
  <main>
    <header>
      <img src="{html.escape(show_cover_file)}" alt="Cover Art"/>
      <div style="flex:1;min-width:240px;">
        <h1>{html.escape(cfg["title"])}</h1>
        <p class="sub">{html.escape(cfg.get("subtitle", cfg["description"]))}</p>
        <a class="rss-btn" href="feed.xml">Subscribe via RSS (feed.xml)</a>
      </div>
    </header>
    {chr(10).join(cards_html) if cards_html else '<p class="sub">No episodes published yet.</p>'}
  </main>
</body>
</html>
"""
    (docs_dir / "index.html").write_text(index_html, encoding="utf-8")
    print(f"Built {docs_dir / 'feed.xml'} and {docs_dir / 'index.html'} with {len(episodes)} episode(s).")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=Path("config/show.json"))
    parser.add_argument("--docs-dir", type=Path, default=Path("docs"))
    args = parser.parse_args()
    build_feed_and_site(args.config, args.docs_dir)


if __name__ == "__main__":
    main()
