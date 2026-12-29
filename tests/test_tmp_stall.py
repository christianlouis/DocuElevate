# ruff: noqa: B023, S311
"""TEMPORARY, removed before this branch is merged: load a real page until a request stalls (#2047)."""

import random
import time

import pytest

from app.config import settings
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import signed_in

READY = """()=>{const n=performance.getEntriesByType('resource').map(e=>e.name);
return n.some(x=>x.endsWith('/api/integrations/'))&&n.some(x=>x.includes('unread-count'))}"""


@pytest.mark.parametrize("routed", [True, False])
@pytest.mark.parametrize("n", range(16))
def test_stall(client, db_session, monkeypatch, caplog, n, routed):
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    real, cache, loads, stalls = client.request, {}, 0, []

    def request(method, url, **options):
        if method != "GET":
            return real(method, url, **options)
        if url not in cache:
            cache[url] = real(method, url, **options)
        return cache[url]

    monkeypatch.setattr(client, "request", request)
    with launch_browser() as browser, signed_in(client, "alice", interface="classic"), live_app(client) as address:
        end = time.time() + 75
        while time.time() < end:
            context = browser.new_context(base_url=address, locale="en-US")
            page, asked, sent = context.new_page(), [], []
            if routed:
                page.route(lambda url: (asked.append(url), not url.startswith(address))[1], lambda route: route.abort())
            page.on("request", lambda request: sent.append(request.url))
            for turn in range(8):
                loads += 1
                for seen in (asked, sent, caplog):
                    seen.clear()
                page.goto("/integrations") if turn == 0 else page.reload(wait_until="commit")
                try:
                    page.wait_for_function(READY, timeout=10_000)
                except Exception:
                    stalls.append((turn, asked[:], sent[:], [m for m in caplog.messages if "onnection" in m]))
                page.wait_for_timeout(random.random() * random.choice([5, 100, 700, 2000]))
            context.close()
    assert not stalls, f"STALL {len(stalls)} of {loads} loads, Chrome {browser.version}: {stalls[:2]}"
    print(f"LOADS {loads} routed={routed}")
