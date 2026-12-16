#!/usr/bin/env python3
"""Cash-first two-tier dip buyer for hourly Solana bars.

Method, in plain terms: stay in cash unless a symbol has fallen far
enough that a bounce is worth paying fees for, and the fall has visibly
stopped. Deep washouts (about 6% or more over the last half day, a
scaled full-day fall, or that far below the day's high, and only once
a full day of bars is in hand) earn a large
position, but only once the last two hours are no longer sliding and
price has lifted off its recent low. Shallower dips (roughly 4-6%)
earn a smaller, shorter position, and only while the broad market is
not itself in a steep slide. Exits are mechanical: take profit, stop
loss, or a maximum holding time, whichever comes first, then a short
cooldown before the same symbol can be bought again. If the clock is
running and too few trades have filled to meet the minimum-trades
guardrail, small probe positions in the strongest symbols keep the
pace. Nothing here reads the clock, the environment, or randomness,
so two runs on the same bars produce identical orders.
"""

import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

# Tier definitions: (dip floor, dip ceiling, base weight, exposure
# budget, take-profit, stop-loss, max holding bars).
DEEP = {
    "floor": 0.06, "weight": 0.19, "weight_cap": 0.24, "budget": 0.95,
    "tp": 0.04, "stop": -0.05, "max_hold": 24,
}
SHALLOW = {
    "floor": 0.04, "ceil": 0.06, "weight": 0.14, "budget": 0.42,
    "tp": 0.02, "stop": -0.02, "max_hold": 8,
}
COOLDOWN_BARS = 4
MIN_ORDER_FRACTION = 0.02      # ignore adjustments under 2% of equity
PACE_START_BAR = 44            # guardrail pace keeper arms here
PACE_MIN_FILLED = 8            # the min-trades guardrail
PACE_WEIGHT = 0.03
PACE_COUNT = 4
STAB_R2_MIN = -0.004    # last-2h return must exceed this
STAB_R1_MIN = -0.006    # last-1h return must exceed this
STAB_BOUNCE_MIN = 0.01  # lift off the 6h low must reach this
DEEP_MIN_HISTORY = 24   # deep tier waits for a full day of bars
SHALLOW_MIN_HISTORY = 12
BUY_SLIPPAGE_BPS = 300
SELL_SLIPPAGE_BPS = 500

closes = {}      # symbol -> [close, ...] in arrival order
lows = {}        # symbol -> [low, ...]
highs = {}       # symbol -> [high, ...]
held_tier = {}   # symbol -> (tier dict, entry decision seq)
cooldown_until = {}
filled_trades = 0


def ret(series, bars):
    """Return over the last `bars` steps, or None without enough history."""
    if len(series) <= bars:
        return None
    return series[-1] / series[-1 - bars] - 1.0


def dip_depth(symbol):
    """How far this symbol has fallen, as a positive fraction.

    The deepest of three lenses: the 12h fall, the 24h fall scaled
    down (a day-long slide is less washed out than the same fall in
    half a day), and the drawdown from the last day's high.
    """
    c = closes[symbol]
    lenses = []
    r12 = ret(c, 12)
    if r12 is not None:
        lenses.append(-r12)
    r24 = ret(c, 24)
    if r24 is not None:
        lenses.append(-r24 * 0.75)
        day_high = max(highs[symbol][-24:])
        lenses.append(1.0 - c[-1] / day_high)
    return max(lenses) if lenses else None


def stabilised(symbol):
    """The fall has stopped: last 2h and 1h not sliding, off the low."""
    c = closes[symbol]
    r1 = ret(c, 1)
    r2 = ret(c, 2)
    if r1 is None or r2 is None:
        return False
    bounce = c[-1] / min(lows[symbol][-6:]) - 1.0
    return r2 > STAB_R2_MIN and r1 > STAB_R1_MIN and bounce >= STAB_BOUNCE_MIN


def market_median_12h():
    vals = [r for s in closes if (r := ret(closes[s], 12)) is not None]
    return statistics.median(vals) if vals else None


def strength(symbol):
    """Relative strength for pace probes: half-day plus recent drift."""
    r12 = ret(closes[symbol], 12)
    r3 = ret(closes[symbol], 3)
    if r12 is None:
        return None
    return r12 + (r3 or 0.0)


