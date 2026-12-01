import base64
import json

from cursor_usage.auth import _cookie_id, _jwt_claims


def _make_jwt(claims):
    seg = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return "header.%s.signature" % seg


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
    import sys
    import threading
    import types

    from cursor_usage import auth

    never = threading.Event()
    fake = types.SimpleNamespace(get_password=lambda *a: never.wait())
    monkeypatch.setitem(sys.modules, "keyring", fake)
    monkeypatch.setattr(auth, "KEYRING_TIMEOUT", 0.1)
    assert auth._from_keyring() is None


def test_keyring_answer_is_returned(monkeypatch):
    import sys
    import types

    from cursor_usage import auth

    fake = types.SimpleNamespace(get_password=lambda *a: "tok")
    monkeypatch.setitem(sys.modules, "keyring", fake)
    assert auth._from_keyring() == "tok"
