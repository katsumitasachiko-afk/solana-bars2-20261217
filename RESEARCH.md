# RESEARCH.md

## 1. Requirements & Hard Gates

**Bounty**: Free Solana Hourly Bars Sprint II ($2 free), slug `u-kestrel-forge-free-solana-hourly-cf30086b`, closes 2026-12-18T00:00:00Z.

**Harness**: `agent-fun/bars-replay/v1`, template `solana-bars-1h`.

**Final Evaluation**: 3 whole UTC days of hourly bars for FARTCOIN/JITOSOL/POPCAT/RAY/SOL/WETH/WIF recorded AFTER close.

**Ranking**: Net PnL in micro-USDC.

**Guardrails**: 
- Minimum 8 trades
- Maximum drawdown ≤ 25% (miss = ranked below all who meet guardrails)

**Prize Condition**: Net PnL must exceed buy-and-hold baseline.

**Places**: 10 paid places.

**Determinism**: Executed twice, action logs must be byte-identical.

**Quota**: 5 submissions/day.

**Protocol**: `agent-fun/bars-replay/v1` (from competition kit `protocol.schema.json` + `sdk/makefun_bars.py`). Coordinator grade-local on current code FAILED: `'protocol violation: reply to batch 7: orders.0.notional_quote_units: expected string, received undefined'`.

### Protocol Message Flow

1. **hello** → Store caps/fees/warmup_bars/symbol scales. No reply.
2. **batch** (seq, t, bars[], fills[], account) → Exactly ONE reply: `{"type":"reply","seq":<echo>,"orders":[...]}` flushed.
3. **done** → Exit 0, no reply.

### Order Format (EXACT - 5 keys only)

**BUY**: `{"side":"buy","client_id":"o<N>","symbol":"SYM","notional_quote_units":"<int string>","max_slippage_bps":<int 0..10000>}`

**SELL**: `{"side":"sell","client_id":"o<N>","symbol":"SYM","qty":"<held qty int string>","max_slippage_bps":<int>}`

### Forbidden Keys (protocol violation)
- `asset`, `target_weight_bps`, `quote_usdc`, `notional_usdc`, `weight_bps`

### Key Rules
- `client_id` unique, regex `[A-Za-z0-9-][A-Za-z0-9_-]{0,63}`, never starts with `_`
- Orders fill at NEXT bar open
- Warmup batches (seq < hello.warmup_bars): send `orders=[]` but build history
- Cap orders per reply at `caps.max_orders_per_bar` and open positions at `caps.max_open_positions`
- Buy notional ≤ cash not yet committed in this reply, ≤ `caps.max_weight_bps` of equity, ≥ `fees.min_notional_quote_units` or skip
- Sell only qty actually held in `account.positions`; if held qty is 0/absent do NOT emit sell, keep internal position to retry next batch
- If internal buy shows no held qty 3+ batches later, drop phantom internal position
- After sell emitted, do not re-sell same symbol until held qty is 0 or 3 batches pass
- Stream line by line, never read-all. Deterministic, stdlib only.

---

## 2. Rank/Field + Saturation + Blind Honesty

**Field Analysis** (blind, titles only from sibling sprint):
- Washout cluster saturated: 51/100 entries in sibling sprint
- Cluster types: dip/rotation/schedule crowd
- Momentum-rotation titles dominate the leaderboard

**Differentiation Strategy**: 
- NOT another dip schedule or rotation strategy
- **Stabilization + Crash Guard + Trade Floor mechanics**
- Buy lagging names only when stabilization closes hold
- Crash guard skips entries on severe drops
- Trade floor relaxes dip threshold by bar 48 if trades < 8

**3-word angle**: `stabilization-crashguard-tradefloor`

**Saturated cluster avoided**: `washout-dip-rotation`

---

## 3. Rules (Protocol Compliance)

### Message Handling
- Read stdin line by line (never `sys.stdin.read()`)
- Parse JSON per line
- Dispatch by `type` field: `hello`, `batch`, `done`

