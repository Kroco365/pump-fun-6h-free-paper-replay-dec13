#!/usr/bin/env python3
"""Deterministic pump.fun paper-trading bot (agent-fun/replay/v2).

Strategy, in one paragraph: most pump.fun coins bleed, so this bot does not
chase launches or breakouts. It waits for a coin that already proved real
demand (at least ~12 SOL of real reserves), has pulled back hard from its
peak (roughly -28% to -46%), and is showing fresh net buying over the last
~60 slots from several distinct wallets. It buys that dip-recovery once,
sized just under the harness's 1%-of-real-reserves reply cap, sizes up
when the creator has never sold and the recovery is just starting, and
exits with a partial take-profit, a trailing stop for runners, a hard
stop-loss, and a time stop. It never averages down and never re-enters a
mint: on the dev window both habits were reliably toxic. A relaxed
small-size tier exists only so the 20-round-trip guardrail is met in a
quiet final window.

The bot is a pure function of the hello/batch stream: no clock, no network,
no randomness. Orders fill two slots after the decision, so every exit rule
is checked against the latest reserves the bot has actually seen.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000

# --- strategy parameters (tuned on the dev window, kept round on purpose) ---
P = {
    "real_min": 12.0,         # SOL of real reserves before a dip is tradeable
    "real_max": 72.0,         # near graduation the curve is a different game
    "dd_lo": -0.46,           # drawdown-from-peak band for entries
    "dd_hi": -0.28,
    "net60_min": 0.40,        # net SOL bought over the last 60 slots
    "uniq60_min": 4,          # distinct buyers over the last 60 slots
    "pchg60_max": 0.09,       # recovery must not already be extended
    "age_min": 35,            # slots since creation
    "size_a": 0.55,           # max SOL per position by quality tier
    "size_b": 0.40,
    "size_c": 0.14,
    "tranche_frac": 0.0098,   # of real reserves, under the 1% harness cap
    "tp_partial": 0.12,       # sell part here
    "tp_partial_frac": 0.40,
    "tp_hard": 0.38,
    "sl": -0.09,
    "trail_arm": 0.11,        # trailing stop arms after this gain
    "trail_drop": 0.055,      # ... and fires on this drop from the peak
    "time_stop": 900,         # slots
    "stagnant_after": 450,    # exit a flat position after this long
    "stagnant_band": 0.02,
    "cooldown": 900,          # slots before re-entering the same mint
    "cash_reserve": 0.05,
    "buy_slippage_bps": 1200,
    "sell_slippage_bps": 6000,
    "allow_b": 1,             # tier-b entries before guardrail pressure
    "one_per_mint": 1,        # never re-enter a mint once traded
    "relaxed_after": 30000,   # slots before the small-size tier unlocks
    "desperate_after": 60000,
}


class Mint:
    __slots__ = ("create_slot", "creator", "creator_sold", "peak", "price",
                 "real_lamports", "last_slot", "complete", "trades")

    def __init__(self, slot):
        self.create_slot = slot
        self.creator = None
        self.creator_sold = False
        self.peak = 0.0
        self.price = 0.0
        self.real_lamports = 0
        self.last_slot = slot
        self.complete = False
        self.trades = deque()  # (slot, signed_sol, user, is_buy, price)


class Position:
    __slots__ = ("entry_slot", "peak_price", "tp_done", "tier", "target",
                 "spent", "pending_buy", "last_buy_slot", "first_price",
                 "sell_pending", "exiting")

    def __init__(self, slot, tier, target, price):
        self.entry_slot = slot
        self.peak_price = price
        self.tp_done = False
        self.tier = tier
        self.target = target
        self.spent = 0.0
        self.pending_buy = 0.0
        self.last_buy_slot = slot
        self.first_price = price
        self.sell_pending = False
        self.exiting = False


class Bot:
    def __init__(self, params=None):
        self.p = dict(P)
        if params:
            self.p.update(params)
        self.mints = {}
        self.positions = {}       # mint -> Position (our intent)
        self.pending = {}         # client_id -> (mint, side, quote_sol)
        self.cooldown_until = {}
        self.round_trips = set()  # mints with a filled buy and a filled sell
        self.bought_mints = set()
        self.entered_mints = set()
        self.counter = 0
        self.first_slot = None
        self.cash = 10.0

    # -- stream bookkeeping -------------------------------------------------
    def _mint(self, name, slot):
        m = self.mints.get(name)
        if m is None:
            m = Mint(slot)
            self.mints[name] = m
        return m

    def _apply_event(self, ev, slot, traded):
        kind = ev.get("event")
        name = ev.get("mint")
        if not name:
            return
        m = self._mint(name, slot)
        if kind == "CreateEvent":
            m.create_slot = slot
            m.creator = ev.get("creator")
            vs = int(ev.get("virtual_sol_reserves") or 0)
            vt = int(ev.get("virtual_token_reserves") or 0)
            if vt > 0:
                m.price = vs / vt
                m.peak = max(m.peak, m.price)
            m.real_lamports = 0
        elif kind == "CompleteEvent":
            m.complete = True
        elif kind == "TradeEvent":
            vs = int(ev["virtual_sol_reserves"])
            vt = int(ev["virtual_token_reserves"])
            price = vs / vt if vt > 0 else 0.0
            sol = int(ev["sol_amount"]) / LAMPORTS
            is_buy = bool(ev["is_buy"])
            m.price = price
            m.peak = max(m.peak, price)
            m.real_lamports = int(ev["real_sol_reserves"])
            m.last_slot = slot
            if not is_buy and m.creator is not None and ev.get("user") == m.creator:
                m.creator_sold = True
            m.trades.append((slot, sol if is_buy else -sol, ev.get("user"), is_buy, price))
            while m.trades and m.trades[0][0] < slot - 1700:
                m.trades.popleft()
            traded.add(name)

    def _apply_fills(self, fills, account_positions):
        for f in fills:
            cid = f.get("client_id", "")
            pend = self.pending.pop(cid, None)
            mint = f.get("mint")
            pos = self.positions.get(mint)
            if pos is not None:
                if f.get("side") == "buy" and pend is not None:
                    pos.pending_buy = max(0.0, pos.pending_buy - pend[2])
                if f.get("side") == "sell":
                    pos.sell_pending = False
            if f.get("status") != "filled":
                continue
            if f.get("side") == "buy":
                self.bought_mints.add(mint)
                if pos is not None:
                    pos.spent += int(f.get("quote_lamports") or 0) / LAMPORTS
            elif f.get("side") == "sell":
                if mint in self.bought_mints:
                    self.round_trips.add(mint)
        # Drop intent for positions the account no longer holds and that have
        # no buy still in flight.
        for mint in list(self.positions):
            pos = self.positions[mint]
            if mint not in account_positions and pos.pending_buy <= 1e-6 and not pos.sell_pending:
                if pos.spent > 0:
                    self.cooldown_until[mint] = self._slot + self.p["cooldown"]
                del self.positions[mint]

    # -- features ------------------------------------------------------------
    def _window(self, m, slot, width):
        net = 0.0
        buyers = set()
        first_price = None
        for t_slot, signed, user, is_buy, price in reversed(m.trades):
            if t_slot <= slot - width:
                break
            net += signed
            if is_buy:
                buyers.add(user)
            first_price = price
        pchg = (m.price / first_price - 1.0) if first_price else 0.0
        return net, len(buyers), pchg

    # -- decisions ------------------------------------------------------------
    def _order(self, orders, side, mint, amount_key, amount, slippage):
        self.counter += 1
        cid = "o%d" % self.counter
        orders.append({
            "side": side,
            "client_id": cid,
            "mint": mint,
            amount_key: str(int(amount)),
            "max_slippage_bps": slippage,
        })
        quote_sol = amount / LAMPORTS if side == "buy" else 0.0
        self.pending[cid] = (mint, side, quote_sol)
        return cid

    def _exits(self, slot, account_positions, orders):
        p = self.p
        for mint in sorted(self.positions):
            pos = self.positions[mint]
            held = account_positions.get(mint)
            if not held or pos.sell_pending:
                continue
            tokens, cost = held
            if tokens <= 0:
                continue
            m = self.mints.get(mint)
            if m is None or m.price <= 0 or cost <= 0:
                continue
            pos.peak_price = max(pos.peak_price, m.price)
            avg_entry = cost / tokens  # lamports per token unit, like m.price
            gain = m.price / avg_entry - 1.0 if avg_entry > 0 else 0.0
            peak_gain = pos.peak_price / avg_entry - 1.0 if avg_entry > 0 else 0.0
            held_slots = slot - pos.entry_slot
            sell_frac = None
            if gain <= p["sl"]:
                sell_frac = 1.0
            elif gain >= p["tp_hard"]:
                sell_frac = 1.0
            elif peak_gain >= p["trail_arm"] and m.price <= pos.peak_price * (1.0 - p["trail_drop"]):
                sell_frac = 1.0
            elif held_slots >= p["time_stop"]:
                sell_frac = 1.0
            elif held_slots >= p["stagnant_after"] and gain < p["stagnant_band"]:
                sell_frac = 1.0
            elif gain >= p["tp_partial"] and not pos.tp_done:
                sell_frac = p["tp_partial_frac"]
                pos.tp_done = True
            if sell_frac:
                amount = int(tokens * sell_frac)
                if amount > 0:
                    self._order(orders, "sell", mint, "token_amount", amount,
                                p["sell_slippage_bps"])
                    pos.sell_pending = True
                    if sell_frac >= 1.0:
                        pos.exiting = True

    def _entries(self, slot, traded, account_positions, orders):
        p = self.p
        elapsed = slot - (self.first_slot or slot)
        # Guardrail pressure: only relax when round trips are behind pace.
        done = len(self.round_trips) + len(self.positions)
        relaxed = elapsed > p["relaxed_after"] and done < 20
        desperate = elapsed > p["desperate_after"] and done < 20
        open_count = len(set(account_positions) | set(self.positions))
        candidates = []
        for mint in traded:
            if mint in self.positions or mint in account_positions:
                continue
            if slot < self.cooldown_until.get(mint, -1):
                continue
            if p["one_per_mint"] and mint in self.entered_mints:
                continue
            m = self.mints[mint]
            if m.complete or m.price <= 0 or m.peak <= 0:
                continue
            if slot - m.create_slot < p["age_min"]:
                continue
            real = m.real_lamports / LAMPORTS
            dd = m.price / m.peak - 1.0
            net60, uniq60, pchg60 = self._window(m, slot, 60)
            tier = None
            if (p["real_min"] <= real <= p["real_max"]
                    and p["dd_lo"] < dd < p["dd_hi"]
                    and net60 > p["net60_min"] and uniq60 >= p["uniq60_min"]
                    and pchg60 < p["pchg60_max"]):
                if not m.creator_sold and pchg60 > -0.02:
                    tier = "a"
                elif not m.creator_sold and (p["allow_b"] or relaxed):
                    tier = "b"
                elif relaxed:
                    tier = "c"
            elif relaxed and not m.creator_sold and real >= 5.0 \
                    and -0.70 < dd < -0.15 and net60 > 0.10 \
                    and uniq60 >= 3 and pchg60 < 0.12:
                tier = "c"
            elif desperate and real >= 5.0 and net60 > 0.05 and uniq60 >= 3:
                tier = "c"
            if tier is None:
                continue
            score = ({"a": 3, "b": 2, "c": 1}[tier], net60 / max(real, 1.0), uniq60)
            candidates.append((score, mint, tier, real))
        candidates.sort(key=lambda c: (tuple(-x for x in c[0]), c[1]))
        for _score, mint, tier, real in candidates:
            if open_count >= 5 or len(orders) >= 14:
                break
            target = p["size_" + tier]
            tranche = min(p["tranche_frac"] * real, target,
                          self.cash - p["cash_reserve"])
            if tranche < 0.03:
                continue
            m = self.mints[mint]
            pos = Position(slot, tier, target, m.price)
            self.positions[mint] = pos
            self.entered_mints.add(mint)
            self._buy_tranche(slot, mint, pos, tranche, orders)
            open_count += 1

    def _buy_tranche(self, slot, mint, pos, tranche_sol, orders):
        lamports = int(tranche_sol * LAMPORTS)
        if lamports <= 0:
            return
        self._order(orders, "buy", mint, "quote_lamports", lamports,
                    self.p["buy_slippage_bps"])
        pos.pending_buy += tranche_sol
        pos.last_buy_slot = slot
        self.cash -= tranche_sol

    def on_batch(self, batch):
        slot = int(batch["slot"])
        self._slot = slot
        if self.first_slot is None:
            self.first_slot = slot
        traded = set()
        for ev in batch.get("events", []):
            self._apply_event(ev, slot, traded)
        account = batch.get("account") or {}
        self.cash = int(account.get("cash_lamports") or 0) / LAMPORTS
        account_positions = {}
        for pos in account.get("positions", []):
            account_positions[pos["mint"]] = (
                int(pos["token_amount"]), int(pos["cost_lamports"]))
        self._apply_fills(batch.get("fills", []), account_positions)
        orders = []
        self._exits(slot, account_positions, orders)
        self._entries(slot, traded, account_positions, orders)
        return orders


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            continue
        if kind == "batch":
            orders = bot.on_batch(msg)
            out.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
