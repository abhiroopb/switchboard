#!/usr/bin/env python3
"""phone_files.py: the Switchboard Files view and the viewer's extra rules (Dec 10 2026).

Files and notes open on the phone directly: the note paths, obsidian links, file:/// links and compare pages that
CoS and worker reports end with did not open on the phone before.

phone_console.py already resolves a tapped link to a vault file and decides whether the phone may see it
(`resolve`, `refusal`). This module adds what the Files view and the viewer's share button need, all read-only and
served by inbox_server.py behind the same tailnet, Tailscale-login and paired-cookie checks:

* `listing(query)`: today's notes and each workstream's latest notes, or a search by name and title. Only files
  the viewer would also open are listed: the same path rules, never a gitignored file, never a private workstream.
* `share_payload(ref)`: what the share button sends. A note is its text (frontmatter dropped, redacted like the
  viewer); an image or PDF is its /file link; a compare page is its images.
* `hard_deny(path)`: a second wall the viewer checks on the real path, whatever the allow rules say: C:\\Users\\
  <me>\\Secure, the router backups, the signing keys, the sign-in extension and host, the agent browser profile,
  Credential Manager exports, password-manager material, Downloads\\Photos, *.env and key or certificate files.
* `artifact_roots`: named switchboard artifact folders under %LOCALAPPDATA%\\switchboard the viewer may open besides the vault,
  from system/config/phone-files.json (ios-ports today). Never one of the denied folders.
* `by_file_name(name)`: a bare dated file name a report writes ("Note: 2026-12-10-x.md") found in a workstream or
  outputs/reviews.
* `log_open(rel)`: one line per file the phone opens, with the time and the path only, in the private inbox folder.

Environment for tests: PHONE_ROOT (the vault), PHONE_ARTIFACTS_DIR (stands in for %LOCALAPPDATA%\\switchboard),
PHONE_DENY_HOME (stands in for the user's home), INBOX_PRIVATE_DIR, PHONE_NO_GIT=1.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

CONFIG = "system/config/phone-files.json"
LIST_CACHE_S = 60
TODAY_MAX = 40
LATEST_PER_WS = 4
SEARCH_MAX = 50
SHARE_TEXT_MAX = 60_000

# Folders under %LOCALAPPDATA%\switchboard that never open, even if phone-files.json names them.
DENIED_ARTIFACT_DIRS = {"router-backups", "signing", "signin-extension", "signin-host", "agent-brave",
                        "backup-staging", "repo-backups", "leak-dump", "scrub-cache", "inbox", "worktrees",
                        "phone-uploads", "dropbox-restore-2026-12-06", "netlog", "exports", "gmail-cleanup"}
DENIED_EXT = {".env", ".pem", ".key", ".pfx", ".p12", ".crt", ".cer", ".der", ".jks", ".keystore", ".kdbx",
              ".dash", ".ovpn", ".gpg", ".asc", ".ppk", ".csr"}
DENIED_NAME = re.compile(r"dashlane|1password|bitwarden|lastpass|keepass|credential|^id_(?:rsa|ed25519|ecdsa|dsa)|^\.?secrets?(?:\.\w+)?$", re.I)


def vault() -> Path:
    import phone_console  # noqa: PLC0415
    return phone_console.root()


def artifacts_home() -> Path:
    forced = os.environ.get("PHONE_ARTIFACTS_DIR")
    if forced:
        return Path(forced)
    return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "switchboard"


def _home() -> Path:
    return Path(os.environ.get("PHONE_DENY_HOME") or Path.home())


def _norm(path: Path | str) -> str:
    return os.path.normcase(os.path.abspath(str(path))).rstrip("\\/")


def _under(path: Path | str, parent: Path | str) -> bool:
    a, b = _norm(path), _norm(parent)
    return a == b or a.startswith(b + os.sep)


def settings() -> dict[str, Any]:
    try:
        data = json.loads((vault() / CONFIG).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def owner_scope(rel: str) -> str:
    """"people" or "private" when this vault path is a people/ profile or a private workstream's file and the owner
    let the phone show them, else "". Notes only; the caller still applies
    every other rule."""
    import phone_console as pc  # noqa: PLC0415
    parts = [p.lower() for p in rel.replace("\\", "/").split("/") if p]
    if len(parts) < 2 or not parts[-1].endswith(".md") or any(p.startswith(".") or p in ("..", ".") for p in parts):
        return ""
    conf = settings()
    if parts[0] == "people" and conf.get("show_people") is True:
        return "people"
    if parts[0] == "workstreams" and conf.get("show_private_workstreams") is True:
        slug = parts[2] if parts[1] == "_archive" and len(parts) > 3 else parts[1]
        try:
            private = {x.casefold() for x in pc.private_slugs()}
        except Exception:
            return ""
        if slug in private and len(parts) > (3 if parts[1] == "_archive" else 2):
            return "private"
    return ""


def artifact_roots() -> list[Path]:
    """Named artifact folders the viewer may open, each a direct child of %LOCALAPPDATA%\\switchboard."""
    home = artifacts_home()
    out = []
    for name in settings().get("artifact_roots") or []:
        name = str(name)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,60}", name) or name.lower() in DENIED_ARTIFACT_DIRS:
            continue
        path = home / name
        try:
            if path.is_dir() and not path.is_symlink() and _under(path.resolve(), home.resolve()):
                out.append(path.resolve())
        except OSError:
            continue
    return out


def denied_dirs() -> list[Path]:
    home = _home()
    dirs = [home / "Secure", home / "Downloads" / "Photos", home / "Dropbox" / "Downloads" / "Photos",
            home / ".switchboard", home / ".ssh", home / ".gnupg"]
    dirs += [artifacts_home() / name for name in DENIED_ARTIFACT_DIRS if name != "worktrees"]  # a worktree can be the vault
    return dirs


def hard_deny(path: Path | str) -> str:
    """Why this real path never reaches the phone, or "". Checked after every allow rule, on the resolved path."""
    p = Path(path)
    name = p.name
    if p.suffix.lower() in DENIED_EXT or name.lower().startswith(".env"):
        return "key or secret file"
    if any(DENIED_NAME.search(part) for part in p.parts[-6:]):
        return "secret material"
    for d in denied_dirs():
        if _under(p, d):
            return "denied folder"
    return ""


# --- listing -------------------------------------------------------------------------------------------------------

_cache: dict[str, Any] = {"at": 0.0, "root": "", "items": [], "refreshing": False}
_lock = threading.Lock()
_memo: dict[str, Any] = {"key": None, "text": {}}


def _memo_key() -> tuple:
    """Changes when the private lists change, so a memoized redaction never outlives them."""
    import phone_console as pc  # noqa: PLC0415
    base = vault()
    out = []
    for path in (base / "system" / "config" / "private-workstreams.txt",
                 Path(os.environ.get("SWITCHBOARD_PRIVATE_IDENTIFIERS") or base / "local" / "private-identifiers.txt")):
        try:
            st = path.stat()
            out.append((str(path), st.st_mtime_ns, st.st_size))
        except OSError:
            out.append((str(path), 0, 0))
    out.append(str(id(pc.redact)))
    return tuple(out)


def _redacted(text: str, owner: bool = False) -> str:
    """phone_console.redact (or redact_owner), memoized: it runs a slow key-derivation check per candidate, and a
    list run touches hundreds of names and titles. The bucket is taken with the key, so a result computed against
    an older identifier list never lands in the newer bucket."""
    import phone_console as pc  # noqa: PLC0415
    key = _memo_key()
    with _lock:
        if _memo["key"] != key:
            _memo.update(key=key, text={})
        bucket = _memo["text"]
    slot = ("o:" if owner else "p:") + text
    got = bucket.get(slot)
    if got is None:
        got = pc.redact_owner(text) if owner else pc.redact(text)
        if len(bucket) < 20_000:
            bucket[slot] = got
    return got


def owner_name_ok(rel: str) -> bool:
    """An owner-scope path (people/, a private workstream) shows only when its own path holds no private
    identifier: the path is printed in the listing, the viewer's path line and the share name."""
    return _redacted(rel, owner=True) == rel


