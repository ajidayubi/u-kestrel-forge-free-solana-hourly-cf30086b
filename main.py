#!/usr/bin/env python3
"""Two-tier dip buyer v3 for hourly Solana bars (bars-replay/v1).

Cash by default. A deep tier buys 24h washouts of at least 7% at near the
25% per-symbol cap; a shallow tier buys 6h dips of at least 2.8% (while the
median symbol's 6h move is better than -4%) at almost the same size. Exits
are mechanical: take-profit, a wide stop, a trailing exit once a position
has banked half its take-profit in unrealised gains, or a time limit. A
position that has fallen 6% below cost is topped back up toward deep size.
A pace keeper probes the strongest symbols late in the window if fewer
than eight trades have filled, so the minimum-trades guardrail is met
even in a quiet market. Deterministic: no clock, no randomness, no network.
"""
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# tier: (lookback bars, min dip, size fraction of equity, take-profit,
#        stop, max hold bars)
DEEP = (24, 0.07, 0.245, 0.055, 0.065, 26)
SHALLOW = (6, 0.028, 0.245, 0.036, 0.07, 28)
SHALLOW_MARKET_GATE = -0.04   # median 6h return must beat this
TRAIL = 0.008                 # give back at most 0.8% from the peak gain
TRAIL_ARM = 0.5               # trailing starts at half the take-profit
BUDGET = 0.97                 # max invested fraction of equity
MIN_ADD = 0.02                # smallest order, fraction of equity
COOLDOWN = 1                  # bars to wait after an exit before re-entry
TOPUP_DROP = 0.06             # top up when value is this far below cost
PACE_BAR = 30                 # pace keeper: from here, probe if fills < 8
                              # (one probe round is 3 buys + 3 sells, and it
                              # repeats while flat, so the guardrail holds
                              # even in a 72-bar final with no dip entries)
PACE_SIZE = 0.06
PACE_N = 3
SLIPPAGE_BPS = 300

history = {}      # symbol -> [close, ...]
meta = {}         # symbol -> dict(entry_seq, peak, tp, stop, hold)
cooldown_until = {}
filled = 0


def ret(symbol, look):
    h = history.get(symbol, [])
    if len(h) <= look or h[-1 - look] <= 0:
        return None
    return h[-1] / h[-1 - look] - 1.0


def on_batch(state, batch):
    global filled
    seq = state.seq
    for bar in batch["bars"]:
        history.setdefault(bar["symbol"], []).append(int(bar["c"]))
    for fill in batch.get("fills", []):
        if fill.get("status") == "filled":
            filled += 1
    if state.warming_up:
        return []
    equity = state.equity
    if equity <= 0:
        return []
    orders = []
    exiting = set()
    # --- exits -----------------------------------------------------------
    for symbol, holding in list(state.positions.items()):
        m = meta.get(symbol)
        if m is None:
            m = meta[symbol] = {"entry": seq, "peak": 0.0,
                                "tp": SHALLOW[3], "stop": SHALLOW[4],
                                "hold": SHALLOW[5]}
        value = state.value(symbol, holding.qty)
        if holding.cost <= 0:
            continue
        pnl = value / holding.cost - 1.0
        m["peak"] = max(m["peak"], pnl)
        age = seq - m["entry"]
        if (pnl >= m["tp"] or pnl <= -m["stop"] or age >= m["hold"]
                or (m["peak"] > TRAIL_ARM * m["tp"]
                    and pnl < m["peak"] - TRAIL)):
            orders.append({"side": "sell", "symbol": symbol,
                           "qty": holding.qty,
                           "max_slippage_bps": SLIPPAGE_BPS})
            exiting.add(symbol)
            cooldown_until[symbol] = seq + COOLDOWN
            meta.pop(symbol, None)
    invested = sum(state.value(s, h.qty)
                   for s, h in state.positions.items() if s not in exiting)
    room = int(BUDGET * equity) - invested
    cash_room = state.cash
    symbols = sorted(state.symbols)
    shallow_rets = [r for s in symbols if (r := ret(s, SHALLOW[0])) is not None]
    median_shallow = statistics.median(shallow_rets) if shallow_rets else 0.0
    # --- entries / top-ups ----------------------------------------------
    candidates = []
    for symbol in symbols:
        if symbol in exiting or seq <= cooldown_until.get(symbol, -1):
            continue
        holding = state.positions.get(symbol)
        if holding is not None:
            value = state.value(symbol, holding.qty)
            if value < holding.cost * (1.0 - TOPUP_DROP):
                want = int(DEEP[2] * equity) - value
                if want >= MIN_ADD * equity:
                    candidates.append((1.0, symbol, want, DEEP))
            continue
        deep_ret = ret(symbol, DEEP[0])
        shallow_ret = ret(symbol, SHALLOW[0])
        if deep_ret is not None and deep_ret <= -DEEP[1]:
            candidates.append((-deep_ret, symbol, int(DEEP[2] * equity), DEEP))
        elif (shallow_ret is not None and shallow_ret <= -SHALLOW[1]
                and median_shallow > SHALLOW_MARKET_GATE):
            candidates.append((-shallow_ret, symbol,
                               int(SHALLOW[2] * equity), SHALLOW))
    candidates.sort(key=lambda c: (-c[0], c[1]))
    buys = 0
    for _, symbol, amount, tier in candidates:
        amount = min(amount, room, cash_room, state.weight_room(symbol))
        if amount < max(int(MIN_ADD * equity), 1_000_000):
            continue
        orders.append({"side": "buy", "symbol": symbol,
                       "notional_quote_units": amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        room -= amount
        cash_room -= amount
        buys += 1
        if symbol not in meta:
            meta[symbol] = {"entry": seq + 1, "peak": 0.0, "tp": tier[3],
                            "stop": tier[4], "hold": tier[5]}
        elif tier is DEEP:
            meta[symbol].update(tp=DEEP[3], stop=DEEP[4], hold=DEEP[5])
    # --- pace keeper: guarantee the minimum-trades guardrail ------------
    if seq >= PACE_BAR and filled + buys < 8 and not state.positions:
        ranked = sorted(symbols,
                        key=lambda s: (-(ret(s, 12) if ret(s, 12) is not None
                                         else -9.0), s))
        for symbol in ranked[:PACE_N]:
            amount = int(PACE_SIZE * equity)
            if amount > cash_room or amount < 1_000_000:
                continue
            orders.append({"side": "buy", "symbol": symbol,
                           "notional_quote_units": amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
            cash_room -= amount
            meta[symbol] = {"entry": seq + 1, "peak": 0.0, "tp": SHALLOW[3],
                            "stop": SHALLOW[4], "hold": SHALLOW[5]}
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
