#!/usr/bin/env python3
"""Render docs/demo.gif with agg using the real CLI and illustrative local data.

Run from a checkout: python3 docs/record_demo.py
Requires agg (https://github.com/asciinema/agg) on PATH. The recorded commands
use no credentials or network. The temporary asciicast is deleted afterward.
Set CURSOR_USAGE_DEMO_FONT_DIR if DejaVu Sans Mono is outside agg's font search path.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
LOCAL_CLI = '''
import json
import sys
from datetime import datetime
from urllib import request

from cursor_usage import api, cli


def no_http(*args, **kwargs):
    raise AssertionError("the demo attempted an HTTP request")


class DemoDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 6, 9, 12, tzinfo=tz)


data = json.load(sys.stdin)
cli.datetime = DemoDateTime
request.urlopen = request.OpenerDirector.open = api.CursorClient._request = no_http
cli.authenticate = lambda verbose=False: (api.CursorClient('demo-user::demo-session'),
                                          {'id': 42, 'email': 'you@example.com'})
api.CursorClient.usage = lambda self, user_id: {'startOfMonth': '2026-06-04T00:00:00Z'}
api.CursorClient.aggregated_usage = lambda self, *args: {'aggregations': data['models']}
api.CursorClient.current_period_usage = lambda self: data['limits']


def events_page(self, user_id, start_ms, end_ms, page, page_size):
    start = (page - 1) * page_size
    events = data['events']
    return {'totalUsageEventsCount': len(events), 'usageEventsDisplay': events[start:start + page_size]}


api.CursorClient._events_page = events_page
raise SystemExit(cli.main())
'''


def day_events(day, count, cents, inputs, outputs):
    start_ms = int(datetime(2026, 6, day, 12, tzinfo=timezone.utc).timestamp() * 1000)
    cents, extra_cents = divmod(cents, count)
    inputs, extra_inputs = divmod(inputs, count)
    outputs, extra_outputs = divmod(outputs, count)
    for index in range(count):
        yield {'timestamp': start_ms + index * 1000, 'tokenUsage': {
            'totalCents': cents + (index < extra_cents),
            'inputTokens': inputs + (index < extra_inputs),
            'outputTokens': outputs + (index < extra_outputs),
        }}


def demo_data():
    model_totals = [
        ('composer-2.5', 46014, 95638983, 13315470, 1700000000, 5000000),
        ('claude-4.6-opus-high', 23371, 786434, 1059451, 400000000, 1200000),
        ('gemini-3.5-flash', 4577, 16097065, 1075904, 250000000, 900000),
        ('gpt-5.4-high', 4365, 4069043, 1041967, 100000000, 500000),
        ('composer-2.5-fast', 4000, 4000000, 1000000, 20000000, 300000),
        ('claude-4.6-sonnet', 3254, 3000000, 900000, 15000000, 250000),
        ('auto', 2000, 2442335, 596276, 7781450, 172520),
    ]
    fields = ('modelIntent', 'totalCents', 'inputTokens', 'outputTokens',
              'cacheReadTokens', 'cacheWriteTokens')
    day_totals = [
        (4, 433, 32446, 38602275, 6080617),
        (5, 368, 25258, 40616543, 6469309),
        (6, 416, 12106, 29686247, 4497010),
        (7, 444, 17771, 17128795, 1942132),
    ]
    return {
        'models': [dict(zip(fields, totals)) for totals in model_totals],
        'events': [event for totals in day_totals for event in day_events(*totals)],
        'limits': {
            'billingCycleEnd': '2026-07-04T00:00:00Z',
            'planUsage': {'autoPercentUsed': 36.7, 'apiPercentUsed': 12.4,
                          'totalSpend': 14680, 'limit': 40000, 'remaining': 25320},
        },
    }


def main():
    agg = shutil.which('agg')
    if not agg:
        raise SystemExit('Install agg from https://github.com/asciinema/agg/releases first.')

    data = json.dumps(demo_data()).encode('utf-8')
    env = {'TZ': 'UTC', 'PYTHONPATH': str(ROOT / 'src'),
           'PYTHONIOENCODING': 'utf-8', 'PYTHONUNBUFFERED': '1'}
    if os.name == 'nt':
        env['SYSTEMROOT'] = os.environ['SYSTEMROOT']

    events = []
    elapsed = 0.0

    def emit(text, delay=0.0):
        nonlocal elapsed
        elapsed += delay
        events.append([round(elapsed, 3), 'o', text.replace('\n', '\r\n')])

    def page():
        emit('\x1b[2J\x1b[H\x1b[?25l'
             '\x1b[1;36mcursor-usage | Cursor usage and cycle limits\x1b[0m\n'
             '\x1b[90mIllustrative data | no network\x1b[0m\n\n')

    def record(args, expected=0, show_exit=False):
        command = ' '.join(['cursor-usage', *args])
        if show_exit:
            command += '; echo "exit: $?"'
        emit('\x1b[32m$ \x1b[0m')
        for char in command:
            emit(char, 0.035)
        emit('\n', 0.2)
        result = subprocess.run([sys.executable, '-c', LOCAL_CLI, *args], input=data,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                cwd=ROOT, env=env, timeout=15)
        output = result.stdout.decode('utf-8')
        if result.returncode != expected or 'cursor-usage:' in output:
            raise RuntimeError(f'{command} failed:\n{output}')
        emit(output, 0.15)
        if show_exit:
            emit(f'exit: {result.returncode}\n')

    page()
    record([])
    elapsed += 4
    page()
    record(['--by-day'])
    elapsed += 6
    page()
    record(['--warn', '30'], expected=1, show_exit=True)
    elapsed += 4
    page()
    record(['--format', 'short'])

    with tempfile.TemporaryDirectory(prefix='cursor-usage-demo-', dir=ROOT / 'docs') as directory:
        cast = Path(directory) / 'demo.cast'
        gif = Path(directory) / 'demo.gif'
        with cast.open('w', encoding='utf-8') as stream:
            stream.write(json.dumps({'version': 2, 'width': 96, 'height': 41,
                                     'title': 'cursor-usage demo'}) + '\n')
            for event in events:
                stream.write(json.dumps(event) + '\n')
        font_dir = os.environ.get('CURSOR_USAGE_DEMO_FONT_DIR')
        font_args = ['--font-dir', font_dir] if font_dir else []
        subprocess.run([agg, *font_args, '--theme', 'github-dark', '--font-size', '17',
                        '--font-family', 'DejaVu Sans Mono', '--idle-time-limit', '8',
                        '--last-frame-duration', '5', str(cast), str(gif)], check=True)
        gif.replace(ROOT / 'docs/demo.gif')
    print('Regenerated docs/demo.gif')


if __name__ == '__main__':
    main()
