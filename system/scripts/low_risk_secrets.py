#!/usr/bin/env python3
"""The owner's low-risk keys and passwords: read only by scripts, never by an agent.

One store for the keys and passwords the owner rates low risk, so an agent can ask for one once and scripts can use
it from then on. Low risk means scoped API keys and media, add-on and home-device sign-ins. It never covers bank,
brokerage, payment, tax, email, Google, Apple, password-manager, private-topic or work sign-ins, or anything that can
spend money or reset other accounts: this helper refuses those names, they stay in the owner's password manager, and
they still need the owner each time.

Where values live (rt-5bf8364a0596):

  * Windows: Windows Credential Manager, one generic credential per entry, named switchboard-<service>-<purpose> (the
    target), with /user: set to the account's sign-in name when it is a sign-in and to the service otherwise. The owner
    saves each one in their own PowerShell window with the one line add-command prints:
        cmdkey /generic:switchboard-<name> /user:<user> /pass
    cmdkey prompts for the value, so it never sits in an argument, a transcript or a log.
    `migrate` moves an old-file entry with no user name, because the file never recorded one; to give it one, the owner
    re-saves it with the add-command line and --user <sign-in name>.
  * The old file, ~/.switchboard/secrets/low-risk-passwords.txt (SWITCHBOARD_LOW_RISK_PASSWORDS overrides it, for tests), one
    <service>-<account>=<password> line per entry. On Windows get() falls back to it while an entry is not yet moved
    (`migrate` moves them); on macOS it stays the store, unchanged.

Scope note: any program running as the owner can read their Credential Manager entries, the same exposure as the old
file. So it holds scoped API keys and low-risk passwords only.

Scripts use it in-process:

    from low_risk_secrets import get
    password = get("weather-main")          # a Secret: printing it shows <secret weather-main>
    send({"password": password.reveal()})   # the real value, only where the request needs it
    password.user                           # the credential's user name; "" for file and migrated entries

get() never prints. A missing entry raises MissingSecret, whose message carries the exact line to ask the owner for.
scrub(text) replaces any stored value in text before it is printed or logged. From the first read on, the script's
own stdout, stderr and logging show [low-risk:<name>] in place of the value (guard_output, rt-2da6001bf910), so even
print(password.reveal()) never lands in a transcript.

Commands (agents may run list, check, add-command and help; only the owner runs add, remove and migrate, in their own
window):

    python low_risk_secrets.py list                 names and where each lives, never values
    python low_risk_secrets.py check <name>         present or missing (exit 0 or 1)
    python low_risk_secrets.py add-command <name> [--user <sign-in name>] [--from "<where to copy it from>"]
                                                    the one line to send the owner through ask-cos.sh
    python low_risk_secrets.py add <name>           Mac: hidden input, typed twice (Windows: prints the cmdkey line)
    python low_risk_secrets.py remove <name>        drops that line from the old file
    python low_risk_secrets.py migrate [--dry-run]  Windows: moves every old-file entry into Credential Manager

A guard keeps agents off the values: hooks/secrets-gate.ts refuses any shell, file or MCP call that reads, copies,
greps or writes a file in ~/.switchboard/secrets, imports this module outside a script, reads Credential Manager from inline
code, or prints a revealed value. Tests: system/scripts/test_low_risk_secrets.py.
"""
from __future__ import annotations

import argparse
import functools
import getpass
import os
import re
import subprocess
import sys
from pathlib import Path

DEFAULT_STORE = Path.home() / ".switchboard" / "secrets" / "low-risk-passwords.txt"
HEADER = "# low-risk passwords: <service>-<account>=<password> (media and add-on accounts only)"
NAME_RE = re.compile(r"^[a-z0-9]+(?:[._][a-z0-9]+)*(?:-[a-z0-9]+(?:[._][a-z0-9]+)*)+$")
MAX_NAME = 64
MIN_SCRUB_LEN = 4

