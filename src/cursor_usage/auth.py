"""Cross-platform resolution of the Cursor web session token.

Why this exists
---------------
A personal Cursor API key (``crsr_...``) only reaches the Agent API
(``api.cursor.com/v1/*``). It CANNOT read usage/spend -- those endpoints reject
it with "Invalid Team API Key". The data the web dashboard shows comes from
``cursor.com/api/*`` and is gated by a WorkOS *session* cookie
(``WorkosCursorSessionToken``), not the API key.

We collect sessions from local sources and try each distinct JWT in priority
order against the dashboard identity endpoint.

The dashboard cookie value is ``<workos_sub>::<jwt>``; ``sub`` is the ``sub``
claim of the JWT, so we can derive the whole cookie from just the token.
"""

import base64
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import unquote

from .api import CursorAPIError, CursorClient

KEYCHAIN_SERVICE = "cursor-access-token"
KEYCHAIN_ACCOUNT = "cursor-user"
EXPIRY_MARGIN = 60  # seconds
JWT_FORMAT = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
COOKIE_ID_FORMAT = re.compile(r"[A-Za-z0-9_-]+")


class SessionNotFound(RuntimeError):
    """Raised when a usable Cursor session is missing."""


@dataclass
class _Candidate:
    source: str
    cookie: str = field(repr=False)
    exp: Optional[float]
    expiry_date: Optional[str]


def _jwt_claims(token):
    """Decode a JWT payload to a dict, or ``{}`` if it can't be parsed."""
    try:
        _, payload, _ = token.split(".")
        payload += "=" * (-len(payload) % 4)  # restore base64url padding
        claims = json.loads(base64.urlsafe_b64decode(payload))
        return claims if isinstance(claims, dict) else {}
    except Exception:
        return {}


def _cookie_id(claims):
    """Return the cookie id from a token's ``sub`` claim, or ``None``.

    WorkOS subjects look like ``<connection>|<user_id>`` (e.g.
    ``github|user_01ABC...``). The dashboard cookie wants the bare ``user_...``
    part (what ``/api/auth/me`` reports as ``sub``), so strip any connection
    prefix before the last ``|``.
    """
    sub = claims.get("sub")
    return sub.split("|")[-1] if isinstance(sub, str) else None


def _from_env():
    return os.environ.get("CURSOR_SESSION_TOKEN")


def _session_file_path():
    override = os.environ.get("CURSOR_USAGE_SESSION_FILE")
    if override:
        return Path(override).expanduser()
    if sys.platform.startswith("win"):
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    else:
        base = Path.home() / ".config"
    return base / "cursor-usage" / "session"