def _visible_set(base: Path) -> set[str] | None:
    """Files git tracks or would add (not ignored) under the listed folders; None without git (tests)."""
    if os.environ.get("PHONE_NO_GIT") == "1":
        return None
    try:
        out = subprocess.run(["git", "-C", str(base), "ls-files", "-co", "--exclude-standard", "-z", "--",
                              "workstreams", "outputs", "projects"],
                             capture_output=True, timeout=20, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return set()
    if out.returncode != 0:
        return set()   # fail closed: list nothing
    return {p.replace("\\", "/") for p in out.stdout.decode("utf-8", "replace").split("\0") if p}


def _title(path: Path) -> str:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            head = fh.read(4096)
    except OSError:
        return ""
    m = re.search(r"^title:\s*\"?(.+?)\"?\s*$", head, re.M) if head.startswith("---") else None
    if m:
        return m.group(1).strip()
    m = re.search(r"^#\s+(.+)$", head, re.M)
    return m.group(1).strip() if m else ""


def _path_ok(rel: str) -> bool:
    """The cheap half of phone_console.refusal (path, folder, privacy, type), for every listed file."""
    import phone_console as pc  # noqa: PLC0415
    if owner_scope(rel):
        return not hard_deny(rel) and owner_name_ok(rel)
    parts = tuple(p.lower() for p in rel.split("/") if p)
    if not parts or any(p in ("..", ".") or ":" in p for p in parts):
        return False
    if parts[0] in pc.BLOCKED_TOP or parts[:2] in pc.BLOCKED_PAIRS:
        return False
    if any(p.startswith(".") for p in parts):
        return False
    private = {s.casefold() for s in pc.private_slugs()}
    if parts[0] == "workstreams" and len(parts) > 1:
        slug = parts[2] if parts[1] == "_archive" and len(parts) > 2 else parts[1]
        if slug in private:
            return False
    if any(s in rel.casefold() for s in private) or pc.names_private(re.sub(r"[-_./]+", " ", rel)) or _redacted(rel) != rel:
        return False
    kind = pc.kind_of(rel)
    if kind not in ("note", "compare", "pdf", "image"):
        return False
    if kind == "compare" and (len(parts) < 2 or parts[-2] != "compare"):
        return False
    return not hard_deny(rel)


def _workstream_names(base: Path) -> dict[str, tuple[str, str]]:
    out = {}
    for cfg in (base / "workstreams").glob("*/config.yaml"):
        try:
            text = cfg.read_text(encoding="utf-8", errors="replace")[:2000]
        except OSError:
            continue
        name = re.search(r"^name:\s*['\"]?(.+?)['\"]?\s*$", text, re.M)
        emoji = re.search(r"^emoji:\s*['\"]?(.+?)['\"]?\s*$", text, re.M)
        out[cfg.parent.name] = (name.group(1) if name else cfg.parent.name, emoji.group(1) if emoji else "")
    return out


def _scan(base: Path) -> list[dict[str, Any]]:
    import phone_console as pc  # noqa: PLC0415
    visible = _visible_set(base)
    names = _workstream_names(base)
    base_real = base.resolve()
    items: list[dict[str, Any]] = []

    def add(path: Path, workstream: str) -> None:
        try:
            rel = path.relative_to(base).as_posix()
        except ValueError:
            return
        scope = owner_scope(rel)
        if visible is not None and rel not in visible and not scope:
            return
        if not _path_ok(rel):
            return
        try:
            real = path.resolve(strict=True)
            st = real.stat()
        except (OSError, RuntimeError, ValueError):
            return
        # A link out of the vault, or onto another path, is never read for a title (the viewer refuses it too).
        if not _under(real, base_real) or real.relative_to(base_real).as_posix().lower() != rel.lower() or hard_deny(real):
            return
        if st.st_size > pc.FILE_MAX:
            return
        kind = pc.kind_of(rel)
        title = _title(path) if kind == "note" else ""
        if scope:
            title = pc.redact_owner(title).strip() if title else ""
            title = title or path.stem.replace("-", " ")
        else:
            title = _redacted(title) if title else ""
            if not title or title != title.strip() or pc.names_private(title):
                title = path.stem.replace("-", " ") if not title or pc.names_private(title) else title
        ws_name, emoji = names.get(workstream, ("", ""))
        if workstream == "people":
            ws_name, emoji = "People", "👤"

        items.append({"ref": rel, "title": title, "name": path.name, "kind": kind, "mtime": st.st_mtime,
                      "workstream": workstream, "workstream_name": ws_name, "emoji": emoji,
                      "archived": "/_archive/" in f"/{rel}"})

    if settings().get("show_people") is True and (base / "people").is_dir():
        for path in (base / "people").glob("*.md"):
            if not path.name.startswith("_"):
                add(path, "people")
    ws_root = base / "workstreams"
    for folder in sorted(ws_root.iterdir()) if ws_root.is_dir() else []:
        if not folder.is_dir() or folder.name.startswith((".", "_")):
            continue
        for path in folder.glob("*.md"):
            add(path, folder.name)
        for path in folder.glob("assets/compare/*.html"):
            add(path, folder.name)
    for path in (base / "outputs" / "reviews").glob("*.md") if (base / "outputs" / "reviews").is_dir() else []:
        add(path, "")
    for path in (base / "outputs").glob("*.md") if (base / "outputs").is_dir() else []:
        add(path, "")
    return items


def _inputs_key() -> tuple:
    """What decides privacy in the list: the private lists, plus phone-files.json."""
    path = vault() / "system" / "config" / "phone-files.json"
    try:
        st = path.stat()
        cfg = (st.st_mtime_ns, st.st_size)
    except OSError:
        cfg = (0, 0)
    return (_memo_key(), cfg)


def _refresh(base: Path) -> list[dict[str, Any]]:
    try:
        key = _inputs_key()
        items = _scan(base)
        with _lock:
            _cache.update(at=time.time(), root=str(base), items=items, key=key)
        return items
    except Exception:
        with _lock:   # fail closed: never keep serving an old list the rebuild could not confirm
            _cache.update(at=0.0, items=[], key=None)
        raise
    finally:
        with _lock:
            _cache["refreshing"] = False


def all_items(fresh: bool = False) -> list[dict[str, Any]]:
    """Every listable file. A list older than a minute is still answered at once while a fresh one builds."""
    base = vault()
    key = _inputs_key()
    with _lock:
        same = _cache["root"] == str(base) and _cache["at"] > 0 and _cache.get("key") == key
        if same and not fresh and time.time() - _cache["at"] < LIST_CACHE_S:
            return _cache["items"]
        if same and not fresh:
            if not _cache["refreshing"]:
                _cache["refreshing"] = True
                threading.Thread(target=_refresh, args=(base,), daemon=True).start()
            return _cache["items"]
        _cache["refreshing"] = True
    return _refresh(base)


def warm() -> None:
    """Build the list in the background (the server calls this at start), so the first Files tap is quick."""
    threading.Thread(target=lambda: all_items(), daemon=True).start()


def _public(item: dict[str, Any]) -> dict[str, Any]:
    out = {k: item[k] for k in ("ref", "title", "name", "kind", "workstream", "workstream_name", "emoji")}
    out["modified"] = datetime.fromtimestamp(item["mtime"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return out


def _local_day(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


def listing(query: str = "", now: float | None = None) -> dict[str, Any]:
    """The Files view: {today, workstreams} with no query, {results} with one."""
    items = all_items()
    query = (query or "").strip()[:200]
    if query:
        words = [w for w in re.split(r"\s+", query.casefold()) if w]
        hits = [i for i in items if all(w in f"{i['ref']} {i['title']} {i['workstream_name']}".casefold() for w in words)]
        hits.sort(key=lambda i: i["mtime"], reverse=True)
        return {"query": query, "results": [_public(i) for i in hits[:SEARCH_MAX]], "total": len(hits)}
    now = now if now is not None else time.time()
    today_key = _local_day(now)
    named_today = re.compile(r"(?:^|/)" + re.escape(today_key) + r"-")
    today = [i for i in items if i["kind"] in ("note", "compare")
             and (_local_day(i["mtime"]) == today_key or named_today.search(i["ref"]))
             and not i["name"].lower() in ("context.md", "readme.md")]
    today.sort(key=lambda i: i["mtime"], reverse=True)
    groups: dict[str, list[dict[str, Any]]] = {}
    for i in items:
        if i["workstream"] and i["kind"] == "note":
            groups.setdefault(i["workstream"], []).append(i)
    blocks = []
    for slug, notes in groups.items():
        notes.sort(key=lambda i: (i["name"].lower() != "context.md", i["mtime"]), reverse=True)
        context = [n for n in notes if n["name"].lower() == "context.md"]
        dated = sorted([n for n in notes if n["name"].lower() != "context.md"], key=lambda i: i["mtime"], reverse=True)
        latest = dated[:LATEST_PER_WS] + context[:1]
        newest = max(n["mtime"] for n in notes)
        blocks.append((newest, {"workstream": slug, "name": notes[0]["workstream_name"] or slug,
                                "emoji": notes[0]["emoji"], "notes": [_public(n) for n in latest]}))
    blocks.sort(key=lambda b: b[0], reverse=True)
    return {"today": [_public(i) for i in today[:TODAY_MAX]], "day": today_key,
            "workstreams": [b for _, b in blocks]}


def by_file_name(name: str) -> str:
    """A bare dated file name a report writes (2026-12-10-topic.md), as the vault path of the one listed file with
    that name, or "" when none or several match: a guess between two files could open the wrong one."""
    name = name.strip().replace("\\", "/")
    if "/" in name or not re.fullmatch(r"\d{4}-\d{2}-\d{2}-[\w.-]{1,190}", name):
        return ""
    low = name.lower()
    if not low.endswith((".md", ".html", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf")):
        low += ".md"
    hits = [i for i in all_items() if i["name"].lower() == low]
    return hits[0]["ref"] if len(hits) == 1 else ""


# --- share ---------------------------------------------------------------------------------------------------------

def share_payload(ref: str) -> dict[str, Any]:
    """What the share button sends, under the same rules as the viewer."""
    import phone_console as pc  # noqa: PLC0415
    got = pc.resolve(ref)
    if not isinstance(got, pc.Target) or pc.refusal(got):
        return {"kind": "refused", "message": pc.REFUSED}
    name = Path(got.rel).name
    if got.kind == "note":
        text = got.path.read_text(encoding="utf-8", errors="replace")
        lines = text.replace("\r\n", "\n").split("\n")
        if lines and lines[0].strip() == "---":
            end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), 0)
            lines = lines[end + 1:] if end else lines
        red = (lambda t, limit=pc.TEXT_MAX: pc.redact_owner(t, limit=limit)) if owner_scope(got.rel) else pc.redact
        body = red("\n".join(lines).strip(), limit=SHARE_TEXT_MAX)
        title = red(_title(got.path) or Path(got.rel).stem)
        return {"kind": "note", "name": name, "title": title, "text": body}
    if got.kind in ("image", "pdf"):
        return {"kind": got.kind, "name": name, "title": name,
                "files": [{"name": name, "url": pc.file_href(got), "mime": pc.IMAGE_TYPES.get(got.path.suffix.lower(),
                                                                                             "application/pdf")}]}
    if got.kind == "compare":
        title, images = pc.compare_items(got)
        files = []
        for label, img in images:
            if img is None or img.kind != "image" or pc.refusal(img):
                continue
            files.append({"name": img.path.name, "url": pc.file_href(img),
                          "mime": pc.IMAGE_TYPES.get(img.path.suffix.lower(), "image/png")})
        return {"kind": "compare", "name": name, "title": pc.redact(title), "files": files[:20]}
    return {"kind": "refused", "message": pc.REFUSED}


# --- log -----------------------------------------------------------------------------------------------------------

LOG_MAX = 2 * 1024 * 1024


def log_open(rel: str) -> None:
    """One line per file the phone opens: the UTC time and the path, nothing else."""
    try:
        import inbox_server  # noqa: PLC0415
        folder = inbox_server.private_dir()
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "phone-files.log"
        if path.is_file() and path.stat().st_size > LOG_MAX:
            path.replace(folder / "phone-files.log.1")
        safe = re.sub(r"[\x00-\x1f\x7f]", "", str(rel))[:500]
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}\t{safe}\n")
    except Exception:
        pass   # logging never blocks a read


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("list", help="print what the Files view lists")
    s.add_argument("--query", default="")
    s = sub.add_parser("check", help="say whether the phone may open a link or path")
    s.add_argument("ref")
    s = sub.add_parser("warm", help="run the phone checks on vault paths now, so a first tap opens at once "
                                    "(report-to-cos.sh starts this for the pages and notes a callback links)")
    s.add_argument("rels", nargs="+")
    s.add_argument("--wait", type=int, default=0, help="seconds to wait for a path to land on main first")
    args = ap.parse_args()
    if args.cmd == "warm":
        import phone_console as pc  # noqa: PLC0415
        deadline = time.time() + max(0, min(args.wait, 3600))
        todo = list(dict.fromkeys(args.rels))[:20]
        while todo:
            for rel in list(todo):
                got = pc.resolve(rel)
                if isinstance(got, pc.Target) and got.path.is_file():
                    pc.refusal(got)   # caches the identifier verdict (phone_console.holds_private_file)
                    todo.remove(rel)
            if not todo or time.time() > deadline:
                break
            time.sleep(10)
        sys.exit(0)
    if args.cmd == "list":
        print(json.dumps(listing(args.query), indent=2, ensure_ascii=False))
    else:
        import phone_console as pc  # noqa: PLC0415
        got = pc.resolve(args.ref)
        why = pc.refusal(got) if isinstance(got, pc.Target) else ("browser" if got == "browser" else "unresolved")
        print(json.dumps({"ref": args.ref, "allowed": why == "", "why": why,
                          "rel": got.rel if isinstance(got, pc.Target) else ""}))