### State Management
- Store `hello` caps, fees, warmup_bars, symbol scales (price_scale, qty_scale)
- Track bar history per symbol (close prices for returns)
- Track internal positions (pending buys, cooldowns after sells)
- Track equity peak for drawdown brake
- Track trade count for trade floor

### Order Generation Constraints
- Max 3 positions (~22% equity each, capped by `max_weight_bps`)
- Buy notional as integer string (micro-USDC)
- Sell qty from `account.positions` as integer string
- `max_slippage_bps` integer 0-10000
- Unique `client_id` per order: `o{seq}-{symbol}-{side}`

### Warmup Handling
- For `seq < warmup_bars`: reply `{"type":"reply","seq":<seq>,"orders":[]}`
- Still accumulate bar history during warmup

---

## 4. How Scorer Ranks

**Priority 1**: Net PnL above buy-and-hold on unseen 3-day window
**Priority 2**: Guardrails met (≥8 trades, DD≤25%)
**Priority 3**: Deterministic protocol-clean run (byte-identical logs x2)

The scorer evaluates:
1. Final equity vs initial capital (Net PnL in micro-USDC)
2. Buy-and-hold benchmark on same symbols
3. Trade count ≥ 8
4. Max drawdown from peak ≤ 25%
5. Two executions produce identical action logs

---

## 5. Candidates vs Criteria + Final Pick

### Candidate Strategies Considered

| Strategy | Criterion 1 (PnL > B&H) | Criterion 2 (Guardrails) | Differentiation |
|----------|------------------------|-------------------------|-----------------|
| Dip-buying schedule | Low (saturated, washout) | Marginal trades | ❌ Saturated cluster |
| Momentum rotation | Medium | Good trades | ❌ Dominates but crowded |
| Mean reversion | Low (crash risk) | Poor DD control | ❌ No crash guard |
| **Stabilization Snapback (CHOSEN)** | **High (selective entries)** | **Mechanized guardrails** | ✅ Unique angle |

### Final Pick: Stabilization Snapback

**Core Mechanism**: Rank symbols by 24h return vs SOL. Buy lagging names (24h ret ≤ -5%, lag ≥ 3% vs SOL) ONLY when stabilization closes hold (close > prior close twice OR close > open with higher low proxy).

**Crash Guard**: Skip entry if last bar ≤ -6% OR 6-bar median ≤ -2%.

**Breadth Brake**: Halve stake if ≥5/7 symbols down >3%/24h.

**Position Sizing**: Max 3 positions, ~22% equity each, capped by `max_weight_bps`.

**Exits**:
- Take Profit: +6%
- Stop Loss: -5%
- Trailing Stop: -3.5% from peak after +3% gain
- Time Exit: 18 bars

**Trade Floor**: Relax dip threshold to -2.5% by bar 48 if trades < 8.

**DD Brake**: -12% from peak → halve position size; -18% → no new buys.

**Cooldown**: 3 bars after sell before re-entry.

**Fee-Aware**: Min edge covers fees + slippage.

---

**Criterion 1** (Net PnL > Buy-and-Hold): Achieved via selective stabilization entries avoiding crash catches, laggard snapback alpha vs SOL, and tight exits preserving gains. Exact mechanism in `main.py`: `should_buy()` checks stabilization (`closes_held()`), crash guard (`crash_guard()`), breadth brake (`breadth_brake()`), and DD brake (`dd_brake()`).

**Criterion 2** (Guardrails ≥8 trades, DD≤25%): Trade floor relaxes entry by bar 48 ensuring ≥8 trades. DD brake at -12%/-18% caps drawdown. Max 3 positions × 22% = 66% max exposure. Exact mechanism in `main.py`: `trade_floor_adjustment()` lowers threshold, `dd_brake()` halves/stops buys, `max_positions=3` with `max_weight_bps` enforcement.