#!/usr/bin/env python3
"""Christmas pump.fun paper sprint: buy proven second waves, leave before the music stops.

Deterministic agent-fun/replay/v2 bot (paper money only, no network, no clock,
no unseeded randomness; the two graded executions must agree byte for byte).

Idea: most fresh pump.fun coins die in their first minutes, and the first
vertical scream is usually one wallet painting the chart. This bot waits for
proof a crowd actually showed up — at least 14 trades, at least 2.0 SOL of
real quote reserves, price at least 35% above the creation price but no more
than 2.2x it (a second wave, not a blow-off top) — then probes small:
0.02-0.10 SOL, never more than 0.8% of the coin's real reserves, so the
0.01 SOL round-trip guardrail is met on every fill while slippage stays sane.

Exits are mechanical and quick, because in a 24h replay the flatten at the
end is the worst seller in the market: take profit at +28% marked value,
stop out at -14%, trail out if price falls 20% from its post-entry peak, and
time-stop after 1,800 slots (~12 minutes) whatever the mark says. A loss
brake stops new buys if cash plus marked positions falls under 8.5 SOL, so
the 50% max-drawdown guardrail is defended long before it is threatened.
With at most 5 open positions and ~12-minute holds, 20+ distinct round trips
over a 24h window need only a handful of qualifying coins per hour.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script directory off sys.path)

SOL = makefun_bot.LAMPORTS_PER_SOL

# Entry proof: a crowd, real reserves, and a second wave rather than a top.
MIN_TRADES = 14
MIN_REAL_RESERVE = 2 * SOL
MIN_RISE_BPS = 13_500        # price >= 1.35x creation price
MAX_RISE_BPS = 22_000        # price <= 2.2x creation price (not the blow-off)
MAX_AGE_SLOTS = 9_000        # only coins created in the last ~1 hour
MIN_STAKE = SOL // 50        # 0.02 SOL: clears the 0.01 SOL round-trip bar
MAX_STAKE = SOL // 10        # 0.10 SOL per probe
MAX_RESERVE_BPS = 80         # stake <= 0.8% of real reserves
BUY_SLIPPAGE_BPS = 800
SELL_SLIPPAGE_BPS = 1_500

# Mechanical exits.
TAKE_PROFIT_BPS = 12_800     # marked value >= 1.28x cost
STOP_LOSS_BPS = 8_600        # marked value <= 0.86x cost
TRAIL_DROP_BPS = 8_000       # price <= 0.80x post-entry peak
TIME_STOP_SLOTS = 1_800      # ~12 minutes, then out regardless

# Drawdown defence: no new buys once equity marks under 8.5 of 10 SOL.
EQUITY_FLOOR = 85 * SOL // 10

# Per-mint memory, all derived from batches (deterministic).
creation_price = {}   # mint -> (virtual_quote, virtual_token) at CreateEvent
entry_slot = {}       # mint -> slot our buy was decided
peak_price = {}       # mint -> (virtual_quote, virtual_token) best since entry
traded = set()        # mints already bought once; never re-enter a coin
selling = set()       # mints with a sell already in flight


def price_pair(curve):
    """Price as an exact (quote, token) pair; compare by cross-multiplication."""
    if curve.virtual_token_reserves <= 0 or curve.virtual_quote_reserves <= 0:
        return None
    return (curve.virtual_quote_reserves, curve.virtual_token_reserves)


def at_least_bps(pair, base, bps):
    """pair price >= base price * bps/10000, in integers."""
    return pair[0] * base[1] * 10_000 >= base[0] * pair[1] * bps


def at_most_bps(pair, base, bps):
    """pair price <= base price * bps/10000, in integers."""
    return pair[0] * base[1] * 10_000 <= base[0] * pair[1] * bps


def marked_value(holding, pair):
    """Lamport value of a holding at the curve's current virtual price."""
    return holding.token_amount * pair[0] // pair[1]


def equity(state):
    total = state.free_cash_lamports()
    for mint, holding in state.positions.items():
        curve = state.curves.get(mint)
        pair = price_pair(curve) if curve else None
        total += marked_value(holding, pair) if pair else holding.cost_lamports
    return total


def exit_orders(state, orders, budget):
    """Sell any holding that hit TP, SL, trailing drop or the time stop."""
    for mint in sorted(state.positions):
        if len(orders) >= budget or mint in selling:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue  # the harness closes completed curves itself
        pair = price_pair(curve)
        if pair is None:
            continue
        holding = state.positions[mint]
        peak = peak_price.get(mint)
        if peak is None or at_least_bps(pair, peak, 10_000):
            peak_price[mint] = pair
            peak = pair
        value = marked_value(holding, pair)
        cost = holding.cost_lamports
        held_slots = state.slot - entry_slot.get(mint, state.slot)
        reason = (
            value * 10_000 >= cost * TAKE_PROFIT_BPS
            or value * 10_000 <= cost * STOP_LOSS_BPS
            or at_most_bps(pair, peak, TRAIL_DROP_BPS)
            or held_slots >= TIME_STOP_SLOTS
        )
        if reason and holding.token_amount > 0:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            selling.add(mint)
    return orders


def entry_orders(state, batch, orders, budget):
    """Probe second-wave coins that proved a crowd showed up."""
    if equity(state) < EQUITY_FLOOR:
        return orders
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    slots = caps["max_open_positions"] - state.committed_position_count()
    seen = []
    for event in batch["events"]:
        mint = event["mint"]
        if mint not in seen:
            seen.append(mint)
    for mint in seen:
        if len(orders) >= budget or slots <= 0:
            break
        if mint in traded or mint in state.positions:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete or curve.created_slot is None:
            continue
        if state.slot - curve.created_slot > MAX_AGE_SLOTS:
            continue
        if curve.trades < MIN_TRADES or curve.real_quote_reserves < MIN_REAL_RESERVE:
            continue
        base = creation_price.get(mint)
        pair = price_pair(curve)
        if base is None or pair is None:
            continue
        if not at_least_bps(pair, base, MIN_RISE_BPS):
            continue
        if not at_most_bps(pair, base, MAX_RISE_BPS):
            continue
        cap = min(state.max_buy_lamports(mint),
                  curve.real_quote_reserves * MAX_RESERVE_BPS // 10_000)
        amount = min(cap, MAX_STAKE)
        if amount < MIN_STAKE or free < amount + tx:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        traded.add(mint)
        entry_slot[mint] = state.slot
        peak_price[mint] = pair
        free -= amount + tx
        slots -= 1
    return orders


def on_batch(state, batch):
    for event in batch["events"]:
        if event["event"] == "CreateEvent":
            # Take the creation price from the event itself: by the time we
            # run, the curve may already carry later trades from this batch.
            vq = int(event["virtual_quote_reserves"])
            vt = int(event["virtual_token_reserves"])
            if vq > 0 and vt > 0:
                creation_price[event["mint"]] = (vq, vt)
    # A sell that filled (or was rejected) is no longer in flight.
    for fill in batch["fills"]:
        order_mint = fill.get("mint")
        if order_mint in selling and fill.get("side") == "sell":
            selling.discard(order_mint)
    budget = state.hello["caps"]["max_orders_per_batch"]
    orders = exit_orders(state, [], budget)
    orders = entry_orders(state, batch, orders, budget)
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
