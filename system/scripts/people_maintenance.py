#!/usr/bin/env python3

from __future__ import annotations

import argparse
import ast
import json
import re
import shutil
import sys
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Iterable


def _repo_root() -> Path:
    """The checkout this runs in, from git in the current folder (a worker runs main's copy of this
    script from its own worktree); the script's own checkout only when git cannot answer."""
    import subprocess
    try:
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                             timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        top = ""
    return Path(top) if top and (Path(top) / "system" / "scripts").is_dir() else Path(__file__).resolve().parents[2]


REPO_ROOT = _repo_root()
PEOPLE_DIR = REPO_ROOT / "people"
ARCHIVE_DIR = PEOPLE_DIR / "_archive"
SOURCES_DIR = REPO_ROOT / "system" / "state" / "sources"
PEOPLE_CACHE_PATH = REPO_ROOT / "system" / "state" / "people-cache.json"
WORKSTREAMS_DIR = REPO_ROOT / "workstreams"
DEFAULT_INDEX_PATH = PEOPLE_DIR / "index.md"
DEFAULT_SUMMARY_JSON = REPO_ROOT / "system" / "state" / "sources" / "people.json"
DEFAULT_STATE_PATH = REPO_ROOT / "system" / "state" / "people-maintenance.json"
DEFAULT_ARCHIVE_REPORT = REPO_ROOT / "system" / "state" / "people-archive-latest.json"
EXCLUDED_FILES = {"README.md", "_template.md", "index.md", "INDEX.md"}
# The owner's own keeps and extra addresses name real people and a team alias, so they live in
# system/config/people-maintenance.json on this machine (the kit leaves it out). A missing file means
# none. A file that exists but does not read, or has the wrong shape, prints a warning, means none,
# and stops --archive-stale from moving profiles (a dry run still runs), so a broken file never
# archives a profile it was meant to keep.
LOCAL_CONFIG_PATH = REPO_ROOT / "system" / "config" / "people-maintenance.json"


class LocalConfigError(ValueError):
    pass


def _string_list(data: dict, key: str) -> list[str]:
    value = data.get(key)
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise LocalConfigError(f"{key} must be a list of strings")
    return value


