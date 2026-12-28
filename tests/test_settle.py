"""a held payment that may have gone out can't be approved again until the user says what happened to it."""
import time

import pytest
from solders.keypair import Keypair

from fakes import FakeClient
from store import Store
from test_plugin import M


class Flaky(FakeClient):
    """sends for real (in the fake chain), then fails the way `fail` says. a refusal sends nothing."""
    fail = None

    def relay_post(self, wire, dry=False):
        if dry or self.fail is None:
            return super().relay_post(wire, dry)
        if getattr(self.fail, "code", None) is None:
            super().relay_post(wire)
        raise self.fail


@pytest.fixture
def held(tmp_path):
    store = Store(tmp_path)
    c = Flaky(str(store.helper().pubkey()), str(Keypair().pubkey()))
    p = M.Plugin(None, store, c)
    p.watcher.tick()
    p._tool(p.t_pay, {"to": str(Keypair().pubkey()), "amount": "25"})
    return p, c


def later(monkeypatch, seconds=3600):
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + seconds)


def lost_reply(p, c):
    c.fail = TimeoutError("read timed out")
    out = p.command("approve p1")
    c.fail = None
    return out


def test_maybe_sent_is_never_sent_twice(held):
    p, c = held
    out = lost_reply(p, c)
    assert "/money paid p1" in out and "/money unpaid p1" in out
    out = p.command("approve p1")
    assert len(c.sent) == 1 and "/money paid p1" in out
    assert "/money paid p1" in p.command("deny p1") and p.store.pending(1)["status"] == "sending"
    assert "/money unpaid p1" in p.rules_text() and "waiting for you: 1" in p.status()


def test_mark_paid_closes_it(held, monkeypatch):
    p, c = held
    lost_reply(p, c)
    assert "marked paid" in p.command("paid p1")
    assert p.store.pending(1)["status"] == "paid" and "$25.00" in p.history_text()
    later(monkeypatch)
    for cmd in ("approve", "unpaid", "paid"):
        p.command(f"{cmd} p1")
    assert len(c.sent) == 1 and p.store.pending(1)["status"] == "paid"
    assert "p1" not in p.rules_text()


def test_unpaid_puts_it_back_but_not_while_it_can_still_land(held, monkeypatch):
    p, c = held
    lost_reply(p, c)
    assert "too soon" in p.command("unpaid p1")
    p.command("approve p1")
    assert len(c.sent) == 1
    later(monkeypatch)
    assert "/money approve p1" in p.command("unpaid p1")
    assert p.store.pending(1)["status"] == "waiting"
    assert p.command("approve p1").startswith("sent $25.00") and len(c.sent) == 2


def test_only_an_unsettled_payment_can_be_settled(held):
    p, c = held
    for cmd in ("paid p1", "unpaid p1", "paid p9", "unpaid p9"):
        assert "nothing to settle" in p.command(cmd)
    assert p.store.pending(1)["status"] == "waiting"


def test_interrupt_is_not_put_back(held):
    p, c = held
    c.fail = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        p.command("approve p1")
    c.fail = None
    p.command("approve p1")
    assert len(c.sent) == 1


@pytest.mark.parametrize("step", ["add_spent", "log", "bump"])
def test_a_failure_after_the_send_is_not_put_back(held, monkeypatch, step):
    p, c = held
    real = getattr(p.store, step)

    def locked(*a, **k):
        if c.sent:
            raise RuntimeError("database is locked")
        return real(*a, **k)

    with monkeypatch.context() as m:
        m.setattr(p.store, step, locked)
        assert "/money paid p1" in p.command("approve p1")
    p.command("approve p1")
    assert len(c.sent) == 1


def test_clear_refusal_goes_back_to_waiting(held):
    p, c = held
    c.fail = M.MoneyError("solana refused it")
    c.fail.code = 400
    assert "solana refused it" in p.command("approve p1")
    c.fail = None
    assert p.command("approve p1").startswith("sent $25.00") and len(c.sent) == 1
