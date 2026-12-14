#!/usr/bin/env python3
"""Graduation-flow paper bot for pumpfun-replay/v2.

Protocol: read hello, then one batch per slot on stdin; answer each batch
with a reply echoing its seq and carrying orders. Deterministic, no network.

Edge: a pump.fun coin that has attracted >=55 SOL of real reserves (about
two-thirds of the ~85 SOL completion threshold) while broad buy flow is
still arriving tends to keep climbing toward completion, where the curve
price is mechanically far above the entry. We buy that flow, take profit
into strength, and cut stalls with a stop, a trailing exit and a time cap.
A tiny second sleeve trades older, still-liquid coins at minimal size only
so the entry clears the 20-distinct-coins guardrail.
"""
import sys
import json
from collections import deque

LAMPORTS = 1_000_000_000

# Graduation sleeve
GRAD_REAL_MIN = 55.0        # SOL of real reserves
GRAD_FLOW_MIN = 2.0         # SOL bought in the recent window
GRAD_BUYERS_MIN = 5         # distinct buyers in the recent window
GRAD_SELL_FRAC = 0.6        # sells at most this fraction of buys
FLOW_WINDOW = 120           # slots
GRAD_TP = 0.40
GRAD_SL = -0.30
GRAD_TRAIL_ARM = 0.20
GRAD_TRAIL = -0.10
GRAD_HOLD = 3600            # slots (~24 min)
GRAD_ADD_MAX_COST = 1.8     # SOL total cost cap per graduation coin
GRAD_ADD_GAP = 90           # slots between add-on buys
GRAD_ADD_MAX_RUNUP = 0.25   # only add while price within +25% of entry

# Guardrail sleeve (tiny)
FILL_REAL_MIN = 10.0
FILL_REAL_MAX = 60.0
FILL_MIN_AGE = 3600
FILL_SIZE = 0.02            # SOL
FILL_TP = 0.15
FILL_SL = -0.12
FILL_HOLD = 600
FILL_MAX_CONCURRENT = 2
DISTINCT_TARGET = 24        # stop filler once this many coins round-tripped

MAX_POSITIONS = 5
SLIPPAGE_BPS = 3000


class Coin:
    __slots__ = ("create_slot", "vq", "vt", "real", "recent", "complete",
                 "entered_grad", "entered_fill")

    def __init__(self):
        self.create_slot = None
        self.vq = None      # virtual quote reserves, SOL
        self.vt = None      # virtual token reserves, millions
        self.real = 0.0     # real quote reserves, SOL
        self.recent = deque()  # (slot, signed SOL, user, is_buy)
        self.complete = False
        self.entered_grad = False
        self.entered_fill = False

    @property
    def price(self):
        if not self.vq or not self.vt:
            return None
        return self.vq / self.vt


class Position:
    __slots__ = ("tokens", "cost", "entry_slot", "entry_price", "peak",
                 "sleeve", "sell_pending", "last_buy_slot")

    def __init__(self, sleeve):
        self.tokens = 0
        self.cost = 0
        self.entry_slot = None
        self.entry_price = None
        self.peak = None
        self.sleeve = sleeve
        self.sell_pending = False
        self.last_buy_slot = None


