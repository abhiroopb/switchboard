"""providers.py: where browser_signin.py reads a login from. One small class per password manager CLI.

Every provider answers three questions and nothing else:
    available()       is its CLI installed?
    ready()           "" when it can answer now, or why not (locked, signed out), never a secret
    get_login(domain) the one login saved for that domain, as a Login whose values never print

The value is read from the CLI's stdout inside this process and handed straight to the extension. It is never put on
a command line, in an environment variable of another process, in a log, or in this program's output. Every error
names the provider and the exit code only, never the CLI's output, which can hold vault data.

Bitwarden is the default (docs/browser-signin.md says why). 1Password and Dashlane are options:
    SWITCHBOARD_SIGNIN_PROVIDER=bitwarden | 1password | dashlane     (or "provider" in signin-sites.json)
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from typing import Any, Mapping

CLI_SECONDS = 90
SECOND_LEVEL = {"co", "com", "net", "org", "gov", "ac", "edu"}
# The environment a provider CLI gets: the OS basics, its own session variables, nothing else.
BASE_ENV = ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "PATH", "PATHEXT", "COMSPEC", "USERPROFILE", "HOMEDRIVE",
            "HOMEPATH", "HOME", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "TEMP", "TMP", "USERNAME", "USER", "LANG",
            "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_RUNTIME_DIR", "TMPDIR")


class ProviderError(Exception):
    """A refusal or failure, with a message safe to print."""


class Login:
    """User name and password for one site. Neither prints, reprs or pickles."""

    __slots__ = ("_user", "_password", "url")

    def __init__(self, user: str, password: str, url: str = "") -> None:
        self._user = user
        self._password = password
        self.url = url  # the saved item's website: the default sign-in page for a site with no config entry

    def user(self) -> str:
        return self._user

    def password(self) -> str:
        return self._password

    def __repr__(self) -> str:
        return "Login(<hidden>)"

    __str__ = __repr__

    def __reduce__(self):
        raise TypeError("a Login is never serialized")


def registrable(host: str) -> str:
    """The registrable domain (example.com, example.co.uk): close enough for matching a vault item to a site."""
    labels = (host or "").lower().strip(".").split(".")
    if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in SECOND_LEVEL:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def url_domain(url: str) -> str:
    host = re.sub(r"^[a-z][a-z0-9+.-]*://", "", (url or "").strip().lower()).split("/")[0].split(":")[0].split("@")[-1]
    return registrable(host) if host and "." in host else ""


def pick_one(items: list[dict[str, Any]], domain: str, urls_of) -> dict[str, Any]:
    """The one login on the domain. None or several is refused, never guessed."""
    want = registrable(domain)
    mine = [i for i in items if isinstance(i, dict) and any(url_domain(u) == want for u in urls_of(i))]
    if not mine:
        raise ProviderError(f"no login saved for {want}: save one (or share it into the account switchboard reads)")
    if len(mine) > 1:
        raise ProviderError(f"{len(mine)} logins saved for {want}: keep exactly one for switchboard to use")
    return mine[0]


class Provider:
    name = ""
    cli = ""
    session_vars: tuple[str, ...] = ()
    setup = ""

    def __init__(self, env: Mapping[str, str] | None = None) -> None:
        self.env = dict(os.environ if env is None else env)

    def command(self) -> str | None:
        return shutil.which(self.cli, path=self.env.get("PATH"))

    def available(self) -> bool:
        return bool(self.command())

    def child_env(self) -> dict[str, str]:
        keep = {k: v for k, v in self.env.items() if k.upper() in BASE_ENV or k in self.session_vars}
        keep["NO_COLOR"] = "1"
        return keep

    def run(self, args: list[str]) -> subprocess.CompletedProcess:
        exe = self.command()
        if not exe:
            raise ProviderError(f"{self.name}: the {self.cli} command is not installed ({self.setup})")
        try:
            return subprocess.run([exe, *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                                  env=self.child_env(), timeout=CLI_SECONDS, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired as exc:
            raise ProviderError(f"{self.name}: {self.cli} did not answer within {CLI_SECONDS} s") from exc
        except OSError as exc:
            raise ProviderError(f"{self.name}: {self.cli} could not run ({type(exc).__name__})") from exc

    def json_out(self, args: list[str]) -> Any:
        done = self.run(args)
        if done.returncode != 0:
            raise ProviderError(f"{self.name}: `{self.cli} {args[0]}` failed (exit {done.returncode}); run "
                                f"`browser_signin.py status` for the setup state")
        try:
            return json.loads(done.stdout or "null")
        except ValueError as exc:
            raise ProviderError(f"{self.name}: {self.cli}'s answer was not JSON") from exc

    def ready(self) -> str:
        raise NotImplementedError

    def get_login(self, domain: str) -> Login:
        raise NotImplementedError


class Bitwarden(Provider):
    """Bitwarden's official CLI. Unlock once per session: `bw unlock --raw` prints a session key; keep it in BW_SESSION
    for this shell (never the master password). A separate free account, or an organization collection, holding only
    the logins you want switchboard to use keeps the rest of your vault out of reach."""
    name = "bitwarden"
    cli = "bw"
    session_vars = ("BW_SESSION", "BITWARDENCLI_APPDATA_DIR", "BW_CLIENTID", "BW_CLIENTSECRET", "NODE_EXTRA_CA_CERTS")
    setup = "install the Bitwarden CLI: https://bitwarden.com/help/cli/"

    def ready(self) -> str:
        if not self.available():
            return f"bw is not installed ({self.setup})"
        try:
            state = self.json_out(["status"])
        except ProviderError as exc:
            return str(exc)
        status = str((state or {}).get("status") or "")
        if status == "unlocked":
            return ""
        if status == "locked":
            return "Bitwarden is locked: run `bw unlock --raw` and put the key it prints in BW_SESSION"
        return "Bitwarden is signed out: run `bw login`, then `bw unlock --raw` into BW_SESSION"

    def get_login(self, domain: str) -> Login:
        problem = self.ready()
        if problem:
            raise ProviderError(problem)
        self.run(["sync"])  # newly shared items reach the CLI only after a sync; a failed sync still reads the cache
        items = self.json_out(["list", "items", "--url", f"https://{registrable(domain)}"])
        logins = [i for i in items or [] if isinstance(i, dict) and i.get("type") == 1 and isinstance(i.get("login"), dict)]

        def urls(item):
            return [str(u.get("uri") or "") for u in item["login"].get("uris") or [] if isinstance(u, dict)]

        item = pick_one(logins, domain, urls)
        user = str(item["login"].get("username") or "").strip()
        secret = str(item["login"].get("password") or "")
        if not user or not secret:
            raise ProviderError(f"the {registrable(domain)} login has no user name or no password")
        return Login(user, secret, next(iter(urls(item)), ""))


class OnePassword(Provider):
    """1Password CLI (`op`), signed in through the desktop app integration or a service account
    (OP_SERVICE_ACCOUNT_TOKEN scoped to one vault). The CLI needs a paid 1Password plan."""
    name = "1password"
    cli = "op"
    session_vars = ("OP_SERVICE_ACCOUNT_TOKEN", "OP_ACCOUNT", "OP_CONNECT_HOST", "OP_CONNECT_TOKEN", "OP_VAULT",
                    "OP_BIOMETRIC_UNLOCK_ENABLED", "OP_CONFIG_DIR")
    setup = "install 1Password CLI: https://developer.1password.com/docs/cli/get-started/"

    def session_vars_all(self) -> list[str]:
        return [k for k in self.env if k.startswith("OP_SESSION_")]

    def child_env(self) -> dict[str, str]:
        keep = super().child_env()
        keep.update({k: self.env[k] for k in self.session_vars_all()})
        return keep

    def ready(self) -> str:
        if not self.available():
            return f"op is not installed ({self.setup})"
        done = self.run(["whoami", "--format", "json"])
        return "" if done.returncode == 0 else "1Password CLI is not signed in: run `op signin` (or set a service account)"

    def get_login(self, domain: str) -> Login:
        problem = self.ready()
        if problem:
            raise ProviderError(problem)
        args = ["item", "list", "--categories", "Login", "--format", "json"]
        if self.env.get("OP_VAULT"):
            args += ["--vault", self.env["OP_VAULT"]]
        items = self.json_out(args) or []
        item = pick_one(items, domain, lambda i: [str(u.get("href") or "") for u in i.get("urls") or []
                                                  if isinstance(u, dict)])
        fields = self.json_out(["item", "get", str(item.get("id") or ""), "--fields", "label=username,label=password",
                                "--reveal", "--format", "json"])
        values = {str(f.get("label") or f.get("id") or "").lower(): str(f.get("value") or "")
                  for f in (fields if isinstance(fields, list) else [fields]) if isinstance(f, dict)}
        user, secret = values.get("username", "").strip(), values.get("password", "")
        if not user or not secret:
            raise ProviderError(f"the {registrable(domain)} login has no user name or no password")
        hrefs = [str(u.get("href") or "") for u in item.get("urls") or [] if isinstance(u, dict)]
        return Login(user, secret, next(iter(hrefs), ""))


class Dashlane(Provider):
    """Dashlane CLI (`dcli`), which reads the vault (it cannot add items). Some plans gate it; a separate account
    holding only shared logins keeps the rest of your vault out of reach. A non-interactive run reads the device key
    from DASHLANE_SERVICE_DEVICE_KEYS."""
    name = "dashlane"
    cli = "dcli"
    session_vars = ("DASHLANE_SERVICE_DEVICE_KEYS",)
    setup = "install the Dashlane CLI: https://cli.dashlane.com/"

    def ready(self) -> str:
        if not self.available():
            return f"dcli is not installed ({self.setup})"
        done = self.run(["sync"])
        return "" if done.returncode == 0 else "dcli could not sync: run `dcli sync` once by hand to sign in"

    def get_login(self, domain: str) -> Login:
        problem = self.ready()
        if problem:
            raise ProviderError(problem)
        items = self.json_out(["password", f"url={registrable(domain)}", "-o", "json"])
        items = [items] if isinstance(items, dict) else items or []
        item = pick_one(items, domain, lambda i: [str(i.get("url") or "")])
        user = str(item.get("login") or item.get("email") or "").strip()
        secret = str(item.get("password") or "")
        if not user or not secret:
            raise ProviderError(f"the {registrable(domain)} login has no user name or no password")
        return Login(user, secret, str(item.get("url") or ""))


PROVIDERS = {p.name: p for p in (Bitwarden, OnePassword, Dashlane)}
DEFAULT = "bitwarden"


def get(name: str | None, env: Mapping[str, str] | None = None) -> Provider:
    key = (name or DEFAULT).strip().lower()
    if key not in PROVIDERS:
        raise ProviderError(f"unknown provider {name!r}: pick one of {', '.join(PROVIDERS)}")
    return PROVIDERS[key](env)
