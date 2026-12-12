#!/usr/bin/env python3
"""browser_signin.py: sign in to an ordinary website in your own browser, with a login from your password manager.

Optional module. Nothing here runs until you install it. docs/browser-signin.md is the guide.

    python3 system/browser-signin/browser_signin.py install            copy the extension and host out of the repo, register
                                                                     the host for Chrome (and Brave and Edge); then load
                                                                     the extension once: Developer mode, Load unpacked
    python3 system/browser-signin/browser_signin.py status             provider, extension and host state (no secrets)
    python3 system/browser-signin/browser_signin.py list               the sites in ~/.switchboard/signin-sites.json
    python3 system/browser-signin/browser_signin.py check <site>       confirm the vault holds exactly one login for it
    python3 system/browser-signin/browser_signin.py signin <site>      sign in (a config key, or a domain with a saved login)
    python3 system/browser-signin/browser_signin.py signin <site> --no-submit   fill, never send, close the tab
    python3 system/browser-signin/browser_signin.py update             copy newer committed files and reload the extension
    python3 system/browser-signin/browser_signin.py uninstall          remove the installed copy and the registrations

How a login travels: the provider's CLI answers this process on its stdout; the value goes over a local channel only
your user can open (a named pipe on Windows, a 0600 unix socket elsewhere) to the native host the browser started,
then to the extension, which types it into the field. It is never printed, logged, put on a command line or kept.

Never filled, whatever the vault or a request says: the blocklist (deny-default.json: banks and brokerages, payment,
tax, email, password managers and account security), every site on shared hosting, anything in
~/.switchboard/signin-deny.txt, and any sign-in URL with an explicit port.

Only committed code reaches the browser: install and update copy the files as committed at HEAD in the git checkout
this module sits in (`git show HEAD:<path>`), never the files on disk, and refuse when git, HEAD or a tracked copy
of a file is missing.

A worker (SWITCHBOARD_WORKER_TASK_ID set) signs in only to a site its own brief names, and a scheduled job never
signs in. That guards against mistakes and instructions injected into an agent; it is not a security boundary,
because anything running as you can set or clear those variables.

Prints one JSON object. Exit: 0 signed in / filled / found, 2 refused, 3 rejected by the site, 4 needs you, 5 error.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import providers  # noqa: E402
import signin_host  # noqa: E402

STEP_SECONDS = 45
CONNECT_SECONDS = 20
RELOAD_WAIT_SECONDS = 30
SITE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,30}$")
HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$")
DEFAULT_HOST_NAME = signin_host.DEFAULT_NAME
EXTENSION_FILES = ("manifest.json", "background.js")
HOST_FILES = ("signin_host.py",)
SOURCE_PATHS = ("system/browser-signin",)
EXIT = {"signed-in": 0, "already-signed-in": 0, "filled-not-submitted": 0, "found": 0, "ok": 0, "refused": 2,
        "rejected": 3, "needs-you": 4, "error": 5}

# Where each browser looks for a native messaging host. Windows: HKCU registry keys. Brave on Windows reads Chromium's
# key and then Google Chrome's; Edge reads its own.
WINDOWS_KEYS = {
    "chrome": r"Software\Google\Chrome\NativeMessagingHosts",
    "brave": r"Software\Chromium\NativeMessagingHosts",
    "edge": r"Software\Microsoft\Edge\NativeMessagingHosts",
}
MAC_DIRS = {
    "chrome": "Library/Application Support/Google/Chrome/NativeMessagingHosts",
    "brave": "Library/Application Support/BraveSoftware/Brave-Browser/NativeMessagingHosts",
    "edge": "Library/Application Support/Microsoft Edge/NativeMessagingHosts",
}
LINUX_DIRS = {
    "chrome": ".config/google-chrome/NativeMessagingHosts",
    "brave": ".config/BraveSoftware/Brave-Browser/NativeMessagingHosts",
    "edge": ".config/microsoft-edge/NativeMessagingHosts",
}

# Shared hosting: every tenant sits under one of these, so a domain match would treat strangers' sites as one site.
SHARED_HOSTING = ("github.io", "gitlab.io", "vercel.app", "now.sh", "netlify.app", "netlify.com", "pages.dev",
                  "workers.dev", "herokuapp.com", "web.app", "firebaseapp.com", "appspot.com", "azurewebsites.net",
                  "azurestaticapps.net", "cloudfront.net", "amazonaws.com", "onrender.com", "fly.dev", "glitch.me",
                  "repl.co", "replit.app", "ngrok.io", "ngrok-free.app", "blogspot.com", "wordpress.com", "wixsite.com",
                  "squarespace.com", "myshopify.com", "notion.site", "surge.sh", "carrd.co", "webflow.io",
                  "framer.app", "bubbleapps.io", "streamlit.app", "hf.space", "railway.app", "deno.dev",
                  "pythonanywhere.com")


class Refused(Exception):
    """A refusal with a message safe to print."""


class BrowserError(Exception):
    """The extension or its host could not do a step (a message safe to print)."""


class ExtensionRefused(BrowserError):
    """The extension refused a request on one of its own checks (deny list, exact host, its own tabs)."""


# ── places ──────────────────────────────────────────────────────────────

def repo_root() -> Path:
    try:
        out = subprocess.run(["git", "-C", str(HERE), "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                             timeout=10)
        if out.returncode == 0 and out.stdout.strip():
            return Path(out.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    return HERE.parents[1]


class Source:
    """This module's files as committed at HEAD in the git checkout it sits in. Installed files come from here, never
    from disk, so an edit nobody committed (or a file swapped between a check and a copy) never reaches the browser.
    Wherever the module lives, its path is worked out from `git rev-parse --show-toplevel`."""

    def __init__(self, folder: Path) -> None:
        self.folder = Path(folder).resolve()
        top = self._git(["rev-parse", "--show-toplevel"], cwd=self.folder)
        if top is None:
            raise Refused(f"{self.folder} is not in a git checkout: the sign-in module installs only committed files")
        self.top = Path(top.decode("utf-8").strip()).resolve()
        try:
            self.rel = self.folder.relative_to(self.top).as_posix()
        except ValueError as exc:
            raise Refused("the sign-in module is not inside its git checkout's top folder") from exc
        if self._git(["rev-parse", "--verify", "--quiet", "HEAD^{commit}"]) is None:
            raise Refused("the git checkout has no commit yet: commit the sign-in module first")
        self.cache: dict[str, bytes] = {}

    def _git(self, args: list[str], cwd: Path | None = None) -> bytes | None:
        try:
            out = subprocess.run(["git", "-C", str(cwd or self.top), *args], capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return None
        return out.stdout if out.returncode == 0 else None

    def read(self, name: str) -> bytes:
        if name not in self.cache:
            path = f"{self.rel}/{name}" if self.rel not in ("", ".") else name
            data = self._git(["show", f"HEAD:{path}"])
            if data is None:
                raise Refused(f"{path} is not committed at HEAD: only committed files are installed")
            self.cache[name] = data
        return self.cache[name]

    def dirty(self) -> bool:
        """Whether the files on disk differ from HEAD (they are never installed until committed)."""
        out = self._git(["status", "--porcelain", "--", self.rel or "."])
        return out is None or bool(out.strip())


_source: Source | None = None


def source() -> Source:
    global _source
    if _source is None:
        _source = Source(HERE)
    return _source


def home(env: Mapping[str, str]) -> Path:
    """~/.switchboard: your site list, your deny list and the log."""
    return Path(env.get("SWITCHBOARD_SIGNIN_HOME") or Path.home() / ".switchboard")


def install_root(env: Mapping[str, str]) -> Path:
    if env.get("SWITCHBOARD_SIGNIN_INSTALL_ROOT"):
        return Path(env["SWITCHBOARD_SIGNIN_INSTALL_ROOT"])
    if os.name == "nt":
        return Path(env.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "switchboard"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "switchboard"
    return Path(env.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "switchboard"


def extension_dir(env: Mapping[str, str]) -> Path:
    return install_root(env) / "signin-extension"


def host_dir(env: Mapping[str, str]) -> Path:
    return install_root(env) / "signin-host"


def host_name(env: Mapping[str, str]) -> str:
    name = env.get("SWITCHBOARD_SIGNIN_HOST_NAME") or DEFAULT_HOST_NAME
    if not signin_host.NAME_RE.match(name):
        raise Refused("SWITCHBOARD_SIGNIN_HOST_NAME must be com.switchboard.signin or com.switchboard.signin_<word>")
    return name


def extension_id() -> str:
    """The extension's id, which the "key" in its manifest pins: the first 32 hex digits of the key's SHA-256, a-p."""
    import base64
    key = json.loads(source().read("extension/manifest.json").decode("utf-8"))["key"]
    digest = hashlib.sha256(base64.b64decode(key)).hexdigest()[:32]
    return "".join(chr(ord("a") + int(c, 16)) for c in digest)


def registry_off(env: Mapping[str, str]) -> bool:
    return env.get("SWITCHBOARD_SIGNIN_REGISTRY") == "off"


# ── your site list and the deny list ────────────────────────────────────

def load_config(env: Mapping[str, str]) -> dict[str, Any]:
    path = home(env) / "signin-sites.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise Refused(f"{path} is not valid JSON") from exc
    return data if isinstance(data, dict) else {}


def load_sites(env: Mapping[str, str]) -> dict[str, dict[str, Any]]:
    sites = load_config(env).get("sites")
    return {str(k).lower(): v for k, v in sites.items() if isinstance(v, dict)} if isinstance(sites, dict) else {}


def provider_name(env: Mapping[str, str]) -> str:
    return env.get("SWITCHBOARD_SIGNIN_PROVIDER") or str(load_config(env).get("provider") or providers.DEFAULT)


def deny_kinds(env: Mapping[str, str]) -> dict[str, list[str]]:
    data = json.loads(source().read("deny-default.json").decode("utf-8"))
    kinds = {str(k): [str(d).lower() for d in v] for k, v in data["kinds"].items()}
    user = home(env) / "signin-deny.txt"
    if user.is_file():
        mine = [ln.split("#", 1)[0].strip().lower() for ln in user.read_text(encoding="utf-8").splitlines()]
        kinds["your deny list"] = [d for d in mine if HOST_RE.match(d)]
    return kinds


def deny_suffixes(env: Mapping[str, str]) -> list[str]:
    """Every blocklist entry, for the extension's deny.json; it matches them the way host_kind does."""
    return sorted({d for ds in deny_kinds(env).values() for d in ds})


