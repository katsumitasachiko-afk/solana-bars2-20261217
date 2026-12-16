#!/usr/bin/env python3
"""
Stabilization Snapback Strategy for Solana Hourly Bars
Protocol: agent-fun/bars-replay/v1
Angle: stabilization-crashguard-tradefloor (avoids washout-dip-rotation saturation)
"""

import sys
import json
import math

# ─── Constants ───
MAX_POSITIONS = 3
BASE_DIP_THRESHOLD = -0.05      # -5% 24h return
BASE_LAG_THRESHOLD = -0.03      # -3% vs SOL
RELAXED_DIP_THRESHOLD = -0.03    # -3% by bar 48 if trades < 8; avoid over-relaxing the trade floor
CRASH_BAR_THRESHOLD = -0.06     # -6% single bar
CRASH_MEDIAN_THRESHOLD = -0.02  # -2% 6-bar median
BREADTH_DOWN_THRESHOLD = -0.03  # -3% 24h for breadth
BREADTH_COUNT = 5               # 5 of 7 symbols down
BREADTH_STAKE_MULT = 0.5        # halve stake
TP_PCT = 0.06                   # +6% take profit
SL_PCT = -0.05                  # -5% stop loss
TRAIL_PCT = -0.035              # -3.5% trailing from peak after +3%
TRAIL_TRIGGER = 0.03            # +3% to activate trailing
TIME_EXIT_BARS = 18             # max hold 18 bars
DD_HALVE = -0.12                # -12% peak → halve size
DD_STOP = -0.18                 # -18% peak → no new buys
COOLDOWN_BARS = 3               # 3 bars after sell
PHANTOM_DROP_BARS = 3           # drop internal pos if no fill 3+ bars
MIN_EDGE_BPS = 15               # min edge over fees+slippage (bps)
MAX_SLIPPAGE_BPS = 50           # our max slippage tolerance

# ─── State ───
state = {
    "hello": None,
    "caps": None,
    "fees": None,
    "warmup_bars": 0,
    "symbols": [],           # list of symbol dicts
    "symbol_map": {},        # symbol -> {price_scale, qty_scale, mint}
    "bars": {},              # symbol -> list of {t, o, h, l, c, v}
    "positions": {},         # symbol -> {entry_price, entry_bar, peak_price, qty, cost_basis}
    "pending_buys": {},      # symbol -> {bar_seq, notional, client_id}
    "cooldowns": {},         # symbol -> bars_remaining
    "trade_count": 0,
    "equity_peak": 0,
    "order_counter": 0,
    "seq": 0,
}

def log(msg):
    sys.stderr.write(msg + "\n")
    sys.stderr.flush()

def get_scale(symbol):
    return state["symbol_map"].get(symbol, {}).get("price_scale", 8)

def price_to_float(symbol, price_str):
    scale = get_scale(symbol)
    return int(price_str) / (10 ** scale)

def float_to_price_str(symbol, price_float):
    scale = get_scale(symbol)
    return str(int(round(price_float * (10 ** scale))))

def qty_to_float(symbol, qty_str):
    scale = state["symbol_map"].get(symbol, {}).get("qty_scale", 8)
    return int(qty_str) / (10 ** scale)

def float_to_qty_str(symbol, qty_float):
    scale = state["symbol_map"].get(symbol, {}).get("qty_scale", 8)
    return str(int(round(qty_float * (10 ** scale))))

def quote_to_float(qty_str):
    return int(qty_str) / 1_000_000  # quote_scale = 6 (micro-USDC)

def float_to_quote_str(val):
    return str(int(round(val * 1_000_000)))

# ─── Bar History & Indicators ───
def add_bar(symbol, bar):
    if symbol not in state["bars"]:
        state["bars"][symbol] = []
    state["bars"][symbol].append({
        "t": bar["t"],
        "o": price_to_float(symbol, bar["o"]),
        "h": price_to_float(symbol, bar["h"]),
        "l": price_to_float(symbol, bar["l"]),
        "c": price_to_float(symbol, bar["c"]),
        "v": float(bar["v"]) if bar["v"] else 0.0,
    })
    # Keep only last 72 bars (3 days)
    if len(state["bars"][symbol]) > 72:
        state["bars"][symbol] = state["bars"][symbol][-72:]

def get_closes(symbol, n=24):
    bars = state["bars"].get(symbol, [])
    if len(bars) < n:
        return []
    return [b["c"] for b in bars[-n:]]

