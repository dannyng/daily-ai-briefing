# Daily AI Briefing

A daily 15–20 minute two-host AI, software engineering, internet culture, and markets podcast generated locally with Kokoro-82M ONNX TTS and published via GitHub Pages.

- **Web Player:** https://dannyng.github.io/daily-ai-briefing/
- **RSS Feed (Apple Podcasts / Pocket Casts / Overcast):** `https://dannyng.github.io/daily-ai-briefing/feed.xml`

## Hosts
- **Elena** (`af_heart`, `en-us`, `1.0x`) — Lead host
- **Marcus** (`am_puck`, `en-us`, `1.0x`) — Co-host

## Pipeline
1. `scripts/fetch_sources.py` — Fetches Kagi News AI clusters and curated Gmail newsletters with history deduplication.
2. `scripts/render_kokoro.py` — Renders dialogue scripts to mastered 128 kbps MP3, WebVTT transcripts, and Podcasting 2.0 JSON chapters using local Kokoro-82M ONNX.
3. `scripts/build_feed.py` — Builds `docs/feed.xml`, `docs/index.html`, and `.nojekyll`, pruning MP3s older than 30 days.