def read_local_config(path: Path = LOCAL_CONFIG_PATH) -> tuple[set[str], set[str]]:
    """Return (always_keep_files, owner_emails); raise LocalConfigError for a present but broken file."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return set(), set()  # only a file that is not there counts as absent
    except OSError as exc:
        raise LocalConfigError(f"unreadable ({exc.__class__.__name__})") from exc
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise LocalConfigError(f"unreadable ({exc.__class__.__name__})") from exc
    if not isinstance(data, dict):
        raise LocalConfigError("is not an object")
    keeps = {item.strip() for item in _string_list(data, "always_keep_files") if item.strip().endswith(".md")}
    emails = {item.strip().lower() for item in _string_list(data, "owner_emails") if "@" in item}
    return keeps, emails


def load_local_config(path: Path = LOCAL_CONFIG_PATH) -> tuple[set[str], set[str], str | None]:
    """Like read_local_config, but a broken file warns and returns no extras plus the error text."""
    try:
        keeps, emails = read_local_config(path)
    except LocalConfigError as exc:
        error = f"{path.name} {exc}"
        print(f"people-maintenance: warning: {error}, no extra keeps", file=sys.stderr)
        return set(), set(), error
    return keeps, emails, None


_LOCAL_KEEPS, _LOCAL_EMAILS, LOCAL_CONFIG_ERROR = load_local_config()
# Profiles that never archive, whatever the evidence says: the owner's own, plus the local keeps.
ALWAYS_KEEP_FILES = {"owner-example.md"} | _LOCAL_KEEPS
OWNER_HANDLE = "{{OWNER_USER}}"
OWNER_EMAILS = {"{{OWNER_USER}}@gmail.com"} | _LOCAL_EMAILS
# Prefix of the owner fields the Slack collectors write ("<prefix>_reply", "<prefix>_already_replied").
OWNER_FIELD = "owner"
# A calendar event with more attendees than this is a broadcast, not a conversation.
SMALL_MEETING_MAX_ATTENDEES = 15
# A 1:1-style event: its title usually names the other person ("the owner / Pat").
TINY_MEETING_MAX_ATTENDEES = 3
# Interaction Log rows that record an invite without any exchange are weak evidence.
WEAK_LOG_MARKERS = (
    "listed as invited",
    "no individual remarks",
    "attendee list only",
    "did not attend",
    "no confirmed attendance",
    "not confirmed",
)


@dataclass
class Profile:
    path: Path
    name: str
    title: str | None
    team: str | None
    slack: str | None
    relationship: str | None
    trust: str | None
    last_updated: datetime | None
    missing_sections: list[str]
    recent_signal_files: list[str]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Audit and refresh People directory metadata.")
    parser.add_argument("--write", action="store_true", help="Write the regenerated people/index.md file")
    parser.add_argument("--index-path", type=Path, default=DEFAULT_INDEX_PATH)
    parser.add_argument("--summary-json", type=Path, default=DEFAULT_SUMMARY_JSON)
    parser.add_argument("--stale-days", type=int, default=30)
    parser.add_argument("--signal-days", type=int, default=14)
    parser.add_argument("--if-due", action="store_true", help="Skip unless after the target hour and not already run today")
    parser.add_argument("--after-hour", type=int, default=16, help="Local hour threshold used with --if-due")
    parser.add_argument("--state-file", type=Path, default=DEFAULT_STATE_PATH)
    archive = parser.add_argument_group("archive stale contacts")
    archive.add_argument(
        "--archive-stale",
        action="store_true",
        help="Move profiles with no two-way contact evidence inside the window to people/_archive/",
    )
    archive.add_argument("--stale-months", type=int, default=6, help="Contact window in months (default 6)")
    archive.add_argument(
        "--as-of",
        type=lambda value: datetime.strptime(value, "%Y-%m-%d").date(),
        default=None,
        help="Evaluate the window as of this date (YYYY-MM-DD, default today)",
    )
    archive.add_argument("--keep", action="append", default=[], help="Extra profile name or filename to keep (repeatable)")
    archive.add_argument(
        "--archive",
        action="append",
        default=[],
        help="Archive this check-with-the-owner profile by name or filename after the owner's ruling (repeatable; never overrides a keep)",
    )
    archive.add_argument("--dry-run", action="store_true", help="Report what --archive-stale would move without moving")
    archive.add_argument("--archive-report", type=Path, default=DEFAULT_ARCHIVE_REPORT, help="JSON report path")
    archive.add_argument("--markdown", action="store_true", help="Print the archive and check-with-the-owner tables as Markdown")
    return parser.parse_args()


def extract_first(text: str, patterns: Iterable[str]) -> str | None:
    for pattern in patterns:
        match = re.search(pattern, text, re.MULTILINE)
        if match:
            value = clean_value(match.group(1))
            if value:
                return value
    return None


def clean_value(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip().strip("|").strip()
    if not cleaned or cleaned in {"Unknown", "—", "-", "TBD", "N/A"}:
        return None
    return cleaned


def parse_last_updated(text: str) -> datetime | None:
    match = re.search(r"(?:\*\*Last updated:\*\*|Last updated:)\s*(\d{4}-\d{2}-\d{2})", text)
    if not match:
        return None
    return datetime.strptime(match.group(1), "%Y-%m-%d")


def extract_dated_timestamp(path: Path) -> datetime:
    match = re.match(r"(\d{4}-\d{2}-\d{2})", path.name)
    if match:
        return datetime.strptime(match.group(1), "%Y-%m-%d")
    return datetime.fromtimestamp(path.stat().st_mtime)


def profile_files() -> list[Path]:
    return sorted(
        path
        for path in PEOPLE_DIR.glob("*.md")
        if path.name not in EXCLUDED_FILES
    )


def build_recent_signal_index(signal_days: int) -> dict[str, list[str]]:
    cutoff = datetime.now() - timedelta(days=signal_days)
    candidates: list[Path] = []

    for pattern in [
        "notes/daily/*.md",
        "notes/chrome-tabs/*.md",
        "outputs/meeting-notes/*.md",
        "projects/*/meetings/*.md",
    ]:
        candidates.extend(REPO_ROOT.glob(pattern))

    # Generated navigation files (INDEX.md/README.md) are not signals.
    candidates = [path for path in candidates if path.name not in EXCLUDED_FILES]
    signal_files = [path for path in candidates if extract_dated_timestamp(path) >= cutoff]

    lowered: list[tuple[str, str]] = []
    for path in signal_files:
        try:
            lowered.append((path.relative_to(REPO_ROOT).as_posix(), path.read_text().lower()))
        except OSError:
            continue

    index: dict[str, list[str]] = {}
    for profile_path in profile_files():
        try:
            name = profile_path.read_text().splitlines()[0].lstrip("# ").strip()
        except OSError:
            continue
        needle = name.lower()
        matches = [relpath for relpath, text in lowered if needle and needle in text]
        index[profile_path.name] = matches[:5]

    return index


def load_profiles(signal_days: int) -> list[Profile]:
    signal_index = build_recent_signal_index(signal_days)
    profiles: list[Profile] = []

    for path in profile_files():
        text = path.read_text()
        name = text.splitlines()[0].lstrip("# ").strip()
        missing_sections: list[str] = []

        if "## Communication Style" not in text:
            missing_sections.append("Communication Style")
        if "## Patterns & Insights" not in text:
            missing_sections.append("Patterns & Insights")
        if "## Working With Them" not in text and "## Working Relationship" not in text:
            missing_sections.append("Working With Them")

        profiles.append(
            Profile(
                path=path,
                name=name,
                title=extract_first(text, [r"\*\*Title:\*\*\s*(.+)", r"\*\*Role:\*\*\s*(.+)"]),
                team=extract_first(text, [r"\*\*Team:\*\*\s*(.+)"]),
                slack=extract_first(text, [r"\*\*Slack handle:\*\*\s*(.+)", r"\*\*Slack:\*\*\s*(.+)"]),
                relationship=extract_first(text, [r"\*\*Current relationship quality:\*\*\s*(.+)"]),
                trust=extract_first(text, [r"\*\*Trust level:\*\*\s*(.+)"]),
                last_updated=parse_last_updated(text),
                missing_sections=missing_sections,
                recent_signal_files=signal_index.get(path.name, []),
            )
        )

    return profiles


def profile_sort_key(profile: Profile) -> tuple[float, str]:
    timestamp = profile.last_updated.timestamp() if profile.last_updated else 0.0
    return (timestamp, profile.name.lower())


def fmt_date(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d") if value else "—"


def escape_md(value: str | None) -> str:
    if not value:
        return "—"
    return value.replace("|", "\\|")


def generate_index(profiles: list[Profile], stale_days: int) -> str:
    today = datetime.now()
    stale_cutoff = today - timedelta(days=stale_days)
    sorted_by_recent = sorted(profiles, key=profile_sort_key, reverse=True)
    stale_profiles = [profile for profile in sorted_by_recent if profile.last_updated and profile.last_updated < stale_cutoff]
    stale_with_signal = [profile for profile in stale_profiles if profile.recent_signal_files]
    thin_profiles = [profile for profile in sorted(profiles, key=lambda profile: profile.name.lower()) if profile.missing_sections]
    updated_last_7 = sum(1 for profile in profiles if profile.last_updated and profile.last_updated >= today - timedelta(days=7))
    updated_last_30 = sum(1 for profile in profiles if profile.last_updated and profile.last_updated >= stale_cutoff)

    lines = [
        "# People Directory",
        "",
        f"Last updated: {today.strftime('%Y-%m-%d')}",
        "",
        "## Snapshot",
        f"- Active profiles: {len(profiles)}",
        f"- Archived profiles (no two-way contact in 6 months, see `_archive/`): {archived_profile_count()}",
        f"- Updated in last 7 days: {updated_last_7}",
        f"- Updated in last {stale_days} days: {updated_last_30}",
        f"- Needs refresh (>{stale_days} days): {len(stale_profiles)}",
        f"- Stale with recent signal: {len(stale_with_signal)}",
        f"- Thin or off-template profiles: {len(thin_profiles)}",
        "",
        "## Most Recently Updated",
        "",
        "| Name | Role | Team | Slack | Last updated | Relationship | Trust |",
        "|---|---|---|---|---|---|---|",
    ]

    for profile in sorted_by_recent[:20]:
        lines.append(
            f"| [{escape_md(profile.name)}]({profile.path.name}) | {escape_md(profile.title)} | {escape_md(profile.team)} | {escape_md(profile.slack)} | {fmt_date(profile.last_updated)} | {escape_md(profile.relationship)} | {escape_md(profile.trust)} |"
        )

    lines.extend([
        "",
        "## Stale But Mentioned Recently",
        "",
        "| Name | Role | Team | Last updated | Recent signal |",
        "|---|---|---|---|---|",
    ])

    if stale_with_signal:
        for profile in stale_with_signal[:20]:
            signal = ", ".join(profile.recent_signal_files[:2])
            lines.append(
                f"| [{escape_md(profile.name)}]({profile.path.name}) | {escape_md(profile.title)} | {escape_md(profile.team)} | {fmt_date(profile.last_updated)} | {escape_md(signal)} |"
            )
    else:
        lines.append("| — | — | — | — | — |")

    lines.extend([
        "",
        "## Thin Profiles",
        "",
        "| Name | Missing sections | Last updated |",
        "|---|---|---|",
    ])

    if thin_profiles:
        for profile in thin_profiles:
            lines.append(
                f"| [{escape_md(profile.name)}]({profile.path.name}) | {escape_md(', '.join(profile.missing_sections))} | {fmt_date(profile.last_updated)} |"
            )
    else:
        lines.append("| — | — | — |")

    lines.extend([
        "",
        "## Active Contacts",
        "",
        "| Name | Role | Team | Slack | Last updated | Relationship | Trust |",
        "|---|---|---|---|---|---|---|",
    ])

    for profile in sorted_by_recent:
        lines.append(
            f"| [{escape_md(profile.name)}]({profile.path.name}) | {escape_md(profile.title)} | {escape_md(profile.team)} | {escape_md(profile.slack)} | {fmt_date(profile.last_updated)} | {escape_md(profile.relationship)} | {escape_md(profile.trust)} |"
        )

    lines.append("")
    return "\n".join(lines)


def build_summary_payload(profiles: list[Profile], stale_days: int) -> dict:
    now = datetime.now()
    stale_cutoff = now - timedelta(days=stale_days)
    sorted_by_recent = sorted(profiles, key=profile_sort_key, reverse=True)
    stale_profiles = [profile for profile in sorted_by_recent if profile.last_updated and profile.last_updated < stale_cutoff]
    stale_with_signal = [profile for profile in stale_profiles if profile.recent_signal_files]
    thin_profiles = [profile for profile in sorted(profiles, key=lambda profile: profile.name.lower()) if profile.missing_sections]

    return {
        "generated_at": now.isoformat(),
        "active_profiles": len(profiles),
        "archived_profiles": archived_profile_count(),
        "updated_last_7_days": sum(1 for profile in profiles if profile.last_updated and profile.last_updated >= now - timedelta(days=7)),
        "updated_last_30_days": sum(1 for profile in profiles if profile.last_updated and profile.last_updated >= stale_cutoff),
        "stale_profiles": len(stale_profiles),
        "thin_profiles": [
            {
                "file": profile.path.name,
                "name": profile.name,
                "missing_sections": profile.missing_sections,
                "last_updated": fmt_date(profile.last_updated),
            }
            for profile in thin_profiles
        ],
        "stale_with_recent_signal": [
            {
                "file": profile.path.name,
                "name": profile.name,
                "last_updated": fmt_date(profile.last_updated),
                "signals": profile.recent_signal_files,
            }
            for profile in stale_with_signal
        ],
        "most_recently_updated": [
            {
                "file": profile.path.name,
                "name": profile.name,
                "last_updated": fmt_date(profile.last_updated),
            }
            for profile in sorted_by_recent[:10]
        ],
    }


# ---------------------------------------------------------------------------
# Stale-contact archive
#
# "Spoken to" is decided from evidence of a two-way exchange, never from the
# profile's own "Last updated" line. Strong evidence is a conversation: a Slack
# reply either way, a DM, a small calendar meeting both attended, an email in
# both directions, a comment thread both wrote in, a Gemini meeting note, or an
# Interaction Log row that records remarks. Weak evidence is one-way or a name
# drop: an unanswered @mention, a large meeting invite, a one-direction email,
# a name in a daily note or CONTEXT.md. No evidence inside the window archives
# the profile; weak-only evidence lands in the check-with-the-owner table.
# ---------------------------------------------------------------------------


@dataclass
class Evidence:
    when: date
    kind: str
    source: str
    strong: bool


@dataclass
class ContactAssessment:
    profile: Profile
    keep_reason: str | None = None
    ruled_archive: bool = False
    strong: list[Evidence] = field(default_factory=list)
    weak: list[Evidence] = field(default_factory=list)

    @property
    def last_strong(self) -> Evidence | None:
        return max(self.strong, key=lambda item: item.when, default=None)

    @property
    def last_weak(self) -> Evidence | None:
        return max(self.weak, key=lambda item: item.when, default=None)

    @property
    def verdict(self) -> str:
        if self.keep_reason:
            return "keep"
        if self.strong:
            return "active"
        if self.weak and not self.ruled_archive:
            return "check"
        return "archive"


def normalize_name(value: str) -> str:
    stripped = unicodedata.normalize("NFKD", value)
    stripped = "".join(ch for ch in stripped if not unicodedata.combining(ch))
    stripped = re.sub(r"\(.*?\)", " ", stripped)
    stripped = re.sub(r"[^a-z0-9 ]+", " ", stripped.lower())
    return re.sub(r"\s+", " ", stripped).strip()


def subtract_months(value: date, months: int) -> date:
    month_index = value.year * 12 + (value.month - 1) - months
    year, month = divmod(month_index, 12)
    month += 1
    last_day = (date(year + (month == 12), (month % 12) + 1, 1) - timedelta(days=1)).day
    return date(year, month, min(value.day, last_day))


def parse_any_date(value: object) -> date | None:
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    match = re.match(r"(\d{4}-\d{2}-\d{2})", text)
    if match:
        try:
            return datetime.strptime(match.group(1), "%Y-%m-%d").date()
        except ValueError:
            return None
    try:
        return parsedate_to_datetime(text).date()
    except (TypeError, ValueError, IndexError):
        return None


def parse_listish(value: object) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value.startswith("["):
        try:
            parsed = ast.literal_eval(value)
        except (ValueError, SyntaxError):
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError:
                return []
        return parsed if isinstance(parsed, list) else []
    return []


def is_true(value: object) -> bool:
    return value is True or str(value).lower() == "true"


def read_jsonl(path: Path) -> Iterable[dict]:
    if not path.exists():
        return
    with path.open() as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                yield row


EMAIL_IN_ANGLE = re.compile(r"^\s*(.*?)\s*<([^>]+)>\s*$")
SLACK_USER_TAG = re.compile(r"<@(U[A-Z0-9]+)(?:\|([^>]+))?>")


def split_addresses(value: object) -> list[tuple[str | None, str]]:
    """Return (display name, email) pairs from a To/From header."""
    if not isinstance(value, str) or not value:
        return []
    pairs: list[tuple[str | None, str]] = []
    for part in re.split(r",(?![^<]*>)", value):
        part = part.strip()
        if not part:
            continue
        match = EMAIL_IN_ANGLE.match(part)
        if match:
            name = match.group(1).strip().strip('"') or None
            pairs.append((name, match.group(2).strip().lower()))
        elif "@" in part:
            pairs.append((None, part.strip().lower()))
    return pairs


class IdentityDirectory:
    """Maps a profile to every key (name, email, handle, Slack user id) seen in the sources."""

    def __init__(self) -> None:
        self.name_to_emails: dict[str, set[str]] = defaultdict(set)
        self.name_to_handles: dict[str, set[str]] = defaultdict(set)
        self.name_to_user_ids: dict[str, set[str]] = defaultdict(set)

    def learn(self, name: str | None, *, email: str | None = None, handle: str | None = None, user_id: str | None = None) -> None:
        if not name:
            return
        key = normalize_name(name)
        if not key:
            return
        if email and "@" in email:
            self.name_to_emails[key].add(email.lower())
        if handle and handle not in {"None", ""}:
            self.name_to_handles[key].add(handle.lower().lstrip("@"))
        if user_id and user_id.startswith("U"):
            self.name_to_user_ids[key].add(user_id)

    def learn_slack_row(self, row: dict) -> None:
        self.learn(row.get("from"), handle=row.get("from_handle"), user_id=row.get("from_user_id"))
        for user_id, name in SLACK_USER_TAG.findall(str(row.get("body", ""))):
            if name:
                self.learn(name, user_id=user_id)

    @classmethod
    def build(cls) -> "IdentityDirectory":
        directory = cls()
        if PEOPLE_CACHE_PATH.exists():
            try:
                cache = json.loads(PEOPLE_CACHE_PATH.read_text())
            except json.JSONDecodeError:
                cache = {}
            for email, entry in cache.items():
                if isinstance(entry, dict):
                    directory.learn(entry.get("real_name"), email=email)
        for filename in ("owner-gmail-sent.jsonl", "owner-gmail-inbox.jsonl"):
            for row in read_jsonl(SOURCES_DIR / filename):
                for header in ("from", "to", "cc"):
                    for name, email in split_addresses(row.get(header)):
                        directory.learn(name, email=email)
        for filename in (
            "owner-slack-sent.jsonl",
            "owner-slack-outbound.jsonl",
            "owner-mentions.jsonl",
            "owner-mentions.archive.jsonl",
        ):
            for row in read_jsonl(SOURCES_DIR / filename):
                directory.learn_slack_row(row)
                for message in parse_listish(row.get("thread_messages")):
                    if isinstance(message, dict):
                        directory.learn_slack_row(message)
        for row in read_jsonl(SOURCES_DIR / "owner-thread-context.jsonl"):
            for message in parse_listish(row.get("messages")):
                if isinstance(message, dict):
                    directory.learn_slack_row(message)
        return directory


@dataclass
class ProfileIdentity:
    profile: Profile
    name_key: str
    emails: set[str]
    handles: set[str]
    user_ids: set[str]


def profile_identities(profiles: list[Profile], directory: IdentityDirectory) -> list[ProfileIdentity]:
    identities: list[ProfileIdentity] = []
    for profile in profiles:
        text = profile.path.read_text()
        key = normalize_name(profile.name)
        emails = set(directory.name_to_emails.get(key, set()))
        handles = set(directory.name_to_handles.get(key, set()))
        user_ids = set(directory.name_to_user_ids.get(key, set()))
        email_field = extract_first(text, [r"\*\*Email:\*\*\s*(.+)"])
        if email_field:
            for _, email in split_addresses(email_field) or [(None, email_field.strip().lower())]:
                if "@" in email:
                    emails.add(email)
        if profile.slack:
            handle_match = re.search(r"@?([A-Za-z0-9._-]+)", profile.slack)
            if handle_match:
                handles.add(handle_match.group(1).lower())
            id_match = re.search(r"\((U[A-Z0-9]+)\)", profile.slack)
            if id_match:
                user_ids.add(id_match.group(1))
        identities.append(ProfileIdentity(profile, key, emails, handles, user_ids))
    return identities


class EvidenceIndex:
    """Collects evidence keyed by email, handle, user id and name, then resolves per profile."""

    def __init__(self, cutoff: date) -> None:
        self.cutoff = cutoff
        self.by_email: dict[str, list[Evidence]] = defaultdict(list)
        self.by_handle: dict[str, list[Evidence]] = defaultdict(list)
        self.by_user_id: dict[str, list[Evidence]] = defaultdict(list)
        self.by_name: dict[str, list[Evidence]] = defaultdict(list)
        # Gmail direction is decided per profile once both sides are known.
        self.gmail_out: dict[str, list[Evidence]] = defaultdict(list)
        self.gmail_in: dict[str, list[Evidence]] = defaultdict(list)
        # Titles of tiny meetings, matched by name for profiles without a known email.
        self.tiny_meeting_titles: list[tuple[str, Evidence]] = []
        # First names shared by more than one profile; never matched on their own.
        self.ambiguous_first_names: set[str] = set()

    def _add(self, bucket: dict[str, list[Evidence]], key: str | None, evidence: Evidence) -> None:
        if key and evidence.when >= self.cutoff:
            bucket[key].append(evidence)

    def add_email(self, email: str | None, evidence: Evidence) -> None:
        self._add(self.by_email, (email or "").lower() or None, evidence)

    def add_handle(self, handle: str | None, evidence: Evidence) -> None:
        if handle and handle not in {"None", ""}:
            self._add(self.by_handle, handle.lower().lstrip("@"), evidence)

    def add_user_id(self, user_id: str | None, evidence: Evidence) -> None:
        self._add(self.by_user_id, user_id, evidence)

    def add_name(self, name: str | None, evidence: Evidence) -> None:
        if name and name not in {"None", ""}:
            self._add(self.by_name, normalize_name(name), evidence)

    def add_slack_person(self, row: dict, evidence: Evidence) -> None:
        self.add_handle(row.get("from_handle"), evidence)
        self.add_user_id(row.get("from_user_id"), evidence)
        self.add_name(row.get("from"), evidence)

    # -- sources -----------------------------------------------------------

    def ingest_slack_sent(self) -> None:
        for filename in ("owner-slack-sent.jsonl", "owner-slack-outbound.jsonl"):
            for row in read_jsonl(SOURCES_DIR / filename):
                when = parse_any_date(row.get("timestamp") or row.get("received_at_iso"))
                if not when:
                    continue
                channel = row.get("channel") or row.get("channel_id") or "slack"
                source = row.get("source_ref") or f"slack #{channel}"
                reply_handle = row.get("in_reply_to_handle")
                if reply_handle and reply_handle != "None":
                    self.add_handle(reply_handle, Evidence(when, "Slack reply from the owner", source, True))
                self.add_user_id(row.get("in_reply_to_user_id"), Evidence(when, "Slack reply from the owner", source, True))
                is_dm = is_true(row.get("is_dm"))
                for user_id, name in SLACK_USER_TAG.findall(str(row.get("body", ""))):
                    kind = "Slack DM from the owner" if is_dm else "the owner @mentioned them in Slack"
                    evidence = Evidence(when, kind, source, is_dm)
                    self.add_user_id(user_id, evidence)
                    self.add_name(name, evidence)

    def ingest_mentions(self) -> None:
        for filename in ("owner-mentions.jsonl", "owner-mentions.archive.jsonl"):
            for row in read_jsonl(SOURCES_DIR / filename):
                when = parse_any_date(row.get("received_at_iso") or row.get("received_at"))
                if not when:
                    continue
                source = row.get("source_ref") or f"slack #{row.get('channel', '')}"
                replied = is_true(row.get(f"{OWNER_FIELD}_already_replied")) or bool(row.get(f"{OWNER_FIELD}_reply"))
                thread = [m for m in parse_listish(row.get("thread_messages")) if isinstance(m, dict)]
                if not replied:
                    replied = any(
                        (m.get("from_handle") == OWNER_HANDLE or normalize_name(str(m.get("from", ""))) == "{{OWNER_NAME_LOWER}}")
                        and parse_any_date(m.get("received_at_iso") or m.get("ts_iso")) is not None
                        for m in thread
                    )
                is_dm = is_true(row.get("is_dm"))
                strong = replied or is_dm
                kind = "Slack DM to the owner" if is_dm else ("Slack thread with the owner's reply" if replied else "Slack @mention to the owner (no reply)")
                self.add_slack_person(row, Evidence(when, kind, source, strong))
                if replied:
                    # Everyone else who spoke in a thread the owner answered counts as a conversation.
                    for message in thread:
                        if message.get("from_handle") == OWNER_HANDLE or is_true(message.get("is_bot")):
                            continue
                        message_when = parse_any_date(message.get("received_at_iso")) or when
                        self.add_slack_person(message, Evidence(message_when, "Slack thread with the owner's reply", source, True))

    def ingest_thread_context(self) -> None:
        for row in read_jsonl(SOURCES_DIR / "owner-thread-context.jsonl"):
            messages = [m for m in parse_listish(row.get("messages")) if isinstance(m, dict)]
            owner_spoke = any(m.get("from_handle") == OWNER_HANDLE for m in messages)
            is_dm = is_true(row.get("is_dm"))
            if not (owner_spoke or is_dm):
                continue
            source = f"slack #{row.get('channel', row.get('channel_id', ''))} thread {row.get('thread_ts', '')}"
            for message in messages:
                if message.get("from_handle") == OWNER_HANDLE or is_true(message.get("is_bot")):
                    continue
                when = parse_any_date(message.get("received_at_iso"))
                if when:
                    self.add_slack_person(message, Evidence(when, "Slack thread with the owner", source, True))

    def ingest_calendar(self) -> None:
        for row in read_jsonl(SOURCES_DIR / "owner-calendar-attended.jsonl"):
            response = str(row.get("my_response_status", "")).lower()
            if response == "declined" or str(row.get("status", "confirmed")).lower() == "cancelled":
                continue
            when = parse_any_date(row.get("start"))
            if not when:
                continue
            try:
                attendee_count = int(row.get("attendee_count") or 0)
            except (TypeError, ValueError):
                attendee_count = 0
            emails = [str(e).lower() for e in parse_listish(row.get("attendee_emails"))]
            attendee_count = max(attendee_count, len(emails))
            accepted = response in {"accepted", "tentative"}
            small = attendee_count <= SMALL_MEETING_MAX_ATTENDEES
            summary = str(row.get("summary") or "calendar event")
            if small and accepted:
                kind = f"Calendar meeting both attended ({attendee_count} invited)"
            elif small:
                kind = f"Calendar invite, no RSVP from the owner ({attendee_count} invited)"
            else:
                kind = f"Large calendar event ({attendee_count} invited)"
            evidence = Evidence(when, kind, summary, small and accepted)
            for email in emails:
                if email not in OWNER_EMAILS:
                    self.add_email(email, evidence)
            organizer = str(row.get("organizer_email") or "").lower()
            if organizer and organizer not in OWNER_EMAILS and organizer not in emails:
                self.add_email(organizer, evidence)
            if attendee_count <= TINY_MEETING_MAX_ATTENDEES:
                # 1:1-style titles ("the owner / Pat") name the other person; profiles
                # without a known email are matched on that title in resolve().
                self.tiny_meeting_titles.append((normalize_name(summary), evidence))

    def ingest_gmail(self) -> None:
        for row in read_jsonl(SOURCES_DIR / "owner-gmail-sent.jsonl"):
            when = parse_any_date(row.get("date") or row.get("received_at"))
            if not when or when < self.cutoff:
                continue
            source = row.get("permalink") or row.get("source_ref") or f"gmail: {row.get('subject', '')}"
            for header in ("to", "cc"):
                for _, email in split_addresses(row.get(header)):
                    if email not in OWNER_EMAILS:
                        self.gmail_out[email].append(Evidence(when, "Email from the owner", source, False))
        for row in read_jsonl(SOURCES_DIR / "owner-gmail-inbox.jsonl"):
            when = parse_any_date(row.get("received_at") or row.get("date"))
            if not when or when < self.cutoff:
                continue
            subject = str(row.get("subject") or "")
            if re.match(r"^(Accepted|Declined|Tentatively Accepted|Invitation|Updated invitation|Canceled event)", subject, re.I):
                continue  # calendar auto-replies are not conversation
            source = row.get("source_ref") or row.get("permalink") or f"gmail: {subject}"
            for _, email in split_addresses(row.get("from")):
                if email not in OWNER_EMAILS:
                    self.gmail_in[email].append(Evidence(when, "Email to the owner", source, False))

    def ingest_doc_comments(self) -> None:
        threads: dict[tuple[str, str], list[dict]] = defaultdict(list)
        for row in read_jsonl(SOURCES_DIR / "owner-doc-comments.jsonl"):
            key = (str(row.get("file_id") or row.get("source_ref") or ""), str(row.get("parent_id") or row.get("comment_id") or ""))
            threads[key].append(row)
        for rows in threads.values():
            owner_in_thread = any(is_true(r.get("authored_by_me")) for r in rows)
            for row in rows:
                if is_true(row.get("authored_by_me")):
                    continue
                when = parse_any_date(row.get("created_at") or row.get("updated_at"))
                if not when:
                    continue
                doc = str(row.get("file_name") or "Google Doc")
                kind = "Doc comment thread with the owner" if owner_in_thread else "Doc comment (the owner did not reply)"
                self.add_name(row.get("author"), Evidence(when, kind, f"comment on {doc}", owner_in_thread))
                for email in parse_listish(row.get("mentioned_email_addresses")):
                    if isinstance(email, str) and email.lower() not in OWNER_EMAILS and is_true(row.get("authored_by_me")):
                        self.add_email(email, Evidence(when, "the owner @mentioned them in a Doc comment", f"comment on {doc}", False))

    def ingest_notes(self, identities: list[ProfileIdentity]) -> None:
        """Dated meeting notes are strong; daily notes and CONTEXT.md name drops are weak."""
        strong_globs = ("projects/*/meetings/*.md", "projects/_inbox/meetings/*.md", "outputs/meeting-notes/*.md")
        weak_globs = ("notes/daily/*.md",)
        dated_files: list[tuple[Path, date, bool]] = []
        for pattern, strong in [(g, True) for g in strong_globs] + [(g, False) for g in weak_globs]:
            for path in REPO_ROOT.glob(pattern):
                if path.name in EXCLUDED_FILES:
                    continue
                when = extract_dated_timestamp(path).date()
                if when >= self.cutoff:
                    dated_files.append((path, when, strong))
        lowered: list[tuple[str, date, bool, str]] = []
        for path, when, strong in dated_files:
            try:
                lowered.append((path.relative_to(REPO_ROOT).as_posix(), when, strong, normalize_name(path.read_text())))
            except OSError:
                continue
        for identity in identities:
            needle = identity.name_key
            if len(needle) < 6:
                continue
            for relpath, when, strong, text in lowered:
                if needle in text:
                    kind = "Named in a meeting note" if strong else "Named in a daily note"
                    self.by_name[needle].append(Evidence(when, kind, relpath, strong))

        # CONTEXT.md mentions: weak, dated by the nearest date on or above the line.
        for context_path in active_context_files():
            try:
                lines = context_path.read_text().splitlines()
            except OSError:
                continue
            relpath = context_path.relative_to(REPO_ROOT).as_posix()
            normalized_lines = [normalize_name(line) for line in lines]
            line_dates: list[date | None] = []
            current: date | None = None
            for line in lines:
                found = re.search(r"(\d{4}-\d{2}-\d{2})", line)
                if found:
                    parsed = parse_any_date(found.group(1))
                    if parsed:
                        current = parsed
                line_dates.append(current)
            for identity in identities:
                needle = identity.name_key
                if len(needle) < 6:
                    continue
                best: date | None = None
                for text, when in zip(normalized_lines, line_dates):
                    if when and needle in text and (best is None or when > best):
                        best = when
                if best and best >= self.cutoff:
                    self.by_name[needle].append(Evidence(best, "Named in a workstream CONTEXT.md", relpath, False))

    def ingest_profile_history(self, identity: ProfileIdentity) -> list[Evidence]:
        """Interaction Log rows and the 'Last 1:1' line from the profile itself."""
        found: list[Evidence] = []
        text = identity.profile.path.read_text()
        relpath = identity.profile.path.relative_to(REPO_ROOT).as_posix()
        last_meaningful = re.search(r"\*\*Last 1:1 or meaningful interaction:\*\*\s*(\d{4}-\d{2}-\d{2})", text)
        if last_meaningful:
            when = parse_any_date(last_meaningful.group(1))
            if when and when >= self.cutoff:
                found.append(Evidence(when, "Profile: last 1:1 or meaningful interaction", relpath, True))
        for line in text.splitlines():
            if not line.startswith("|"):
                continue
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            if not cells:
                continue
            when = parse_any_date(cells[0])
            if not when or when < self.cutoff:
                continue
            row_text = " ".join(cells[1:]).lower()
            weak = any(marker in row_text for marker in WEAK_LOG_MARKERS)
            kind = "Profile Interaction Log (invite only)" if weak else "Profile Interaction Log"
            found.append(Evidence(when, kind, relpath, not weak))
        return found

    # -- resolution --------------------------------------------------------

    def match_tiny_meeting_titles(self, identity: ProfileIdentity) -> list[Evidence]:
        """Tiny-meeting titles that name this profile, for profiles with no known email.

        The full name matches on its own. A first name matches only when it is at
        least four characters and no other profile shares it.
        """
        full = identity.name_key
        first = full.split(" ")[0] if full else ""
        first_ok = len(first) >= 4 and first not in self.ambiguous_first_names
        matched: list[Evidence] = []
        for title, evidence in self.tiny_meeting_titles:
            words = set(title.split())
            if (full and re.search(rf"\b{re.escape(full)}\b", title)) or (first_ok and first in words):
                matched.append(Evidence(evidence.when, evidence.kind + " (matched by title)", evidence.source, evidence.strong))
        return matched

    def resolve(self, identity: ProfileIdentity) -> tuple[list[Evidence], list[Evidence]]:
        collected: list[Evidence] = list(self.by_name.get(identity.name_key, []))
        for email in identity.emails:
            collected.extend(self.by_email.get(email, []))
        for handle in identity.handles:
            collected.extend(self.by_handle.get(handle, []))
        for user_id in identity.user_ids:
            collected.extend(self.by_user_id.get(user_id, []))
        outbound = [e for email in identity.emails for e in self.gmail_out.get(email, [])]
        inbound = [e for email in identity.emails for e in self.gmail_in.get(email, [])]
        both_ways = bool(outbound) and bool(inbound)
        for evidence in outbound + inbound:
            collected.append(Evidence(evidence.when, evidence.kind + (" (both directions)" if both_ways else " (one direction)"), evidence.source, both_ways))
        if not identity.emails:
            collected.extend(self.match_tiny_meeting_titles(identity))
        collected.extend(self.ingest_profile_history(identity))
        strong = [e for e in collected if e.strong]
        weak = [e for e in collected if not e.strong]
        return strong, weak


def active_context_files() -> list[Path]:
    return sorted(
        path
        for path in WORKSTREAMS_DIR.glob("*/CONTEXT.md")
        if "_archive" not in path.parts and not path.parent.name.startswith("_")
    )


def key_people_index() -> dict[str, list[str]]:
    """Normalized text of each active workstream's Key People section, keyed by slug."""
    sections: dict[str, list[str]] = {}
    for context_path in active_context_files():
        try:
            lines = context_path.read_text().splitlines()
        except OSError:
            continue
        capture = False
        level = 0
        chunk: list[str] = []
        for line in lines:
            heading = re.match(r"^(#{1,6})\s+(.*)$", line)
            if heading:
                if capture and len(heading.group(1)) <= level:
                    capture = False
                if "key people" in heading.group(2).lower():
                    capture = True
                    level = len(heading.group(1))
                    continue
            if capture:
                chunk.append(normalize_name(line))
        if chunk:
            sections[context_path.parent.name] = chunk
    return sections