def shared_hosting(host: str) -> bool:
    host = host.lower().strip(".")
    return any(host == s or host.endswith("." + s) for s in SHARED_HOSTING)


def host_kind(host: str, env: Mapping[str, str]) -> str:
    """The blocklist kind for a host ("" when not listed). An entry blocks itself and every host under it, nothing
    else: `chase.com` blocks secure.chase.com, while `pay.amazon.com` blocks only that host and its subdomains, never
    www.amazon.com."""
    host = host.lower().strip(".")
    for kind, domains in deny_kinds(env).items():
        for d in domains:
            if host == d or host.endswith("." + d):
                return kind
    return ""


def site_problem(name: str, site: dict[str, Any], env: Mapping[str, str]) -> str:
    """Why this site entry may not be used, or ""."""
    if not SITE_RE.match(name):
        return f"bad site name {name!r}"
    hosts = site.get("hosts")
    if not isinstance(hosts, list) or not hosts or not all(isinstance(h, str) and HOST_RE.match(h) for h in hosts):
        return f"{name}: hosts must list exact host names"
    start = str(site.get("start_url") or "")
    if re.match(r"^https://[^/?#@]+:\d*(?:[/?#]|$)", start):
        return f"{name}: start_url has an explicit port; only the standard https port is used"
    match = re.match(r"^https://([^/:?#@]+)(?:[/?#]|$)", start)
    if not match:
        return f"{name}: start_url must be an https URL"
    parents = {providers.registrable(h) for h in hosts}
    if len(parents) != 1:
        return f"{name}: every sign-in host must be on one domain"
    if match.group(1).lower() not in [h.lower() for h in hosts]:
        return f"{name}: start_url must be on one of the site's exact sign-in hosts"
    domain = str(site.get("login_domain") or providers.registrable(hosts[0]))
    if not HOST_RE.match(domain) or providers.registrable(domain) not in parents:
        return f"{name}: login_domain must be the site's own domain"
    for host in hosts + [domain]:
        if shared_hosting(host):
            return f"{host} is on shared hosting, where one domain holds many people's sites, so no login is filled"
        kind = host_kind(host, env)
        if kind:
            return f"{host} is on the deny list ({kind}): no login is ever filled there"
    return ""