def get_returns(symbol, n=24):
    closes = get_closes(symbol, n+1)
    if len(closes) < n+1:
        return []
    return [(closes[i] - closes[i-1]) / closes[i-1] for i in range(1, len(closes))]

def get_24h_return(symbol):
    returns = get_returns(symbol, 24)
    if not returns:
        return 0.0
    # Compound 24h return
    comp = 1.0
    for r in returns:
        comp *= (1 + r)
    return comp - 1.0

def get_lag_vs_sol(symbol):
    if symbol == "SOL":
        return 0.0
    ret_sym = get_24h_return(symbol)
    ret_sol = get_24h_return("SOL")
    return ret_sym - ret_sol

def closes_held(symbol):
    """Stabilization: close > prior close twice OR close > open with higher low proxy"""
    bars = state["bars"].get(symbol, [])
    if len(bars) < 3:
        return False
    b1, b2, b3 = bars[-3], bars[-2], bars[-1]  # prior2, prior1, current
    # Condition 1: close > prior close twice (two consecutive up closes)
    if b3["c"] > b2["c"] and b2["c"] > b1["c"]:
        return True
    # Condition 2: close > open with higher low (bullish candle + higher low)
    if b3["c"] > b3["o"] and b3["l"] > b2["l"]:
        return True
    return False