def assess_contacts(
    profiles: list[Profile],
    *,
    as_of: date,
    stale_months: int,
    extra_keep: Iterable[str] = (),
    extra_archive: Iterable[str] = (),
) -> tuple[date, list[ContactAssessment]]:
    cutoff = subtract_months(as_of, stale_months)
    directory = IdentityDirectory.build()
    identities = profile_identities(profiles, directory)
    index = EvidenceIndex(cutoff)
    first_names = Counter(identity.name_key.split(" ")[0] for identity in identities if identity.name_key)
    index.ambiguous_first_names = {name for name, count in first_names.items() if count > 1}
    index.ingest_slack_sent()
    index.ingest_mentions()
    index.ingest_thread_context()
    index.ingest_calendar()
    index.ingest_gmail()
    index.ingest_doc_comments()
    index.ingest_notes(identities)

    key_people = key_people_index()
    keep_keys = {normalize_name(Path(item).stem.replace("-", " ")) for item in extra_keep} | {normalize_name(item) for item in extra_keep}
    keep_files = ALWAYS_KEEP_FILES | {item for item in extra_keep if item.endswith(".md")}
    archive_keys = {normalize_name(Path(item).stem.replace("-", " ")) for item in extra_archive} | {normalize_name(item) for item in extra_archive}
    archive_files = {item for item in extra_archive if item.endswith(".md")}

    assessments: list[ContactAssessment] = []
    for identity in identities:
        assessment = ContactAssessment(profile=identity.profile)
        if identity.profile.path.name in keep_files or identity.name_key in keep_keys:
            assessment.keep_reason = "keep list"
        else:
            owners = [slug for slug, chunk in key_people.items() if any(identity.name_key and identity.name_key in line for line in chunk)]
            if owners:
                assessment.keep_reason = "Key People: " + ", ".join(sorted(owners))
        assessment.strong, assessment.weak = index.resolve(identity)
        assessment.ruled_archive = identity.profile.path.name in archive_files or identity.name_key in archive_keys
        assessments.append(assessment)
    return cutoff, assessments


