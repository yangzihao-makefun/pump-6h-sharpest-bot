#!/usr/bin/env python3
"""Sharpest-bot variant for the pump.fun six-hour paper sprint.

Protocol: one JSON object per line on stdin -- a hello, then a
batch per slot, then done; every batch gets exactly one reply line
with that slot's orders.

This variant trades smaller and pickier than a plain momentum bot:
it demands broader distinct-buyer breadth, caps entries to curves
that have risen enough to prove demand but not so far that the
exit is crowded, trails winners instead of a fixed take-profit,
and cuts losers faster. Cash is a position too: in a six-hour
replay, finishing above holding cash matters more than activity,
so late relaxation only opens the gate a crack.
Revised: peak-price trailing replaces the fixed take-profit, and
the candidate score weights distinct buyers over raw buy volume.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000
WINDOW_SLOTS = 120
MIN_TRADES = 10
MIN_BUYERS = 7
BUY_SELL_RATIO = 2.8
MIN_RISE = 1.25
MAX_RISE = 2.4
MIN_REAL_SOL = 5.0
MAX_REAL_SOL = 55.0
CLIP_SOL = 0.25
RESERVE_BPS = 80
TRAIL_ARM = 1.30        # start trailing once up 30%
TRAIL_GIVEBACK = 0.88   # exit if price falls to 88% of the peak
STOP_LOSS = 0.80
TIME_STOP_SLOTS = 800
MAX_POSITIONS = 4
RELAX_AFTER_SEQ = 30000


class Mint:
    __slots__ = ("trades", "price", "real_sol", "complete", "first_price")

    def __init__(self):
        self.trades = deque()
        self.price = 0.0
        self.real_sol = 0.0
        self.complete = False
        self.first_price = 0.0


def price_of(virtual_sol, virtual_token):
    return virtual_sol / virtual_token if virtual_token > 0 else 0.0


class Bot:
    def __init__(self):
        self.mints = {}
        self.entry_price = {}
        self.entry_slot = {}
        self.peak_price = {}
        self.pending_buy = set()
        self.pending_sell = set()
        self.traded = set()
        self.counter = 0

    def client_id(self, tag):
        self.counter += 1
        return f"{tag}-{self.counter}"

    def observe(self, batch):
        slot = batch["slot"]
        for ev in batch.get("events", []):
            mint = ev.get("mint")
            if not mint:
                continue
            state = self.mints.setdefault(mint, Mint())
            if ev.get("event") == "CompleteEvent":
                state.complete = True
                continue
            if ev.get("event") != "TradeEvent":
                continue
            sol = int(ev["sol_amount"]) / LAMPORTS
            state.trades.append((slot, bool(ev["is_buy"]), sol,
                                 ev.get("user", "")))
            state.price = price_of(int(ev["virtual_sol_reserves"]),
                                   int(ev["virtual_token_reserves"]))
            state.real_sol = int(ev["real_sol_reserves"]) / LAMPORTS
            if state.first_price == 0.0 and state.price > 0:
                state.first_price = state.price
            while state.trades and state.trades[0][0] < slot - WINDOW_SLOTS:
                state.trades.popleft()
        for mark in batch.get("marks", []):
            state = self.mints.setdefault(mark["mint"], Mint())
            p = price_of(int(mark["virtual_quote_reserves"]),
                         int(mark["virtual_token_reserves"]))
            if p > 0:
                state.price = p
            state.real_sol = int(mark["real_quote_reserves"]) / LAMPORTS
        for fill in batch.get("fills", []):
            mint = fill["mint"]
            if fill["side"] == "buy":
                self.pending_buy.discard(mint)
                if fill["status"] == "filled":
                    self.traded.add(mint)
                else:
                    self.entry_price.pop(mint, None)
                    self.entry_slot.pop(mint, None)
            else:
                self.pending_sell.discard(mint)
                if fill["status"] == "filled":
                    self.entry_price.pop(mint, None)
                    self.entry_slot.pop(mint, None)
                    self.peak_price.pop(mint, None)

    def flow(self, state):
        buys = [t for t in state.trades if t[1]]
        sells = [t for t in state.trades if not t[1]]
        return (len(state.trades), len({t[3] for t in buys}),
                sum(t[2] for t in buys), sum(t[2] for t in sells))

    def decide(self, batch):
        slot = batch["slot"]
        seq = batch["seq"]
        account = batch.get("account", {})
        cash = int(account.get("cash_lamports", "0")) / LAMPORTS
        positions = {p["mint"]: p for p in account.get("positions", [])}
        orders = []

        for mint, pos in positions.items():
            if mint in self.pending_sell:
                continue
            state = self.mints.get(mint)
            entry = self.entry_price.get(mint, 0.0)
            held = slot - self.entry_slot.get(mint, slot)
            exit_now = held >= TIME_STOP_SLOTS
            if state is not None and entry > 0 and state.price > 0:
                ratio = state.price / entry
                peak = max(self.peak_price.get(mint, state.price),
                           state.price)
                self.peak_price[mint] = peak
                if ratio <= STOP_LOSS:
                    exit_now = True
                if peak / entry >= TRAIL_ARM and \
                        state.price <= peak * TRAIL_GIVEBACK:
                    exit_now = True
                _, _, buy_sol, sell_sol = self.flow(state)
                if held > 150 and sell_sol > buy_sol * 1.8 and ratio < 1.02:
                    exit_now = True
            if state is not None and state.complete:
                exit_now = True
            if exit_now and int(pos["token_amount"]) > 0:
                orders.append({
                    "side": "sell",
                    "client_id": self.client_id("sell"),
                    "mint": mint,
                    "token_amount": pos["token_amount"],
                    "max_slippage_bps": 1000,
                })
                self.pending_sell.add(mint)

        relax = seq > RELAX_AFTER_SEQ and len(self.traded) < 16
        min_trades = 7 if relax else MIN_TRADES
        min_buyers = 5 if relax else MIN_BUYERS
        ratio_needed = 2.0 if relax else BUY_SELL_RATIO
        open_slots = MAX_POSITIONS - len(positions) - len(self.pending_buy)
        candidates = []
        for mint, state in self.mints.items():
            if state.complete or mint in positions or mint in self.pending_buy:
                continue
            if not (MIN_REAL_SOL <= state.real_sol <= MAX_REAL_SOL):
                continue
            trades, buyers, buy_sol, sell_sol = self.flow(state)
            if trades < min_trades or buyers < min_buyers:
                continue
            if buy_sol < ratio_needed * max(sell_sol, 0.05):
                continue
            if state.first_price <= 0 or state.price <= 0:
                continue
            rise = state.price / state.first_price
            if not (MIN_RISE <= rise <= MAX_RISE):
                continue
            score = buyers * buy_sol / max(sell_sol, 0.05)
            candidates.append((score, mint, state))
        candidates.sort(key=lambda c: -c[0])
        for _, mint, state in candidates:
            if open_slots <= 0 or len(orders) >= 16:
                break
            cap = state.real_sol * RESERVE_BPS / 10000.0
            clip = min(CLIP_SOL, cap, cash * 0.15)
            if clip < 0.03:
                continue
            orders.append({
                "side": "buy",
                "client_id": self.client_id("buy"),
                "mint": mint,
                "quote_lamports": str(int(clip * LAMPORTS)),
                "max_slippage_bps": 700,
            })
            self.pending_buy.add(mint)
            self.entry_price[mint] = state.price
            self.entry_slot[mint] = slot
            self.peak_price[mint] = state.price
            cash -= clip
            open_slots -= 1
        return {"type": "reply", "seq": seq, "orders": orders[:16]}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "batch":
            bot.observe(msg)
            out.write(json.dumps(bot.decide(msg)) + "\n")
            out.flush()
        elif kind == "done":
            break
        # hello needs no answer; the first batch starts the replies.


if __name__ == "__main__":
    main()
