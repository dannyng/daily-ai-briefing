# Daily AI Briefing

A daily 15–20 minute conversational two-host podcast covering AI breakthroughs, software engineering, internet culture, and Matt Levine's *Money Stuff* — voiced with **Google AI Studio Gemini 3.8 Flash TTS** (with automatic local **Kokoro-82M ONNX** fallback) and published via GitHub Pages.

- **Web Player:** https://dannyng.github.io/daily-ai-briefing/
- **RSS Feed (Apple Podcasts / Pocket Casts / Overcast):** `https://dannyng.github.io/daily-ai-briefing/feed.xml`

## Hosts & Voices
- **Primary TTS (`gemini-3.8-flash-tts` via `GEMINI_TTS_KEY`):**
  - **Elena** (`Despina`, casual modern London British accent) — curious product & tech co-host
  - **Marcus** (`Fenrir`, American English) — sharp structural, business-model, and markets skeptic
- **Automatic Local Fallback (Kokoro-82M ONNX at `1.0x`):**
  - **Elena** (`af_heart`, `en-us`) & **Marcus** (`am_puck`, `en-us`) — triggered automatically if `GEMINI_TTS_KEY` is missing or hits quota

## Pipeline
1. **`.github/workflows/fetch-kagi.yml`** — Runs daily at 7:45 AM EST to cache public Kagi News AI clusters into `data/kagi_ai_latest.json`.
2. **`scripts/fetch_sources.py`** — Combines Kagi News AI clusters (live or cached) with curated newsletters, scrubbing personal footers/emails and deduplicating with SHA-256 hashes in `data/history.json`.
3. **`scripts/render_gemini_tts.py`** — Renders multi-speaker dialogue via Gemini 3.8 Flash TTS into mastered 128 kbps MP3, WebVTT transcripts, and Podcasting 2.0 JSON chapters (automatically falling back to `scripts/render_kokoro.py` if needed).
4. **`scripts/build_feed.py`** — Generates `docs/feed.xml`, `docs/index.html`, and `.nojekyll`, pruning MP3s older than 30 days.
5. **`scripts/preflight_check.py`** — Deterministic pre-push security & PII gate blocking secrets, personal emails, raw Gmail IDs, or unexpected files before publishing.