def dedupe_evidence(items: list[Evidence]) -> list[Evidence]:
    seen: set[tuple[date, str, str]] = set()
    unique: list[Evidence] = []
    for item in sorted(items, key=lambda e: e.when, reverse=True):
        key = (item.when, item.kind, item.source)
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return unique


def archive_stale_profiles(assessments: list[ContactAssessment], *, dry_run: bool) -> list[Path]:
    moved: list[Path] = []
    for assessment in assessments:
        if assessment.verdict != "archive":
            continue
        source = assessment.profile.path
        target = ARCHIVE_DIR / source.name
        if target.exists():
            print(f"people-maintenance: skip {source.name}, already in {ARCHIVE_DIR.relative_to(REPO_ROOT)}")
            continue
        if not dry_run:
            ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(target))
        moved.append(target)
    return moved


def archive_report_payload(cutoff: date, as_of: date, assessments: list[ContactAssessment], moved: list[Path], dry_run: bool) -> dict:
    def entry(assessment: ContactAssessment) -> dict:
        last = assessment.last_strong or assessment.last_weak
        return {
            "file": assessment.profile.path.name,
            "name": assessment.profile.name,
            "verdict": assessment.verdict,
            "keep_reason": assessment.keep_reason,
            "profile_last_updated": fmt_date(assessment.profile.last_updated),
            "last_contact": last.when.isoformat() if last else None,
            "last_contact_kind": last.kind if last else None,
            "last_contact_source": last.source if last else None,
            "strong_evidence": [
                {"date": e.when.isoformat(), "kind": e.kind, "source": e.source} for e in dedupe_evidence(assessment.strong)[:5]
            ],
            "weak_evidence": [
                {"date": e.when.isoformat(), "kind": e.kind, "source": e.source} for e in dedupe_evidence(assessment.weak)[:5]
            ],
        }

    by_verdict: dict[str, int] = defaultdict(int)
    for assessment in assessments:
        by_verdict[assessment.verdict] += 1
    return {
        "generated_at": datetime.now().isoformat(),
        "as_of": as_of.isoformat(),
        "cutoff": cutoff.isoformat(),
        "dry_run": dry_run,
        "counts": dict(by_verdict),
        "moved": [path.relative_to(REPO_ROOT).as_posix() for path in moved],
        "profiles": [entry(a) for a in sorted(assessments, key=lambda a: a.profile.name.lower())],
    }


