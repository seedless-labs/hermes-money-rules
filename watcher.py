"""the watcher: a background thread that checks your wallet every 30s and runs the rules you approved.

it only ever spends through send_pay, which is bounded twice: by the on-chain cap you signed (the token program
enforces it, not us) and by a daily cap kept here. anything over the daily cap waits for /money approve.
"""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from typing import Callable, Optional

try:
    from . import rules as R
    from .solana_tx import (DEFAULT_MAX_ACCOUNT_FEE, DEFAULT_MAX_FEE, Client, MaybeSent, MoneyError, pubkey, send_pay,
                            usd, pay_link, usdc_account)
    from .store import Store
except ImportError:  # run as plain modules (tests)
    import rules as R  # type: ignore
    from solana_tx import (DEFAULT_MAX_ACCOUNT_FEE, DEFAULT_MAX_FEE, Client, MaybeSent, MoneyError, pubkey, send_pay,  # type: ignore
                           usd, pay_link, usdc_account)
    from store import Store  # type: ignore

try:
    import fcntl
except ImportError:  # windows: the atomic claims in the store still make each rule pay once
    fcntl = None  # type: ignore

DEFAULT_DAILY_CAP = 100_000_000  # $100 a day unless you set another with /money cap


def short(a: str) -> str:
    return f"{a[:4]}…{a[-4:]}"


def tx_link(sig: str) -> str:
    return f"https://solscan.io/tx/{sig}"