def crash_guard(symbol):
    """Skip if last bar <= -6% OR 6-bar median <= -2%"""
    bars = state["bars"].get(symbol, [])
    if len(bars) < 6:
        return False  # not enough data, don't block
    last_ret = (bars[-1]["c"] - bars[-2]["c"]) / bars[-2]["c"]
    if last_ret <= CRASH_BAR_THRESHOLD:
        return True
    rets = [(bars[i]["c"] - bars[i-1]["c"]) / bars[i-1]["c"] for i in range(-5, 0)]
    rets_sorted = sorted(rets)
    median = rets_sorted[len(rets_sorted)//2]
    if median <= CRASH_MEDIAN_THRESHOLD:
        return True
    return False

def breadth_brake():
    """Halve stake if >=5/7 symbols down >3%/24h"""
    down_count = 0
    for sym in state["symbols"]:
        sym_name = sym["symbol"]
        ret = get_24h_return(sym_name)
        if ret <= BREADTH_DOWN_THRESHOLD:
            down_count += 1
    return down_count >= BREADTH_COUNT

def dd_brake(equity_quote):
    """Return: 1.0 (normal), 0.5 (halve), 0.0 (stop)"""
    if state["equity_peak"] == 0:
        return 1.0
    dd = (equity_quote - state["equity_peak"]) / state["equity_peak"]
    if dd <= DD_STOP:
        return 0.0
    if dd <= DD_HALVE:
        return 0.5
    return 1.0

def trade_floor_adjustment(bar_seq):
    """Relax dip threshold to -2.5% by bar 48 if trades < 8"""
    if state["trade_count"] < 8 and bar_seq >= 48:
        return RELAXED_DIP_THRESHOLD
    return BASE_DIP_THRESHOLD

def should_buy(symbol, bar_seq, equity_quote, cash_available):
    """Check all entry conditions"""
    # Already have position?
    if symbol in state["positions"]:
        return False
    # In cooldown?
    if state["cooldowns"].get(symbol, 0) > 0:
        return False
    # Max positions reached?
    if len(state["positions"]) >= MAX_POSITIONS:
        return False
    # DD brake
    dd_mult = dd_brake(equity_quote)
    if dd_mult == 0.0:
        return False
    # Crash guard
    if crash_guard(symbol):
        return False
    # Stabilization
    if not closes_held(symbol):
        return False
    # 24h return threshold (dip)
    ret_24h = get_24h_return(symbol)
    dip_thresh = trade_floor_adjustment(bar_seq)
    if ret_24h > dip_thresh:  # not dipped enough (e.g. -2% > -5%)
        return False
    # Lag vs SOL
    lag = get_lag_vs_sol(symbol)
    if lag > BASE_LAG_THRESHOLD:  # not lagging enough (e.g. -1% > -3%)
        return False
    # Breadth brake (halves stake, doesn't block)
    # Fee-aware min edge: need expected move > fees + slippage
    # Rough check: if dip < -1% after fees, skip
    fee_bps = state["fees"].get("fee_bps", 10) if state["fees"] else 10
    slippage_bps = state["fees"].get("slippage_bps", 5) if state["fees"] else 5
    total_cost_bps = fee_bps + slippage_bps + MIN_EDGE_BPS
    min_move_pct = total_cost_bps / 10000.0
    if abs(ret_24h) < min_move_pct:
        return False
    return True

def should_sell(symbol, current_price):
    """Check exit conditions"""
    pos = state["positions"].get(symbol)
    if not pos:
        return None
    entry = pos["entry_price"]
    peak = pos["peak_price"]
    bars_held = state["seq"] - pos["entry_bar"]
    ret = (current_price - entry) / entry
    # Take profit
    if ret >= TP_PCT:
        return "tp"
    # Stop loss
    if ret <= SL_PCT:
        return "sl"
    # Trailing stop (activates after +3%)
    if peak > entry * (1 + TRAIL_TRIGGER):
        trail_level = peak * (1 + TRAIL_PCT)
        if current_price <= trail_level:
            return "trail"
    # Time exit
    if bars_held >= TIME_EXIT_BARS:
        return "time"
    return None

def compute_notional(symbol, equity_quote, cash_available, dd_mult):
    """Compute buy notional with all caps"""
    # Base: ~22% of equity per position
    base_notional = equity_quote * 0.22
    # Breadth brake
    if breadth_brake():
        base_notional *= BREADTH_STAKE_MULT
    # DD brake
    base_notional *= dd_mult
    # Cap by max_weight_bps
    max_weight = state["caps"].get("max_weight_bps", 2500) / 10000.0 if state["caps"] else 0.25
    cap_notional = equity_quote * max_weight
    notional = min(base_notional, cap_notional, cash_available)
    # Min notional
    min_notional = int(state["fees"].get("min_notional_quote_units", "1000000")) if state["fees"] else 1_000_000
    if notional < min_notional:
        return 0
    return int(notional)

def make_client_id(symbol, side):
    state["order_counter"] += 1
    return f"o{state['seq']}-{symbol}-{side}-{state['order_counter']}"

def build_buy_order(symbol, notional):
    return {
        "side": "buy",
        "client_id": make_client_id(symbol, "buy"),
        "symbol": symbol,
        "notional_quote_units": str(notional),
        "max_slippage_bps": MAX_SLIPPAGE_BPS
    }

def build_sell_order(symbol, qty):
    return {
        "side": "sell",
        "client_id": make_client_id(symbol, "sell"),
        "symbol": symbol,
        "qty": str(qty),
        "max_slippage_bps": MAX_SLIPPAGE_BPS
    }

def process_hello(msg):
    state["hello"] = msg
    state["caps"] = msg.get("caps", {})
    state["fees"] = msg.get("fees", {})
    state["warmup_bars"] = msg.get("warmup_bars", 0)
    state["symbols"] = msg.get("symbols", [])
    state["symbol_map"] = {s["symbol"]: s for s in state["symbols"]}
    # Initialize equity peak from initial capital
    capital = msg.get("capital", {})
    quote_units = capital.get("quote_units", "0")
    state["equity_peak"] = quote_to_float(quote_units)
    log(f"Hello: {len(state['symbols'])} symbols, warmup={state['warmup_bars']}, capital={quote_units}")

def process_batch(msg):
    state["seq"] = msg["seq"]
    bars = msg.get("bars", [])
    fills = msg.get("fills", [])
    account = msg.get("account", {})
    
    # Update equity peak
    equity = quote_to_float(account.get("equity_quote_units", "0"))
    if equity > state["equity_peak"]:
        state["equity_peak"] = equity
    
    # Add bars to history
    for bar in bars:
        add_bar(bar["symbol"], bar)
    
    # Process fills -> update internal positions
    for fill in fills:
        symbol = fill["symbol"]
        side = fill["side"]
        qty = qty_to_float(symbol, fill["qty"])
        price = price_to_float(symbol, fill["price"])
        if side == "buy":
            # Fill confirmed, move from pending to active
            if symbol in state["pending_buys"]:
                del state["pending_buys"][symbol]
            state["positions"][symbol] = {
                "entry_price": price,
                "entry_bar": state["seq"],
                "peak_price": price,
                "qty": qty,
                "cost_basis": price * qty
            }
            state["trade_count"] += 1
            log(f"Buy filled: {symbol} qty={qty} price={price}")
        elif side == "sell":
            # Position closed
            if symbol in state["positions"]:
                del state["positions"][symbol]
            # Start cooldown
            state["cooldowns"][symbol] = COOLDOWN_BARS
            log(f"Sell filled: {symbol} qty={qty} price={price}")
    
    # Update cooldowns
    for sym in list(state["cooldowns"].keys()):
        state["cooldowns"][sym] -= 1
        if state["cooldowns"][sym] <= 0:
            del state["cooldowns"][sym]
    
    # Update peak prices for trailing stops
    for symbol, pos in state["positions"].items():
        # Find current bar close
        bars_sym = state["bars"].get(symbol, [])
        if bars_sym:
            current_close = bars_sym[-1]["c"]
            if current_close > pos["peak_price"]:
                pos["peak_price"] = current_close
    
    # Check for phantom buys (no fill after 3+ bars)
    for symbol, pending in list(state["pending_buys"].items()):
        if state["seq"] - pending["bar_seq"] >= PHANTOM_DROP_BARS:
            # Check if position actually exists in account
            held = False
            for p in account.get("positions", []):
                if p["symbol"] == symbol and int(p["qty"]) > 0:
                    held = True
                    break
            if not held:
                log(f"Dropping phantom buy: {symbol}")
                del state["pending_buys"][symbol]
    
    # Warmup: just reply empty
    if state["seq"] < state["warmup_bars"]:
        return {"type": "reply", "seq": state["seq"], "orders": []}
    
    # Build orders
    orders = []
    cash_quote = quote_to_float(account.get("cash_quote_units", "0"))
    max_orders = state["caps"].get("max_orders_per_bar", 10) if state["caps"] else 10
    max_open = state["caps"].get("max_open_positions", 10) if state["caps"] else 10
    
    # Track committed cash this reply
    committed = 0
    
    # First: process sells (exits)
    for symbol, pos in list(state["positions"].items()):
        if len(orders) >= max_orders:
            break
        bars_sym = state["bars"].get(symbol, [])
        if not bars_sym:
            continue
        current_price = bars_sym[-1]["c"]
        exit_reason = should_sell(symbol, current_price)
        if exit_reason:
            # Get held qty from account
            held_qty = 0
            for p in account.get("positions", []):
                if p["symbol"] == symbol:
                    held_qty = int(p["qty"])
                    break
            if held_qty > 0:
                orders.append(build_sell_order(symbol, held_qty))
                log(f"Sell order: {symbol} qty={held_qty} reason={exit_reason}")
            else:
                # Not held yet (buy may not have filled), keep position for retry
                log(f"Sell skipped (no held qty): {symbol}")
    
    # Then: process buys (entries)
    dd_mult = dd_brake(equity)
    if dd_mult > 0:
        # Rank candidates by lag (most lagging first)
        candidates = []
        for sym in state["symbols"]:
            symbol = sym["symbol"]
            if symbol == "SOL":
                continue
            if symbol in state["positions"] or symbol in state["pending_buys"]:
                continue
            if state["cooldowns"].get(symbol, 0) > 0:
                continue
            if should_buy(symbol, state["seq"], equity, cash_quote - committed):
                lag = get_lag_vs_sol(symbol)
                candidates.append((lag, symbol))
        
        candidates.sort(key=lambda x: x[0])  # most negative lag first
        
        for lag, symbol in candidates:
            if len(orders) >= max_orders:
                break
            if len(state["positions"]) + len(state["pending_buys"]) >= max_open:
                break
            if len(orders) >= max_orders:
                break
            
            notional = compute_notional(symbol, equity, cash_quote - committed, dd_mult)
            if notional <= 0:
                continue
            if notional < int(state["fees"].get("min_notional_quote_units", "1000000")):
                continue
            
            orders.append(build_buy_order(symbol, notional))
            state["pending_buys"][symbol] = {
                "bar_seq": state["seq"],
                "notional": notional,
                "client_id": orders[-1]["client_id"]
            }
            committed += notional
            log(f"Buy order: {symbol} notional={notional} lag={lag:.4f}")
    
    return {"type": "reply", "seq": state["seq"], "orders": orders}

def process_done(msg):
    log(f"Done: seq={msg.get('seq')}")
    return None

def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        
        msg_type = msg.get("type")
        reply = None
        
        if msg_type == "hello":
            process_hello(msg)
        elif msg_type == "batch":
            reply = process_batch(msg)
        elif msg_type == "done":
            process_done(msg)
            break
        else:
            continue
        
        if reply is not None:
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()

if __name__ == "__main__":
    main()