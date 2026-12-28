"""the ways left to pay twice or lose count after an unconfirmed send: chat payments, limits, midnight, deny, quotes."""
import base64

import pytest
from solders.keypair import Keypair
from solders.signature import Signature
from solders.transaction import VersionedTransaction

import store as S
from test_settle import held, later  # noqa: F401  (held is a fixture)

TO = str(Keypair().pubkey())


@pytest.fixture
def chat(held):  # noqa: F811
    p, c = held
    p.store.allow(TO, 50_000_000, "ada")
    return p, c


def ask(p, amount="5"):
    return p._tool(p.t_pay, {"to": TO, "amount": amount})


def test_chat_payment_that_may_have_gone_out_is_never_sent_twice(chat, monkeypatch):
    p, c = chat
    c.fail = TimeoutError("read timed out")
    assert "/money paid p2" in ask(p)
    c.fail = None
    assert "/money paid p2" in ask(p) and len(c.sent) == 1
    assert ask(p, "6").startswith("paid $6.00") and len(c.sent) == 2  # another amount is another payment
    assert "marked paid" in p.command("paid p2")
    assert ask(p).startswith("paid $5.00") and len(c.sent) == 3


def test_interrupted_chat_payment_is_locked_too(chat):
    p, c = chat
    c.fail = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        ask(p)
    c.fail = None
    assert "/money paid p2" in ask(p) and len(c.sent) == 1


def test_chat_payment_clearly_refused_can_be_asked_again(chat):
    p, c = chat
    c.fail = S_refusal()
    assert "solana refused it" in ask(p) and not p.store.pending(status="sending")
    c.fail = None
    assert ask(p).startswith("paid $5.00") and len(c.sent) == 1


def test_chat_payment_over_the_daily_limit_waits_once(chat):
    p, c = chat
    p.store.put("daily_cap", 1_000_000)
    assert "/money approve p2" in ask(p)
    assert not c.sent and [q["id"] for q in p.store.pending()] == [1, 2]
    assert p.command("approve p2").startswith("sent $5.00") and len(c.sent) == 1


def test_unpaid_gives_the_daily_limit_back(held, monkeypatch):  # noqa: F811
    p, c = held
    c.fail = TimeoutError("read timed out")
    p.command("approve p1")
    c.fail = None
    assert p.store.spent_today() > 25_000_000
    p.store.put("sending_p1", 0)  # ten minutes have passed
    assert "waiting again" in p.command("unpaid p1")
    assert p.store.spent_today() == 0
    p.command("approve p1")
    assert p.store.spent_today() == 25_010_000


def test_refund_after_midnight_leaves_the_new_day_alone(tmp_path, monkeypatch):
    s = S.Store(tmp_path)
    monkeypatch.setattr(S.Store, "today", staticmethod(lambda: "2026-01-01"))
    s.add_spent(20)
    monkeypatch.setattr(S.Store, "today", staticmethod(lambda: "2026-01-02"))
    s.add_spent(7)
    s.add_spent(-20, day="2026-01-01")
    assert s.spent_today() == 7


def test_deny_loses_to_a_send_that_started(held, monkeypatch):  # noqa: F811
    p, c = held
    real = p.store.pending

    def stale(pid=None, status="waiting"):
        q = real(pid, status)
        if pid is not None:
            p.store.claim_pending(pid, "waiting", "sending")  # another process starts sending right after this read
        return q

    monkeypatch.setattr(p.store, "pending", stale)
    assert "nothing was sent" not in p.command("deny p1")
    assert real(1)["status"] == "sending"


def test_a_quote_never_carries_the_helper_signature(held):  # noqa: F811
    p, c = held
    quotes, real = [], c.relay_post

    def spy(wire, dry=False):
        if dry:
            quotes.append(VersionedTransaction.from_bytes(base64.b64decode(wire)))
        return real(wire, dry)

    c.relay_post = spy
    assert p.command("approve p1").startswith("sent $25.00")
    assert quotes and all(s == Signature.default() for q in quotes for s in q.signatures)
    assert any(s != Signature.default() for s in c.sent[0].signatures)


def S_refusal():
    from test_plugin import M
    e = M.MoneyError("solana refused it")
    e.code = 400
    return e