# Credential Manager (rt-5bf8364a0596): every switchboard entry is a generic credential named switchboard-<name>.
CREDMAN_PREFIX = "switchboard-"
CRED_TYPE_GENERIC = 1
CRED_PERSIST_ENTERPRISE = 3  # what cmdkey /generic writes (the roaming store); a second persistence makes a 2nd copy

# Never low risk: money, email, identity, password managers, account security, work.
# A name is refused when any dash-separated part equals one of these, or contains one of HIGH_RISK_PARTS.
HIGH_RISK_WORDS = frozenset("""
    bank banking credit card debit chase wellsfargo wells bofa boa citi citibank capitalone amex americanexpress discover
    usbank pnc ally sofi chime schwab fidelity vanguard etrade robinhood wealthfront betterment merrill tdameritrade
    ibkr coinbase kraken binance paypal venmo zelle stripe wise revolut klarna affirm
    tax taxes irs turbotax intuit hrblock ssa medicare insurance mortgage loan loans
    gmail google googleworkspace gsuite outlook hotmail live msn yahoo proton protonmail fastmail email mail icloud apple
    appleid microsoft msft 1password onepassword bitwarden lastpass dashlane keeper keepass authy duo sso mfa 2fa
    totp recovery work slack github gitlab anthropic claude openai dropbox amazon aws ebay realdebrid real.debrid
    premiumize torbox alldebrid debridlink steam epic playstation xbox nintendo
""".split())
HIGH_RISK_PARTS = ("bank", "mail", "tax", "mortgage", "brokerage", "wallet", "crypto", "password", "payment", "billing")

# Exact names the owner chose to keep here although a word in them is high risk. Each one must be a key, never a
# sign-in, with a hard spend limit set at its provider, and only scripts read it through get(). Nothing else with
# these words passes. Empty by default: add a name only on the owner's word, with a comment saying who reads it.
OWNER_NAMED_KEYS: frozenset[str] = frozenset()


class LowRiskSecretError(Exception):
    """Base for the helper's refusals. Messages never hold a value."""


class MissingSecret(LowRiskSecretError):
    pass


class NotLowRisk(LowRiskSecretError):
    pass


class Secret:
    """A stored value that does not print itself. Call reveal() only where a request needs the real value."""

    __slots__ = ("_name", "_value", "_user", "_source")

    def __init__(self, name: str, value: str, user: str = "", source: str = "file") -> None:
        self._name = name
        self._value = value
        self._user = user
        self._source = source

    @property
    def name(self) -> str:
        return self._name

    @property
    def user(self) -> str:
        """The credential's user name: the sign-in name for a sign-in, the service for a key. Empty for file entries."""
        return self._user

    @property
    def source(self) -> str:
        """Where the value came from: credential-manager or file."""
        return self._source

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return f"<secret {self._name}>"

    __str__ = __repr__

    def __format__(self, spec: str) -> str:
        return repr(self)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Secret) and other._name == self._name and other._value == self._value

    def __hash__(self) -> int:
        return hash(("Secret", self._name))

    def __bool__(self) -> bool:
        return bool(self._value)

    def __reduce__(self):  # never pickled into a cache or a subprocess
        raise TypeError("a Secret is not picklable")


def store_path() -> Path:
    raw = os.environ.get("SWITCHBOARD_LOW_RISK_PASSWORDS")
    return Path(raw).expanduser() if raw else DEFAULT_STORE


def short_name(name: str) -> str:
    """name without a leading switchboard- (the Credential Manager target form), so either spelling works."""
    clean = (name or "").strip()
    return clean[len(CREDMAN_PREFIX):] if clean.lower().startswith(CREDMAN_PREFIX) else clean