@contextmanager
def only_one(folder):
    """an exclusive lock on watcher.lock in the data dir. yields false when another hermes process holds it."""
    if fcntl is None:
        yield True
        return
    with open(folder / "watcher.lock", "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


class Money:
    """the one place money moves. rules, money_pay and /money approve all come through here."""

    def __init__(self, store: Store, client: Client, notify: Callable[[str], None],
                 max_fee: int = DEFAULT_MAX_FEE, max_account_fee: int = DEFAULT_MAX_ACCOUNT_FEE):
        self.store, self.client, self.notify = store, client, notify
        self.max_fee, self.max_account_fee = int(max_fee), int(max_account_fee)
        self.lock = threading.Lock()

    def owner(self) -> Optional[str]:
        return self.store.get("owner")

    def daily_cap(self) -> int:
        return int(self.store.get("daily_cap", DEFAULT_DAILY_CAP))

    def name(self, addr: str) -> str:
        p = self.store.payee(addr)
        return f"{p['label']} ({short(addr)})" if p and p.get("label") else addr  # not saved: show all of it

    def pay_now(self, payments: list[tuple[str, int]], memo: str = "", why: str = "", force: bool = False,
                pid: Optional[int] = None) -> dict:
        """pay or hold. returns {'paid': sig, 'fee'} or {'held': [ids]}. force skips the daily cap (a human said yes).
        pid is the held payment this sends, if there is one."""
        owner = self.owner()
        if not owner:
            raise MoneyError("no wallet connected yet. run /money connect <cap>")
        total = sum(m for _, m in payments)
        new = {t for t, _ in payments if not self.client.exists(usdc_account(pubkey(t)))}
        ceiling = self.max_fee + len(new) * self.max_account_fee  # the most this run may pay the relay
        with self.lock:
            day = self.store.today()
            # the fee counts toward the daily cap: reserve the amount plus the fee ceiling, settle to the real fee after
            if not self.store.add_spent(total + ceiling, None if force else self.daily_cap()):
                ids = [pid] if pid else [self.store.hold(to, amt, memo, why or "over today's limit")
                                         for to, amt in payments]
                self.notify(f"holding {usd(total)} ({why or 'over your daily limit'}). "
                            + " ".join(f"/money approve p{i}" for i in ids) + " to send it")
                return {"held": ids}
            if pid:  # so /money unpaid can give back what this reserved
                self.store.put(f"reserved_p{pid}", [day, total + ceiling])
            try:
                r = send_pay(self.client, self.store.helper(), pubkey(owner), [(pubkey(t), m) for t, m in payments],
                             memo or None, max_fee=ceiling)
            except MaybeSent:  # it may be on chain: keep it counted
                raise
            except Exception:  # nothing went out. an interrupt is not caught, so it stays counted too
                self.store.add_spent(-(total + ceiling), day=day)
                raise
            try:
                self.store.add_spent(int(r["fee"]) - ceiling, day=day)
                what = ", ".join(f"{usd(m)} to {self.name(t)}" for t, m in payments)
                self.store.log(f"paid {what}" + (f" ({why})" if why else ""), r["signature"])
                self.store.bump("paid_since_tick", total + int(r["fee"]))
                self.notify(f"paid {what}. fee {usd(r['fee'])}. {tx_link(r['signature'])}")
            except Exception as e:  # already sent: never let this look like a payment that failed
                raise MaybeSent(f"the relay sent this payment but it couldn't be recorded here ({e}). "
                                f"{tx_link(r['signature'])}") from e
            return {"paid": r["signature"], "fee": r["fee"]}


class Watcher:
    def __init__(self, money: Money, interval: float = 30):
        self.m, self.store, self.client = money, money.store, money.client
        self.interval = interval
        self.skipped: set = set()  # rules whose skip is already logged
        self.stop_ev = threading.Event()
        self.thread: Optional[threading.Thread] = None
        self.fails = 0

    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        self.stop_ev.clear()
        self.thread = threading.Thread(target=self._loop, name="money-rules-watcher", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_ev.set()

    def _loop(self) -> None:
        while not self.stop_ev.is_set():
            try:
                self.tick()
                self.fails = 0
            except Exception as e:  # keep watching; tell the user once if it keeps failing
                self.fails += 1
                if self.fails == 5:
                    self.m.notify(f"money rules can't reach solana right now ({e}). still trying.")
            self.stop_ev.wait(min(300, self.interval * (2 ** min(self.fails, 4))))

    # ---- one pass ----

    def tick(self, now: Optional[float] = None) -> None:
        """one pass. every hermes process that loads the plugin runs a watcher on the same money.db, so only the
        one holding watcher.lock works; the rest skip this tick."""
        with only_one(self.store.dir) as mine:
            if mine:
                self._tick(time.time() if now is None else now)

    def _tick(self, now: float) -> None:
        helper = str(self.store.helper().pubkey())
        owner = self.m.owner()
        if not owner:
            found = self.client.find_connect(pubkey(helper))
            if not found:
                return
            self.store.put("owner", found)
            owner = found
            acct = self.client.account(pubkey(owner))
            self.store.put("last_balance", acct["balance"])
            self.store.put("connected", True)
            self.m.notify(f"connected to {short(owner)}. hermes can spend up to {usd(acct['allowance'])} of your usdc "
                          "under rules you approve. /money rules to see them.")
            return
        acct = self.client.account(pubkey(owner))
        live = acct["delegate"] == helper and acct["allowance"] > 0
        if not live:
            if self.store.get("connected", False):
                self.store.put("connected", False)
                self.m.notify("hermes can't pay from your wallet anymore (revoked or cap used up). "
                              "rules are paused until you run /money connect <cap>.")
        else:
            self.store.put("connected", True)

        bal = acct["balance"]
        last, paid = self.store.take_tick(bal)
        incoming = max(0, bal - (last - paid)) if last is not None else 0

        self._requests(acct, now)
        if not live:
            return
        for rule in self.store.rules(enabled_only=True):
            try:
                self._rule(rule, bal, incoming, now)
            except Exception as e:  # one bad rule never stops the others
                why = str(e) if isinstance(e, MoneyError) else f"{type(e).__name__}: {e}"
                self.m.notify(f"rule r{rule['id']} didn't run: {why}")
                self.store.log(f"rule r{rule['id']} failed: {why}")

    def _rule(self, rule: dict, bal: int, incoming: int, now: float) -> None:
        k, s = rule["kind"], rule["spec"]
        fire = latch = False
        if k == "time":
            nr = rule.get("next_run")
            if nr is None:
                nr = R.next_run(s, now)
                if not self.store.claim_rule(rule["id"], "next_run", None, nr):
                    return
            if now >= nr:  # claim the run: only the process that moves next_run forward pays
                fire = self.store.claim_rule(rule["id"], "next_run", nr, R.next_run(s, now, after_run=True))
        elif k == "incoming":
            fire = incoming > 0 and incoming >= s.get("min", 0)
        else:
            over = bal > s["amount"] if k == "above" else bal < s["amount"]
            if over and not rule["latched"]:
                fire = latch = self.store.claim_rule(rule["id"], "latched", 0, 1)  # the claim picks one process
            elif not over and rule["latched"]:
                self.store.claim_rule(rule["id"], "latched", 1, 0)
            if not over:
                self.skipped.discard(rule["id"])
        if not fire:
            return
        try:
            p = R.plan(rule, bal, incoming)
        except BaseException:
            if latch:  # no plan, so nothing was sent: give the latch back so a later tick tries again
                self.store.claim_rule(rule["id"], "latched", 1, 0)
            raise
        if "alert" in p:
            self.m.notify(f"r{rule['id']}: {p['alert']}")
            self.store.log(f"rule r{rule['id']} alert")
        elif "skip" in p:
            if latch:  # a skipped sweep is not a run: stay unlatched and try again next tick
                self.store.claim_rule(rule["id"], "latched", 1, 0)
                if rule["id"] in self.skipped:
                    return
                self.skipped.add(rule["id"])
            self.store.log(f"rule r{rule['id']} skipped: {p['skip']}")
            return
        self.skipped.discard(rule["id"])
        if "pay" in p:  # a send that fails stays latched: it may have landed, so it is never retried blind
            self.m.pay_now(p["pay"], p.get("memo", ""), why=f"rule r{rule['id']}")

    def _requests(self, acct: dict, now: float) -> None:
        owner = self.m.owner()
        for q in self.store.requests("open"):
            sig = self.client.reference_paid(pubkey(q["reference"]), acct["ata"], q["amount"])
            if sig:
                self.store.set_request(q["reference"], status="paid", sig=sig)
                self.store.log(f"request paid: {usd(q['amount'])} {q['label'] or ''}".strip(), sig)
                self.m.notify(f"{q['label'] or 'your request'} paid you {usd(q['amount'])}. {tx_link(sig)}")
            elif q["every_s"] and now - (q["last_remind"] or 0) >= q["every_s"]:
                self.store.set_request(q["reference"], last_remind=now)
                link = pay_link(owner, q["amount"], q["reference"], q["label"] or "", q["memo"] or "")
                self.m.notify(f"still waiting on {usd(q['amount'])} from {q['label'] or 'them'}. "
                              f"send them this again: {link}")