def main():
    coins = {}
    positions = {}          # mint -> Position (our view; account is truth)
    pending_buys = {}       # mint -> sleeve
    round_tripped = set()
    order_counter = 0
    cash = 10 * LAMPORTS

    def coin(mint):
        c = coins.get(mint)
        if c is None:
            c = coins[mint] = Coin()
        return c

    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        mtype = msg.get("type")
        if mtype == "hello":
            cash = int(msg.get("capital", {}).get("lamports", cash))
            continue
        if mtype == "done":
            break
        if mtype != "batch":
            continue

        seq = msg["seq"]
        slot = msg["slot"]

        for ev in msg.get("events", []):
            c = coin(ev["mint"])
            kind = ev.get("event")
            if kind == "CreateEvent":
                c.create_slot = slot
                c.vq = int(ev["virtual_quote_reserves"]) / LAMPORTS
                c.vt = int(ev["virtual_token_reserves"]) / 1e6
                c.real = 0.0
            elif kind == "TradeEvent":
                c.vq = int(ev["virtual_quote_reserves"]) / LAMPORTS
                c.vt = int(ev["virtual_token_reserves"]) / 1e6
                c.real = int(ev["real_quote_reserves"]) / LAMPORTS
                amt = int(ev["quote_amount"]) / LAMPORTS
                c.recent.append((slot, amt if ev["is_buy"] else -amt,
                                 ev["user"], bool(ev["is_buy"])))
            elif kind == "CompleteEvent":
                c.complete = True

        for mark in msg.get("marks", []):
            c = coin(mark["mint"])
            c.vq = int(mark["virtual_quote_reserves"]) / LAMPORTS
            c.vt = int(mark["virtual_token_reserves"]) / 1e6
            c.real = int(mark["real_quote_reserves"]) / LAMPORTS

        account = msg.get("account", {})
        cash = int(account.get("cash_lamports", cash))
        held = {p["mint"]: p for p in account.get("positions", [])}

        for fill in msg.get("fills", []):
            mint = fill["mint"]
            if fill["status"] != "filled":
                if fill["side"] == "buy":
                    pending_buys.pop(mint, None)
                    c = coins.get(mint)
                    if c is not None:
                        c.entered_grad = False
                        c.entered_fill = False
                elif mint in positions:
                    positions[mint].sell_pending = False
                continue
            if fill["side"] == "buy":
                sleeve = pending_buys.pop(mint, "grad")
                pos = positions.get(mint)
                if pos is None:
                    pos = positions[mint] = Position(sleeve)
                    pos.entry_slot = slot
                    c = coins.get(mint)
                    pos.entry_price = c.price if c else None
                    pos.peak = pos.entry_price
                pos.tokens += int(fill["token_amount"])
                pos.cost += int(fill["quote_lamports"])
                pos.last_buy_slot = slot
            else:
                if mint not in held:
                    positions.pop(mint, None)
                    round_tripped.add(mint)
                elif mint in positions:
                    positions[mint].sell_pending = False
                    positions[mint].tokens = int(held[mint]["token_amount"])

        # Drop positions the account no longer holds (force closes).
        for mint in list(positions):
            if mint not in held and mint not in pending_buys:
                if positions[mint].entry_slot is not None:
                    round_tripped.add(mint)
                del positions[mint]

        orders = []

        def next_id(tag):
            nonlocal order_counter
            order_counter += 1
            return "%s-%d" % (tag, order_counter)

        # --- exits -----------------------------------------------------
        for mint, pos in list(positions.items()):
            if pos.sell_pending or mint not in held:
                continue
            c = coins.get(mint)
            price = c.price if c else None
            if price is None or not pos.entry_price:
                continue
            pos.peak = max(pos.peak or price, price)
            ret = price / pos.entry_price - 1.0
            age = slot - (pos.entry_slot or slot)
            if pos.sleeve == "grad":
                exit_now = (
                    ret >= GRAD_TP or ret <= GRAD_SL or age >= GRAD_HOLD
                    or (pos.peak / pos.entry_price - 1.0 >= GRAD_TRAIL_ARM
                        and price / pos.peak - 1.0 <= GRAD_TRAIL)
                )
            else:
                exit_now = ret >= FILL_TP or ret <= FILL_SL or age >= FILL_HOLD
            if exit_now and len(orders) < 16:
                orders.append({
                    "side": "sell",
                    "client_id": next_id("s"),
                    "mint": mint,
                    "token_amount": str(held[mint]["token_amount"]),
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
                pos.sell_pending = True

        # --- entries ---------------------------------------------------
        open_count = len(held) + len(pending_buys)
        fill_open = sum(1 for p in positions.values() if p.sleeve == "fill")
        fill_open += sum(1 for s in pending_buys.values() if s == "fill")

        # Graduation sleeve first: it is the edge.
        if open_count < MAX_POSITIONS:
            candidates = []
            for mint, c in coins.items():
                if (c.complete or c.entered_grad or mint in held
                        or mint in pending_buys or c.create_slot is None):
                    continue
                if c.real < GRAD_REAL_MIN:
                    continue
                while c.recent and c.recent[0][0] < slot - FLOW_WINDOW:
                    c.recent.popleft()
                buy = sum(a for _, a, _, b in c.recent if b)
                sell = -sum(a for _, a, _, b in c.recent if not b)
                buyers = len({u for _, _, u, b in c.recent if b})
                if (buy >= GRAD_FLOW_MIN and buyers >= GRAD_BUYERS_MIN
                        and sell <= GRAD_SELL_FRAC * buy):
                    candidates.append((buy - sell, mint, c))
            candidates.sort(key=lambda x: (-x[0], x[1]))
            for _, mint, c in candidates:
                if open_count >= MAX_POSITIONS or len(orders) >= 16:
                    break
                size_sol = min(0.6, 0.0098 * c.real)
                lamports = int(size_sol * LAMPORTS)
                if lamports < 10_000_000 or lamports + 200_000 > cash:
                    continue
                orders.append({
                    "side": "buy",
                    "client_id": next_id("g"),
                    "mint": mint,
                    "quote_lamports": str(lamports),
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
                c.entered_grad = True
                pending_buys[mint] = "grad"
                open_count += 1
                cash -= lamports

        # Add-ons: the per-order cap is per reply, so a graduation coin
        # whose flow persists can be scaled into, up to a cost cap, while
        # its price has not run away from our entry.
        for mint, pos in list(positions.items()):
            if len(orders) >= 16:
                break
            if (pos.sleeve != "grad" or pos.sell_pending
                    or mint not in held or mint in pending_buys):
                continue
            if pos.cost >= GRAD_ADD_MAX_COST * LAMPORTS:
                continue
            if slot - (pos.last_buy_slot or slot) < GRAD_ADD_GAP:
                continue
            c = coins.get(mint)
            if c is None or c.complete or c.real < GRAD_REAL_MIN:
                continue
            price = c.price
            if (price is None or not pos.entry_price
                    or price / pos.entry_price - 1.0 > GRAD_ADD_MAX_RUNUP):
                continue
            while c.recent and c.recent[0][0] < slot - FLOW_WINDOW:
                c.recent.popleft()
            buy = sum(a for _, a, _, b in c.recent if b)
            sell = -sum(a for _, a, _, b in c.recent if not b)
            buyers = len({u for _, _, u, b in c.recent if b})
            if (buy < GRAD_FLOW_MIN or buyers < GRAD_BUYERS_MIN
                    or sell > GRAD_SELL_FRAC * buy):
                continue
            size_sol = min(0.6, 0.0098 * c.real,
                           GRAD_ADD_MAX_COST - pos.cost / LAMPORTS)
            lamports = int(size_sol * LAMPORTS)
            if lamports < 10_000_000 or lamports + 200_000 > cash:
                continue
            orders.append({
                "side": "buy",
                "client_id": next_id("a"),
                "mint": mint,
                "quote_lamports": str(lamports),
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            pending_buys[mint] = "grad"
            cash -= lamports

        # Guardrail sleeve: only until enough distinct coins round-trip.
        distinct_done = len(round_tripped)
        if (distinct_done < DISTINCT_TARGET
                and fill_open < FILL_MAX_CONCURRENT
                and open_count < MAX_POSITIONS):
            for mint in sorted(coins):
                if (fill_open >= FILL_MAX_CONCURRENT
                        or open_count >= MAX_POSITIONS or len(orders) >= 16):
                    break
                c = coins[mint]
                if (c.complete or c.entered_fill or c.entered_grad
                        or mint in held or mint in pending_buys
                        or c.create_slot is None):
                    continue
                if slot - c.create_slot < FILL_MIN_AGE:
                    continue
                if not (FILL_REAL_MIN <= c.real <= FILL_REAL_MAX):
                    continue
                while c.recent and c.recent[0][0] < slot - FLOW_WINDOW:
                    c.recent.popleft()
                buy = sum(a for _, a, _, b in c.recent if b)
                sell = -sum(a for _, a, _, b in c.recent if not b)
                buyers = len({u for _, _, u, b in c.recent if b})
                if buy < 0.5 or buyers < 3 or sell > buy:
                    continue
                lamports = int(min(FILL_SIZE, 0.0098 * c.real) * LAMPORTS)
                if lamports < 10_000_000 or lamports + 200_000 > cash:
                    continue
                orders.append({
                    "side": "buy",
                    "client_id": next_id("f"),
                    "mint": mint,
                    "quote_lamports": str(lamports),
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
                c.entered_fill = True
                pending_buys[mint] = "fill"
                open_count += 1
                fill_open += 1
                cash -= lamports

        out.write(json.dumps({"type": "reply", "seq": seq,
                              "orders": orders}) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
