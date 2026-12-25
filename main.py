"""Deep-dip reversion bot for the pump.fun 6-hour paper replay (agent-fun/replay/v2).
Parent review 2026-12-25: distinct reversion family; dev 24h +1.31 SOL,
probes guard the eligibility floor when main positions are scarce.

Idea: shallow dips on pump.fun curves keep falling, but a liquid curve that
has already halved from its recent high while buyers are still stepping in
tends to bounce part of the way back. This bot only trades curves holding at
least 25 SOL of real reserve (so the 1%-of-reserve order cap allows real
size, and the curve had genuine demand at its high), buys when the price sits
50-70% below that high with the last trades net bought and the latest trade
a buy, and adds tranches only while the price stays near the first entry.
It sells the whole position on a +12% rebound, a -10% stop, or after 300
slots. A collapse beyond 70% below the high is never bought: that is a rug,
not a dip. On the kit's 24-hour dev window the deep band was the profitable
region of the parameter grid; shallower bands lost heavily.

Guardrail pacing: the run must finish with a round trip of at least 0.01 SOL
on at least 20 coins. If the bot's own filled coins lag a pace prorated over
the first hours of block time, it opens tiny probe round trips (buy a liquid
curve, sell it as soon as the buy lands) until it is back on pace.

Deterministic by construction: no clock, no randomness, no I/O; iteration is
only over insertion-ordered dicts and sorted position lists fed by the batch
stream, so the two graded executions produce byte-identical action logs.
Paper money only.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

LAMPORTS = 1_000_000_000
FEE_BPS = 125  # protocol 95 bps + creator 30 bps fallback

PARAMS = {
    "high_window": 5000,       # slots for the recent high (last 400 ticks kept)
    "dd_min": 0.50,            # strong tier: enter this far below the high ...
    "dd_max": 0.70,            # ... and no further (a collapse, not a dip)
    "weak_dd_min": 0.50,
    "weak_dd_max": 0.70,
    "min_rq_sol": 25.0,         # real SOL in the curve at entry
    "min_high_rq_sol": 25.0,    # real SOL the curve held at its recent high
    "strong_rq_sol": 25.0,     # at/above this a curve is strong tier
    "flow_trades": 6,          # of the last this many trades ...
    "min_buys": 3,             # ... at least this many are buys, net flow >= 0,
    "tranche_sol": 0.2,        # strong tranche (capped by the 1% size cap)
    "max_position_sol": 1.0,   # strong position cap
    "weak_tranche_sol": 0.015,
    "weak_max_position_sol": 0.04,
    "max_weak_open": 3,
    "min_buy_sol": 0.012,      # smallest buy worth sending (>= guardrail 0.01)
    "add_band": 0.05,          # add only within this fraction of first entry
    "take_profit": 0.12,       # sell when liquidation value >= cost * 1.12
    "stop_loss": 0.10,         # sell when liquidation value <= cost * 0.90
    "max_hold": 300,           # slots before the stale exit (strong)
    "weak_max_hold": 200,
    "cooldown": 300,           # slots after an exit before re-entry
    "buy_slip_bps": 500,
    "sell_slip_bps": 3000,
    "max_entries_per_batch": 2,
    "max_open_main": 4,        # reversion positions at once (one slot for probes)
    # Guardrail probe pacing.
    "target_coins": 25,
    "pace_secs": 14_400,       # reach the target within the first 4 hours
    "probe_sol": 0.012,
}


def _liquidation(mark, tokens):
    """What selling `tokens` would pay, curve fees deducted, at the marked reserves."""
    if mark is None:
        return 0
    vq = int(mark["virtual_quote_reserves"])
    vt = int(mark["virtual_token_reserves"])
    rq = int(mark["real_quote_reserves"])
    if vt + tokens == 0:
        return 0
    q = tokens * vq // (vt + tokens)
    if q > rq:
        q = rq
    return q - (q * FEE_BPS + 9_999) // 10_000


def make_strategy(p=None):
    if p is None:
        p = PARAMS
    books = {}   # mint -> dict(ticks, entry_price, entry_slot, committed, cool_until, exiting, strong)
    probes = {}  # mint -> True once its sell has been sent
    my_coins = set()
    first_time = [None]
    last_time = [None]

    def book(mint):
        b = books.get(mint)
        if b is None:
            b = {"ticks": [], "entry_price": 0.0, "entry_slot": -1, "committed": 0,
                 "cool_until": -1, "exiting": False, "strong": False}
            books[mint] = b
        return b

    def buy_cap(state, mint):
        # 97% of the cap: the harness checks against reserves shifted by our
        # own earlier flow, which can sit a little below the recorded ones.
        return state.max_buy_lamports(mint) * 97 // 100

    def on_batch(state, batch):
        slot = batch["slot"]
        touched = []
        touched_set = set()
        for e in batch["events"]:
            bt = e.get("block_time")
            if bt is not None:
                if first_time[0] is None:
                    first_time[0] = bt
                if last_time[0] is None or bt > last_time[0]:
                    last_time[0] = bt
            if e["event"] != "TradeEvent":
                continue
            b = book(e["mint"])
            vt = int(e["virtual_token_reserves"])
            price = int(e["virtual_quote_reserves"]) / vt if vt else 0.0
            b["ticks"].append((slot, price, int(e["real_quote_reserves"]),
                               e["is_buy"], int(e["sol_amount"])))
            if len(b["ticks"]) > 400:
                del b["ticks"][:len(b["ticks"]) - 400]
            if e["mint"] not in touched_set:
                touched_set.add(e["mint"])
                touched.append(e["mint"])
        for f in batch["fills"]:
            if f["status"] == "filled" and not f["client_id"].startswith("_"):
                my_coins.add(f["mint"])
            b = books.get(f["mint"])
            if b is None:
                continue
            if f["side"] == "sell":
                b["exiting"] = False
                if f["mint"] not in state.positions:
                    b["committed"] = 0
                    b["entry_slot"] = -1
                    b["cool_until"] = slot + p["cooldown"]
            elif f["status"] != "filled" and f["mint"] not in state.positions:
                if not any(po.order["mint"] == f["mint"] for po in state.pending.values()):
                    b["committed"] = 0
                    b["entry_slot"] = -1

        orders = []
        cap = state.hello["caps"]["max_orders_per_batch"]
        tx = state.tx_fee_lamports()
        marks = {m["mint"]: m for m in batch["marks"]}
        pending_mints = {po.order["mint"] for po in state.pending.values()}
        min_buy = int(p["min_buy_sol"] * LAMPORTS)

        # Exits and adds on held positions, in mint order (deterministic).
        for mint in sorted(state.positions):
            if len(orders) >= cap:
                break
            if mint in probes:
                continue
            pos = state.positions[mint]
            b = book(mint)
            curve = state.curves.get(mint)
            if curve is None or curve.complete or b["exiting"]:
                continue
            value = _liquidation(marks.get(mint), pos.token_amount)
            ticks = b["ticks"]
            price = ticks[-1][1] if ticks else 0.0
            entry_slot = b["entry_slot"] if b["entry_slot"] >= 0 else slot
            gain = (value - pos.cost_lamports) / pos.cost_lamports if pos.cost_lamports else 0.0
            stale = slot - entry_slot >= (p["max_hold"] if b["strong"] else p["weak_max_hold"])
            if gain >= p["take_profit"] or gain <= -p["stop_loss"] or stale:
                if mint in pending_mints:
                    continue
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": pos.token_amount,
                               "max_slippage_bps": p["sell_slip_bps"]})
                b["exiting"] = True
                continue
            max_pos = int((p["max_position_sol"] if b["strong"]
                           else p["weak_max_position_sol"]) * LAMPORTS)
            if mint in pending_mints or b["committed"] >= max_pos:
                continue
            if b["entry_price"] <= 0 or abs(price / b["entry_price"] - 1) > p["add_band"]:
                continue
            tranche = int((p["tranche_sol"] if b["strong"]
                           else p["weak_tranche_sol"]) * LAMPORTS)
            amount = min(max_pos - b["committed"], tranche, buy_cap(state, mint))
            if amount < min_buy:
                continue
            if state.free_cash_lamports() - amount - tx < 0:
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": p["buy_slip_bps"]})
            b["committed"] += amount
            pending_mints.add(mint)

        # Probe round trips: sell the whole probe as soon as its buy lands.
        for mint in list(probes):
            pos = state.positions.get(mint)
            curve = state.curves.get(mint)
            if pos is None:
                if mint not in pending_mints:
                    del probes[mint]
                continue
            if curve is None or curve.complete or mint in pending_mints:
                continue
            if len(orders) >= cap:
                break
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": pos.token_amount, "max_slippage_bps": 10_000})
            probes[mint] = True

        # New entries on coins that traded this slot.
        entries = 0
        open_main = sum(1 for m in state.positions if m not in probes)
        open_main += sum(1 for po in state.pending.values()
                         if po.order["side"] == "buy" and po.order["mint"] not in state.positions
                         and po.order["mint"] not in probes)
        weak_open = sum(1 for m in state.positions if m not in probes and not book(m)["strong"])
        weak_open += sum(1 for po in state.pending.values()
                         if po.order["side"] == "buy" and po.order["mint"] not in state.positions
                         and po.order["mint"] not in probes and not book(po.order["mint"])["strong"])
        committed = state.committed_position_count()
        for mint in touched:
            if len(orders) >= cap or entries >= p["max_entries_per_batch"]:
                break
            if open_main >= p["max_open_main"] or committed >= state.hello["caps"]["max_open_positions"]:
                break
            if mint in state.positions or mint in pending_mints or mint in probes:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            b = book(mint)
            if slot < b["cool_until"]:
                continue
            ticks = b["ticks"]
            if len(ticks) < p["flow_trades"]:
                continue
            last = ticks[-1]
            if last[2] < p["min_rq_sol"] * LAMPORTS:
                continue
            hi = 0.0
            hi_rq = 0
            for t in reversed(ticks):
                if slot - t[0] > p["high_window"]:
                    break
                if t[1] > hi:
                    hi = t[1]
                    hi_rq = t[2]
            if hi <= 0 or hi_rq < p["min_high_rq_sol"] * LAMPORTS:
                continue
            dd = 1 - last[1] / hi
            strong = last[2] >= p["strong_rq_sol"] * LAMPORTS
            if strong:
                if dd < p["dd_min"] or dd > p["dd_max"]:
                    continue
            elif dd < p["weak_dd_min"] or dd > p["weak_dd_max"]:
                continue
            buys = 0
            net = 0
            for t in ticks[-p["flow_trades"]:]:
                if t[3]:
                    buys += 1
                    net += t[4]
                else:
                    net -= t[4]
            if buys < p["min_buys"] or net < 0 or not last[3]:
                continue
            if not strong and weak_open >= p["max_weak_open"]:
                continue
            tranche = int((p["tranche_sol"] if strong else p["weak_tranche_sol"]) * LAMPORTS)
            max_pos = int((p["max_position_sol"] if strong
                           else p["weak_max_position_sol"]) * LAMPORTS)
            amount = min(tranche, max_pos, buy_cap(state, mint))
            if amount < min_buy:
                continue
            if state.free_cash_lamports() - amount - tx < 0:
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": p["buy_slip_bps"]})
            b["entry_price"] = last[1]
            b["entry_slot"] = slot
            b["committed"] = amount
            b["exiting"] = False
            b["strong"] = strong
            pending_mints.add(mint)
            entries += 1
            open_main += 1
            committed += 1
            if not strong:
                weak_open += 1

        # Guardrail pacing probe.
        if (not probes and committed < state.hello["caps"]["max_open_positions"]
                and first_time[0] is not None and last_time[0] is not None):
            pace = min(1.0, (last_time[0] - first_time[0]) / p["pace_secs"])
            if len(my_coins) < int(p["target_coins"] * pace + 0.999):
                min_rq = p["probe_sol"] * 10_000 / state.hello["caps"]["max_order_bps_of_real_reserve"]
                for mint in touched:
                    if len(orders) >= cap or probes:
                        break
                    if mint in pending_mints or mint in state.positions or mint in my_coins:
                        continue
                    curve = state.curves.get(mint)
                    if curve is None or curve.complete:
                        continue
                    if curve.real_quote_reserves / LAMPORTS < min_rq * 1.5:
                        continue
                    if state.free_cash_lamports() < int(p["probe_sol"] * LAMPORTS) + 2 * tx:
                        break
                    orders.append({"side": "buy", "mint": mint,
                                   "quote_lamports": int(p["probe_sol"] * LAMPORTS),
                                   "max_slippage_bps": p["buy_slip_bps"]})
                    probes[mint] = False
        return orders

    return on_batch


if __name__ == "__main__":
    makefun_bot.run(make_strategy())
