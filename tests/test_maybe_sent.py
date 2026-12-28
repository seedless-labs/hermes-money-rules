"""a send can fail after the payment went out. only a clear refusal gives the daily limit back. no network: urlopen is faked."""
import http.client
import io
import json
import urllib.error

import pytest
from solders.keypair import Keypair

import solana_tx as T
import watcher as W
from fakes import FakeClient
from store import Store

TO = str(Keypair().pubkey())
PAY = 20_000_000


class Body(io.BytesIO):
    status = 200


class BrokenBody(Body):
    def __init__(self, err):
        super().__init__()
        self.err = err

    def read(self, *a):
        raise self.err


def status(code, body):
    return urllib.error.HTTPError("http://relay", code, "x", {}, body)


class WireClient(FakeClient):
    """the fake chain for reads and quotes, the real http code for the real send."""
    base, timeout = "http://relay.invalid", 1
    _post, _open = T.Client._post, T.Client._open

    def relay_post(self, wire, dry=False):
        return super().relay_post(wire, True) if dry else T.Client.relay_post(self, wire)


def run(tmp_path, monkeypatch, answer):
    store = Store(tmp_path)
    c = WireClient(str(store.helper().pubkey()), str(Keypair().pubkey()))
    store.put("owner", c.owner)
    posts = []

    def urlopen(req, timeout=None):
        posts.append(req)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(T.urllib.request, "urlopen", urlopen)
    with pytest.raises(BaseException) as e:
        W.Money(store, c, lambda s: None).pay_now([(TO, PAY)])
    return store.spent_today(), e.value, len(posts)


@pytest.mark.parametrize("answer", [
    lambda: TimeoutError("read timed out"),
    lambda: ConnectionResetError("reset"),
    lambda: http.client.BadStatusLine("junk"),
    lambda: BrokenBody(http.client.IncompleteRead(b"")),
    lambda: Body(b"<html>"),                              # 200, not json
    lambda: Body(b"{}"),                                  # 200, no signature
    lambda: Body(b"[]"),                                  # 200, not an object
    lambda: status(502, Body(b'{"error": "relay is busy, try again"}')),  # what relay.ts says when its send times out
    lambda: status(502, Body(b'{"error": "expired"}')),   # must not trigger the resend
    lambda: status(504, Body(b"<html>")),
    lambda: status(500, Body(b"[]")),
    lambda: status(502, BrokenBody(TimeoutError("body"))),
], ids=["timeout", "reset", "bad-status-line", "cut-body", "not-json", "no-signature", "not-object", "502",
        "502-expired", "504-html", "500-list", "502-body-timeout"])
def test_unknown_outcome_keeps_the_limit_reserved(tmp_path, monkeypatch, answer):
    spent, err, posts = run(tmp_path, monkeypatch, answer())
    assert spent == PAY + T.DEFAULT_MAX_FEE
    assert posts == 1  # never sent twice
    assert isinstance(err, T.MoneyError) and "may have gone out" in str(err)


def test_interrupt_keeps_the_limit_reserved(tmp_path, monkeypatch):
    spent, err, _ = run(tmp_path, monkeypatch, KeyboardInterrupt())
    assert spent == PAY + T.DEFAULT_MAX_FEE and isinstance(err, KeyboardInterrupt)


@pytest.mark.parametrize("code", [400, 402, 403, 413, 429])
def test_clear_refusal_gives_the_limit_back(tmp_path, monkeypatch, code):
    spent, err, _ = run(tmp_path, monkeypatch, status(code, Body(json.dumps({"error": "refused"}).encode())))
    assert spent == 0 and str(err) == "refused"
