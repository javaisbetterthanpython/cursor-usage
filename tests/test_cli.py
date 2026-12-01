import base64
import io
import json
import urllib.error
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from cursor_usage import api, auth
from cursor_usage.cli import main


def _jwt(**claims):
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


COOKIE = "demo-user::" + _jwt(sub="demo-user", type="web", exp=2000)
AUTH_LOG = "credentials: $CURSOR_SESSION_TOKEN (expiry: 1970-01-01)"
AGG = {"aggregations": [{"modelIntent": "composer", "totalCents": 123}]}
LIMITS = {"planUsage": {"autoPercentUsed": 36.7, "apiPercentUsed": 12.4}}
CURRENT = "/api/dashboard/get-current-period-usage"
FALLBACK = "/api/usage-summary"
ME = "/api/auth/me"
AGGREGATED = "/api/dashboard/get-aggregated-usage-events"
EVENTS = "/api/dashboard/get-filtered-usage-events"


@pytest.fixture(autouse=True)
def local_only(monkeypatch, tmp_path):
    def no_http(*args, **kwargs):
        pytest.fail("unexpected HTTP request")

    monkeypatch.setattr(auth, "_from_env", lambda: COOKIE)
    monkeypatch.setenv("CURSOR_USAGE_SESSION_FILE", str(tmp_path / "missing-session"))
    monkeypatch.setattr(auth, "_from_macos_keychain", lambda: None)
    monkeypatch.setattr(auth, "_from_cursor_agent_login", lambda: None)
    monkeypatch.setattr(auth, "_from_keyring", lambda: None)
    monkeypatch.setattr(auth, "_state_db_candidates", lambda: ())
    monkeypatch.setattr(auth, "_firefox_db_candidates", lambda: ())
    monkeypatch.setattr(auth, "time", SimpleNamespace(time=lambda: 1000))
    monkeypatch.setattr(api.urllib.request.OpenerDirector, "open", no_http)


@pytest.fixture
def requests(monkeypatch):
    routes = {
        ME: {"id": 42, "email": "you@example.com"},
        AGGREGATED: AGG,
        CURRENT: LIMITS,
    }

    def request(path, method="GET", body=None):
        result = routes[path]
        if isinstance(result, Exception):
            raise result
        return result

    mock = Mock(side_effect=request)
    monkeypatch.setattr(api.CursorClient, "_request", mock)
    return routes, mock


def paths(mock):
    return [call.args[0] for call in mock.call_args_list]


@pytest.mark.parametrize("payload, expected", [
    (LIMITS, "composer 37% · other 12%"),
    ({"individualUsage": {"plan": {"apiPercentUsed": 0}}}, "other 0%"),
    ({"isUnlimited": True}, "unlimited"),
])
def test_short_validates_identity_then_calls_current_period(requests, capsys, payload, expected):
    routes, mock = requests
    routes[CURRENT] = payload
    assert main(["--json", "--format", "short", "--by-day"]) == 0
    assert capsys.readouterr() == (expected + "\n", "")
    assert paths(mock) == [ME, CURRENT]


def test_short_falls_back_when_primary_has_no_percentages(requests, capsys):
    routes, mock = requests
    routes[CURRENT] = {"planUsage": {"totalSpend": 1200}}
    routes[FALLBACK] = LIMITS
    assert main(["--format", "short"]) == 0
    assert capsys.readouterr().out == "composer 37% · other 12%\n"
    assert paths(mock) == [ME, CURRENT, FALLBACK]


def test_short_fails_when_limits_unavailable(requests, capsys):
    routes, mock = requests
    routes[CURRENT] = routes[FALLBACK] = {}
    assert main(["--format", "short"]) == 1
    assert capsys.readouterr() == ("", "cursor-usage: cycle limits are unavailable\n")
    assert paths(mock) == [ME, CURRENT, FALLBACK]


@pytest.mark.parametrize("options", [["--format", "json"], ["--format", "short", "--json"]])
def test_json_alias_only_fetches_aggregated_usage(requests, capsys, options):
    _, mock = requests
    assert main(["--days", "7", *options]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out) == AGG
    assert err == ""
    assert paths(mock) == [ME, AGGREGATED]


@pytest.mark.parametrize("args, plan, expected", [
    (["--warn", "30"], {"autoPercentUsed": 36.7}, 1),
    (["--warn", "37"], {"autoPercentUsed": 36.7}, 0),
    (["--warn"], {"apiPercentUsed": "70"}, 1),
    (["--warn", "70"], {"autoPercentUsed": 12.4, "apiPercentUsed": None}, 0),
    (["--warn", "0"], {"apiPercentUsed": 0}, 1),
])
def test_plain_warn_prints_output(requests, capsys, args, plan, expected):
    routes, _ = requests
    routes[CURRENT] = {"planUsage": plan}
    assert main(["--days", "7", *args]) == expected
    out, err = capsys.readouterr()
    assert "CURSOR USAGE" in out
    assert err == ""