def check_name(name: str) -> str:
    """The name, lower-cased, or a refusal: bad shape, or a service that is never low risk."""
    clean = short_name(name).lower()
    if not clean or len(clean) > MAX_NAME or not NAME_RE.match(clean):
        raise LowRiskSecretError(
            f"bad name {name!r}: use <service>-<purpose> in lowercase letters and digits, for example weather-api")
    if clean in OWNER_NAMED_KEYS:
        return clean
    parts = re.split(r"[-]", clean)
    hit = next((p for p in parts if p in HIGH_RISK_WORDS or p.replace(".", "") in HIGH_RISK_WORDS), None)
    hit = hit or next((p for p in parts if any(w in p for w in HIGH_RISK_PARTS)), None)
    if hit:
        raise NotLowRisk(
            f"{clean} is not a low-risk sign-in ({hit!r}): bank, brokerage, payment, tax, email, Google, Apple, "
            "password-manager, private-topic and work sign-ins, and anything that can spend money or reset other "
            "accounts, never go in this store. They stay in the owner's password manager; ask the owner for that "
            "sign-in each time through ask-cos.sh.")
    return clean


def target_for(name: str) -> str:
    """The Credential Manager target for name: switchboard-<name>."""
    return CREDMAN_PREFIX + check_name(name)


# ---------------------------------------------------------------- Windows Credential Manager (rt-5bf8364a0596)
# Read through the Windows credential API (advapi32 CredReadW and CredEnumerateW) with ctypes, so nothing is
# installed and no value passes through a child process, an argument or a pipe. Only migrate and set_value write.


def _windows() -> bool:
    return sys.platform == "win32"


def credman_on() -> bool:
    """Credential Manager is read first on Windows. SWITCHBOARD_CREDMAN=off turns it off, and a test store
    (SWITCHBOARD_LOW_RISK_PASSWORDS) turns it off unless SWITCHBOARD_CREDMAN=on, so a test never reads a real entry."""
    if not _windows():
        return False
    flag = os.environ.get("SWITCHBOARD_CREDMAN", "").strip().lower()
    if flag in ("off", "0", "no"):
        return False
    return flag in ("on", "1", "yes") or not os.environ.get("SWITCHBOARD_LOW_RISK_PASSWORDS")


class Credential:
    """One generic credential. Its value never prints: repr shows the target only."""

    __slots__ = ("target", "user", "persist", "_value")

    def __init__(self, target: str, user: str, value: str, persist: int = CRED_PERSIST_ENTERPRISE) -> None:
        self.target = target
        self.user = user or ""
        self.persist = persist
        self._value = value or ""

    @property
    def name(self) -> str:
        return short_name(self.target).lower()

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return f"<credential {self.target}>"

    __str__ = __repr__

    def __reduce__(self):
        raise TypeError("a Credential is not picklable")


def decode_blob(blob: bytes) -> str:
    """cmdkey and the Credential Manager dialog store UTF-16LE; other tools may store UTF-8."""
    if not blob:
        return ""
    wide = len(blob) % 2 == 0
    if wide and not any(blob[1::2]):
        return blob.decode("utf-16-le", "replace").rstrip("\x00")  # ASCII stored as UTF-16LE: a zero in every odd byte
    candidates = []
    try:
        candidates.append(blob.decode("utf-8").rstrip("\x00"))
    except UnicodeDecodeError:
        pass
    if wide:
        candidates.append(blob.decode("utf-16-le", "replace").rstrip("\x00"))
    # Non-ASCII UTF-16 can also pass as UTF-8 full of control characters: keep the reading that prints.
    return next((c for c in candidates if c.isprintable()), candidates[0] if candidates else "")


@functools.lru_cache(maxsize=1)
def _api():
    import ctypes
    from ctypes import wintypes

    class CREDENTIAL(ctypes.Structure):
        _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
                    ("Comment", wintypes.LPWSTR), ("LastWritten", wintypes.FILETIME),
                    ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                    ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD),
                    ("Attributes", ctypes.c_void_p), ("TargetAlias", wintypes.LPWSTR),
                    ("UserName", wintypes.LPWSTR)]

    pcred = ctypes.POINTER(CREDENTIAL)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(pcred)]
    advapi.CredReadW.restype = wintypes.BOOL
    advapi.CredEnumerateW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                      ctypes.POINTER(ctypes.POINTER(pcred))]
    advapi.CredEnumerateW.restype = wintypes.BOOL
    advapi.CredWriteW.argtypes = [pcred, wintypes.DWORD]
    advapi.CredWriteW.restype = wintypes.BOOL
    advapi.CredFree.argtypes = [ctypes.c_void_p]
    advapi.CredFree.restype = None
    return ctypes, advapi, CREDENTIAL


