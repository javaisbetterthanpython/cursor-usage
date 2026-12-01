import io
import urllib.request
import urllib.response
from email.message import Message

import pytest

from cursor_usage.api import BASE, CursorAPIError, CursorClient


def test_redirect_is_an_http_error_and_cookie_is_not_forwarded(monkeypatch):
    requests = []

    def redirect(handler, request):
        requests.append(request.full_url)
        assert request.full_url == BASE + "/api/auth/me"
        assert request.get_header("Cookie") == "WorkosCursorSessionToken=demo-user%3A%3Ademo-session"
        headers = Message()
        headers["Location"] = "https://elsewhere.invalid/"
        response = urllib.response.addinfourl(io.BytesIO(), headers, request.full_url, 302)
        response.msg = "Found"
        return response

    monkeypatch.setattr(urllib.request, "getproxies", lambda: {})
    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", redirect)
    with pytest.raises(CursorAPIError, match=r"HTTP 302 from https://cursor\.com/api/auth/me") as exc:
        CursorClient("demo-user::demo-session").me()
    assert exc.value.status == 302
    assert requests == [BASE + "/api/auth/me"]
