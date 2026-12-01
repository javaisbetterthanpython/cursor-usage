"""Minimal client for the Cursor dashboard usage API (stdlib only).

Endpoints used (all on ``https://cursor.com``):
  GET  /api/auth/me                                  -> {email, id, sub, ...}
  GET  /api/usage?user=<id>                          -> legacy counter + startOfMonth
  POST /api/dashboard/get-aggregated-usage-events    -> per-model tokens + cents
  POST /api/dashboard/get-filtered-usage-events       -> per-event log (paginated)
  POST /api/dashboard/get-current-period-usage        -> cycle limits (primary)
  GET  /api/usage-summary                             -> cycle limits (fallback)

State-changing POSTs require an ``Origin: https://cursor.com`` header (CSRF guard).
Auth is the ``WorkosCursorSessionToken`` cookie, value ``<sub>::<jwt>`` (the ``::``
is sent URL-encoded as ``%3A%3A``).
"""

import http.client
import json
import urllib.error
import urllib.request

from . import __version__

BASE = "https://cursor.com"
USER_AGENT = "cursor-usage/%s" % __version__


class CursorAPIError(RuntimeError):
    def __init__(self, status, url):
        self.status = status
        hint = "; sign in to Cursor again" if status in (401, 403) else ""
        super().__init__(f"HTTP {status} from {url}{hint}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # urllib otherwise forwards the Cookie header to redirect targets.
        return None


class CursorClient:
    def __init__(self, cookie_value, timeout=30):
        self._cookie = "WorkosCursorSessionToken=" + cookie_value.replace("::", "%3A%3A")
        self._timeout = timeout

    def _request(self, path, method="GET", body=None):
        headers = {
            "Cookie": self._cookie,
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Origin"] = BASE  # required: dashboard CSRF check
        url = BASE + path
        endpoint = url.split("?", 1)[0]
        try:
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            opener = urllib.request.build_opener(_NoRedirect())
            with opener.open(req, timeout=self._timeout) as resp:
                raw = resp.read()
            return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            exc.close()
            raise CursorAPIError(exc.code, endpoint) from None
        except (OSError, http.client.HTTPException):
            raise RuntimeError(f"could not reach {endpoint}") from None
        except (ValueError, TypeError):
            # An invalid header can appear verbatim in the library error.
            raise RuntimeError(f"invalid request or JSON response from {endpoint}") from None

    # -- endpoints ---------------------------------------------------------
    def me(self):
        return self._request("/api/auth/me")

    def usage(self, user_id):
        return self._request("/api/usage?user=%s" % user_id)

    def aggregated_usage(self, user_id, start_ms, end_ms):
        return self._request(
            "/api/dashboard/get-aggregated-usage-events", "POST",
            {"teamId": 0, "startDate": str(start_ms), "endDate": str(end_ms),
             "userId": user_id},
        )

    def _events_page(self, user_id, start_ms, end_ms, page, page_size):
        return self._request(
            "/api/dashboard/get-filtered-usage-events", "POST",
            {"teamId": 0, "startDate": str(start_ms), "endDate": str(end_ms),
             "userId": user_id, "page": page, "pageSize": page_size},
        )

    def current_period_usage(self):
        return self._request("/api/dashboard/get-current-period-usage", "POST", {})

    def usage_summary(self):
        return self._request("/api/usage-summary")

    def all_events(self, user_id, start_ms, end_ms, page_size=1000, progress=None):
        """Fetch every usage event in the window by paginating.

        Returns ``(events, total_reported)``. ``progress(fetched, total)`` is
        called after each page if provided.
        """
        first = self._events_page(user_id, start_ms, end_ms, 1, page_size)
        total = int(first.get("totalUsageEventsCount", 0) or 0)
        events = list(first.get("usageEventsDisplay", []))
        if progress:
            progress(len(events), total)
        page = 2
        while len(events) < total and page <= 1000:  # 1000-page safety cap
            chunk = self._events_page(user_id, start_ms, end_ms, page, page_size)
            rows = chunk.get("usageEventsDisplay", [])
            if not rows:
                break
            events.extend(rows)
            if progress:
                progress(len(events), total)
            page += 1
        return events, total
