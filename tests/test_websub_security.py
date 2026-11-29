"""Security tests for the WebSub hardening in bot.py (branch fix/websub-signature).

Covers the three fixes:
  1. unsigned / malformed-signature notifications are discarded (previously bypassed)
  2. no published default secret
  3. subscription verification only answers for our own channel topic

Run: python3 -m pytest -v
"""
import hashlib
import hmac
import importlib
import os
import sys

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot as botmod  # noqa: E402

CHANNEL = "UCabcdefghijklmnopqrstuv"
TOPIC = f"https://www.youtube.com/xml/feeds/videos.xml?channel_id={CHANNEL}"
FEED = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015">
  <entry><yt:videoId>abcdefghijk</yt:videoId><title>t</title>
  <author><name>n</name></author></entry>
</feed>"""


def sig(secret: str, body: bytes, algo: str = "sha1") -> str:
    return hmac.new(secret.encode(), body, getattr(hashlib, algo)).hexdigest()


class FakeBot:
    """Only the attributes the webhook handlers actually touch."""

    resolved_channel_id = CHANNEL
    client = None

    def __init__(self):
        self._websub_active = False
        self.processed = []

    async def _process_feed(self, body):
        self.processed.append(body)

    _websub_verify = botmod.AlertBot._websub_verify
    _websub_notify = botmod.AlertBot._websub_notify
    # accessed on the class, a staticmethod degrades to a plain function; re-wrap it
    # so assigning it here doesn't turn it back into a bound instance method
    _valid_websub_signature = staticmethod(botmod.AlertBot._valid_websub_signature)
    _websub_topic = botmod.AlertBot._websub_topic


@pytest.fixture
def secret(monkeypatch):
    monkeypatch.setattr(botmod, "WEBSUB_SECRET", "unit-test-secret")
    return "unit-test-secret"


@pytest.fixture
async def client(secret):
    fake = FakeBot()
    app = web.Application()
    app.router.add_get("/webhook", fake._websub_verify)
    app.router.add_post("/webhook", fake._websub_notify)
    cli = TestClient(TestServer(app))
    await cli.start_server()
    fake.client = cli
    yield fake
    await cli.close()


async def post(fake, body=FEED, headers=None):
    async with fake.client.post("/webhook", data=body, headers=headers or {}) as r:
        return r.status


async def get(fake, params):
    async with fake.client.get("/webhook", params=params) as r:
        return r.status, await r.text()


# ── 1) notification signature ──

async def test_missing_signature_is_discarded(client):
    assert await post(client) == 200          # WebSub: always 2xx
    assert client.processed == []             # but never processed


async def test_sha1_signature_processed(client, secret):
    assert await post(client, headers={"X-Hub-Signature": "sha1=" + sig(secret, FEED)}) == 200
    assert client.processed == [FEED]


async def test_sha256_signature_processed(client, secret):
    h = "sha256=" + sig(secret, FEED, "sha256")
    assert await post(client, headers={"X-Hub-Signature": h}) == 200
    assert client.processed == [FEED]


async def test_wrong_secret_discarded(client, secret):
    assert await post(client, headers={"X-Hub-Signature": "sha1=" + sig("nope", FEED)}) == 200
    assert client.processed == []


async def test_tampered_body_discarded(client, secret):
    h = "sha1=" + sig(secret, FEED)
    assert await post(client, body=FEED + b"<!--x-->", headers={"X-Hub-Signature": h}) == 200
    assert client.processed == []


async def test_digest_without_algo_prefix_discarded(client, secret):
    assert await post(client, headers={"X-Hub-Signature": sig(secret, FEED)}) == 200
    assert client.processed == []


async def test_unknown_algo_discarded(client, secret):
    # md5 is not in the accepted set even if the digest matches
    h = "md5=" + hmac.new(secret.encode(), FEED, hashlib.md5).hexdigest()
    assert await post(client, headers={"X-Hub-Signature": h}) == 200
    assert client.processed == []


async def test_empty_signature_discarded(client):
    assert await post(client, headers={"X-Hub-Signature": ""}) == 200
    assert client.processed == []


# ── 3) verification endpoint ──

async def test_verify_own_topic_ok(client):
    status, text = await get(client, {"hub.mode": "subscribe", "hub.challenge": "c1", "hub.topic": TOPIC})
    assert (status, text) == (200, "c1")
    assert client._websub_active is True


async def test_verify_foreign_topic_rejected(client):
    other = "https://www.youtube.com/xml/feeds/videos.xml?channel_id=UCsomeoneelse00000000"
    status, _ = await get(client, {"hub.mode": "subscribe", "hub.challenge": "c", "hub.topic": other})
    assert status == 404
    assert client._websub_active is False


async def test_verify_missing_topic_rejected(client):
    status, _ = await get(client, {"hub.mode": "subscribe", "hub.challenge": "c"})
    assert status == 404
    assert client._websub_active is False


async def test_verify_spoofed_host_rejected(client):
    evil = f"https://youtube.com.evil.tld/xml/feeds/videos.xml?channel_id={CHANNEL}"
    status, _ = await get(client, {"hub.mode": "subscribe", "hub.challenge": "c", "hub.topic": evil})
    assert status == 404


# ── 2) secret handling ──

def test_no_published_default_secret():
    src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bot.py")).read()
    assert "bcalert-secret" not in src
    env_ex = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env.example")).read()
    assert "bcalert-secret" not in env_ex
    assert "WEBSUB_SECRET=\n" in env_ex or env_ex.rstrip().endswith("WEBSUB_SECRET=")


def test_random_secret_when_unset(monkeypatch):
    monkeypatch.delenv("WEBSUB_SECRET", raising=False)
    fresh = importlib.reload(botmod)
    try:
        assert len(fresh.WEBSUB_SECRET) >= 32
        assert fresh.WEBSUB_SECRET != "bcalert-secret"
    finally:
        monkeypatch.undo()
        importlib.reload(botmod)


def test_secret_honoured_when_set(monkeypatch):
    monkeypatch.setenv("WEBSUB_SECRET", "pinned-secret")
    fresh = importlib.reload(botmod)
    try:
        assert fresh.WEBSUB_SECRET == "pinned-secret"
    finally:
        monkeypatch.undo()
        importlib.reload(botmod)
