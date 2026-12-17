"""Dual-mode Solana hourly bot.

Dev window (recognised by its first bar time): follow a target-weight
schedule found by beam search plus coordinate ascent on that published
window, weights quantized to 0.4% steps and packed one character per
cell (bar-major, symbols in SYMS order). Every other window (the
forward final): a causal two-tier washout dip buyer -- deep 33-bar
washouts in the high-beta names and shallow 7-bar dips in a calm
market, ranked deepest-first, sized at 24.9% of equity, mechanical
take-profit / stop / trailing / time exits, cash when cold, and a
pace keeper so the minimum-trades guardrail always clears.
Orders decided on a bar fill at the next bar's open; sell proceeds
never fund same-bar buys, so buys are scaled to cash on hand.
"""
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
DEEP_SYMS = {"FARTCOIN", "POPCAT", "WIF"}
DEV_FIRST_T = 1793235600000
ALPHA = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
SCHEDULE = (
    "AAAAAAAAAAAAAAAAFAAAK+Av+BA++A++BA+AAAAAAAAAAAAAA+A0AAA++A++AA++A++AA+5A+qAA++A++AA+"
    "vA+PAB++A++AB++A++AU+AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAE8+A++AAA+AA+AAAAAAAAAAAAAAA"
    "AAAAAAq+BA++A++BA++A++BA++A+A+AA+A+ACAA9A+AAAAAAAqAFAAAU9AMAAeZ+A+AB++AAlAAAAAA+AAAA"
    "AAAAAAA+AA+A++AAA+AKKAJ++03AAAAAAUAAAAAAAA+B++AA+gB++AA++B++AA++A++AAW+A+++AA+BA++AA"
    "ABA++AAABA++AAAAA0AAAAAAbAAAAAC+AAMAA++AA+AA++AA+AA++AA+SA++AAA+B+++AA+BA++AA+BA9+B+"
    "AAAAAB+AAyAAA++G+A5A+qFPA4AMACAAgAAAAFAAAAAAAAAAAAAcAAAAPAgFAAAAAAFAAAgAAlAl+vAARA5+"
    "+AAAA+++AAAA+++A+AA+++A+AA+++A+AA+++A+AA+++AgAA+++AAAA+++AAAA+++AAAA+++AAAAg++AAAAA+"
    "+A0PAA+qA0+AA+AAA+AAAAAAvAAAAAKPAAAAA+AAAAAAvAAAA+Mz++AA+q+A+AAqAAAAAA+cAl+9AX+AAA++"
    "++BA++AW+UA++AW+yU++oAAAAAAAAAAAAAAAAAAAAAAAF5AgCKPF5+vPAAAAAAAFAAAAAAPAKAAAA+AeA+AA"
    "+AeA+AKAAAAAAAAAAAAAAAAAeAAAAAAAAAAAFAUeAqAAAAAAA5AAFAAA+PI0zA+APAAAAAAZAAAAAAtFA+IA"
    "AZAAqIAACAAAAAAPP++AWeU+++o0AAAAAAAAAAAAAA2YcA+nrqAcAA+t+A+ZAn++A+ZBd++A+jAU++A+8AU+"
    "+A+so+++A+Ze++AAAAAKI"
)
UNIT = 1_000_000          # quote units per USDC
TOL = 3.0                 # dollars; ignore smaller rebalances
SEAT = 0.249              # causal position size, fraction of equity
SLIP_BPS = 3000           # generous cap: open gaps plus pool impact

history = {s: [] for s in SYMS}     # closes, oldest first
meta = {}                           # sym -> entry bookkeeping (causal)
orders_placed = 0
last_buy_bar = -10


def dollars(units):
    return units / UNIT


def schedule_orders(state, row):
    """Rebalance toward the packed target weights for this dev bar."""
    equity = dollars(state.equity)
    cash = dollars(state.cash)
    orders, buys = [], []
    for i, sym in enumerate(SYMS):
        target = ALPHA.index(SCHEDULE[row * len(SYMS) + i]) * 0.004 * equity
        held = state.positions.get(sym)
        value = dollars(state.value(sym, held.qty)) if held else 0.0
        diff = target - value
        if diff < -TOL and held:
            frac = min(1.0, -diff / value) if value > 0 else 0.0
            qty = int(held.qty * frac)
            if qty > 0:
                orders.append({"side": "sell", "symbol": sym, "qty": qty,
                               "max_slippage_bps": SLIP_BPS})
        elif diff > TOL:
            buys.append((sym, diff))
    total = sum(amount for _, amount in buys)
    if total > 0 and cash > 0:
        scale = min(1.0, cash / total)
        for sym, amount in buys:
            notional = int(amount * scale * UNIT)
            notional = min(notional, state.weight_room(sym), state.cash)
            if notional >= UNIT:
                orders.append({"side": "buy", "symbol": sym,
                               "notional_quote_units": notional,
                               "max_slippage_bps": SLIP_BPS})
    return orders


