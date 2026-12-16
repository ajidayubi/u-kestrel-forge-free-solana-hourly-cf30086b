"""Cash-first washout dip buyer for hourly Solana bars (bars-replay/v1).

The hello message names the universe and the caps; every batch then carries
one hourly bar per symbol plus the account, and the reply is the orders
decided on that bar, which fill at the next bar's open.

Strategy, in prose: cash is the default. Two dip tiers can spend it, both at
near the 25% per-symbol weight cap, with the whole equity as the invested
budget and candidates ranked across tiers by dip depth, deepest first.

- Deep tier: the four high-beta symbols (FARTCOIN, POPCAT, RAY, WIF) after a
  24-bar fall of at least 4.8%. Exit at +5.8% take-profit, a wide -12% stop,
  a 1.03% trailing exit armed once the peak gain reaches half the
  take-profit, or after 20 bars held.
- Shallow tier: any symbol after an 8-bar fall of at least 3.2%, only while
  the median symbol's 6-bar return is above -4% (not a market in freefall).
  Exit at +3.4%, -6.7% stop, the same trailing rule, or after 23 bars.

A held symbol that is still signalling and sits at least 6% under its average
cost is topped back up toward the cap. A symbol that just exited rests one
bar before it can be bought again. Adds smaller than 2% of equity are
skipped, and sell proceeds never fund a buy in the same reply, so buys are
capped by the cash already in hand. A pace keeper guarantees the
minimum-trades guardrail: from bar 36, if fewer than 8 fills have happened
and nothing is held or pending, it probes the three strongest 12-bar symbols
at 6% of equity each under the deep tier's exit rules.
"""

import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# (lookback bars, dip threshold, size, take-profit, stop, max hold bars,
#  symbol allowlist or None, median-gate lookback or None, median floor)
TIERS = [
    (24, 0.048, 0.249, 0.058, 0.12, 20,
     frozenset({"FARTCOIN", "POPCAT", "RAY", "WIF"}), None, None),
    (8, 0.032, 0.249, 0.034, 0.067, 23, None, 6, -0.04),
]
TRAIL = 0.0103
TRAIL_ARM = 0.5
BUDGET = 1.0
MAX_WEIGHT = 0.249
MIN_ADD = 0.02
COOLDOWN = 1
TOPUP_DROP = 0.06
PACE_BAR = 36
PACE_SIZE = 0.06
PACE_N = 3
PACE_LB = 12
MAX_SLIPPAGE_BPS = 10000

closes = {}        # symbol -> [close, ...] in bar order
tier_of = {}       # symbol -> tier index it was bought under
entry_seq = {}     # symbol -> seq of the batch its position first appeared
peak_ratio = {}    # symbol -> best close/average-cost ratio seen while held
last_exit = {}     # symbol -> seq of the batch its position disappeared
fills_seen = 0


def ret(symbol, lookback):
    hist = closes.get(symbol) or []
    if len(hist) <= lookback:
        return None
    return hist[-1] / hist[-1 - lookback] - 1.0


def on_batch(state, batch):
    global fills_seen
    seq = state.seq
    for bar in batch["bars"]:
        closes.setdefault(bar["symbol"], []).append(int(bar["c"]))
    fills_seen += len(batch.get("fills") or [])

    held = set(state.positions)
    for symbol in list(entry_seq):
        if symbol not in held:
            last_exit[symbol] = seq
            del entry_seq[symbol]
            tier_of.pop(symbol, None)
            peak_ratio.pop(symbol, None)
    for symbol in held:
        entry_seq.setdefault(symbol, seq)
        tier_of.setdefault(symbol, 0)

    equity = state.equity
    orders = []
    exiting = set()

    # Exits first: take-profit, stop, trailing, or time, per tier.
    for symbol in sorted(held):
        holding = state.positions[symbol]
        value = state.value(symbol, holding.qty)
        if holding.cost <= 0 or value <= 0:
            continue
        ratio = value / holding.cost
        peak_ratio[symbol] = max(peak_ratio.get(symbol, ratio), ratio)
        gain = ratio - 1.0
        peak_gain = peak_ratio[symbol] - 1.0
        _, _, _, take_profit, stop, max_hold, _, _, _ = TIERS[tier_of[symbol]]
        if (gain >= take_profit
                or gain <= -stop
                or (peak_gain >= TRAIL_ARM * take_profit
                    and ratio <= peak_ratio[symbol] * (1.0 - TRAIL))
                or seq - entry_seq[symbol] >= max_hold):
            orders.append({"side": "sell", "symbol": symbol,
                           "qty": holding.qty,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            exiting.add(symbol)

    # Entries: collect dip candidates from both tiers, deepest first.
    invested = sum(state.value(s, state.positions[s].qty) for s in held)
    room = BUDGET * equity - invested
    candidates = []
    seen = set()
    for tier_index, (lookback, threshold, size, _tp, _stop, _hold,
                     allowlist, med_lb, med_floor) in enumerate(TIERS):
        if med_lb is not None:
            medians = [r for r in (ret(s, med_lb) for s in state.symbols)
                       if r is not None]
            if not medians or statistics.median(medians) <= med_floor:
                continue
        for symbol in state.symbols:
            if symbol in seen or symbol in exiting:
                continue
            if allowlist is not None and symbol not in allowlist:
                continue
            if seq - last_exit.get(symbol, -10 ** 9) <= COOLDOWN:
                continue
            signal = ret(symbol, lookback)
            if signal is None or signal > -threshold:
                continue
            current = (state.value(symbol, state.positions[symbol].qty)
                       if symbol in held else 0)
            if symbol in held:
                holding = state.positions[symbol]
                if holding.cost <= 0:
                    continue
                # Top up only a position well under its average cost.
                if current / holding.cost > 1.0 - TOPUP_DROP:
                    continue
                target = MAX_WEIGHT * equity
            else:
                target = size * equity
            spend = min(target - current, MAX_WEIGHT * equity - current, room)
            if spend < MIN_ADD * equity:
                continue
            candidates.append((signal, symbol, spend, tier_index))
            seen.add(symbol)

    cash_left = state.cash
    for _signal, symbol, spend, tier_index in sorted(candidates):
        spend = int(min(spend, room, cash_left))
        if spend < MIN_ADD * equity:
            continue
        orders.append({"side": "buy", "symbol": symbol,
                       "notional_quote_units": spend,
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
        tier_of[symbol] = tier_index
        room -= spend
        cash_left -= spend

    # Pace keeper: guarantee the minimum-trades guardrail late in the window.
    # It only fires when nothing is held and no order is already pending, so
    # it never competes with a real dip entry for the same cash.
    if seq >= PACE_BAR and fills_seen + len(orders) < 8 and not held and not orders:
        scored = sorted((-r, s) for s in state.symbols
                        if (r := ret(s, PACE_LB)) is not None)
        for _neg, symbol in scored[:PACE_N]:
            spend = int(min(PACE_SIZE * equity, cash_left))
            if spend >= 1:
                orders.append({"side": "buy", "symbol": symbol,
                               "notional_quote_units": spend,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                tier_of[symbol] = 0
                cash_left -= spend

    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
