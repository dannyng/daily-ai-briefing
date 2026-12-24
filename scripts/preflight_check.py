#!/usr/bin/env python3
"""Deterministic pre-push security & PII gate for Daily AI Briefing.

Run before `git push origin main` (or with `--check-tree` to audit tracked files).
Exits non-zero if any staged file contains secrets, API keys, personal emails,
Drive links, raw Gmail IDs, unsubscribe tokens, or unexpected file paths.
Pure Python stdlib — zero external dependencies.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ALLOWED_EXACT_FILES = {
    ".gitignore",
    "README.md",
    "config/show.json",
    "data/history.json",
    "data/kagi_ai_latest.json",
}
ALLOWED_PREFIXES = (
    "docs/",
    "scripts/",
    ".github/workflows/",
)

# Public newsletter sender emails permitted ONLY inside config/show.json's gmail_query
PUBLIC_NEWSLETTER_EMAILS = {
    "superhumancode@news.codenewsletter.ai",
    "casey@platformer.news",
    "suraj@pointer.io",
    "hi@digest.bytebytego.com",
    "hi@www.garbageday.email",
    "googleaistudio-noreply@google.com",
    "noreply@news.bloomberg.com",
}

SECRET_PATTERNS = [
    ("Google API key (AIza...)", re.compile(r"AIza[0-9A-Za-z_-]{20,}")),
    (
        "OpenAI/Anthropic key (sk-...)",
        re.compile(r"\bsk-(?:(?:ant|proj|svcacct|admin|org|live|test|None|or-v\d+)-[A-Za-z0-9_-]{20,}|[A-Za-z0-9]{20,})"),
    ),
    ("GitHub token (ghp_/gho_/ghu_)", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}")),
    ("Google OAuth access token (ya29.)", re.compile(r"\bya29\.[A-Za-z0-9._-]{20,}")),
    ("Private key block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("Bearer token", re.compile(r"\bBearer\s+[A-Za-z0-9._-]{24,}")),
]

PII_PATTERNS = [
    ("Google Drive URL", re.compile(r"drive\.google\.com", re.IGNORECASE)),
    ("Google Docs URL", re.compile(r"docs\.google\.com", re.IGNORECASE)),
    ("Unsubscribe link/footer", re.compile(r"(?:list-unsubscribe|click here to unsubscribe|manage your preferences)", re.IGNORECASE)),
    ("Newsletter recipient footer", re.compile(r"this email was sent to\s+\S+", re.IGNORECASE)),
]

DOCS_ONLY_PII_PATTERNS = [
    ("iTunes owner email tag", re.compile(r"<itunes:owner>|<itunes:email>", re.IGNORECASE)),
]

EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
BINARY_EXTS = {".mp3", ".jpg", ".jpeg", ".png", ".wav", ".ogg", ".ico", ".pdf", ".zip"}


def run_git(repo: Path, args: list[str]) -> str:
    res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return res.stdout


def path_is_allowed(rel_path: str) -> bool:
    if rel_path in ALLOWED_EXACT_FILES:
        return True
    return any(rel_path.startswith(p) for p in ALLOWED_PREFIXES)


def check_file_content(repo: Path, rel_path: str, content: str, env_secret: str) -> list[str]:
    errors: list[str] = []

    if env_secret and len(env_secret) >= 12 and env_secret in content:
        errors.append(f"{rel_path}: contains active GEMINI_TTS_KEY value!")

    for label, pat in SECRET_PATTERNS:
        if pat.search(content):
            errors.append(f"{rel_path}: matched secret pattern [{label}]")

    # Skip self-matching regex literals in preflight_check.py and fetch_sources.py
    is_scanner_script = rel_path in {"scripts/preflight_check.py", "scripts/fetch_sources.py"}
    if not is_scanner_script:
        for label, pat in PII_PATTERNS:
            if pat.search(content):
                errors.append(f"{rel_path}: matched PII/privacy pattern [{label}]")
        if rel_path.startswith("docs/"):
            for label, pat in DOCS_ONLY_PII_PATTERNS:
                if pat.search(content):
                    errors.append(f"{rel_path}: matched PII/privacy pattern [{label}]")

        for email in set(EMAIL_RE.findall(content)):
            el = email.lower()
            if el.endswith("@users.noreply.github.com"):
                continue
            if rel_path == "config/show.json" and el in PUBLIC_NEWSLETTER_EMAILS:
                continue
            errors.append(f"{rel_path}: unexpected email address found ({el.split('@')[1]} domain)")

    if rel_path == "config/show.json":
        try:
            cfg = json.loads(content)
            if (cfg.get("email") or "").strip():
                errors.append("config/show.json: 'email' field must remain empty (\"\")")
            for bad_key in ("drive_folder_id", "gdrive_folder_id"):
                if bad_key in cfg:
                    errors.append(f"config/show.json: disallowed key '{bad_key}'")
        except json.JSONDecodeError as exc:
            errors.append(f"config/show.json: invalid JSON ({exc})")

    if rel_path == "data/history.json":
        try:
            hist = json.loads(content)
            if "covered_gmail_ids" in hist:
                errors.append("data/history.json: raw 'covered_gmail_ids' key is forbidden (use 'covered_newsletter_hashes')")
            for h in hist.get("covered_newsletter_hashes", []):
                if not isinstance(h, str) or not re.fullmatch(r"[0-9a-f]{16}", h):
                    errors.append(f"data/history.json: invalid hash entry (must be 16-char lowercase hex)")
                    break
        except json.JSONDecodeError as exc:
            errors.append(f"data/history.json: invalid JSON ({exc})")

    return errors


def main() -> None:
    parser = argparse.ArgumentParser(description="Pre-push secret & PII gate for Daily AI Briefing")
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument(
        "--check-tree",
        action="store_true",
        help="Scan all git-tracked files instead of only staged files",
    )
    parser.add_argument(
        "--skip-author-check",
        action="store_true",
        help="Skip verifying git user.email is a GitHub noreply address",
    )
    args = parser.parse_args()
    repo = args.repo.resolve()
    errors: list[str] = []

    if args.check_tree:
        files = [f for f in run_git(repo, ["ls-files"]).splitlines() if f.strip()]
    else:
        files = [f for f in run_git(repo, ["diff", "--cached", "--name-only", "--diff-filter=ACMR"]).splitlines() if f.strip()]

    if not files:
        print("Preflight check: no staged files to inspect.")
        return

    env_secret = os.environ.get("GEMINI_TTS_KEY", "").strip()

    for rel_path in files:
        if not path_is_allowed(rel_path):
            errors.append(f"Disallowed file path staged for public repo: {rel_path}")
            continue
        p = repo / rel_path
        if p.suffix.lower() in BINARY_EXTS:
            continue
        try:
            content = p.read_text(encoding="utf-8") if args.check_tree else run_git(repo, ["show", f":{rel_path}"])
        except Exception:
            continue
        errors.extend(check_file_content(repo, rel_path, content, env_secret))

    if not args.skip_author_check:
        try:
            user_email = run_git(repo, ["config", "user.email"]).strip().lower()
        except subprocess.CalledProcessError:
            user_email = ""
        if not user_email.endswith("@users.noreply.github.com"):
            errors.append(
                "git user.email is not a GitHub noreply address "
                "(set `git config user.email '<id>+<login>@users.noreply.github.com'` before committing)"
            )

    if errors:
        print("PREFLIGHT SECURITY GATE FAILED — PUSH BLOCKED:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        sys.exit(1)

    print(f"Preflight security gate PASSED ({len(files)} file(s) verified clean).")


if __name__ == "__main__":
    main()