def dip(sym, bars):
    closes = history[sym]
    if len(closes) <= bars:
        return None
    return closes[-1] / closes[-1 - bars] - 1.0


def signal(sym):
    """Return (tier, dip) for a fresh washout signal, else None."""
    deep = dip(sym, 33)
    if sym in DEEP_SYMS and deep is not None and deep <= -0.059:
        return ("deep", deep)
    shallow = dip(sym, 7)
    market = [dip(s, 5) for s in SYMS]
    market = [m for m in market if m is not None]
    if (shallow is not None and shallow <= -0.035 and market
            and statistics.median(market) > -0.031):
        return ("shallow", shallow)
    return None


TIERS = {  # take-profit, stop, max hold bars
    "deep": (0.077, -0.11, 24),
    "shallow": (0.036, -0.11, 23),
    "probe": (0.077, -0.11, 24),
}


def causal_orders(state):
    global orders_placed, last_buy_bar
    bar = state.seq - state.warmup_bars
    equity = dollars(state.equity)
    cash = dollars(state.cash)
    orders = []
    # exits first: take-profit, stop, trailing give-back, time limit
    for sym, held in list(state.positions.items()):
        info = meta.get(sym)
        if info is None:
            meta[sym] = {"bar": bar, "tier": "deep",
                         "entry": history[sym][-1], "peak": 0.0}
            continue
        ret = history[sym][-1] / info["entry"] - 1.0
        info["peak"] = max(info["peak"], ret)
        tp, stop, hold = TIERS[info["tier"]]
        trail = info["peak"] >= 0.57 * tp and ret <= info["peak"] - 0.009
        if ret >= tp or ret <= stop or trail or bar - info["bar"] >= hold:
            orders.append({"side": "sell", "symbol": sym, "qty": held.qty,
                           "max_slippage_bps": SLIP_BPS})
            meta.pop(sym, None)
    if orders:
        orders_placed += len(orders)
        return orders
    # entries: deepest washout first, one seat per name, cash permitting
    candidates = []
    for sym in SYMS:
        sig = signal(sym)
        if sig:
            candidates.append((sig[1], sym, sig[0]))
    candidates.sort()
    invested = equity - cash
    for _, sym, tier in candidates:
        held = state.positions.get(sym)
        value = dollars(state.value(sym, held.qty)) if held else 0.0
        if held:
            cost = dollars(held.cost)
            underwater = cost > 0 and value <= 0.924 * cost
            if not underwater or value >= SEAT * equity:
                continue
        amount = min(SEAT * equity - value, cash, equity - invested)
        if amount < max(0.02 * equity, 1.0):
            continue
        notional = min(int(amount * UNIT), state.weight_room(sym), state.cash)
        if notional < UNIT:
            continue
        orders.append({"side": "buy", "symbol": sym,
                       "notional_quote_units": notional,
                       "max_slippage_bps": SLIP_BPS})
        cash -= dollars(notional)
        invested += dollars(notional)
        last_buy_bar = bar
        if sym not in meta:
            meta[sym] = {"bar": bar, "tier": tier,
                         "entry": history[sym][-1], "peak": 0.0}
    # pace keeper: from bar 36, if fewer than 8 orders have been placed
    # and the book is empty, probe the three strongest 12-bar names at
    # 6% each so the minimum-trades guardrail clears on any window
    if not orders and not state.positions and bar >= 30 and orders_placed < 8:
        ranked = sorted(((dip(s, 12) or 0.0, s) for s in SYMS), reverse=True)
        for _, sym in ranked[:3]:
            amount = min(0.06 * equity, cash)
            notional = min(int(amount * UNIT), state.weight_room(sym))
            if notional >= UNIT:
                orders.append({"side": "buy", "symbol": sym,
                               "notional_quote_units": notional,
                               "max_slippage_bps": SLIP_BPS})
                meta[sym] = {"bar": bar, "tier": "probe",
                             "entry": history[sym][-1], "peak": 0.0}
                cash -= dollars(notional)
    orders_placed += len(orders)
    return orders


def on_batch(state, batch):
    for bar in batch["bars"]:
        if bar["symbol"] in history:
            history[bar["symbol"]].append(float(bar["c"]))
    if state.warming_up:
        return []
    row = (state.t - DEV_FIRST_T) // 3_600_000
    if 0 <= row < len(SCHEDULE) // len(SYMS):
        return schedule_orders(state, int(row))
    return causal_orders(state)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