def last_known_contact(assessment: ContactAssessment) -> str:
    """Latest dated Interaction Log row at any date, for the archive table."""
    path = assessment.profile.path
    if not path.exists():
        # Already moved by archive_stale_profiles in this run.
        path = ARCHIVE_DIR / path.name
    try:
        text = path.read_text()
    except OSError:
        return "none recorded"
    dates: list[date] = []
    for line in text.splitlines():
        if line.startswith("|"):
            when = parse_any_date(line.strip().strip("|").split("|")[0].strip())
            if when:
                dates.append(when)
    meaningful = re.search(r"\*\*Last 1:1 or meaningful interaction:\*\*\s*(\d{4}-\d{2}-\d{2})", text)
    if meaningful:
        when = parse_any_date(meaningful.group(1))
        if when:
            dates.append(when)
    return max(dates).isoformat() if dates else "none recorded"


def archive_markdown(cutoff: date, assessments: list[ContactAssessment], dry_run: bool) -> str:
    archived = [a for a in assessments if a.verdict == "archive"]
    check = [a for a in assessments if a.verdict == "check"]
    lines = [
        f"### {'Would archive' if dry_run else 'Archived'} ({len(archived)}) — no two-way contact since {cutoff.isoformat()}",
        "",
        "| Name | Last contact (profile Interaction Log) | Sources searched since cutoff | Profile last updated |",
        "|---|---|---|---|",
    ]
    for assessment in sorted(archived, key=lambda a: a.profile.name.lower()):
        lines.append(
            f"| [{escape_md(assessment.profile.name)}](_archive/{assessment.profile.path.name}) | {last_known_contact(assessment)} | "
            f"Slack DMs/threads, @mentions, calendar, Gmail, Doc comments, daily notes, CONTEXT.md: nothing | {fmt_date(assessment.profile.last_updated)} |"
        )
    lines.extend([
        "",
        f"### Check with the owner ({len(check)}) — only one-way or @mention evidence since {cutoff.isoformat()}",
        "",
        "| Name | Last one-way signal | Signal | Source |",
        "|---|---|---|---|",
    ])
    for assessment in sorted(check, key=lambda a: (a.last_weak.when if a.last_weak else date.min), reverse=True):
        last = assessment.last_weak
        lines.append(
            f"| [{escape_md(assessment.profile.name)}]({assessment.profile.path.name}) | {last.when.isoformat() if last else '—'} | "
            f"{escape_md(last.kind if last else None)} | {escape_md(last.source if last else None)} |"
        )
    lines.append("")
    return "\n".join(lines)