def _from_struct(cred) -> Credential:
    ctypes = _api()[0]
    size = cred.CredentialBlobSize
    blob = bytes(ctypes.string_at(cred.CredentialBlob, size)) if size and cred.CredentialBlob else b""
    found = Credential(cred.TargetName or "", cred.UserName or "", decode_blob(blob), int(cred.Persist))
    if found.reveal():  # masked from the first read on, whoever called (code review, rt-5bf8364a0596)
        guard_output(found.name, found.reveal())
    return found


def _cm_read(target: str) -> Credential | None:
    """The generic credential named target, or None. Its value is masked in this process's output."""
    ctypes, advapi, CREDENTIAL = _api()
    pointer = ctypes.POINTER(CREDENTIAL)()
    if not advapi.CredReadW(target, CRED_TYPE_GENERIC, 0, ctypes.byref(pointer)):
        return None
    try:
        return _from_struct(pointer.contents)
    finally:
        advapi.CredFree(pointer)


def _cm_list() -> list[Credential]:
    """Every generic credential named switchboard-*."""
    ctypes, advapi, CREDENTIAL = _api()
    from ctypes import wintypes
    count = wintypes.DWORD(0)
    array = ctypes.POINTER(ctypes.POINTER(CREDENTIAL))()
    if not advapi.CredEnumerateW(CREDMAN_PREFIX + "*", 0, ctypes.byref(count), ctypes.byref(array)):
        return []
    try:
        return [_from_struct(array[i].contents) for i in range(count.value)
                if array[i].contents.Type == CRED_TYPE_GENERIC]
    finally:
        advapi.CredFree(array)


def _cm_write(target: str, user: str, value: str, persist: int = CRED_PERSIST_ENTERPRISE) -> None:
    """Save one generic credential as cmdkey does (UTF-16LE, the roaming store unless the entry already lives in
    another), so a later cmdkey save replaces it instead of adding a second copy (rt-c11bba49c7ff)."""
    ctypes, advapi, CREDENTIAL = _api()
    data = value.encode("utf-16-le")
    buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    cred = CREDENTIAL()
    cred.Type = CRED_TYPE_GENERIC
    cred.TargetName = target
    cred.UserName = user or None  # a migrated entry carries no user name
    cred.CredentialBlobSize = len(data)
    cred.CredentialBlob = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))
    cred.Persist = persist
    if not advapi.CredWriteW(ctypes.byref(cred), 0):
        raise LowRiskSecretError(f"Windows refused to save {target} (error {ctypes.get_last_error()})")


def _credential(name: str) -> Credential | None:
    """The Credential Manager entry for a checked name, its value guarded; None when off or missing."""
    if not credman_on():
        return None
    cred = _cm_read(CREDMAN_PREFIX + name)
    if cred is None or not cred.reveal():
        return None
    guard_output(name, cred.reveal())
    return cred


def credentials() -> list[Credential]:
    """Every switchboard-* entry with a value, each value guarded in this process's output. Empty when off."""
    if not credman_on():
        return []
    found = [c for c in _cm_list() if c.reveal()]
    for cred in found:
        guard_output(cred.name, cred.reveal())
    return found


def credential_values() -> list[str]:
    """Every switchboard-* value, for the nightly backup's transcript redaction only. Never printed."""
    return [c.reveal() for c in credentials()]


# ---------------------------------------------------------------- the old file


