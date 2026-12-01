import base64
import io
import json
import urllib.error
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from cursor_usage import api, auth
from cursor_usage.cli import main


COOKIE = "demo-user::illustrative-session"
AGG = {"aggregations": [{"modelIntent": "composer", "totalCents": 123}]}
LIMITS = {"planUsage": {"autoPercentUsed": 36.7, "apiPercentUsed": 12.4}}
CURRENT = "/api/dashboard/get-current-period-usage"
FALLBACK = "/api/usage-summary"
ME = "/api/auth/me"
AGGREGATED = "/api/dashboard/get-aggregated-usage-events"
EVENTS = "/api/dashboard/get-filtered-usage-events"


@pytest.fixture(autouse=True)
def local_only(monkeypatch):
    def no_http(*args, **kwargs):
        pytest.fail("unexpected HTTP request")

    monkeypatch.setattr(auth, "_from_env", lambda: COOKIE)
    monkeypatch.setattr(auth, "_LOCAL_SOURCES", ())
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
def test_short_only_calls_current_period(requests, capsys, payload, expected):
    routes, mock = requests
    routes[CURRENT] = payload
    assert main(["--json", "--format", "short", "--by-day"]) == 0
    assert capsys.readouterr() == (expected + "\n", "")
    assert paths(mock) == [CURRENT]


def test_short_falls_back_when_primary_has_no_percentages(requests, capsys):
    routes, mock = requests
    routes[CURRENT] = {"planUsage": {"totalSpend": 1200}}
    routes[FALLBACK] = LIMITS
    assert main(["--format", "short"]) == 0
    assert capsys.readouterr().out == "composer 37% · other 12%\n"
    assert paths(mock) == [CURRENT, FALLBACK]


def test_short_fails_when_limits_unavailable(requests, capsys):
    routes, mock = requests
    routes[CURRENT] = routes[FALLBACK] = {}
    assert main(["--format", "short"]) == 1
    assert capsys.readouterr() == ("", "cursor-usage: cycle limits are unavailable\n")
    assert paths(mock) == [CURRENT, FALLBACK]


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
    assert paths(mock) == ([ME, AGGREGATED, CURRENT] if "--json" in options else [CURRENT])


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
    assert err.splitlines() == ["credentials: $CURSOR_SESSION_TOKEN",
                                "cursor-usage: cycle limits are unavailable"]


def test_plain_verbose_reports_optional_limits_failure(requests, capsys):
    routes, _ = requests
    routes[CURRENT] = routes[FALLBACK] = {}
    assert main(["--days", "7", "-v"]) == 0
    out, err = capsys.readouterr()
    assert "CURSOR USAGE" in out
    assert err == ("credentials: $CURSOR_SESSION_TOKEN\n"
                   "limits: unavailable (cycle limits are unavailable)\n")


def test_missing_session_keeps_exit_two(monkeypatch, capsys):
    monkeypatch.setattr(auth, "_from_env", lambda: None)
    monkeypatch.setattr(auth, "_LOCAL_SOURCES", (("test store", lambda: None),))
    assert main([]) == 2
    assert capsys.readouterr() == (
        "", "cursor-usage: no Cursor session found (tried: $CURSOR_SESSION_TOKEN, test store); "
        "sign in to the Cursor app or set CURSOR_SESSION_TOKEN\n")


def test_missing_session_explains_api_key_token(monkeypatch, capsys):
    payload = base64.urlsafe_b64encode(b'{"type": "api_key_token"}').decode().rstrip("=")
    monkeypatch.setattr(auth, "_from_env", lambda: f"header.{payload}.signature")
    assert main([]) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert err.splitlines() == [
        "cursor-usage: no Cursor session found (tried: $CURSOR_SESSION_TOKEN); "
        "api_key_token is for the Agent API; sign in to the Cursor app or set CURSOR_SESSION_TOKEN"
    ]


def test_identity_with_no_user_id_keeps_exit_two(requests, capsys):
    routes, _ = requests
    routes[ME] = {}
    assert main([]) == 2
    assert capsys.readouterr() == (
        "", "cursor-usage: Cursor session is invalid or expired; sign in to Cursor again\n")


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
    (urllib.error.HTTPError(api.BASE + ME, 401, "private error", {}, io.BytesIO(COOKIE.encode())),
     "HTTP 401 from https://cursor.com/api/auth/me; sign in to Cursor again"),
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