def _from_session_file(verbose):
    try:
        # Open without blocking on a FIFO and check the actual file before reading.
        fd = os.open(_session_file_path(), os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as session:
            mode = os.fstat(session.fileno()).st_mode
            if not stat.S_ISREG(mode):
                return None
            if os.name == "posix" and mode & (stat.S_IRGRP | stat.S_IROTH):
                _log(verbose, "session file skipped (readable by group or others)")
                return None
            return session.read().decode("utf-8")
    except (OSError, ValueError, RuntimeError):
        return None


def _from_macos_keychain():
    if sys.platform != "darwin":
        return None
    try:
        out = subprocess.run(
            ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
            capture_output=True, text=True, timeout=15,
        )
        return out.stdout.strip() or None
    except Exception:
        return None


def _from_cursor_agent_login():
    try:
        if sys.platform.startswith("linux"):
            base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        elif sys.platform.startswith("win"):
            appdata = os.environ.get("APPDATA")
            if not appdata:
                return None
            base = Path(appdata)
        else:
            return None
        with (base / "cursor" / "auth.json").open(encoding="utf-8") as auth_file:
            login = json.load(auth_file)
    except (OSError, ValueError, RuntimeError):
        return None

    return login.get("accessToken") if isinstance(login, dict) else None


KEYRING_TIMEOUT = 5.0  # seconds


def _from_keyring():
    try:
        import keyring  # optional dependency
    except Exception:
        return None
    # A locked Linux Secret Service keyring blocks forever on an unlock prompt
    # nobody answers (SSH, cron, a desktop nobody is watching). Ask from a
    # daemon thread and give up after KEYRING_TIMEOUT so the other sources are tried.
    result = []

    def lookup():
        try:
            result.append(keyring.get_password(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT))
        except Exception:
            result.append(None)

    worker = threading.Thread(target=lookup, daemon=True)
    worker.start()
    worker.join(KEYRING_TIMEOUT)
    return result[0] if result else None


def _state_db_candidates():
    """Yield possible Cursor IDE ``state.vscdb`` paths for the current OS."""
    home = Path.home()
    if sys.platform == "darwin":
        base = home / "Library" / "Application Support"
    elif sys.platform.startswith("win"):
        base = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
    else:  # linux / other unix
        base = Path(os.environ.get("XDG_CONFIG_HOME", home / ".config"))
    for app in ("Cursor", "Cursor Nightly"):
        yield base / app / "User" / "globalStorage" / "state.vscdb"


def _from_state_db():
    for path in _state_db_candidates():
        try:
            uri = path.absolute().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as con:
                row = con.execute(
                    "SELECT value FROM ItemTable WHERE key = ?",
                    ("cursorAuth/accessToken",),
                ).fetchone()
        except (OSError, sqlite3.Error):
            continue
        if row and row[0]:
            value = row[0]
            if isinstance(value, bytes):
                value = value.decode("utf-8", "ignore")
            if isinstance(value, str):
                yield value.strip().strip('"')


def _firefox_db_candidates():
    home = Path.home()
    if sys.platform == "darwin":
        roots = (home / "Library" / "Application Support" / "Firefox" / "Profiles",)
    elif sys.platform.startswith("win"):
        appdata = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
        roots = (appdata / "Mozilla" / "Firefox" / "Profiles",)
    else:
        roots = (home / ".mozilla" / "firefox",
                 home / "snap" / "firefox" / "common" / ".mozilla" / "firefox")
    for root in roots:
        try:
            yield from root.glob("*/cookies.sqlite")
        except OSError:
            continue


def _firefox_cookie_rows(path):
    # Firefox may have the DB open and recent cookies may live in the WAL.
    # Keep the copy in a private temporary directory and close it before cleanup.
    with tempfile.TemporaryDirectory() as directory:
        snapshot = Path(directory) / path.name
        shutil.copyfile(path, snapshot)
        try:
            shutil.copyfile(path.with_name(path.name + "-wal"),
                            snapshot.with_name(snapshot.name + "-wal"))
        except FileNotFoundError:
            pass
        with closing(sqlite3.connect(snapshot.as_uri() + "?mode=ro", uri=True)) as con:
            return con.execute(
                "SELECT value FROM moz_cookies WHERE name = ? AND host IN (?, ?, ?)",
                ("WorkosCursorSessionToken", "cursor.com", ".cursor.com", "www.cursor.com"),
            ).fetchall()


def _from_firefox():
    for path in _firefox_db_candidates():
        try:
            rows = _firefox_cookie_rows(path)
        except (OSError, sqlite3.Error):
            continue
        for (value,) in rows:
            yield value


def _session_sources(verbose, which="all"):
    # The optional keyring can take KEYRING_TIMEOUT seconds to answer (macOS
    # does, every run), so authenticate() asks it only after every fast source
    # has failed. which: "all", "fast" (everything but the keyring) or "slow".
    fast, slow = which in ("all", "fast"), which in ("all", "slow")
    if fast:
        yield 0, "$CURSOR_SESSION_TOKEN", (_from_env(),)
        yield 0, "session file", (_from_session_file(verbose),)
        yield 1, "macOS keychain", (_from_macos_keychain(),)
        yield 1, "cursor-agent login", (_from_cursor_agent_login(),)
    if slow:
        yield 1, "OS keyring", (_from_keyring(),)
    if fast:
        yield 2, "Firefox", _from_firefox()
        yield 3, "Cursor state DB", _from_state_db()


def _parse_candidate(source, value, cutoff):
    if not isinstance(value, str):
        return None, "undecodable"
    value = unquote(value.strip())
    if value.startswith("cursor") and ":" in value and "." not in value:
        return None, "encrypted"
    cid, delimiter, token = value.partition("::")
    if not delimiter:
        token = cid
    claims = _jwt_claims(token) if JWT_FORMAT.fullmatch(token) else {}
    if claims.get("type") == "api_key_token":
        return None, "api-key token"
    if not delimiter:
        cid = _cookie_id(claims)
    if not claims or not cid or not COOKIE_ID_FORMAT.fullmatch(cid):
        return None, "undecodable"

    exp = claims.get("exp")
    expiry_date = None
    if "exp" in claims or source == "Firefox":
        if type(exp) not in (int, float):
            return None, "undecodable"
        try:
            expiry_date = datetime.fromtimestamp(exp, timezone.utc).date().isoformat()
        except (ValueError, OverflowError, OSError):
            return None, "undecodable"
        if exp <= cutoff:
            return None, f"expired {expiry_date}"
    return _Candidate(source, f"{cid}::{token}", exp, expiry_date), None


def _collect_candidates(verbose=False, which="all"):
    sources = [(tier, name, tuple(values)) for tier, name, values in _session_sources(verbose, which)]
    cutoff = time.time() + EXPIRY_MARGIN
    ranked = []
    statuses = {}
    for tier, name, values in sources:
        statuses[name] = set()
        for value in values:
            if value is None or (isinstance(value, str) and not value.strip()):
                continue
            candidate, reason = _parse_candidate(name, value, cutoff)
            if candidate is None:
                statuses[name].add(reason)
            else:
                ranked.append((tier, candidate))

    def rank(entry):
        tier, candidate = entry
        exp = candidate.exp if candidate.exp is not None else -math.inf
        return tier, -exp

    ranked.sort(key=rank)
    return [candidate for _, candidate in ranked], statuses


def _with_slow_sources(candidates, statuses, verbose):
    """Yield the fast candidates, then (only if none was accepted) the slow ones."""
    yield from candidates
    slow, slow_statuses = _collect_candidates(verbose, "slow")
    statuses.update(slow_statuses)
    yield from slow


def _log(verbose, name):
    if verbose:
        print("credentials: " + name, file=sys.stderr)


def authenticate(verbose=False):
    """Return a dashboard client and the identity from its first accepted session."""
    candidates, fast_statuses = _collect_candidates(verbose, "fast")
    # Keep the report in source order, with the keyring in its usual place.
    statuses = {}
    for name, reasons in fast_statuses.items():
        if name == "Firefox":
            statuses["OS keyring"] = set()
        statuses[name] = reasons
    rejected = set()
    for candidate in _with_slow_sources(candidates, statuses, verbose):
        source = candidate.source
        token = candidate.cookie.split("::", 1)[1]
        if token not in rejected:
            if candidate.exp is not None and candidate.exp <= time.time() + EXPIRY_MARGIN:
                statuses[source].add(f"expired {candidate.expiry_date}")
                continue
            client = CursorClient(candidate.cookie)
            try:
                identity = client.me()
            except CursorAPIError as exc:
                if exc.status not in (401, 403):
                    raise
                reason = f"HTTP {exc.status}"
            else:
                if isinstance(identity, dict) and identity.get("id"):
                    expiry = candidate.expiry_date or "unknown"
                    _log(verbose, f"{source} (expiry: {expiry})")
                    return client, identity
                reason = "auth/me returned no id"
            rejected.add(token)
            _log(verbose, f"{source} rejected by cursor.com ({reason})")
        statuses[source].add("rejected by cursor.com")

    lines = ["no usable Cursor session"]
    for name, reasons in statuses.items():
        lines.append(f"  {name}: {', '.join(sorted(reasons)) or 'not found'}")
    lines.append("run `cursor-agent login`")
    raise SessionNotFound("\n".join(lines))