def on_batch(state, batch):
    global filled_trades
    for fill in batch.get("fills") or []:
        if fill.get("status") == "filled":
            filled_trades += 1
    for bar in batch.get("bars") or []:
        sym = bar["symbol"]
        closes.setdefault(sym, []).append(int(bar["c"]))
        lows.setdefault(sym, []).append(int(bar["l"]))
        highs.setdefault(sym, []).append(int(bar["h"]))

    seq = state.seq
    equity = state.equity
    if equity <= 0 or state.warming_up:
        return []

    # Forget tiers for positions that are gone (sold or rejected buy).
    for sym in list(held_tier):
        tier, entry_seq = held_tier[sym]
        if sym not in state.positions and seq > entry_seq + 1:
            del held_tier[sym]

    orders = []
    exposure = 0.0
    for sym, holding in state.positions.items():
        exposure += state.value(sym, holding.qty) / equity

    # --- exits first: profit, stop, or time, per the tier bought ---
    selling = set()
    for sym in sorted(state.positions):
        holding = state.positions[sym]
        tier, entry_seq = held_tier.get(sym, (SHALLOW, seq))
        value = state.value(sym, holding.qty)
        pnl = value / holding.cost - 1.0 if holding.cost else 0.0
        age = seq - entry_seq
        if pnl >= tier["tp"] or pnl <= tier["stop"] or age >= tier["max_hold"]:
            orders.append({
                "side": "sell", "symbol": sym, "qty": holding.qty,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            selling.add(sym)
            cooldown_until[sym] = seq + COOLDOWN_BARS
            exposure -= value / equity

    # --- entries: deep washouts first, then shallow dips ---
    median12 = market_median_12h()
    candidates = []  # (tier rank, -depth, symbol, tier, target weight)
    for sym in sorted(closes):
        if sym in selling or seq < cooldown_until.get(sym, -1):
            continue
        depth = dip_depth(sym)
        if depth is None:
            continue
        if depth >= DEEP["floor"]:
            if len(closes[sym]) <= DEEP_MIN_HISTORY:
                continue
            if not stabilised(sym):
                continue
            weight = min(DEEP["weight_cap"],
                         DEEP["weight"] + 3.0 * (depth - DEEP["floor"]))
            candidates.append((0, -depth, sym, DEEP, weight))
        elif depth >= SHALLOW["floor"]:
            if len(closes[sym]) <= SHALLOW_MIN_HISTORY:
                continue
            if median12 is None or median12 <= -0.01:
                continue
            candidates.append((1, -depth, sym, SHALLOW, SHALLOW["weight"]))

    cash_left = state.cash
    bought = False
    for _rank, _neg_depth, sym, tier, weight in sorted(candidates):
        held_value = 0
        if sym in state.positions:
            if tier is not DEEP:
                continue  # only a deep washout tops up a position
            held_value = state.value(sym, state.positions[sym].qty)
        target = int(weight * equity)
        amount = target - held_value
        # Respect the tier's total-exposure budget and the weight cap.
        budget_room = int((tier["budget"] - exposure) * equity)
        amount = min(amount, budget_room, cash_left,
                     state.weight_room(sym))
        if amount < MIN_ORDER_FRACTION * equity:
            continue
        orders.append({
            "side": "buy", "symbol": sym,
            "notional_quote_units": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        cash_left -= amount
        exposure += amount / equity
        bought = True
        if sym not in held_tier:
            held_tier[sym] = (tier, seq)
        elif tier is DEEP:
            held_tier[sym] = (DEEP, held_tier[sym][1])

    # --- pace keeper: guarantee the min-trades guardrail is reachable ---
    if (not bought and not state.positions and seq >= PACE_START_BAR
            and filled_trades < PACE_MIN_FILLED):
        ranked = sorted(
            (s for s in closes if strength(s) is not None),
            key=lambda s: (-strength(s), s))
        for sym in ranked[:PACE_COUNT]:
            amount = min(int(PACE_WEIGHT * equity), cash_left,
                         state.weight_room(sym))
            if amount < MIN_ORDER_FRACTION * equity:
                continue
            orders.append({
                "side": "buy", "symbol": sym,
                "notional_quote_units": amount,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            cash_left -= amount
            held_tier[sym] = (SHALLOW, seq)

    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
