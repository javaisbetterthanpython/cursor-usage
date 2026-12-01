import base64
import json
import os
import sqlite3
import sys
from contextlib import closing
from types import SimpleNamespace

import pytest

from cursor_usage import auth
from cursor_usage.auth import _cookie_id, _jwt_claims


SOURCE_NAMES = ("$CURSOR_SESSION_TOKEN", "session file", "macOS keychain",
                "cursor-agent login", "OS keyring", "Firefox", "Cursor state DB")
COOKIE_NAME = "WorkosCursorSessionToken"
COOKIE_TABLE = "CREATE TABLE moz_cookies (host TEXT, name TEXT, value TEXT, expiry INTEGER)"


def _make_jwt(claims):
    seg = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return "header.%s.signature" % seg


def _web_cookie(user, exp):
    return user + "::" + _make_jwt({"sub": user, "type": "web", "exp": exp})


def _candidate_cookies(verbose=False):
    candidates, _ = auth._collect_candidates(verbose)
    return [candidate.cookie for candidate in candidates]


def _write_cookies(path, *rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as con, con:
        con.execute(COOKIE_TABLE)
        con.executemany("INSERT INTO moz_cookies VALUES (?, ?, ?, ?)", rows)


def _write_state_db(path, token):
    with closing(sqlite3.connect(path)) as con, con:
        con.execute("CREATE TABLE ItemTable (key TEXT, value TEXT)")
        con.execute("INSERT INTO ItemTable VALUES (?, ?)", ("cursorAuth/accessToken", token))


@pytest.fixture
def local_only(monkeypatch, tmp_path):
    monkeypatch.delenv("CURSOR_SESSION_TOKEN", raising=False)
    monkeypatch.setenv("CURSOR_USAGE_SESSION_FILE", str(tmp_path / "missing-session"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setattr(auth.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(auth, "_from_macos_keychain", lambda: None)
    monkeypatch.setattr(auth, "_from_keyring", lambda: None)
    monkeypatch.setattr(auth, "_state_db_candidates", lambda: ())
    monkeypatch.setattr(auth, "_firefox_db_candidates", lambda: ())
    monkeypatch.setattr(auth, "time", SimpleNamespace(time=lambda: 1000))


def test_cookie_id_strips_connection_prefix():
    assert _cookie_id({"sub": "github|user_01ABC"}) == "user_01ABC"
    assert _cookie_id({"sub": "user_01ABC"}) == "user_01ABC"
    assert _cookie_id({}) is None


def test_jwt_claims_roundtrip():
    tok = _make_jwt({"sub": "github|user_01XYZ", "type": "session"})
    claims = _jwt_claims(tok)
    assert claims["type"] == "session"
    assert _cookie_id(claims) == "user_01XYZ"


def test_jwt_claims_handles_garbage():
    assert _jwt_claims("not-a-jwt") == {}
    assert _jwt_claims("") == {}
    assert _jwt_claims(_make_jwt(["not a claims object"])) == {}
    assert _cookie_id({"sub": 42}) is None


def test_keyring_that_hangs_is_skipped(monkeypatch):
    import threading
    import types

    never = threading.Event()
    fake = types.SimpleNamespace(get_password=lambda *a: never.wait())
    monkeypatch.setitem(sys.modules, "keyring", fake)
    monkeypatch.setattr(auth, "KEYRING_TIMEOUT", 0.1)
    assert auth._from_keyring() is None


def test_keyring_answer_is_returned(monkeypatch):
    import types

    fake = types.SimpleNamespace(get_password=lambda *a: "tok")
    monkeypatch.setitem(sys.modules, "keyring", fake)
    assert auth._from_keyring() == "tok"


@pytest.mark.parametrize("platform, relative", [
    ("linux", "xdg"),
    ("linux", ".config"),
    ("win32", "appdata"),
])
def test_cursor_agent_login_uses_access_token(local_only, monkeypatch, tmp_path,
                                              platform, relative):
    monkeypatch.setattr(auth, "sys", SimpleNamespace(platform=platform, stderr=sys.stderr))
    if relative == ".config":
        monkeypatch.delenv("XDG_CONFIG_HOME")
    path = tmp_path / relative / "cursor" / "auth.json"
    path.parent.mkdir(parents=True)
    token = _make_jwt({"sub": "github|agent", "type": "session", "exp": 2000})
    path.write_text(json.dumps({"refreshToken": "unused-refresh", "accessToken": token}),
                    encoding="utf-8")
    candidates, _ = auth._collect_candidates()
    assert [candidate.cookie for candidate in candidates] == [f"agent::{token}"]
    assert candidates[0].source == "cursor-agent login"


@pytest.fixture
def cursor_agent_auth(local_only, monkeypatch, tmp_path):
    monkeypatch.setattr(auth, "sys", SimpleNamespace(platform="linux", stderr=sys.stderr))
    path = tmp_path / "xdg" / "cursor" / "auth.json"
    path.parent.mkdir(parents=True)
    return path


def test_cursor_agent_login_skips_api_key_token(cursor_agent_auth):
    token = _make_jwt({"sub": "agent", "type": "api_key_token", "exp": 2000})
    cursor_agent_auth.write_text(json.dumps({"accessToken": token, "apiKey": "unused-key"}),
                                 encoding="utf-8")
    candidates, statuses = auth._collect_candidates()
    assert candidates == []
    assert statuses["cursor-agent login"] == {"api-key token"}


def test_cursor_agent_login_skips_expired_token(cursor_agent_auth, monkeypatch):
    token = _make_jwt({"sub": "agent", "type": "session", "exp": 1000})
    cursor_agent_auth.write_text(json.dumps({"accessToken": token}), encoding="utf-8")
    cookie = _web_cookie("keyring", 2000)
    monkeypatch.setattr(auth, "_from_keyring", lambda: cookie)
    candidates, statuses = auth._collect_candidates()
    assert [candidate.cookie for candidate in candidates] == [cookie]
    assert statuses["cursor-agent login"] == {"expired 1970-01-01"}


@pytest.mark.parametrize("contents", [None, "{", "[]", '{"accessToken": 7}',
                                      json.dumps({"refreshToken": _make_jwt({"sub": "unused"})})])
def test_cursor_agent_login_tolerates_missing_or_malformed_file(cursor_agent_auth, monkeypatch,
                                                                contents):
    if contents is not None:
        cursor_agent_auth.write_text(contents, encoding="utf-8")
    cookie = _web_cookie("keyring", 2000)
    monkeypatch.setattr(auth, "_from_keyring", lambda: cookie)
    assert _candidate_cookies() == [cookie]


@pytest.mark.parametrize("platform, relative", [
    ("darwin", "Library/Application Support/Firefox/Profiles"),
    ("linux", ".mozilla/firefox"),
    ("linux", "snap/firefox/common/.mozilla/firefox"),
    ("win32", "appdata/Mozilla/Firefox/Profiles"),
])
def test_firefox_profile_locations(monkeypatch, tmp_path, platform, relative):
    monkeypatch.setattr(auth, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(auth.Path, "home", lambda: tmp_path)
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    path = tmp_path / relative / "profile.default-release" / "cookies.sqlite"
    path.parent.mkdir(parents=True)
    path.touch()
    assert list(auth._firefox_db_candidates()) == [path]


@pytest.mark.parametrize("host", ["cursor.com", ".cursor.com", "www.cursor.com"])
def test_firefox_reads_url_encoded_cookie(local_only, monkeypatch, tmp_path, host):
    cookie = _web_cookie("browser", 2000)
    newer = _web_cookie("unrelated", 3000)
    path = tmp_path / "profile" / "cookies.sqlite"
    _write_cookies(path, (host, COOKIE_NAME, cookie.replace("::", "%3A%3A"), 0),
                   ("other.cursor.com", COOKIE_NAME, newer, 3000),
                   (host, "UnrelatedCookie", newer, 3000))
    monkeypatch.setattr(auth, "_firefox_db_candidates", lambda: (path,))
    candidates, _ = auth._collect_candidates()
    assert [candidate.cookie for candidate in candidates] == [cookie]
    assert candidates[0].source == "Firefox"


def test_firefox_orders_all_candidates_by_jwt_expiry(local_only, monkeypatch, tmp_path):
    older, newer, expired = [tmp_path / name / "cookies.sqlite"
                             for name in ("old", "new", "expired")]
    cookie = _web_cookie("latest", 3000)
    older_cookie = _web_cookie("older", 2000)
    second = _web_cookie("second", 2500)
    _write_cookies(older, ("cursor.com", COOKIE_NAME, older_cookie, 4000))
    _write_cookies(newer, ("cursor.com", COOKIE_NAME, cookie, 0),
                   (".cursor.com", COOKIE_NAME, second, 5000))
    _write_cookies(expired, ("cursor.com", COOKIE_NAME, _web_cookie("expired", 999), 6000))
    monkeypatch.setattr(auth, "_firefox_db_candidates", lambda: (expired, newer, older))
    candidates, statuses = auth._collect_candidates()
    assert [candidate.cookie for candidate in candidates] == [cookie, second, older_cookie]
    assert statuses["Firefox"] == {"expired 1970-01-01"}


@pytest.mark.parametrize("exp, reason", [(999, "expired 1970-01-01"),
                                         (1060, "expired 1970-01-01"),
                                         (None, "undecodable"), ("5000", "undecodable")])
def test_firefox_skips_expired_or_invalid_jwt_expiry(local_only, monkeypatch, tmp_path, exp, reason):
    path = tmp_path / "profile" / "cookies.sqlite"
    _write_cookies(path, ("cursor.com", COOKIE_NAME, _web_cookie("unusable", exp), 6000))
    monkeypatch.setattr(auth, "_firefox_db_candidates", lambda: (path,))
    candidates, statuses = auth._collect_candidates()
    assert candidates == []
    assert statuses["Firefox"] == {reason}


def test_firefox_reads_locked_wal_and_removes_snapshot(local_only, monkeypatch, tmp_path):
    snapshots = tmp_path / "snapshots"
    snapshots.mkdir()
    monkeypatch.setattr(auth.tempfile, "tempdir", str(snapshots))
    path = tmp_path / "cookies.sqlite"
    cookie = _web_cookie("committed", 2000)
    monkeypatch.setattr(auth, "_firefox_db_candidates", lambda: (path,))
    with closing(sqlite3.connect(path)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(COOKIE_TABLE)
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        writer.execute("INSERT INTO moz_cookies VALUES (?, ?, ?, 0)",
                       ("cursor.com", COOKIE_NAME, cookie))
        writer.commit()
        writer.execute("BEGIN EXCLUSIVE")
        writer.execute("INSERT INTO moz_cookies VALUES (?, ?, ?, 0)",
                       ("cursor.com", COOKIE_NAME, _web_cookie("uncommitted", 3000)))
        assert _candidate_cookies() == [cookie]
    assert list(snapshots.iterdir()) == []


def test_firefox_tolerates_missing_and_unreadable_databases(local_only, monkeypatch, tmp_path):
    missing = tmp_path / "missing" / "cookies.sqlite"
    broken = tmp_path / "broken" / "cookies.sqlite"
    good = tmp_path / "good" / "cookies.sqlite"
    broken.parent.mkdir()
    broken.write_text("not a database")
    cookie = _web_cookie("browser", 2000)
    _write_cookies(good, ("cursor.com", COOKIE_NAME, cookie, 0))
    monkeypatch.setattr(auth, "_firefox_db_candidates", lambda: (missing, broken, good))
    assert _candidate_cookies() == [cookie]


@pytest.mark.parametrize("platform, relative", [
    ("darwin", ".config/cursor-usage/session"),
    ("win32", "appdata/cursor-usage/session"),
])
def test_default_session_file(local_only, monkeypatch, tmp_path, platform, relative):
    monkeypatch.delenv("CURSOR_USAGE_SESSION_FILE")
    monkeypatch.setattr(auth, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(auth.Path, "home", lambda: tmp_path)
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    path = tmp_path / relative
    path.parent.mkdir(parents=True)
    cookie = _web_cookie("file", 2000)
    path.touch(mode=0o600)
    path.write_text(cookie)
    assert _candidate_cookies() == [cookie]


@pytest.mark.parametrize("form", ["jwt", "cookie", "encoded"])
def test_session_file_accepts_token_forms(local_only, monkeypatch, tmp_path, form):
    path = tmp_path / "private-session"
    cookie = _web_cookie("file", 2000)
    value = {"jwt": cookie.split("::", 1)[1], "cookie": cookie,
             "encoded": cookie.replace("::", "%3A%3A")}[form]
    path.touch(mode=0o600)
    path.write_text("  " + value + "\n")
    monkeypatch.setenv("CURSOR_USAGE_SESSION_FILE", str(path))
    candidates, _ = auth._collect_candidates()
    assert [candidate.cookie for candidate in candidates] == [cookie]
    assert candidates[0].source == "session file"


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX permissions")
@pytest.mark.parametrize("mode", [0o640, 0o604])
def test_session_file_refuses_group_or_world_readable_file(
        local_only, monkeypatch, tmp_path, capsys, mode):
    path = tmp_path / "session"
    path.write_text(_web_cookie("file", 2000))
    path.chmod(mode)
    monkeypatch.setenv("CURSOR_USAGE_SESSION_FILE", str(path))
    cookie = _web_cookie("keychain", 2000)
    monkeypatch.setattr(auth, "_from_macos_keychain", lambda: cookie)
    assert _candidate_cookies(verbose=True) == [cookie]
    assert capsys.readouterr() == ("", "credentials: session file skipped (readable by group or others)\n")


@pytest.mark.parametrize("encrypted", ["cursor:synthetic+/=", "cursor::synthetic+/="])
def test_encrypted_state_db_records_reason(local_only, monkeypatch, tmp_path, encrypted):
    path = tmp_path / "state.vscdb"
    _write_state_db(path, encrypted)
    monkeypatch.setattr(auth, "_state_db_candidates", lambda: (path,))
    monkeypatch.setenv("CURSOR_SESSION_TOKEN", _make_jwt({"type": "api_key_token"}))
    candidates, statuses = auth._collect_candidates()
    assert candidates == []
    assert list(statuses) == list(SOURCE_NAMES)
    assert statuses["$CURSOR_SESSION_TOKEN"] == {"api-key token"}
    assert statuses["Cursor state DB"] == {"encrypted"}


def test_encrypted_state_db_allows_next_state_db(local_only, monkeypatch, tmp_path):
    encrypted = tmp_path / "encrypted.vscdb"
    readable = tmp_path / "readable.vscdb"
    cookie = _web_cookie("desktop", 2000)
    _write_state_db(encrypted, "cursor:synthetic+/=")
    _write_state_db(readable, cookie.split("::", 1)[1])
    monkeypatch.setattr(auth, "_state_db_candidates", lambda: (encrypted, readable))
    assert _candidate_cookies() == [cookie]


def test_all_sources_collected_and_ordered_by_tier_then_expiry(local_only, monkeypatch):
    values = [_web_cookie("source-" + str(i), exp)
              for i, exp in enumerate([2000, 3000, 4000, 5000, 4000, 6000, 7000])]
    calls = []

    def source(index):
        calls.append(SOURCE_NAMES[index])
        return values[index]

    monkeypatch.setattr(auth, "_from_env", lambda: source(0))
    monkeypatch.setattr(auth, "_from_session_file", lambda verbose: source(1))
    monkeypatch.setattr(auth, "_from_macos_keychain", lambda: source(2))
    monkeypatch.setattr(auth, "_from_cursor_agent_login", lambda: source(3))
    monkeypatch.setattr(auth, "_from_keyring", lambda: source(4))
    monkeypatch.setattr(auth, "_from_firefox", lambda: (source(5),))
    monkeypatch.setattr(auth, "_from_state_db", lambda: (source(6),))
    assert _candidate_cookies() == [values[i] for i in (1, 0, 3, 2, 4, 5, 6)]
    assert calls == list(SOURCE_NAMES)


def _fake_dashboard(monkeypatch, accepted):
    class FakeClient:
        def __init__(self, cookie):
            self.cookie = cookie

        def me(self):
            if self.cookie in accepted:
                return {"id": self.cookie.split("::", 1)[0]}
            raise auth.CursorAPIError(401, "https://cursor.com/api/auth/me")

    monkeypatch.setattr(auth, "CursorClient", FakeClient)


def test_slow_keyring_is_not_asked_when_a_fast_source_works(local_only, monkeypatch):
    cookie = _web_cookie("keychain", 5000)
    monkeypatch.setattr(auth, "_from_macos_keychain", lambda: cookie)
    calls = []
    monkeypatch.setattr(auth, "_from_keyring", lambda: calls.append(1))
    _fake_dashboard(monkeypatch, {cookie})
    client, identity = auth.authenticate()
    assert client.cookie == cookie and identity == {"id": "keychain"}
    assert calls == []


def test_slow_keyring_is_asked_after_every_fast_source_fails(local_only, monkeypatch):
    rejected = _web_cookie("keychain", 5000)
    accepted = _web_cookie("keyring", 4000)
    monkeypatch.setattr(auth, "_from_macos_keychain", lambda: rejected)
    monkeypatch.setattr(auth, "_from_keyring", lambda: accepted)
    _fake_dashboard(monkeypatch, {accepted})
    client, _ = auth.authenticate()
    assert client.cookie == accepted