def _parse(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        out[key.strip().lower()] = value.rstrip("\r\n")
    return out


def _read_all() -> dict[str, str]:
    """Every file entry. Each value read is masked in this process's output from here on, whoever reads it."""
    path = store_path()
    try:
        entries = _parse(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    for key, value in entries.items():
        if value:
            guard_output(key, value)
    return entries


def where() -> dict[str, str]:
    """Every stored name and where get() finds it: credential-manager, or file when only the old file holds it."""
    out = {k: "file" for k, v in _read_all().items() if v}
    for cred in credentials():
        out[cred.name] = "credential-manager"
    return dict(sorted(out.items()))


def names() -> list[str]:
    """Stored names, sorted; empty entries are left out."""
    return list(where())


def has(name: str) -> bool:
    clean = check_name(name)
    return _credential(clean) is not None or bool(_read_all().get(clean))


def get(name: str) -> Secret:
    """The stored value for name, as a Secret. Never prints. Missing raises MissingSecret with the line to ask for.

    On Windows it reads Credential Manager entry switchboard-<name> first, then the old file. From the first read on, this
    process's stdout and stderr (and logging handlers that write to them) replace the value with [low-risk:<name>],
    so print(secret.reveal()) shows the marker, never the password."""
    clean = check_name(name)
    cred = _credential(clean)
    if cred is not None:
        return Secret(clean, cred.reveal(), user=cred.user, source="credential-manager")
    value = _read_all().get(clean, "")  # _read_all masks every value it reads
    if not value:
        raise MissingSecret(f"no entry {clean}. Ask the owner once through ask-cos.sh to run this in their own "
                            f"PowerShell window: {add_command(clean)}")
    return Secret(clean, value, source="file")


# ---------------------------------------------------------------- output guard (rt-2da6001bf910)
# A script that prints a revealed value would put it in the agent's transcript. Every value read is registered here,
# and sys.stdout and sys.stderr are wrapped so a write that holds one shows the marker instead.
# What this cannot see: writes that bypass the text streams (sys.stdout.buffer, os.write, a child process), a value
# split across two writes, and a value encoded first (base64, reversed). The secrets gate refuses code that prints
# a revealed value, and the nightly backup redacts stored values in transcripts.

_GUARDED: dict[str, str] = {}


def _mask(text: str) -> str:
    for value, name in sorted(_GUARDED.items(), key=lambda kv: -len(kv[0])):
        if value in text:
            text = text.replace(value, f"[low-risk:{name}]")
    return text


class _GuardedStream:
    """A text stream that masks guarded values on write and passes everything else through."""

    def __init__(self, stream: object) -> None:
        object.__setattr__(self, "_stream", stream)

    def write(self, text):  # noqa: ANN001 - same signature as the stream it wraps
        if isinstance(text, str) and _GUARDED:
            text = _mask(text)
        return self._stream.write(text)

    def writelines(self, lines) -> None:  # noqa: ANN001
        for line in lines:
            self.write(line)

    def __getattr__(self, name: str):
        return getattr(self._stream, name)

    def __setattr__(self, name: str, value: object) -> None:
        setattr(self._stream, name, value)


def guard_output(name: str, value: str) -> None:
    """Mask value in this process's stdout, stderr and the logging handlers that write to them."""
    if len(value) < MIN_SCRUB_LEN:
        return
    _GUARDED[value] = name
    swapped: dict[int, object] = {}
    for attr in ("stdout", "stderr"):
        stream = getattr(sys, attr, None)
        if stream is not None and not isinstance(stream, _GuardedStream):
            wrapped = _GuardedStream(stream)
            setattr(sys, attr, wrapped)
            swapped[id(stream)] = wrapped
    logging_module = sys.modules.get("logging")
    if logging_module is None:
        return
    loggers = [logging_module.getLogger()] + [l for l in logging_module.Logger.manager.loggerDict.values()
                                              if isinstance(l, logging_module.Logger)]
    for logger in loggers:
        for handler in logger.handlers:
            stream = getattr(handler, "stream", None)
            if stream is None or isinstance(stream, _GuardedStream):
                continue
            if id(stream) in swapped:
                handler.stream = swapped[id(stream)]
            elif stream in (sys.__stdout__, sys.__stderr__):
                handler.stream = _GuardedStream(stream)


def scrub(text: str) -> str:
    """text with every stored value (4+ characters) replaced by [low-risk:<name>]. For error text and logs."""
    if not text:
        return text
    pairs = list(_read_all().items()) + [(c.name, c.reveal()) for c in credentials()]
    for key, value in sorted(pairs, key=lambda kv: -len(kv[1])):
        if len(value) >= MIN_SCRUB_LEN and value in text:
            text = text.replace(value, f"[low-risk:{key}]")
    return text


def repo_root() -> Path:
    try:
        out = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=10)
        if out.returncode == 0 and out.stdout.strip():
            return Path(out.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    return Path(__file__).resolve().parents[2]


def main_checkout() -> Path:
    """The main checkout, where the command keeps working after a task worktree is gone."""
    root = repo_root()
    try:
        out = subprocess.run(["git", "-C", str(root), "worktree", "list", "--porcelain"], capture_output=True,
                             text=True, timeout=10)
        first = next((l[len("worktree "):] for l in out.stdout.splitlines() if l.startswith("worktree ")), "")
        if first:
            return Path(first)
    except (OSError, subprocess.SubprocessError):
        pass
    return root


def default_user(name: str) -> str:
    """The naming rule's user name for a key: the service, the part before the first dash."""
    return check_name(name).split("-", 1)[0]


def add_command(name: str, user: str | None = None) -> str:
    """The one line the owner runs in their own PowerShell window to save name. Windows: cmdkey, which prompts for the
    value. Elsewhere: this helper's hidden-input add."""
    clean = check_name(name)
    if _windows():
        who = (user or "").strip() or default_user(clean)
        if re.search(r"[\s\"'`$;|&<>]", who):
            raise LowRiskSecretError(f"bad user name {who!r}: one word, no spaces or shell characters")
        return f"cmdkey /generic:{CREDMAN_PREFIX}{clean} /user:{who} /pass"
    script = (main_checkout() / "system" / "scripts" / "low_risk_secrets.py")
    return f'python "{script}" add {clean}'


def owner_ask(name: str, user: str | None = None, source: str | None = None) -> str:
    """What every owner ask to store a key shows: the one command, plus at most one line on where to copy the value
    from. No Credential Manager dialog steps and no alternatives."""
    line = add_command(name, user)
    where_from = " ".join((source or "").split())
    return f"{line}\nCopy the value from {where_from.rstrip('.')}." if where_from else line


def _restrict(path: Path) -> None:
    """Only the current account can read the file: icacls on Windows, mode 600 elsewhere."""
    if os.name == "nt":
        user = os.environ.get("USERNAME") or getpass.getuser()
        subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"], capture_output=True,
                       timeout=30, check=False)
    else:
        os.chmod(path, 0o600)


def _write(entries_lines: list[str]) -> None:
    """Rewrite the file in place, so its permissions stay as they are."""
    path = store_path()
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(entries_lines).rstrip("\n") + "\n")