@pytest.mark.parametrize("options, expected_output", [
    (["--format", "short"], "composer 37% · other 12%\n"),
    (["--json"], json.dumps(AGG, indent=2) + "\n"),
    (["--limits-json"], json.dumps(LIMITS, indent=2) + "\n"),
])
def test_warn_with_other_formats(requests, capsys, options, expected_output):
    _, mock = requests
    assert main(["--days", "7", "--warn", "36", *options]) == 1
    assert capsys.readouterr() == (expected_output, "")
    assert paths(mock) == ([ME, AGGREGATED, CURRENT] if "--json" in options else [ME, CURRENT])


@pytest.mark.parametrize("options", [[], ["--json"], ["--limits-json"]])
def test_warn_falls_back_when_primary_has_no_percentages(requests, capsys, options):
    routes, mock = requests
    routes[CURRENT] = {"planUsage": {"apiPercentUsed": None, "autoPercentUsed": "NaN"}}
    routes[FALLBACK] = LIMITS
    assert main(["--days", "7", "--warn", "36", *options]) == 1
    assert capsys.readouterr().err == ""
    assert paths(mock)[-2:] == [CURRENT, FALLBACK]


def test_unlimited_plan_does_not_trigger_warning(requests, capsys):
    routes, _ = requests
    routes[CURRENT] = dict(LIMITS, isUnlimited=True)
    assert main(["--format", "short", "--warn", "0"]) == 0
    assert capsys.readouterr() == ("unlimited\n", "")


@pytest.mark.parametrize("options, marker", [([], "CURSOR USAGE"), (["--json"], "aggregations")])
def test_warn_requires_limits_after_printing_output(requests, capsys, options, marker):
    routes, _ = requests
    routes[CURRENT] = routes[FALLBACK] = {}
    assert main(["--days", "7", "-v", "--warn", *options]) == 1
    out, err = capsys.readouterr()
    assert marker in out
    assert err.splitlines() == [AUTH_LOG,
                                "cursor-usage: cycle limits are unavailable"]


def test_plain_verbose_reports_optional_limits_failure(requests, capsys):
    routes, _ = requests
    routes[CURRENT] = routes[FALLBACK] = {}
    assert main(["--days", "7", "-v"]) == 0
    out, err = capsys.readouterr()
    assert "CURSOR USAGE" in out
    assert err == AUTH_LOG + "\nlimits: unavailable (cycle limits are unavailable)\n"


def test_missing_session_keeps_exit_two(monkeypatch, capsys):
    monkeypatch.setattr(auth, "_from_env", lambda: None)
    assert main([]) == 2
    assert capsys.readouterr() == (
        "", "cursor-usage: no usable Cursor session\n"
        "  $CURSOR_SESSION_TOKEN: not found\n"
        "  session file: not found\n"
        "  macOS keychain: not found\n"
        "  cursor-agent login: not found\n"
        "  OS keyring: not found\n"
        "  Firefox: not found\n"
        "  Cursor state DB: not found\n"
        "run `cursor-agent login`\n")


def test_all_fail_reports_local_filters_and_server_rejection(monkeypatch, capsys, requests):
    routes, mock = requests
    routes[ME] = api.CursorAPIError(403, api.BASE + ME)
    api_token = _jwt(type="api_key_token", sub="demo-user", exp=2000)
    expiring = _jwt(type="web", sub="demo-user", exp=1059)
    monkeypatch.setattr(auth, "_from_env", lambda: api_token)
    monkeypatch.setattr(auth, "_from_session_file", lambda verbose: expiring)
    monkeypatch.setattr(auth, "_from_macos_keychain", lambda: COOKIE)
    monkeypatch.setattr(auth, "_from_cursor_agent_login", lambda: "demo-user::invalid")
    monkeypatch.setattr(auth, "_from_firefox", lambda: (COOKIE.replace("::", "%3A%3A"),))
    monkeypatch.setattr(auth, "_from_state_db", lambda: ("cursor:synthetic+/=",))
    assert main([]) == 2
    assert paths(mock) == [ME]
    assert capsys.readouterr() == (
        "", "cursor-usage: no usable Cursor session\n"
        "  $CURSOR_SESSION_TOKEN: api-key token\n"
        "  session file: expired 1970-01-01\n"
        "  macOS keychain: rejected by cursor.com\n"
        "  cursor-agent login: undecodable\n"
        "  OS keyring: not found\n"
        "  Firefox: rejected by cursor.com\n"
        "  Cursor state DB: encrypted\n"
        "run `cursor-agent login`\n")