# ── who is asking ───────────────────────────────────────────────────────

def run_gate(env: Mapping[str, str]) -> str:
    if env.get("SWITCHBOARD_SCHEDULED_JOB") == "1" or env.get("CLAUDE_CODE_SESSION_ATTENDED") == "0" \
            or "routines/scheduled-jobs" in os.getcwd().replace("\\", "/"):
        return "scheduled jobs never sign in: nobody is there to see what happens"
    return ""


FENCE_RE = re.compile(r"```.*?```", re.S)


def brief_problem(key: str, site: dict[str, Any] | None, env: Mapping[str, str]) -> str:
    """A worker signs in only to a site its own brief (or a steer to it) names, so text on a page or in an email
    can't start a sign-in. No worker id is you at the keyboard."""
    task = env.get("SWITCHBOARD_WORKER_TASK_ID", "").strip()
    if not task:
        return ""
    try:
        data = json.loads((repo_root() / "system" / "state" / "running-tasks.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return f"this task's ledger row could not be read, so the sign-in to {key} was not started"
    rows = data.get("tasks") if isinstance(data, dict) else data
    rows = list(rows.values()) if isinstance(rows, dict) else rows
    row = next((r for r in rows or [] if isinstance(r, dict) and r.get("id") == task), None)
    if row is None:
        return f"this task's ledger row could not be read, so the sign-in to {key} was not started"
    parts = [str(row.get("prompt") or "")]
    for name, value in row.items():
        if "steer" in name and isinstance(value, list):
            parts += [str(v.get("text") or v.get("message") or "") if isinstance(v, dict) else str(v) for v in value]
    text = FENCE_RE.sub(" ", "\n".join(parts))
    names = {key}
    if site:
        names |= {str(site.get("name") or "").lower(), providers.registrable(str(site.get("login_domain") or ""))}
    names |= {providers.registrable(n) for n in list(names) if "." in n}
    if any(len(n) >= 3 and re.search(rf"(?<![a-z0-9]){re.escape(n)}(?![a-z0-9])", text, re.I) for n in names):
        return ""
    return f"this task's brief never names {key}: a worker signs in only to a site your ask names"


# ── the log: site, status and time, never a value ───────────────────────

def log(env: Mapping[str, str], **fields: Any) -> None:
    record = {"at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), **fields}
    try:
        path = home(env) / "logs" / "site-signins.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
    except OSError:
        pass


# ── install, integrity and hands-free updates ───────────────────────────

def host_python() -> str:
    exe = Path(sys.executable)
    plain = exe.with_name("python.exe")
    return str(plain if os.name == "nt" and exe.name.lower() != "python.exe" and plain.is_file() else exe)


def runner(env: Mapping[str, str], python: str) -> tuple[str, bytes]:
    script = host_dir(env) / "signin_host.py"
    if os.name == "nt":  # -I: isolated mode, so no current-folder module or PYTHON* variable changes what runs
        return "run.bat", f'@echo off\r\n"{python}" -I -u "{script}" %*\r\n'.encode("utf-8")
    return "run.sh", f'#!/bin/sh\nexec "{python}" -I -u "{script}" "$@"\n'.encode("utf-8")


def host_manifest(env: Mapping[str, str], python: str) -> bytes:
    run_name, _ = runner(env, python)
    return (json.dumps({"name": host_name(env), "description": "switchboard sign-in: relays browser_signin.py's requests",
                        "path": str(host_dir(env) / run_name), "type": "stdio",
                        "allowed_origins": [f"chrome-extension://{extension_id()}/"]}, indent=1) + "\n").encode("utf-8")


def expected_files(env: Mapping[str, str], python: str) -> dict[Path, bytes]:
    ext, hst = extension_dir(env), host_dir(env)
    src = source()
    files = {ext / name: src.read(f"extension/{name}") for name in EXTENSION_FILES}
    files[ext / "deny.json"] = (json.dumps({"about": "Written by browser_signin.py install from deny-default.json and "
                                            "your signin-deny.txt. Never filled.", "suffixes": deny_suffixes(env)},
                                           indent=1) + "\n").encode("utf-8")
    files[ext / "host.json"] = (json.dumps({"host": host_name(env)}) + "\n").encode("utf-8")
    for name in HOST_FILES:
        files[hst / name] = src.read(name)
    run_name, run_data = runner(env, python)
    files[hst / run_name] = run_data
    files[hst / f"{host_name(env)}.json"] = host_manifest(env, python)
    return files


def install_record(env: Mapping[str, str]) -> dict[str, Any]:
    try:
        data = json.loads((host_dir(env) / "install.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def files_digest(env: Mapping[str, str], python: str) -> str:
    digest = hashlib.sha256()
    for path, data in sorted(expected_files(env, python).items()):
        digest.update(path.name.encode("utf-8") + b"\0" + hashlib.sha256(data).digest())
    return digest.hexdigest()


def write_install_record(env: Mapping[str, str], python: str, browsers: list[str], live: str | None = None) -> None:
    """install.json: the Python the host runs with, the host name, the browsers registered, and `live`, the file set
    a browser was last seen running after a reload (a different digest means one reload is due)."""
    old = install_record(env)
    channel = str(old.get("channel") or "")
    if not signin_host.CHANNEL_RE.match(channel):
        channel = secrets.token_hex(16)  # the pipe's random name, readable only from your own app-data folder
    record = {"python": python, "host_name": host_name(env), "browsers": browsers, "channel": channel,
              "live": live if live is not None else old.get("live", "")}
    (host_dir(env) / "install.json").write_text(json.dumps(record) + "\n", encoding="utf-8")


def needs_reload(env: Mapping[str, str]) -> bool:
    rec = install_record(env)
    try:
        return rec.get("live") != files_digest(env, str(rec.get("python") or host_python()))
    except OSError:
        return True


def registrations(env: Mapping[str, str], browsers: list[str]) -> dict[str, str]:
    """browser -> where its host registration is (a registry key or a manifest file)."""
    name = host_name(env)
    if os.name == "nt":
        return {b: rf"HKCU\{WINDOWS_KEYS[b]}\{name}" for b in browsers if b in WINDOWS_KEYS}
    table = MAC_DIRS if sys.platform == "darwin" else LINUX_DIRS
    return {b: str(Path.home() / table[b] / f"{name}.json") for b in browsers if b in table}


def registered_value(env: Mapping[str, str], browser: str) -> str | None:
    if registry_off(env):
        return str(host_dir(env) / f"{host_name(env)}.json")
    name = host_name(env)
    if os.name == "nt":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, rf"{WINDOWS_KEYS[browser]}\{name}") as key:
                return str(winreg.QueryValueEx(key, "")[0])
        except OSError:
            return None
    path = Path(registrations(env, [browser])[browser])
    return str(host_dir(env) / f"{name}.json") if path.is_file() and path.read_bytes() == \
        (host_dir(env) / f"{name}.json").read_bytes() else None


def register(env: Mapping[str, str], browsers: list[str]) -> None:
    if registry_off(env):
        return
    name = host_name(env)
    manifest = host_dir(env) / f"{name}.json"
    if os.name == "nt":
        import winreg
        for b in browsers:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"{WINDOWS_KEYS[b]}\{name}") as handle:
                winreg.SetValueEx(handle, "", 0, winreg.REG_SZ, str(manifest))
        return
    for b, where in registrations(env, browsers).items():
        Path(where).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(manifest, where)


def unregister(env: Mapping[str, str], browsers: list[str]) -> list[str]:
    removed = []
    if registry_off(env):
        return removed
    name = host_name(env)
    if os.name == "nt":
        import winreg
        for b in browsers:
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, rf"{WINDOWS_KEYS[b]}\{name}")
                removed.append(b)
            except OSError:
                pass
        return removed
    for b, where in registrations(env, browsers).items():
        if Path(where).is_file():
            Path(where).unlink()
            removed.append(b)
    return removed


def integrity_problem(env: Mapping[str, str]) -> str:
    """Why the installed extension or host is not the repo's, or "" when every file matches byte for byte."""
    rec = install_record(env)
    python = str(rec.get("python") or "")
    if not python or not Path(python).is_file():
        return "the sign-in extension is not installed: run `browser_signin.py install`"
    for path, want in expected_files(env, python).items():
        try:
            if path.read_bytes() != want:
                return f"{path.name} in the installed copy differs from what is committed at HEAD: run `browser_signin.py update`"
        except OSError:
            return f"{path.name} is missing from the installed copy: run `browser_signin.py install`"
    key = host_dir(env) / "pipe.key"
    if not key.is_file() or len(key.read_bytes().strip()) < 32:
        return "the sign-in host's key is missing: run `browser_signin.py install`"
    if not signin_host.CHANNEL_RE.match(str(rec.get("channel") or "")):
        return "the sign-in host has no channel name: run `browser_signin.py install`"
    browsers = [b for b in rec.get("browsers") or [] if b in WINDOWS_KEYS]
    if not browsers:
        return "no browser is registered for the sign-in host: run `browser_signin.py install`"
    want = os.path.normcase(str(host_dir(env) / f"{host_name(env)}.json"))
    if not any(os.path.normcase(registered_value(env, b) or "") == want for b in browsers):
        return "the browser's registration for the sign-in host is missing: run `browser_signin.py install`"
    return ""


def write_key(path: Path) -> None:
    """A new channel key, created 0600 on macOS and Linux and moved into place in one step."""
    data = (secrets.token_hex(32) + "\n").encode("ascii")
    tmp = path.with_name(f".pipe.key.{secrets.token_hex(6)}")
    if os.name == "nt":  # the per-user app-data folder is already closed to other accounts
        with open(tmp, "xb") as handle:
            handle.write(data)
    else:
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
    os.replace(tmp, path)


def install(env: Mapping[str, str], browsers: list[str]) -> dict[str, Any]:
    """Copy the committed extension and host into place and register the host. Every byte comes from HEAD."""
    gate = run_gate(env)
    if gate:
        raise Refused(gate)
    python = host_python()
    expected = expected_files(env, python)  # reads HEAD once; Refused when anything is not committed
    if os.name != "nt":
        for folder in (extension_dir(env), host_dir(env)):
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    changed = False
    for path, data in expected.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.is_file() or path.read_bytes() != data:
            path.write_bytes(data)
            changed = True
        if path.name == "run.sh":
            os.chmod(path, 0o755)
    key = host_dir(env) / "pipe.key"
    if not key.is_file() or len(key.read_bytes().strip()) < 32:
        write_key(key)
    write_install_record(env, python, browsers)
    register(env, browsers)
    return {"extension_folder": str(extension_dir(env)), "extension_id": extension_id(), "changed": changed,
            "registered": registrations(env, browsers)}


def reload_extension(env: Mapping[str, str]) -> bool:
    """Have the running extension reload itself from its folder (chrome.runtime.reload rereads an unpacked
    extension's files), so updated files run with no click and no browser restart. True once the reloaded extension
    answers; only then is the file set recorded as live. With the browser closed, the record keeps the older digest,
    so the first sign-in after the browser is back reloads once more."""
    try:
        ext = Extension(env, connect_seconds=3)
    except BrowserError:
        return False
    try:
        if not ext.call("reload", timeout=10).get("reloading"):
            return False
    except BrowserError:
        return False
    finally:
        ext.close()
    time.sleep(2)
    deadline = time.monotonic() + RELOAD_WAIT_SECONDS
    rec = install_record(env)
    while time.monotonic() < deadline:
        try:
            ext = Extension(env, connect_seconds=5)
            try:
                answer = ext.call("ping", timeout=10)
                if answer.get("extension") == extension_id() and answer.get("deny"):
                    python = str(rec.get("python") or host_python())
                    write_install_record(env, python, list(rec.get("browsers") or []), live=files_digest(env, python))
                    return True
            finally:
                ext.close()
        except BrowserError:
            pass
        time.sleep(1.5)
    return False


def refresh(env: Mapping[str, str]) -> dict[str, Any]:
    """Hands-free updates: when the installed copy differs from the files committed at HEAD, copy those over; when
    the browser has not been seen running the installed files since, reload the extension."""
    rec = install_record(env)
    if not rec:
        return {"refreshed": False, "why": "not installed"}
    reinstalled = False
    if integrity_problem(env):
        problem = run_gate(env)
        if problem:
            return {"refreshed": False, "why": problem}
        try:
            install(env, list(rec.get("browsers") or ["chrome"]))
        except Refused as exc:
            return {"refreshed": False, "why": str(exc)}
        reinstalled = True
    if not needs_reload(env):
        return {"refreshed": reinstalled, "reinstalled": reinstalled, "reloaded": False}
    return {"refreshed": True, "reinstalled": reinstalled, "reloaded": reload_extension(env)}


# ── the channel to the extension ────────────────────────────────────────

class Extension:
    """browser_signin.py's side of the local channel to the extension's native host (signin_host.connect: the pipe's
    owner is checked to be you, then both ends prove the key)."""

    def __init__(self, env: Mapping[str, str], connect_seconds: float = CONNECT_SECONDS) -> None:
        try:
            key = (host_dir(env) / "pipe.key").read_bytes().strip()
            address = signin_host.channel_address(host_dir(env))
        except (OSError, signin_host.ChannelError) as exc:
            raise BrowserError("the sign-in host is not installed: run `browser_signin.py install`") from exc
        deadline = time.monotonic() + connect_seconds
        while True:
            try:
                self.conn = signin_host.connect(address, key)
                return
            except signin_host.NotServing as exc:
                if time.monotonic() >= deadline:
                    raise BrowserError("the sign-in extension is not connected: the browser is closed, or the "
                                       "extension is not loaded yet (Developer mode, then Load unpacked)") from exc
                time.sleep(1)
            except signin_host.ChannelError as exc:
                raise BrowserError(str(exc)) from exc

    def call(self, op: str, timeout: float = STEP_SECONDS, **fields: Any) -> dict[str, Any]:
        try:
            self.conn.send({"op": op, "timeout": timeout, **fields})
            if not self.conn.poll(timeout + 10):
                raise BrowserError("no answer from the sign-in extension in time")
            answer = self.conn.recv()
        except (EOFError, OSError, signin_host.ChannelError) as exc:
            raise BrowserError("the sign-in extension's connection closed") from exc
        if not isinstance(answer, dict) or not answer.get("ok"):
            why = str((answer or {}).get("error") or f"{op} failed")[:300] if isinstance(answer, dict) else f"{op} failed"
            if isinstance(answer, dict) and answer.get("refused") is True:
                raise ExtensionRefused(why)
            raise BrowserError(why)
        return answer

    def close(self) -> None:
        try:
            self.conn.close()
        except OSError:
            pass


class Page:
    """One background tab the extension opened. Fields are named (user, password, code), never addressed by page
    content, and the extension re-checks the exact https host, the field's own frame and the field type on each
    fill."""

    def __init__(self, ext: Extension, tab: int, hosts: list[str]) -> None:
        self.ext, self.tab, self.hosts = ext, tab, hosts

    def where(self) -> tuple[str, str]:
        answer = self.ext.call("where", tab=self.tab)
        return ("https:" if answer.get("https") else "other:"), str(answer.get("host") or "").lower()

    def scan(self) -> dict[str, bool]:
        answer = self.ext.call("scan", tab=self.tab, hosts=self.hosts)
        return {k: bool(answer.get(k)) for k in ("on", "user", "password", "code", "blocked")}

    def fill(self, field: str, value: str) -> bool:
        return bool(self.ext.call("fill", tab=self.tab, hosts=self.hosts, field=field, value=value).get("filled"))

    def submit(self, after: str) -> None:
        self.ext.call("submit", tab=self.tab, hosts=self.hosts, after=after)


def wait_for(check, seconds: float, every: float = 1.5):
    deadline = time.monotonic() + seconds
    while True:
        value = check()
        if value or time.monotonic() >= deadline:
            return value
        time.sleep(every)


# ── the sign-in ─────────────────────────────────────────────────────────

def sign_in(site: dict[str, Any], login: providers.Login, ext: Extension, submit_form: bool = True) -> dict[str, Any]:
    hosts = [h.lower() for h in site["hosts"]]
    tab = ext.call("open", url=site["start_url"], hosts=hosts).get("tab")
    if not isinstance(tab, int):
        raise BrowserError("the sign-in tab did not open")
    page = Page(ext, tab, hosts)
    try:
        return _sign_in(login, page, hosts, submit_form)
    finally:
        try:
            ext.call("close", tab=tab)
        except BrowserError:
            pass


def _sign_in(login: providers.Login, page: Page, hosts: list[str], submit_form: bool = True) -> dict[str, Any]:
    parent = providers.registrable(hosts[0])

    def form() -> dict[str, bool] | None:
        _, host = page.where()
        if host not in hosts:
            return None
        found = page.scan()
        return found if found["user"] or found["password"] or found["blocked"] else None

    found = wait_for(form, STEP_SECONDS)
    protocol, host = page.where()
    if not found:
        if host and host not in hosts:
            return {"status": "needs-you", "host": host, "why": f"the page went to {host}, which is not one of the "
                    "site's exact sign-in hosts; nothing was filled (add it to the site's hosts if it is the site's own)"}
        return {"status": "needs-you", "host": host, "why": "no sign-in form showed on the site's sign-in host"}
    if found["blocked"]:
        return {"status": "needs-you", "host": host, "why": "the page shows a bot check or a passkey step"}
    with_user = found["user"]
    if found["user"] and not found["password"]:  # a user-name-first page
        if not submit_form:
            return {"status": "needs-you", "host": host, "why": "a user-name-first page can't be tested unsent"}
        if not page.fill("user", login.user()):
            return {"status": "refused", "host": host, "why": "the user name field is not on the site's own sign-in page"}
        page.submit("user")

        def password_step() -> dict[str, bool] | None:
            p, h = page.where()
            if p != "https:" or h not in hosts:
                return None
            later = page.scan()
            return later if later["password"] else None

        found = wait_for(password_step, STEP_SECONDS)
        if not found:
            return {"status": "needs-you", "host": page.where()[1], "why": "no password field after the user name"}
        with_user = False
    if not found["password"]:
        return {"status": "needs-you", "host": host,
                "why": "no real password field on the sign-in form, so the password was not filled"}
    protocol, host = page.where()
    if protocol != "https:" or host not in hosts:
        return {"status": "refused", "host": host, "why": "the page left the site's exact https sign-in host"}
    if with_user and not page.fill("user", login.user()):
        return {"status": "refused", "host": host, "why": "the user name field is not on the site's own sign-in page"}
    if not page.fill("password", login.password()):
        return {"status": "refused", "host": host,
                "why": "no real password field on the site's own sign-in page took the password"}
    if not submit_form:
        return {"status": "filled-not-submitted", "host": host}
    submitted = time.time()
    page.submit("password")
    quiet = 0
    deadline = time.monotonic() + STEP_SECONDS
    while time.monotonic() < deadline:
        time.sleep(2)
        _, host = page.where()
        if host not in hosts:
            if providers.registrable(host) == parent:
                return {"status": "signed-in", "host": host}
            return {"status": "needs-you", "host": host, "why": "the sign-in went to another site"}
        found = page.scan()
        if found["blocked"]:
            return {"status": "needs-you", "host": host, "why": "the page shows a bot check or a passkey step"}
        if found["code"] and not found["password"]:
            return {"status": "needs-you", "host": host, "why": "the site asks for a code; enter it yourself"}
        if found["password"] and time.time() - submitted > 12:
            return {"status": "rejected", "host": host,
                    "why": "the site showed the sign-in form again; nothing was retried, check the saved login"}
        if not (found["user"] or found["password"] or found["code"]):
            quiet += 1
            if quiet >= 2:  # the form is gone on the sign-in host itself: the site let you in
                return {"status": "signed-in", "host": host}
        else:
            quiet = 0
    return {"status": "needs-you", "host": page.where()[1], "why": "the sign-in did not finish in time"}


# ── which site ──────────────────────────────────────────────────────────

def resolve(name: str, env: Mapping[str, str]) -> tuple[str, dict[str, Any] | None, str]:
    """(site key, its entry or None for a plain domain, refusal or ""). A name in signin-sites.json uses its entry;
    any other domain uses the saved login's own website as its exact sign-in host."""
    sites = load_sites(env)
    key = name.strip().lower()
    if key in sites:
        return key, sites[key], ""
    if not HOST_RE.match(key):
        return key, None, f"{name} is not in signin-sites.json and is not a domain"
    if shared_hosting(key):
        return key, None, f"{key} is on shared hosting, where one domain holds many people's sites, so no login is filled"
    kind = host_kind(key, env)
    if kind:
        return key, None, f"{key} is on the deny list ({kind}): no login is ever filled there"
    for entry_key, entry in sites.items():
        hosts = entry.get("hosts") or []
        domain = str(entry.get("login_domain") or (hosts[0] if hosts else ""))
        if domain and providers.registrable(domain) == providers.registrable(key):
            return entry_key, entry, ""
    return key, None, ""


def site_from_login(key: str, login: providers.Login) -> tuple[dict[str, Any] | None, str]:
    raw = (login.url or "").strip()
    if re.match(r"^(?:https?://)?[^/:?#@\s]+:\d", raw, re.I):
        return None, f"the saved {key} login's website has an explicit port, so no login is filled there"
    match = re.match(r"^(?:(https?)://)?([^/:?#@\s]+)([/?#]\S*)?$", raw, re.I)
    if not match:
        return None, f"the saved {key} login has no website, so there is no sign-in page to open"
    host, path = match.group(2).lower(), match.group(3) or "/"
    domain = providers.registrable(key)
    if not HOST_RE.match(host) or providers.registrable(host) != domain:
        return None, f"the saved login's website is not on {domain}"
    return {"name": domain, "login_domain": domain, "start_url": f"https://{host}{path}", "hosts": [host]}, ""


def prepare(site_name: str, env: dict[str, str]) -> tuple[str, dict[str, Any] | None, providers.Login | None, dict]:
    key, site, problem = resolve(site_name, env)
    problem = problem or run_gate(env)
    if not problem and site:
        problem = site_problem(key, site, env)
    problem = problem or brief_problem(key, site, env)
    if problem:
        log(env, site=key, status="refused")
        return key, site, None, {"site": key, "status": "refused", "why": problem}
    try:
        provider = providers.get(provider_name(env), env)
        domain = str((site or {}).get("login_domain") or (site["hosts"][0] if site else key))
        login = provider.get_login(domain)
    except (providers.ProviderError, Refused) as exc:
        log(env, site=key, status="refused", why="provider")
        return key, site, None, {"site": key, "status": "refused", "why": str(exc)}
    if site is None:
        site, problem = site_from_login(key, login)
        problem = problem or site_problem(re.sub(r"[^a-z0-9-]", "-", key)[:30], site or {}, env)
        if problem:
            log(env, site=key, status="refused")
            return key, site, None, {"site": key, "status": "refused", "why": problem}
    return key, site, login, {}


# ── commands ────────────────────────────────────────────────────────────

def emit(result: dict[str, Any]) -> int:
    print(json.dumps(result, indent=1))
    return EXIT.get(str(result.get("status")), 5)


def parse_browsers(text: str) -> list[str]:
    names = [b.strip().lower() for b in text.split(",") if b.strip()]
    if names == ["all"]:
        return list(WINDOWS_KEYS)
    bad = [b for b in names if b not in WINDOWS_KEYS]
    if bad or not names:
        raise SystemExit(f"--browsers takes chrome, brave, edge or all (got {text!r})")
    return names


def extension_state(env: Mapping[str, str]) -> dict[str, Any]:
    problem = integrity_problem(env)
    state: dict[str, Any] = {"installed": not problem, "extension_folder": str(extension_dir(env)),
                             "extension_id": extension_id(), "host_name": host_name(env)}
    if problem:
        state["problem"] = problem
        return state
    try:
        ext = Extension(env, connect_seconds=3)
        try:
            answer = ext.call("ping", timeout=10)
            state["connected"] = answer.get("extension") == extension_id() and bool(answer.get("deny"))
            state["version"] = answer.get("version")
        finally:
            ext.close()
    except BrowserError as exc:
        state["connected"] = False
        state["problem"] = str(exc)
    return state


def command_status(args: argparse.Namespace) -> int:
    env = dict(os.environ)
    try:
        provider = providers.get(provider_name(env), env)
        ready = provider.ready()
        prov = {"name": provider.name, "installed": provider.available(), "ready": not ready}
        if ready:
            prov["next"] = ready
    except providers.ProviderError as exc:
        prov = {"name": provider_name(env), "problem": str(exc)}
    out = {"status": "ok", "provider": prov, "extension": extension_state(env),
           "sites_file": str(home(env) / "signin-sites.json")}
    try:
        out["host_status"] = json.loads((host_dir(env) / "host-status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    try:
        if source().dirty():
            out["uncommitted_changes"] = "system/browser-signin has edits that are not committed; they are not installed"
    except Refused as exc:
        out["source_problem"] = str(exc)
    print(json.dumps(out, indent=1))
    return 0


def command_list(args: argparse.Namespace) -> int:
    env = dict(os.environ)
    rows = [{"site": name, "hosts": site.get("hosts"), "problem": site_problem(name, site, env) or None}
            for name, site in sorted(load_sites(env).items())]
    print(json.dumps({"status": "ok", "provider": provider_name(env), "sites": rows,
                      "any_other_domain": "a domain with exactly one saved login, signed in on that login's own "
                      "website, except the deny list"}, indent=1))
    return 0


def command_install(args: argparse.Namespace) -> int:
    env = dict(os.environ)
    try:
        done = install(env, parse_browsers(args.browsers))
    except Refused as exc:
        return emit({"status": "refused", "why": str(exc)})
    problem = integrity_problem(env)
    if problem:
        return emit({"status": "error", "why": problem})
    reloaded = reload_extension(env) if not args.no_reload and needs_reload(env) else False
    state = extension_state(env) if not args.no_reload else {}
    out = {"status": "ok", **done, "reloaded": reloaded, "connected": state.get("connected")}
    if not state.get("connected"):
        out["next"] = ("load it once: open chrome://extensions (brave://extensions, edge://extensions), turn on "
                       f"Developer mode, click Load unpacked and choose {done['extension_folder']}")
    return emit(out)


def command_update(args: argparse.Namespace) -> int:
    env = dict(os.environ)
    done = refresh(env)
    return emit({"status": "ok" if "why" not in done else "refused", **done})


def command_uninstall(args: argparse.Namespace) -> int:
    env = dict(os.environ)
    rec = install_record(env)
    removed = unregister(env, list(rec.get("browsers") or WINDOWS_KEYS))
    for folder in (extension_dir(env), host_dir(env)):
        if folder.is_dir():
            shutil.rmtree(folder)
    return emit({"status": "ok", "unregistered": removed,
                 "next": "remove the extension card in chrome://extensions (Remove) if it is still listed"})


def command_check(args: argparse.Namespace) -> int:
    env = dict(os.environ)
    key, site, login, refusal = prepare(args.site, env)
    if refusal:
        return emit(refusal)
    log(env, site=key, status="checked")
    return emit({"site": key, "status": "found", "hosts": site["hosts"],
                 "note": "exactly one saved login with a user name and a password; neither was printed"})


def command_signin(args: argparse.Namespace) -> int:
    env = dict(os.environ)
    updated = refresh(env) if not run_gate(env) else {"refreshed": False}
    if updated.get("refreshed"):
        log(env, site=args.site, status="extension-updated", reloaded=bool(updated.get("reloaded")))
    problem = integrity_problem(env)
    if problem:
        log(env, site=args.site, status="refused", why="extension")
        return emit({"site": args.site, "status": "refused", "why": problem})
    key, site, login, refusal = prepare(args.site, env)
    if refusal:
        return emit(refusal)
    try:
        ext = Extension(env)
    except BrowserError as exc:
        log(env, site=key, status="error")
        return emit({"site": key, "status": "error", "why": str(exc)})
    try:
        result = sign_in(site, login, ext, submit_form=not args.no_submit)
    except ExtensionRefused as exc:  # the extension's own checks: exit 2, like the same refusal from this script
        result = {"status": "refused", "why": str(exc)}
    except BrowserError as exc:
        result = {"status": "error", "why": str(exc)}
    finally:
        ext.close()
        del login
    log(env, site=key, status=result["status"], host=result.get("host", ""))
    if updated.get("refreshed"):
        result["extension_updated"] = True
    return emit({"site": key, **result})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("install", help="copy the extension and host out of the repo and register the host")
    p.add_argument("--browsers", default="all", help="chrome, brave, edge (comma-separated) or all (default)")
    p.add_argument("--no-reload", action="store_true", help="leave a running extension on its old files")
    p.set_defaults(func=command_install)
    sub.add_parser("status", help="provider, extension and host state").set_defaults(func=command_status)
    sub.add_parser("list", help="the sites in signin-sites.json").set_defaults(func=command_list)
    sub.add_parser("update", help="copy newer committed files and reload the extension").set_defaults(func=command_update)
    sub.add_parser("uninstall", help="remove the installed copy and the host registrations") \
        .set_defaults(func=command_uninstall)
    p = sub.add_parser("check", help="confirm exactly one saved login for a site")
    p.add_argument("site")
    p.set_defaults(func=command_check)
    p = sub.add_parser("signin", help="sign in to a site (a key in signin-sites.json, or a domain)")
    p.add_argument("site")
    p.add_argument("--no-submit", action="store_true", help="fill the form, never send it, close the tab")
    p.set_defaults(func=command_signin)
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Refused as exc:
        return emit({"status": "refused", "why": str(exc)})


if __name__ == "__main__":
    sys.exit(main())
