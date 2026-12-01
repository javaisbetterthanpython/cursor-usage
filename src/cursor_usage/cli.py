"""Command-line entry point for cursor-usage."""

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone

from . import __version__
from .api import CursorClient
from .auth import SessionNotFound, resolve_cookie_value
from .report import (render_by_day, render_limits, render_short, render_summary,
                     warning_reached, write_csv)


def _ms(dt):
    return int(dt.timestamp() * 1000)


def _parse_date(s):
    try:
        return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a date as YYYY-MM-DD") from None


def _parse_month(s):
    try:
        y, m = (int(part) for part in s.split("-"))
        return datetime(y, m, 1, tzinfo=timezone.utc)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a month as YYYY-MM") from None


def _resolve_window(args, client, user_id):
    """Return (start_ms, end_ms, start_label, end_label)."""
    now = datetime.now(timezone.utc)
    end = args.end + timedelta(days=1) if args.end else now
    if args.start:
        start = args.start
    elif args.days:
        start = now - timedelta(days=args.days)
    elif args.month:
        start = args.month
        if not args.end and (start.year, start.month) < (now.year, now.month):
            y, m = start.year, start.month
            nm = datetime(y + (m == 12), (m % 12) + 1, 1, tzinfo=timezone.utc)
            end = min(now, nm)
    else:
        # default: current billing month, per /api/usage startOfMonth
        som = client.usage(user_id).get("startOfMonth")
        try:
            start = (datetime.fromisoformat(som.replace("Z", "+00:00"))
                     if som else now.replace(day=1, hour=0, minute=0, second=0, microsecond=0))
        except (ValueError, AttributeError):
            raise RuntimeError("invalid billing window start from Cursor") from None
    return _ms(start), _ms(end), start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")


def _fetch_limits(client, usable=bool):
    """Return cycle-limits payload; primary endpoint first, then fallback."""
    last_err = None
    for fn in (client.current_period_usage, client.usage_summary):
        try:
            payload = fn()
            if isinstance(payload, dict) and usable(payload):
                return payload
        except (RuntimeError, OSError, ValueError) as exc:
            last_err = exc
    if last_err is not None:
        raise last_err
    raise RuntimeError("cycle limits are unavailable")


def _report_events(args, client, user_id, start_ms, end_ms, meta):
    progress_started = False

    def progress(fetched, total):
        nonlocal progress_started
        if total:
            sys.stderr.write("\r[events] %d/%d" % (fetched, total))
            sys.stderr.flush()
            progress_started = True

    try:
        events, _ = client.all_events(user_id, start_ms, end_ms,
                                      page_size=args.page_size, progress=progress)
    finally:
        if progress_started:
            sys.stderr.write("\n")
    if args.by_day:
        print()
        print(render_by_day(events, meta))
    if args.csv:
        n = write_csv(events, args.csv)
        print("\nWrote %d events to %s" % (n, args.csv))


def build_parser():
    p = argparse.ArgumentParser(
        prog="cursor-usage",
        description="Show Cursor (cursor.com) usage, spend and per-event logs "
                    "for the locally signed-in account.",
    )
    p.add_argument("--by-day", action="store_true",
                   help="break usage down by calendar day (fetches per-event data)")
    p.add_argument("--csv", metavar="FILE",
                   help="write the per-event log to FILE as CSV")
    p.add_argument("--json", action="store_const", dest="format", const="json",
                   help="print the raw aggregated-usage JSON (alias for --format json)")
    p.add_argument("--limits-json", action="store_true",
                   help="print the raw cycle-limits JSON and exit")
    p.add_argument("--warn", type=int, nargs="?", const=70, metavar="N",
                   help="exit 1 when either cycle limit is at or above N%% (default 70)")
    p.add_argument("--format", choices=("plain", "json", "short"), default="plain",
                   help="output format (default: plain)")
    g = p.add_argument_group("time window (default: current billing month)")
    g.add_argument("--start", type=_parse_date, metavar="YYYY-MM-DD", help="window start (inclusive)")
    g.add_argument("--end", type=_parse_date, metavar="YYYY-MM-DD", help="window end (inclusive)")
    g.add_argument("--days", type=int, metavar="N", help="last N days")
    g.add_argument("--month", type=_parse_month, metavar="YYYY-MM", help="a specific calendar month")
    p.add_argument("--page-size", type=int, default=1000,
                   help="events per API page when paginating (default: 1000)")
    p.add_argument("-v", "--verbose", action="store_true",
                   help="log the credential source to stderr")
    p.add_argument("-V", "--version", action="version",
                   version="cursor-usage %s" % __version__)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        client = CursorClient(resolve_cookie_value(verbose=args.verbose))
        limits = None
        limit_error = None
        warn = args.warn is not None
        if args.limits_json:
            limits = _fetch_limits(client, usable=render_short if warn else bool)
            print(json.dumps(limits, indent=2))
        elif args.format == "short":
            limits = _fetch_limits(client, usable=render_short)
            print(render_short(limits))
        else:
            me = client.me()
            user_id = me.get("id")
            if not user_id:
                raise SessionNotFound("Cursor session is invalid or expired; sign in to Cursor again")
            start_ms, end_ms, start_label, end_label = _resolve_window(args, client, user_id)
            meta = {"email": me.get("email", "unknown"), "start": start_label, "end": end_label}
            agg = client.aggregated_usage(user_id, start_ms, end_ms)

            if args.format == "json":
                print(json.dumps(agg, indent=2))
            else:
                print(render_summary(agg, meta))
                try:
                    limits = _fetch_limits(client, usable=render_short if warn else render_limits)
                except (RuntimeError, OSError, ValueError) as exc:
                    limit_error = exc
                section = render_limits(limits)
                if section:
                    print()
                    print(section)
                elif args.verbose and not warn:
                    print(f"limits: unavailable ({limit_error})", file=sys.stderr)

                # The daily view and CSV share one paginated event fetch.
                if args.by_day or args.csv:
                    _report_events(args, client, user_id, start_ms, end_ms, meta)

        if warn:
            if limit_error is not None:
                raise limit_error
            if limits is None:
                limits = _fetch_limits(client, usable=render_short)
            return int(warning_reached(limits, args.warn))
    except SessionNotFound as exc:
        print(f"cursor-usage: {exc}", file=sys.stderr)
        return 2
    except (RuntimeError, OSError, ValueError, TypeError, AttributeError, OverflowError) as exc:
        print("cursor-usage: " + " ".join(str(exc).splitlines()), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