def _lines() -> list[str]:
    path = store_path()
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(path.parent, 0o700)
        path.write_text(HEADER + "\n", encoding="utf-8")
        _restrict(path)
    return path.read_text(encoding="utf-8-sig").splitlines()


def _key(line: str) -> str | None:
    if line.lstrip().startswith("#") or "=" not in line:
        return None
    return line.split("=", 1)[0].strip().lower()


def set_value(name: str, value: str) -> None:
    """Add or replace one entry where get() reads it: the Credential Manager entry when one exists (keeping its user
    name and its store, so no second copy appears), else the old file. Used by scripts that rotate a password and by
    tests; never call it with a value an agent typed."""
    clean = check_name(name)
    if not value or "\n" in value or "\r" in value:
        raise LowRiskSecretError("empty or multi-line value: nothing saved")
    cred = _cm_read(CREDMAN_PREFIX + clean) if credman_on() else None
    if cred is not None:
        _cm_write(cred.target, cred.user, value, cred.persist)
        guard_output(clean, value)
        return
    kept, placed = [], False
    for line in _lines():
        if _key(line) == clean:
            if not placed:
                kept.append(f"{clean}={value}")
                placed = True
            continue
        kept.append(line)
    if not placed:
        kept.append(f"{clean}={value}")
    _write(kept)


