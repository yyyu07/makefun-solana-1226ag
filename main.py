#!/usr/bin/env python3
"""Deterministic momentum bot for agent-fun/bars-replay/v1 (solana-bars-1h).
Raw line protocol, no SDK: one JSON line in per message, exactly one flushed
JSON reply per batch echoing its seq, nothing else on stdout. Orders fill at
the next bar's open; sell proceeds cannot fund a same-reply buy, so rotation
buys wait one batch. Long only, no clock/random. Strategy: rank by blended
6/12/24-bar return (volatility-dampened) every 12 bars, hold the top 4 in a
confirmed uptrend near the 25% weight cap, cash otherwise; hysteresis, a 5%
stop and a trailing stop limit churn (v1 churned 44 trades for -694 USDC)."""
import json
import sys

hist, entry_px, peak_px = {}, {}, {}  # closes / entry close / peak close
pending, orders_sent, oid = None, 0, 0


def score(closes):
    """Blended trailing return, dampened by hourly volatility."""
    n = len(closes)
    if n < 4:
        return None
    total, wsum = 0.0, 0.0
    for look, w in ((6, 0.25), (12, 0.35), (24, 0.4)):
        k = min(look, n - 1)
        total += w * (closes[-1] / closes[-1 - k] - 1.0)
        wsum += w
    rets = [closes[i] / closes[i - 1] - 1.0 for i in range(max(1, n - 24), n)]
    mean = sum(rets) / len(rets)
    vol = (sum((r - mean) ** 2 for r in rets) / len(rets)) ** 0.5
    return (total / wsum) / (1.0 + 8.0 * vol)


def target(symbols, held, force=False):
    ranked, everyone = [], []
    for s in symbols:
        closes = hist.get(s, [])
        sc = score(closes)
        if sc is None:
            continue
        everyone.append((sc, s))
        k = min(24, len(closes) - 1)
        sma = sum(closes[-24:]) / len(closes[-24:])
        # Confirmed uptrend, but not chasing a close stretched >4% over its mean.
        uptrend = (closes[-1] / closes[-1 - k] - 1.0 > 0.005
                   and sma < closes[-1] < 1.04 * sma)
        if (sc > 0.003 and uptrend) or (s in held and sc > 0.0):
            ranked.append((sc, s))
    ranked.sort(key=lambda x: (-x[0], x[1]))
    if force and not ranked:
        # Guardrail insurance: late in the window with too few trades sent,
        # hold the two least-bad names rather than fail the 8-trade minimum.
        everyone.sort(key=lambda x: (-x[0], x[1]))
        return [s for _, s in everyone[:2]]
    return [s for _, s in ranked[:4]]


def sell_order(state, symbol):
    global oid
    oid += 1
    return {"side": "sell", "client_id": f"o{oid}", "symbol": symbol,
            "qty": str(state["positions"][symbol]), "max_slippage_bps": 300}


def make_orders(state, want):
    """Sell held names outside `want`; buy missing ones if no sells went out."""
    global pending, orders_sent
    held = state["positions"]
    orders = []
    for s in sorted(held):
        if s not in want:
            orders.append(sell_order(state, s))
            entry_px.pop(s, None); peak_px.pop(s, None)
    if orders:
        pending = want
    else:
        orders = buy_orders(state, want)
    orders_sent += len(orders)
    return orders


def buy_orders(state, want):
    global oid
    held = state["positions"]
    missing = [s for s in want if s not in held and hist.get(s)]
    if not missing:
        return []
    cap = state["max_weight_bps"] * state["equity"] // 10000
    slice_ = min(cap * 96 // 100, state["cash"] // len(missing))
    orders = []
    for s in missing:
        if slice_ < state["min_notional"]:
            break
        oid += 1
        orders.append({"side": "buy", "client_id": f"o{oid}", "symbol": s,
                       "notional_quote_units": str(slice_),
                       "max_slippage_bps": 300})
        entry_px[s] = peak_px[s] = hist[s][-1]
    return orders


def on_batch(state, batch):
    global pending, orders_sent
    for bar in batch["bars"]:
        close = float(bar["c"])
        if close > 0:  # a zero/negative print would poison every ratio
            hist.setdefault(bar["symbol"], []).append(close)
    eff = batch["seq"] - state["warmup"]
    if eff < 0:
        return []
    if pending is not None:
        want, pending = pending, None
        orders = buy_orders(state, want)
        orders_sent += len(orders)
        return orders
    # Stops between rebalances: 5% below entry, or 3.5% below the peak once
    # the position has been up 2% (lock in a move instead of giving it back).
    for s in state["positions"]:
        if hist.get(s):
            peak_px[s] = max(peak_px.get(s, hist[s][-1]), hist[s][-1])
    stops = [s for s in sorted(state["positions"])
             if s in entry_px and hist.get(s) and (
                 hist[s][-1] < 0.95 * entry_px[s]
                 or (peak_px.get(s, 0) > 1.02 * entry_px[s]
                     and hist[s][-1] < 0.965 * peak_px[s]))]
    if stops:
        out = []
        for s in stops:
            out.append(sell_order(state, s))
            entry_px.pop(s, None); peak_px.pop(s, None)
        orders_sent += len(out)
        return out
    # First look after 6 bars (the final window is only 72), then every 12.
    if eff % 12 == 6 or (eff == 0 and state["warmup"] >= 12):
        force = eff >= 42 and orders_sent < 8
        return make_orders(state, target(state["symbols"],
                                         state["positions"], force))
    return []


def main():
    state = None
    for line in sys.stdin:
        if not line.strip():
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            state = {"symbols": [s["symbol"] for s in msg["symbols"]],
                     "warmup": msg.get("warmup_bars", 0),
                     "max_weight_bps": msg["caps"]["max_weight_bps"],
                     "min_notional": int(msg["fees"]["min_notional_quote_units"]),
                     "cash": int(msg["capital"]["quote_units"]),
                     "equity": int(msg["capital"]["quote_units"]),
                     "positions": {}}
        elif kind == "batch":
            acct = msg["account"]
            state["cash"] = int(acct["cash_quote_units"])
            state["equity"] = int(acct["equity_quote_units"])
            state["positions"] = {p["symbol"]: int(p["qty"])
                                  for p in acct["positions"]}
            try:
                orders = on_batch(state, msg)
            except Exception:
                orders = []  # a missed batch beats a dead process
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