def test_identity_with_no_user_id_keeps_exit_two(requests, capsys):
    routes, _ = requests
    routes[ME] = {}
    assert main([]) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert "  $CURSOR_SESSION_TOKEN: rejected by cursor.com\n" in err


@pytest.mark.parametrize("status, reason", [(401, "HTTP 401"), (403, "HTTP 403"),
                                            (200, "auth/me returned no id")])
def test_rejected_override_falls_through_without_retrying_same_token(monkeypatch, capsys,
                                                                     status, reason):
    duplicate = COOKIE.split("::", 1)[1]
    monkeypatch.setattr(auth, "_from_session_file", lambda verbose: duplicate)
    fresh_cookie = "browser::" + _jwt(sub="browser", type="web", exp=87_000)
    monkeypatch.setattr(auth, "_from_firefox", lambda: (fresh_cookie,))
    stale_header = "WorkosCursorSessionToken=" + COOKIE.replace("::", "%3A%3A")
    fresh_header = "WorkosCursorSessionToken=" + fresh_cookie.replace("::", "%3A%3A")
    calls = []

    def open_request(opener, request, timeout):
        path = request.full_url[len(api.BASE):]
        cookie = request.get_header("Cookie")
        calls.append((path, cookie))
        if path == ME and cookie == stale_header:
            if status != 200:
                raise urllib.error.HTTPError(request.full_url, status, "rejected", {}, io.BytesIO())
            return io.BytesIO(b"{}")
        payload = {ME: {"id": 42}, CURRENT: LIMITS}[path]
        return io.BytesIO(json.dumps(payload).encode())

    monkeypatch.setattr(api.urllib.request.OpenerDirector, "open", open_request)
    assert main(["-v", "--format", "short"]) == 0
    assert calls == [(ME, stale_header), (ME, fresh_header), (CURRENT, fresh_header)]
    assert capsys.readouterr() == (
        "composer 37% · other 12%\n",
        f"credentials: $CURSOR_SESSION_TOKEN rejected by cursor.com ({reason})\n"
        "credentials: Firefox (expiry: 1970-01-02)\n")


@pytest.mark.parametrize("options", [
    ["--format", "bad"], ["--warn", "bad"], ["--start", "bad"],
    ["--end", "2026-02-29"], ["--month", "2026-13"],
])
def test_bad_args_use_argparse_exit(monkeypatch, capsys, options):
    monkeypatch.setattr(auth, "_from_env", lambda: pytest.fail("unexpected credential lookup"))
    with pytest.raises(SystemExit) as exc:
        main(options)
    assert exc.value.code == 2
    assert "cursor-usage: error:" in capsys.readouterr().err


@pytest.mark.parametrize("error, message", [
    (urllib.error.HTTPError(api.BASE + ME, 500, "private error", {}, io.BytesIO(COOKIE.encode())),
     "HTTP 500 from https://cursor.com/api/auth/me"),
    (urllib.error.URLError(COOKIE), "could not reach https://cursor.com/api/auth/me"),
    (ValueError(COOKIE), "invalid request or JSON response from https://cursor.com/api/auth/me"),
])
def test_request_errors_are_one_line_and_do_not_expose_cookie(monkeypatch, capsys, error, message):
    def open_request(*args, **kwargs):
        raise error

    monkeypatch.setattr(api.urllib.request.OpenerDirector, "open", open_request)
    assert main([]) == 1
    assert capsys.readouterr() == ("", "cursor-usage: " + message + "\n")


def test_by_day_and_csv_keep_progress_and_share_event_fetch(requests, capsys, tmp_path):
    routes, mock = requests
    routes[EVENTS] = {"totalUsageEventsCount": 1, "usageEventsDisplay": [{"model": "composer"}]}
    dest = tmp_path / "usage.csv"
    assert main(["--month", "2026-06", "--by-day", "--csv", str(dest), "--page-size", "7"]) == 0
    out, err = capsys.readouterr()
    assert "CURSOR USAGE BY DAY" in out
    assert "Wrote 1 events" in out
    assert err == "\r[events] 1/1\n"
    assert "composer" in dest.read_text()
    assert paths(mock) == [ME, AGGREGATED, CURRENT, EVENTS]
    assert mock.call_args.args[2]["pageSize"] == 7


def test_explicit_dates_keep_inclusive_utc_window(requests):
    _, mock = requests
    assert main(["--json", "--start", "2026-06-03", "--end", "2026-06-07",
                 "--month", "2026-05", "--days", "7"]) == 0
    assert paths(mock) == [ME, AGGREGATED]
    body = mock.call_args.args[2]
    assert int(body["startDate"]) == int(datetime(2026, 6, 3, tzinfo=timezone.utc).timestamp() * 1000)
    assert int(body["endDate"]) == int(datetime(2026, 6, 8, tzinfo=timezone.utc).timestamp() * 1000)