def remove(name: str) -> bool:
    """Drop name from the old file. A Credential Manager entry is the owner's to delete (cmdkey /delete:switchboard-<name>)."""
    clean = short_name(name).strip().lower()
    path = store_path()
    if not path.exists():
        return False
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    kept = [l for l in lines if _key(l) != clean]
    if len(kept) == len(lines):
        return False
    _write(kept)
    return True


def _interactive() -> bool:
    return sys.stdin.isatty()


def cmd_add(args: argparse.Namespace) -> int:
    clean = check_name(args.name)
    if _windows():
        print(add_command(clean))
        return 0
    if not _interactive():
        print("add needs the owner at a keyboard: run it in your own terminal window, not from an agent or a pipe.",
              file=sys.stderr)
        return 2
    first = getpass.getpass(f"{clean} password (hidden): ")
    if not first:
        print("nothing saved")
        return 1
    if getpass.getpass("again: ") != first:
        print("the two entries differ: nothing saved")
        return 1
    set_value(clean, first)
    print(f"saved {clean}")
    return 0


def cmd_remove(args: argparse.Namespace) -> int:
    clean = short_name(args.name).strip().lower()
    print(f"removed {clean}" if remove(clean) else f"{clean} was not stored")
    return 0


def old_file_state() -> str:
    """One names-only line on the old store file, for an agent checking a migrate (rt-82a6692013e4): whether it is
    gone, and if not, how many entries it holds and which names live only there. Never a value."""
    path = store_path()
    if not path.exists():
        return "old store file: gone"
    entries = sorted(k for k, v in _read_all().items() if v)
    in_cm = {c.name for c in credentials()} if credman_on() else set()
    only_file = [n for n in entries if n not in in_cm]
    tail = f"; only in the file: {', '.join(only_file)}" if only_file else "; every one is also in Credential Manager"
    return f"old store file: still there, {len(entries)} entries{tail if credman_on() else ''}"


def cmd_list(_args: argparse.Namespace) -> int:
    found = where()
    print("\n".join(f"{n}  ({src.replace('-', ' ')})" for n, src in found.items()) if found else "no entries")
    if _windows():
        print(old_file_state())
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    clean = check_name(args.name)
    source = "credential manager" if _credential(clean) is not None else "file" if _read_all().get(clean) else ""
    print(f"{clean}: present ({source})" if source else f"{clean}: missing")
    return 0 if source else 1


def cmd_add_command(args: argparse.Namespace) -> int:
    print(owner_ask(args.name, args.user, getattr(args, "source", None)))
    return 0


def _recycle(path: Path) -> bool:
    """Send one file to the Recycle Bin (never a permanent delete). The path goes by environment, not argument text."""
    script = ("Add-Type -AssemblyName Microsoft.VisualBasic; [Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile("
              "$env:SWITCHBOARD_RECYCLE_PATH, 'OnlyErrorDialogs', 'SendToRecycleBin')")
    done = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                          env={**os.environ, "SWITCHBOARD_RECYCLE_PATH": str(path)}, capture_output=True, text=True,
                          timeout=60)
    return done.returncode == 0 and not path.exists()