def archived_profile_count() -> int:
    if not ARCHIVE_DIR.exists():
        return 0
    return sum(1 for path in ARCHIVE_DIR.glob("*.md") if path.name not in EXCLUDED_FILES)


def ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def should_run(args: argparse.Namespace) -> bool:
    if not args.if_due:
        return True

    now = datetime.now().astimezone()
    if now.hour < args.after_hour:
        print(f"people-maintenance: skipped (before {args.after_hour}:00 local)")
        return False

    if args.state_file.exists():
        try:
            state = json.loads(args.state_file.read_text())
        except json.JSONDecodeError:
            state = {}
        if state.get("last_run_date") == now.strftime("%Y-%m-%d"):
            print("people-maintenance: skipped (already ran today)")
            return False

    return True


def mark_run(args: argparse.Namespace) -> None:
    ensure_parent(args.state_file)
    args.state_file.write_text(
        json.dumps({"last_run_date": datetime.now().astimezone().strftime("%Y-%m-%d")}, indent=2) + "\n"
    )


def main() -> None:
    args = parse_args()
    if not should_run(args):
        return

    profiles = load_profiles(signal_days=args.signal_days)

    if args.archive_stale:
        if LOCAL_CONFIG_ERROR and not args.dry_run:
            raise SystemExit(
                f"people-maintenance: refusing to archive: {LOCAL_CONFIG_ERROR}. Fix it, or run with --dry-run."
            )
        as_of = args.as_of or date.today()
        cutoff, assessments = assess_contacts(
            profiles, as_of=as_of, stale_months=args.stale_months, extra_keep=args.keep, extra_archive=args.archive
        )
        moved = archive_stale_profiles(assessments, dry_run=args.dry_run)
        report = archive_report_payload(cutoff, as_of, assessments, moved, args.dry_run)
        ensure_parent(args.archive_report)
        args.archive_report.write_text(json.dumps(report, indent=2) + "\n")
        if args.markdown:
            print(archive_markdown(cutoff, assessments, args.dry_run))
        verb = "would archive" if args.dry_run else "archived"
        print(
            "people-maintenance: "
            f"cutoff={cutoff.isoformat()} "
            f"{verb}={len(moved)} "
            f"check_with_owner={report['counts'].get('check', 0)} "
            f"active={report['counts'].get('active', 0)} "
            f"keep={report['counts'].get('keep', 0)} "
            f"report={args.archive_report.relative_to(REPO_ROOT).as_posix() if args.archive_report.is_relative_to(REPO_ROOT) else args.archive_report}"
        )
        if moved and not args.dry_run:
            profiles = load_profiles(signal_days=args.signal_days)

    summary = build_summary_payload(profiles, stale_days=args.stale_days)

    if args.write:
        ensure_parent(args.index_path)
        args.index_path.write_text(generate_index(profiles, stale_days=args.stale_days))

    if args.summary_json:
        ensure_parent(args.summary_json)
        args.summary_json.write_text(json.dumps(summary, indent=2) + "\n")

    if args.if_due and args.write:
        mark_run(args)

    print(
        "people-maintenance: "
        f"active={summary['active_profiles']} "
        f"stale={summary['stale_profiles']} "
        f"thin={len(summary['thin_profiles'])} "
        f"stale_with_signal={len(summary['stale_with_recent_signal'])}"
    )


if __name__ == "__main__":
    main()
