"""Behavioural RED/GREEN probe for the WebSub signature bypass.

Runs against whatever bot.py sits next to it, so it can be pointed at the OLD code
to prove the vulnerability existed and at the FIXED code to prove it is closed.

  python3 red_unsigned_bypass.py            # probe ./bot.py
  python3 red_unsigned_bypass.py /tmp/old.py  # probe another file

Exit 0 = bypass present (unsigned payload accepted) — a failing security state.
Exit 1 = unsigned payload correctly rejected.
"""
import asyncio
import importlib.util
import os
import sys

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

FEED = b'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><entry/></feed>'
CHANNEL = "UCabcdefghijklmnopqrstuv"


def load(path):
    spec = importlib.util.spec_from_file_location("bot_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["bot_under_test"] = mod
    spec.loader.exec_module(mod)
    return mod


class Fake:
    resolved_channel_id = CHANNEL
    client = None

    def __init__(self):
        self._websub_active = False
        self.processed = []

    async def _process_feed(self, body):
        self.processed.append(body)


async def probe(bot_path):
    mod = load(bot_path)
    fake = Fake()
    bound = []
    for name in ("_websub_verify", "_websub_notify", "_valid_websub_signature", "_websub_topic"):
        fn = getattr(mod.AlertBot, name, None)
        if fn is not None:
            # staticmethod degrades to a plain function on class access; restore it
            if name == "_valid_websub_signature":
                setattr(Fake, name, staticmethod(fn))
            else:
                setattr(Fake, name, fn)
            bound.append(name)

    app = web.Application()
    app.router.add_get("/webhook", fake._websub_verify)
    app.router.add_post("/webhook", fake._websub_notify)
    cli = TestClient(TestServer(app))
    await cli.start_server()
    fake.client = cli

    results = {}

    async with cli.post("/webhook", data=FEED) as r:      # no signature at all
        results["unsigned_status"] = r.status
    await asyncio.sleep(0.15)
    results["unsigned_accepted"] = bool(fake.processed)
    fake.processed.clear()

    # forged digest: right shape, wrong key
    hdr = "sha1=" + "0" * 40
    async with cli.post("/webhook", data=FEED, headers={"X-Hub-Signature": hdr}) as r:
        results["forged_status"] = r.status
    await asyncio.sleep(0.15)
    results["forged_accepted"] = bool(fake.processed)
    fake.processed.clear()

    # verification with a foreign channel topic
    evil = "https://www.youtube.com/xml/feeds/videos.xml?channel_id=UCattacker000000000000"
    async with cli.get("/webhook", params={"hub.mode": "subscribe",
                                           "hub.challenge": "c",
                                           "hub.topic": evil}) as r:
        results["verify_foreign_status"] = r.status
    results["verify_foreign_activated"] = fake._websub_active

    await cli.close()
    return mod, results


def main():
    # Always probe the bot.py that sits next to this repo — no caller-supplied paths.
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bot.py")
    mod, r = asyncio.run(probe(path))
    with open(path, encoding="utf-8") as fh:
        src = fh.read()

    print(f"--- {os.path.basename(path)}")
    print(f"  unsigned POST      : http={r['unsigned_status']}  accepted={r['unsigned_accepted']}")
    print(f"  forged sha1 POST   : http={r['forged_status']}  accepted={r['forged_accepted']}")
    print(f"  verify foreign top.: http={r['verify_foreign_status']} activated={r['verify_foreign_activated']}")
    print(f"  hardcoded secret   : {'bcalert-secret' in src}")

    bad = []
    if r["unsigned_accepted"]:
        bad.append("unsigned notification accepted")
    if r["forged_accepted"]:
        bad.append("forged signature accepted")
    if r["verify_foreign_activated"]:
        bad.append("foreign topic activated WebSub")
    if "bcalert-secret" in src:
        bad.append("published default secret in source")

    if bad:
        print("  VERDICT: VULNERABLE -> " + "; ".join(bad))
        return 0
    print("  VERDICT: hardened")
    return 1


sys.exit(main())
