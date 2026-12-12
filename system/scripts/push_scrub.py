#!/usr/bin/env python3
"""push_scrub.py: the text scrub for phone notifications.

A notification names the workstream and a short first sentence of what happened. Before it leaves the laptop, this
takes out names (the owner's and every people/ profile), emails, handles, money, paths, links, file names and
identifiers, and gives nothing at all for a private workstream or text that holds a listed private identifier.
app_push.describe uses it; it never raises into the caller (every failure is the generic text).
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
SUMMARY_MAX = 80
OWNER_FIRST = os.environ.get("SWITCHBOARD_OWNER_FIRST", "{{OWNER_FIRST}}").strip()


def _people_names(root: Path) -> list[str]:
    names: set[str] = {OWNER_FIRST} if OWNER_FIRST and not OWNER_FIRST.startswith("{{") else set()
    for folder in (root / "people", root / "people" / "_archive"):
        try:
            for f in folder.glob("*.md"):
                parts = [p for p in f.stem.split("-") if p and not p.startswith("_")]
                if 2 <= len(parts) <= 4:
                    names.add(" ".join(p.capitalize() for p in parts))
                    names.add(parts[0].capitalize())
        except OSError:
            continue
    return sorted((n for n in names if len(n) > 2), key=len, reverse=True)


SCRUB_RES = [
    re.compile(r"<@[\w|.-]+>|<#[\w|.-]+>|<https?://[^>]*>"),                      # Slack mentions and links
    re.compile(r"https?://\S+|www\.\S+|obsidian://\S+|file:\S+"),                 # links
    re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"),                                  # emails
    re.compile(r"@[\w.-]+"),                                                       # handles
    re.compile(r"[A-Za-z]:[\\/]\S*|~[\\/]\S*|\S*[\\/]\S+"),                        # paths
    re.compile(r"\S+\.(?:md|py|ps1|psm1|sh|json|jsonl|txt|toml|ya?ml|log|html|csv|pdf|png|jpe?g|xlsx?|docx?)\b", re.I),
    re.compile(r"[$€£¥]\s?\d[\d,]*(?:\.\d+)?\s?[kKmMbB]?|\b\d[\d,]*(?:\.\d+)?\s?(?:USD|EUR|GBP|dollars?|bucks)\b", re.I),
    re.compile(r"\brt-[0-9a-f]{6,}\b|\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I),
    re.compile(r"\b[A-Z][A-Z0-9]{1,9}-\d+\b|#\d+\b|\b[0-9a-f]{7,40}\b|\b\d[\d -]{3,}\d\b"),  # keys, PRs, hashes, numbers
]


def scrub_summary(text: str, root: Path | None = None, limit: int = SUMMARY_MAX) -> str:
    """The first sentence of `text` with names, emails, money, paths, links and identifiers taken out, at most
    `limit` characters. Empty when nothing safe is left or the private identifier list cannot be applied."""
    root = Path(root) if root else SCRIPTS.parent.parent
    out = str(text or "")
    try:
        sys.path.insert(0, str(SCRIPTS))
        import private_identifiers  # noqa: PLC0415
        listed = private_identifiers.load_list(root)
        if listed is not None and listed.kinds_in(out):
            return ""   # a listed private identifier: no summary at all
    except Exception:
        return ""
    for rx in SCRUB_RES:
        out = rx.sub(" ", out)
    out = re.sub(r"[`*_<>\[\]]", " ", out)
    out = _drop_names(out, root)
    out = re.sub(r"[^\s,;:!?()]*\d[^\s,;:!?()]*", " ", out)   # any word with a digit: amounts, card ends, ids
    out = re.sub(r"\b(?:k|m|bn|grand)\b", " ", out, flags=re.I)
    out = re.sub(r"\s+([,.;:!?])", r"\1", re.sub(r"\s+", " ", out)).strip(" ,;:-")
    first = re.split(r"(?<=[.!?])\s", out, maxsplit=1)[0].strip()
    # A capitalized word after the first one may be a name nobody has a profile for: drop it unless it is a
    # known product or switchboard word.
    words = [w for w in first.split(" ") if w]
    lead_ok = bool(words) and (not re.match(r"^[A-Z][a-z]", words[0]) or
                               re.sub(r"[^\w-]", "", words[0]) in KEEP_WORDS | OPENERS)
    first = " ".join(([words[0]] if lead_ok else []) +
                     [w for w in words[1:] if not re.match(r"^[A-Z][a-z]", w) or re.sub(r"[^\w-]", "", w) in KEEP_WORDS])
    first = re.sub(r"\s+([,.;:!?])", r"\1", first).strip(" ,;:-")
    if len(first) > limit:
        first = first[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,;:.-") + "…"
    return first if re.search(r"[A-Za-z]{3}", first) else ""


KEEP_WORDS = {"CoS", "PM", "RustDesk", "OS", "Tailscale", "Phone", "Windows", "Claude", "Code", "GitHub", "Slack",
              "Gmail", "Google", "Obsidian", "Brave", "Chrome", "Dropbox", "Launchpad", "Remote", "Console", "Wi-Fi",
              "UAC", "PR", "Docs", "Drive", "Sheets", "Calendar", "Sweep", "To", "Do"}


OPENERS = {"The", "A", "An", "This", "That", "These", "It", "We", "You", "Your", "All", "No", "Nothing", "One", "Two",
           "Built", "Fixed", "Done", "Found", "Added", "Updated", "Need", "Needs", "Ready", "Setup", "Phone", "Pick",
           "Choose", "Should", "Can", "Is", "Are", "Will", "Which", "What", "How", "Why", "When", "Where", "Run",
           "Re-run", "Answer", "Approve", "Options", "Lean", "Waiting", "Blocked", "Failed", "Nothing", "Both",
           "Most", "Some", "Each", "Every", "New", "Next", "Today", "Tonight", "Tomorrow", "Yes", "Not", "Push",
           "Pushes", "Alerts", "Tests", "Test", "Review", "Draft", "Plan", "Remote", "Laptop", "Setup", "Script"}


def _drop_names(text: str, root: Path) -> str:
    for name in _people_names(root):
        text = re.sub(rf"\b{re.escape(name)}(?:'s)?\b", "someone", text, flags=re.I)
    return text


def detail_for(root: Path, workstream_slug: str, workstream_name: str, text: str) -> tuple[str, str]:
    """(workstream label, summary) for an alert. A private workstream gives ("Private workstream", ""), and an
    unknown one ("A worker", ""), since only a known slug can be checked against the private list."""
    root = Path(root) if root else SCRIPTS.parent.parent
    if not str(workstream_slug or "").strip():
        return "A worker", ""
    try:
        sys.path.insert(0, str(SCRIPTS))
        import private_workstreams  # noqa: PLC0415
        private = bool(workstream_slug) and private_workstreams.is_private_slug(workstream_slug, root)
    except Exception:
        private = True   # unreadable list: say nothing
    if private:
        return "Private workstream", ""
    label = _drop_names(re.sub(r"[^\w &()'-]", "", str(workstream_name or "")), root)
    label = re.sub(r"\s+", " ", re.sub(r"\S*\d\S*", " ", label)).strip()[:40] or "A worker"
    return label, scrub_summary(text, root)