def migrate(dry_run: bool = False) -> tuple[list[tuple[str, str, bool]], bool]:
    """Move every old-file entry into Credential Manager as switchboard-<name>, then read each back. Returns
    (rows of name, outcome, ok) and whether every entry is now safely in Credential Manager. Never prints a value,
    never overwrites an entry that already holds a different value, never touches the old file."""
    entries = {k: v for k, v in _read_all().items() if v}
    rows: list[tuple[str, str, bool]] = []
    for name in sorted(entries):
        value = entries[name]
        try:
            clean = check_name(name)
        except LowRiskSecretError:
            rows.append((name, "skipped: not a low-risk name, so it stays in the file", False))
            continue
        target = CREDMAN_PREFIX + clean
        existing = _cm_read(target)
        if existing is not None and existing.reveal():
            guard_output(clean, existing.reveal())
            if existing.reveal() == value:
                rows.append((clean, f"already in Credential Manager as {target}, same value", True))
            else:
                rows.append((clean, f"{target} already holds a different value: left both as they are", False))
            continue
        if dry_run:
            rows.append((clean, f"would move to {target}", False))
            continue
        try:
            # No user name: the old file never recorded the sign-in name, and the service in its place would
            # send a wrong one to a script that signs in with .user (code review, rt-5bf8364a0596).
            _cm_write(target, "", value)
        except LowRiskSecretError as exc:
            rows.append((clean, str(exc), False))
            continue
        back = _cm_read(target)
        ok = back is not None and back.reveal() == value
        rows.append((clean, f"moved to {target}, read back ok" if ok else f"moved to {target}, read back FAILED", ok))
    all_ok = bool(rows) and all(ok for _, _, ok in rows)
    return rows, all_ok


def cmd_migrate(args: argparse.Namespace) -> int:
    if not _windows():
        print("migrate moves the store into Windows Credential Manager; on this machine the file stays the store.")
        return 2
    if not args.dry_run and not _interactive():
        print("migrate needs the owner at a keyboard: run it in your own PowerShell window, not from an agent or a pipe.",
              file=sys.stderr)
        return 2
    path = store_path()
    if not path.exists():
        print("nothing to move: the old store file is gone.")
        return 0
    rows, all_ok = migrate(dry_run=args.dry_run)
    if not rows:
        print("nothing to move: the old store file has no entries.")
        return 0
    for name, outcome, _ok in rows:
        print(f"{name}: {outcome}")
    if args.dry_run:
        return 0
    if not all_ok:
        print("The old store file stays where it is. For a different value, keep the right one: "
              "`cmdkey /delete:switchboard-<name>` and run migrate again to keep the file's value, or "
              "`python low_risk_secrets.py remove <name>` to keep Credential Manager's.")
        return 1
    answer = input(f"All {len(rows)} entries read back from Credential Manager. Move the old store file "
                   f"({path.name}) to the Recycle Bin? Type yes: ").strip().lower()
    if answer != "yes":
        print("left the old store file where it is; get() reads Credential Manager first either way.")
        return 0
    if _recycle(path):
        print(f"moved {path.name} to the Recycle Bin.")
        return 0
    print(f"could not move {path.name} to the Recycle Bin; it is still there, and get() reads Credential Manager "
          "first either way.")
    return 1


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list").set_defaults(func=cmd_list)
    for verb, func in (("check", cmd_check), ("add", cmd_add), ("remove", cmd_remove)):
        p = sub.add_parser(verb)
        p.add_argument("name")
        p.set_defaults(func=func)
    p = sub.add_parser("add-command", help="the one line to send the owner")
    p.add_argument("name")
    p.add_argument("--user", help="the account's sign-in name (default: the service, for a key)")
    p.add_argument("--from", dest="source", help="where the owner copies the value from, as one short phrase")
    p.set_defaults(func=cmd_add_command)
    p = sub.add_parser("migrate", help="Windows: move the old file's entries into Credential Manager (the owner only)")
    p.add_argument("--dry-run", action="store_true", help="show what would move; write nothing")
    p.set_defaults(func=cmd_migrate)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return args.func(args)
    except LowRiskSecretError as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
