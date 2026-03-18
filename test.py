"""
NIFTY Options Reversal Strategy — Real-Time API Polling Edition
===============================================================
- Polls NIFTY LTP every second via fyers.quotes()
- Builds 5min candles LIVE from LTP ticks (no history fetch during market)
- Seeds today's closed candles ONCE at startup via history API
- Pattern detection on every new candle close
- Breakout + SL/Target checked on every LTP poll
- Hard close at 3:00 PM
"""

import time
from datetime import datetime, timedelta
import pytz

IST = pytz.timezone("Asia/Kolkata")
from fyers_apiv3 import fyersModel

# ─────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────
CLIENT_ID    = "ZDVT1ZAO28-100"   # ← Replace with your Fyers client ID
KEY_FILE     = "daily_key.txt"    # Access token file

SYMBOL       = "NSE:NIFTY50-INDEX"
LOT_SIZE     = 65
LOTS         = 1
QTY          = LOT_SIZE * LOTS
CANDLE_TF    = 5                  # 5 min candles
OTM_FACTOR   = 0.10
CANDLE_HISTORY_COUNT = 20

MARKET_OPEN_H,  MARKET_OPEN_M  = 9,  15
MARKET_CLOSE_H, MARKET_CLOSE_M = 15, 0

POLL_INTERVAL = 1                 # seconds between LTP polls




# ─────────────────────────────────────────────
# STATE
# ─────────────────────────────────────────────
class State:
    def __init__(self):
        self.ltp            = None    # latest NIFTY price
        self.candles        = []      # list of CLOSED 5min candles [ts,o,h,l,c,v]
        self.current_candle = None    # candle being built right now
        self.position       = None    # open position dict
        self.pending_signal = None    # pattern signal waiting for breakout
        self.fyers          = None
        self.trades         = []
        self.total_pnl      = 0.0

state = State()

# ─────────────────────────────────────────────
# TIME HELPERS
# ─────────────────────────────────────────────
def is_market_open():
    t     = datetime.now(IST)
    start = t.replace(hour=MARKET_OPEN_H,  minute=MARKET_OPEN_M,  second=0, microsecond=0)
    end   = t.replace(hour=MARKET_CLOSE_H, minute=MARKET_CLOSE_M, second=0, microsecond=0)
    return start <= t < end

def is_close_time():
    t   = datetime.now(IST)
    end = t.replace(hour=MARKET_CLOSE_H, minute=MARKET_CLOSE_M, second=0, microsecond=0)
    return t >= end

def candle_slot(dt):
    """Return the 5min slot start time for a given datetime."""
    minutes = (dt.hour * 60 + dt.minute)
    slot    = (minutes // CANDLE_TF) * CANDLE_TF
    return dt.replace(hour=slot // 60, minute=slot % 60, second=0, microsecond=0)

# ─────────────────────────────────────────────
# FYERS INIT
# ─────────────────────────────────────────────
def init_fyers():
    print(f"[INIT] Reading token from: {KEY_FILE}")
    with open(KEY_FILE, "r") as f:
        token = f.read().strip()
    print(f"[INIT] Token loaded. Length={len(token)}")
    fyers = fyersModel.FyersModel(
        client_id=CLIENT_ID,
        token=token,
        is_async=False,
        log_path=""
    )
    print("[INIT] Fyers initialized successfully.")
    return fyers

# ─────────────────────────────────────────────
# GET LIVE LTP
# ─────────────────────────────────────────────
def get_ltp():
    try:
        resp = state.fyers.quotes({"symbols": SYMBOL})
        if resp.get("s") == "ok":
            ltp = float(resp["d"][0]["v"]["lp"])
            return ltp
        else:
            print("[ERROR]", f"[LTP] API error: {resp}")
            return None
    except Exception as e:
        print("[ERROR]", f"[LTP] Exception: {e}")
        return None

# ─────────────────────────────────────────────
# SEED TODAY'S CLOSED CANDLES AT STARTUP
# (called ONCE before market open or at start)
# ─────────────────────────────────────────────
def seed_candles():
    """
    Fetch today's already-closed 5min candles from history API.
    Called ONCE at startup. After this, candles are built live from LTP.
    """
    try:
        today = datetime.now(IST).strftime("%Y-%m-%d")
        print(f"[SEED] Fetching today's ({today}) closed candles from history API...")

        resp = state.fyers.history({
            "symbol"     : SYMBOL,
            "resolution" : str(CANDLE_TF),
            "date_format": "1",
            "range_from" : today,
            "range_to"   : today,
            "cont_flag"  : "1"
        })

        if resp.get("s") != "ok":
            print("[ERROR]", f"[SEED] History API error: {resp}")
            return

        raw = resp.get("candles", [])
        print(f"[SEED] Raw candles from API: {len(raw)}")

        # Filter only today's candles and exclude the last one
        # (last candle from history may be incomplete/current)
        today_ts_start = datetime.now(IST).replace(
            hour=MARKET_OPEN_H, minute=MARKET_OPEN_M, second=0, microsecond=0
        ).timestamp()

        today_candles = [c for c in raw if c[0] >= today_ts_start]
        closed        = today_candles[:-1] if today_candles else []
        state.candles = closed[-CANDLE_HISTORY_COUNT:]

        print(f"[SEED] Today's closed candles loaded: {len(state.candles)}")
        if state.candles:
            first = datetime.fromtimestamp(state.candles[0][0]).strftime("%H:%M")
            last  = datetime.fromtimestamp(state.candles[-1][0]).strftime("%H:%M")
            print(f"[SEED] Candle range: {first} → {last}")
        else:
            print("[SEED] No closed candles yet today (market just opened or first candle in progress).")

    except Exception as e:
        print("[ERROR]", f"[SEED] Exception: {e}")

# ─────────────────────────────────────────────
# LIVE CANDLE BUILDER
# Called on every LTP poll — builds candle in real-time
# Returns True when a new candle just closed
# ─────────────────────────────────────────────
def update_candle(ltp):
    now  = datetime.now(IST)
    slot = candle_slot(now)
    cc   = state.current_candle

    # First ever tick
    if cc is None:
        state.current_candle = {
            "ts": slot, "open": ltp, "high": ltp, "low": ltp, "close": ltp
        }
        print(f"[CANDLE] Started first live candle at slot {slot.strftime('%H:%M')} | open={ltp}")
        return False

    # New 5min slot started → close current candle, start new one
    if slot > cc["ts"]:
        closed_candle = [
            cc["ts"].timestamp(),
            cc["open"], cc["high"], cc["low"], cc["close"], 0
        ]
        state.candles.append(closed_candle)
        if len(state.candles) > CANDLE_HISTORY_COUNT:
            state.candles.pop(0)

        print(f"[CANDLE] ★ CLOSED [{cc['ts'].strftime('%H:%M')}] "
                 f"O={cc['open']} H={cc['high']} L={cc['low']} C={cc['close']} "
                 f"| Total closed candles: {len(state.candles)}")

        state.current_candle = {
            "ts": slot, "open": ltp, "high": ltp, "low": ltp, "close": ltp
        }
        print(f"[CANDLE] Started new candle at slot {slot.strftime('%H:%M')} | open={ltp}")
        return True   # ← new candle closed

    # Same slot — update current candle OHLC
    cc["high"]  = max(cc["high"], ltp)
    cc["low"]   = min(cc["low"],  ltp)
    cc["close"] = ltp
    return False

# ─────────────────────────────────────────────
# PATTERN DETECTION
# ─────────────────────────────────────────────
def detect_pattern(candles):
    """
    Candle: [ts, open, high, low, close, vol]
    Index:   0    1     2     3    4      5

    Smooth bearish: lower high + lower low + close < open
    Smooth bullish: higher high + higher low + close > open
    Returns most recent 3 candles if pattern ends at last candle.
    """
    print(f"[PATTERN] Running detection on {len(candles)} closed candles...")

    if len(candles) < 3:
        print("[WARNING]", f"[PATTERN] Need at least 3 closed candles, have {len(candles)}. Waiting...")
        return None

    def is_bearish(c): return c[4] < c[1]
    def is_bullish(c): return c[4] > c[1]

    def smooth_bearish(prev, curr):
        return curr[2] < prev[2] and curr[3] < prev[3] and is_bearish(curr)

    def smooth_bullish(prev, curr):
        return curr[2] > prev[2] and curr[3] > prev[3] and is_bullish(curr)

    latest_pattern = None
    bear_run = []
    bull_run = []

    for i in range(len(candles)):
        c    = candles[i]
        prev = candles[i - 1] if i > 0 else None

        # Update bear run
        if prev and bear_run and smooth_bearish(prev, c):
            bear_run.append(c)
        else:
            bear_run = [c] if is_bearish(c) else []

        # Update bull run
        if prev and bull_run and smooth_bullish(prev, c):
            bull_run.append(c)
        else:
            bull_run = [c] if is_bullish(c) else []

        # If run >= 3, record as latest pattern (always latest 3)
        if len(bear_run) >= 3:
            r = bear_run[-3:]
            print(f"[PATTERN] Bearish run={len(bear_run)} | Using C1={r[0][2]} C3={r[2][2]}")
            latest_pattern = ("bearish", r[0], r[1], r[2])

        if len(bull_run) >= 3:
            r = bull_run[-3:]
            print(f"[PATTERN] Bullish run={len(bull_run)} | Using C1={r[0][3]} C3={r[2][3]}")
            latest_pattern = ("bullish", r[0], r[1], r[2])

    if latest_pattern:
        direction = latest_pattern[0]
        r = latest_pattern[1], latest_pattern[2], latest_pattern[3]
        print(f"[PATTERN] ★ {direction.upper()} EXHAUSTION FOUND ★")
        print(f"[PATTERN]   C1 → O={r[0][1]} H={r[0][2]} L={r[0][3]} C={r[0][4]}")
        print(f"[PATTERN]   C2 → O={r[1][1]} H={r[1][2]} L={r[1][3]} C={r[1][4]}")
        print(f"[PATTERN]   C3 → O={r[2][1]} H={r[2][2]} L={r[2][3]} C={r[2][4]}")
        return latest_pattern

    print("[PATTERN] No valid pattern found in current candles.")
    return None

# ─────────────────────────────────────────────
# OPTION CHAIN
# ─────────────────────────────────────────────
def get_atm_strike(price):
    return round(price / 50) * 50

def fetch_option_data(opt_type):
    try:
        nifty_ltp  = state.ltp
        atm_strike = get_atm_strike(nifty_ltp)
        print(f"[OPTIONS] Fetching chain | NIFTY={nifty_ltp} ATM={atm_strike} type={opt_type}")

        resp = state.fyers.optionchain(data={
            "symbol"     : "NSE:NIFTY50-INDEX",
            "strikecount": 20,
            "timestamp"  : ""
        })

        print(f"[OPTIONS] API status: {resp.get('s')}")
        if resp.get("s") != "ok":
            print("[ERROR]", f"[OPTIONS] API error: {resp}")
            return None, None, None, None

        options = resp.get("data", {}).get("optionsChain", [])
        print(f"[OPTIONS] Total rows: {len(options)}")
        if not options:
            print("[ERROR]", "[OPTIONS] Empty optionsChain")
            return None, None, None, None

        print(f"[OPTIONS] Sample row: {options[0]}")

        filtered = [o for o in options if o.get("option_type") == opt_type]
        print(f"[OPTIONS] {opt_type} rows: {len(filtered)}")
        if not filtered:
            print("[ERROR]", f"[OPTIONS] No {opt_type} rows found")
            return None, None, None, None

        # Find ATM
        atm_sym, atm_prem, target_premium = None, None, None
        for opt in filtered:
            if int(opt["strike_price"]) == int(atm_strike):
                prem = float(opt["ltp"])
                if prem > 0:
                    atm_sym, atm_prem = opt["symbol"], prem
                    target_premium    = prem * OTM_FACTOR
                    print(f"[OPTIONS] ATM {opt_type}: {atm_sym} @ {atm_prem:.2f} | OTM target premium: {target_premium:.2f}")
                    break

        if not atm_sym:
            closest = min(filtered, key=lambda o: abs(int(o["strike_price"]) - int(atm_strike)))
            prem = float(closest["ltp"])
            if prem > 0:
                atm_sym, atm_prem = closest["symbol"], prem
                atm_strike        = int(closest["strike_price"])
                target_premium    = prem * OTM_FACTOR
                print("[WARNING]", f"[OPTIONS] ATM fallback → {atm_strike}: {atm_sym} @ {atm_prem:.2f}")
            else:
                print("[ERROR]", "[OPTIONS] ATM premium is 0. Aborting.")
                return None, None, None, None

        # Find OTM
        otm_sym, otm_prem, best_diff = None, None, float("inf")
        for opt in filtered:
            strike = int(opt["strike_price"])
            prem   = float(opt["ltp"])
            if prem <= 0: continue
            if opt_type == "CE" and strike <= atm_strike: continue
            if opt_type == "PE" and strike >= atm_strike: continue
            diff = abs(prem - target_premium)
            if diff < best_diff:
                best_diff = diff
                otm_sym, otm_prem = opt["symbol"], prem

        if not otm_sym:
            print("[ERROR]", f"[OPTIONS] OTM {opt_type} not found")
            return None, None, None, None

        print(f"[OPTIONS] OTM {opt_type}: {otm_sym} @ {otm_prem:.2f}")
        return atm_sym, atm_prem, otm_sym, otm_prem

    except Exception as e:
        print("[ERROR]", f"[OPTIONS] Exception: {e}")
        return None, None, None, None

# ─────────────────────────────────────────────
# ORDER PLACEMENT
# ─────────────────────────────────────────────
def place_order(symbol, side, qty, label="ORDER"):
    side_str = "BUY" if side == 1 else "SELL"
    print(f"[ORDER] → {label} | {side_str} {symbol} x{qty}")
    try:
        resp = state.fyers.place_order({
            "symbol"      : symbol,
            "qty"         : qty,
            "type"        : 2,
            "side"        : side,
            "productType" : "INTRADAY",
            "limitPrice"  : 0,
            "stopPrice"   : 0,
            "validity"    : "DAY",
            "disclosedQty": 0,
            "offlineOrder": False
        })
        if resp.get("s") == "ok":
            print(f"[ORDER] ✔ SUCCESS | {side_str} {symbol} | OrderID={resp.get('id')}")
        else:
            print("[ERROR]", f"[ORDER] ✘ FAILED  | {side_str} {symbol} | {resp}")
        return resp
    except Exception as e:
        print("[ERROR]", f"[ORDER] Exception: {e}")
        return {"s": "error", "message": str(e)}

# ─────────────────────────────────────────────
# CLOSE POSITION
# ─────────────────────────────────────────────
def close_position(reason="manual"):
    pos = state.position
    if not pos:
        return
    print(f"[CLOSE] Closing {pos['direction'].upper()} position | reason={reason}")
    for leg in pos["legs"]:
        place_order(leg["symbol"], -leg["side"], leg["qty"], label=f"CLOSE [{reason}]")
    pnl = (state.ltp - pos["entry_price"]) if pos["direction"] == "bearish" \
          else (pos["entry_price"] - state.ltp)
    state.trades.append({
        "direction": pos["direction"],
        "entry"    : pos["entry_price"],
        "exit"     : state.ltp,
        "pnl_pts"  : pnl,
        "reason"   : reason
    })
    state.total_pnl += pnl
    print(f"[CLOSE] Done. PnL={pnl:.2f} pts | Total={state.total_pnl:.2f} pts")
    state.position = None

# ─────────────────────────────────────────────
# ENTER TRADE
# ─────────────────────────────────────────────
def enter_trade(direction, entry_price, sl_price):
    print(f"[TRADE] ══════ ENTERING TRADE ══════")
    print(f"[TRADE] Direction  : {direction.upper()} exhaustion → reversal")
    print(f"[TRADE] NIFTY LTP  : {state.ltp}")
    print(f"[TRADE] Entry level: {entry_price} | SL: {sl_price}")

    opt_type = "PE" if direction == "bearish" else "CE"
    atm_sym, atm_prem, otm_sym, otm_prem = fetch_option_data(opt_type)

    if not atm_sym or not otm_sym:
        print("[ERROR]", "[TRADE] Option fetch failed. Skipping.")
        return

    risk   = abs(entry_price - sl_price)
    target = entry_price + (2 * risk) if direction == "bearish" else entry_price - (2 * risk)

    print(f"[TRADE] Risk={risk:.2f} | Target={target:.2f}")
    print(f"[TRADE] BUY  OTM {opt_type}: {otm_sym} @ {otm_prem:.2f}")
    print(f"[TRADE] SELL ATM {opt_type}: {atm_sym} @ {atm_prem:.2f}")

    r1 = place_order(otm_sym, 1, QTY, "BUY OTM")
    if r1.get("s") != "ok":
        print("[ERROR]", "[TRADE] OTM buy failed. Aborting.")
        return

    r2 = place_order(atm_sym, -1, QTY, "SELL ATM")
    if r2.get("s") != "ok":
        print("[ERROR]", "[TRADE] ATM sell failed. Reversing OTM.")
        place_order(otm_sym, -1, QTY, "CANCEL OTM")
        return

    state.position = {
        "direction"  : direction,
        "entry_price": entry_price,
        "sl_price"   : sl_price,
        "target"     : target,
        "legs"       : [
            {"symbol": otm_sym, "side": 1,  "qty": QTY},
            {"symbol": atm_sym, "side": -1, "qty": QTY}
        ]
    }
    print(f"[TRADE] ✔ Position open | Entry={entry_price} SL={sl_price} Target={target:.2f}")

# ─────────────────────────────────────────────
# CHECK SL / TARGET
# ─────────────────────────────────────────────
def check_sl_target(ltp):
    pos = state.position
    if not pos:
        return

    direction = pos["direction"]
    sl        = pos["sl_price"]
    target    = pos["target"]

    print(f"[SL/TGT] NIFTY={ltp} | SL={sl} | Target={target} | Direction={direction.upper()}")

    hit = None
    if direction == "bearish":
        if ltp >= target: hit = "TARGET"
        elif ltp <= sl:   hit = "SL"
    else:
        if ltp <= target: hit = "TARGET"
        elif ltp >= sl:   hit = "SL"

    if hit:
        print(f"[SL/TGT] ★ {hit} HIT at NIFTY={ltp} ★")
        close_position(reason=hit)
        state.pending_signal = None

# ─────────────────────────────────────────────
# CHECK BREAKOUT
# ─────────────────────────────────────────────
def check_breakout(ltp):
    sig = state.pending_signal
    if not sig:
        return

    direction = sig["direction"]
    entry_lvl = sig["entry_level"]
    sl_lvl    = sig["sl_level"]
    need      = f">{entry_lvl}" if direction == "bearish" else f"<{entry_lvl}"

    print(f"[BREAKOUT] Watching {direction.upper()} | NIFTY={ltp} | Need {need}")

    breakout = (
        (direction == "bearish" and ltp > entry_lvl) or
        (direction == "bullish" and ltp < entry_lvl)
    )
    if not breakout:
        return

    print(f"[BREAKOUT] ★ BREAKOUT CONFIRMED ★ | NIFTY={ltp} crossed {entry_lvl}")

    if state.position and state.position["direction"] != direction:
        print(f"[BREAKOUT] Opposite position open. Closing first.")
        close_position(reason="OPPOSITE SIGNAL")

    if state.position and state.position["direction"] == direction:
        print("[BREAKOUT] Same direction already open. Holding.")
        state.pending_signal = None
        return

    if not state.position:
        state.pending_signal = None
        enter_trade(direction, entry_lvl, sl_lvl)

# ─────────────────────────────────────────────
# RESTORE POSITION ON RESTART
# ─────────────────────────────────────────────
def restore_position(candles):
    """
    On script restart:
    1. Check if any open NIFTY options position exists in Fyers
    2. If yes → re-detect pattern from today's candles
    3. Use pattern C1/C3 to recalculate SL and Target
    4. Restore state.position with correct SL/Target
    """
    print("[RESTORE] Checking for existing open positions in Fyers...")
    try:
        resp = state.fyers.positions()
        if resp.get("s") != "ok":
            print(f"[RESTORE] Could not fetch positions: {resp}")
            return

        net_positions = resp.get("netPositions", [])
        if not net_positions:
            print("[RESTORE] No open positions found. Starting fresh.")
            return

        # Filter only open NIFTY option legs (netQty != 0)
        open_legs = []
        for pos in net_positions:
            sym = pos.get("symbol", "")
            qty = pos.get("netQty", 0)
            if qty == 0:
                continue
            if "NIFTY" not in sym:
                continue
            if not (sym.endswith("CE") or sym.endswith("PE")):
                continue
            open_legs.append(pos)
            print(f"[RESTORE]   Found leg: {sym} | netQty={qty} | avgPrice={pos.get('avgPrice')}")

        if not open_legs:
            print("[RESTORE] No open NIFTY option legs found. Starting fresh.")
            return

        # Determine direction from option type
        opt_types = set(leg["symbol"][-2:] for leg in open_legs)
        if "PE" in opt_types:
            direction = "bearish"
        else:
            direction = "bullish"

        print(f"[RESTORE] Open {direction.upper()} position found with {len(open_legs)} legs.")

        # ── Re-detect pattern from today's candles to get SL/Target ──
        print(f"[RESTORE] Re-detecting pattern from today's {len(candles)} candles...")
        pattern = detect_pattern(candles)

        if not pattern:
            print("[RESTORE] WARNING: No pattern found in today's candles.")
            print("[RESTORE] Cannot calculate SL/Target from pattern.")
            print("[RESTORE] Position found but cannot restore SL/Target. Exiting.")
            print("[RESTORE] Please close position manually or set RESTORE_SL/TARGET in config.")
            return

        pat_direction, c1, c2, c3 = pattern

        # Calculate SL and Target from pattern levels
        if pat_direction == "bearish":
            entry_level = c1[2]   # C1 High
            sl          = c3[3]   # C3 Low
        else:
            entry_level = c1[3]   # C1 Low
            sl          = c3[2]   # C3 High

        risk   = abs(entry_level - sl)
        target = entry_level + (2 * risk) if pat_direction == "bearish" else entry_level - (2 * risk)

        print(f"[RESTORE] Pattern: {pat_direction.upper()} | Entry={entry_level} | SL={sl} | Target={target:.2f}")

        # Warn if pattern direction doesn't match position direction
        if pat_direction != direction:
            print(f"[RESTORE] WARNING: Pattern direction ({pat_direction.upper()}) differs from position direction ({direction.upper()})")
            print(f"[RESTORE] Using pattern levels anyway for SL/Target.")

        # Rebuild legs
        legs = []
        for leg in open_legs:
            side = 1 if leg["netQty"] > 0 else -1
            legs.append({
                "symbol": leg["symbol"],
                "side"  : side,
                "qty"   : abs(leg["netQty"])
            })

        ltp = get_ltp()
        state.position = {
            "direction"  : direction,
            "entry_price": entry_level,  # use pattern entry level
            "sl_price"   : sl,
            "target"     : target,
            "legs"       : legs
        }

        print(f"[RESTORE] ✔ Position restored!")
        print(f"[RESTORE]   Direction  : {direction.upper()}")
        print(f"[RESTORE]   Entry level: {entry_level}")
        print(f"[RESTORE]   SL         : {sl}")
        print(f"[RESTORE]   Target     : {target:.2f}")
        print(f"[RESTORE]   NIFTY LTP  : {ltp}")
        print(f"[RESTORE]   Legs       : {len(legs)}")
        print(f"[RESTORE] SL/Target monitoring resuming now...")

    except Exception as e:
        print(f"[RESTORE] Exception: {e}")
        import traceback; traceback.print_exc()
        print(f"[RESTORE] Could not restore position. Starting fresh.")


# ─────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────
def run_strategy():
    state.fyers = init_fyers()

    # Seed today's closed candles FIRST (needed for pattern detection in restore)
    seed_candles()

    # Check and restore any existing open position
    # Pass today's candles so SL/Target can be recalculated from pattern
    restore_position(state.candles)

    # Check if pattern already exists in seeded candles
    if len(state.candles) >= 3:
        pattern = detect_pattern(state.candles)
        if pattern:
            direction, c1, c2, c3 = pattern
            entry_level = c1[2] if direction == "bearish" else c1[3]
            sl_level    = c3[3] if direction == "bearish" else c3[2]
            print(f"[MAIN] Pre-existing pattern found: {direction.upper()} Entry={entry_level} SL={sl_level}")

            # Validate signal against CURRENT LTP — check if breakout already happened
            # before script started (in that case signal is no longer valid)
            current_ltp = get_ltp()
            if current_ltp:
                already_broke = (
                    (direction == "bearish" and current_ltp > entry_level) or
                    (direction == "bullish" and current_ltp < entry_level)
                )
                if already_broke:
                    print(f"[MAIN] ✘ Signal INVALID — price already broke entry level!")
                    print(f"[MAIN]   Entry={entry_level} | Current LTP={current_ltp} | Direction={direction.upper()}")
                    print(f"[MAIN]   Breakout already happened before script started. Discarding signal.")
                else:
                    print(f"[MAIN] ✔ Signal VALID — price has NOT broken entry level yet.")
                    print(f"[MAIN]   Entry={entry_level} | Current LTP={current_ltp} | Direction={direction.upper()}")
                    print(f"[MAIN]   Keeping signal active. Waiting for breakout...")
                    state.pending_signal = {
                        "direction"  : direction,
                        "entry_level": entry_level,
                        "sl_level"   : sl_level
                    }
            else:
                print("[MAIN] Could not fetch LTP to validate signal. Will recheck after market opens.")
    else:
        print(f"[MAIN] Not enough candles to detect pattern ({len(state.candles)} candles). Need at least 3.")

    # Wait for market open
    print("[MAIN] Waiting for market open at 09:15 AM...")
    while not is_market_open():
        if is_close_time():
            print("[MAIN] Already past 3PM. Exiting.")
            return
        print(f"[MAIN] Time={datetime.now(IST).strftime('%H:%M:%S')} | Not open yet. Checking in 5s...")
        time.sleep(5)

    print(f"[MAIN] Market OPEN at {datetime.now(IST).strftime('%H:%M:%S')}. Starting live polling...")
    print("=" * 60)

    poll_count = 0

    while True:

        # Hard close at 3PM
        if is_close_time():
            print("[MAIN] 3:00 PM — Hard close.")
            if state.position:
                close_position(reason="3PM CLOSE")
            print(f"[MAIN] EOD | Trades={len(state.trades)} | Total PnL={state.total_pnl:.2f} pts")
            for i, t in enumerate(state.trades, 1):
                print(f"[MAIN] #{i} {t['direction'].upper()} Entry={t['entry']} "
                         f"Exit={t['exit']} PnL={t['pnl_pts']:.2f} [{t['reason']}]")
            break

        poll_count += 1
        print(f"[POLL #{poll_count}] ── {datetime.now(IST).strftime('%H:%M:%S')} ──────────────────────")

        # Step 1: Get live LTP
        ltp = get_ltp()
        if ltp is None:
            print("[WARNING]", "[POLL] LTP fetch failed. Skipping this poll.")
            time.sleep(POLL_INTERVAL)
            continue
        state.ltp = ltp
        print(f"[POLL] NIFTY LTP = {ltp}")

        # Step 2: Update live candle — check if new candle just closed
        new_candle_closed = update_candle(ltp)

        # Step 3: On new candle close → run pattern detection
        if new_candle_closed:
            print(f"[POLL] New candle closed! Total closed candles: {len(state.candles)}")
            pattern = detect_pattern(state.candles)

            if not pattern:
                # No pattern found → keep existing pending signal as-is
                if state.pending_signal:
                    print(f"[SIGNAL] No new pattern. Keeping existing {state.pending_signal['direction'].upper()} "
                          f"signal (Entry={state.pending_signal['entry_level']} SL={state.pending_signal['sl_level']})")
                else:
                    print("[SIGNAL] No pattern. No pending signal.")

            else:
                direction, c1, c2, c3 = pattern
                entry_level = c1[2] if direction == "bearish" else c1[3]
                sl_level    = c3[3] if direction == "bearish" else c3[2]
                existing    = state.pending_signal

                if not existing:
                    # No existing signal → set new one
                    state.pending_signal = {
                        "direction"  : direction,
                        "entry_level": entry_level,
                        "sl_level"   : sl_level
                    }
                    print(f"[SIGNAL] ★ NEW SIGNAL ★ {direction.upper()} Entry={entry_level} SL={sl_level}")

                elif existing["direction"] == direction:
                    # Same direction → refresh entry/SL to latest candles
                    state.pending_signal = {
                        "direction"  : direction,
                        "entry_level": entry_level,
                        "sl_level"   : sl_level
                    }
                    print(f"[SIGNAL] Same direction signal refreshed: {direction.upper()} "
                          f"Entry={entry_level} SL={sl_level}")

                else:
                    # Opposite direction new pattern found
                    if state.position:
                        # Position already open → ignore opposite signal, hold position
                        print(f"[SIGNAL] Opposite pattern ({direction.upper()}) found but position is open "
                              f"({state.position['direction'].upper()}). Holding position, ignoring new signal.")
                    else:
                        # No open position → replace pending signal with new opposite direction
                        print(f"[SIGNAL] ★ OPPOSITE SIGNAL ★ Replacing {existing['direction'].upper()} "
                              f"→ {direction.upper()} Entry={entry_level} SL={sl_level}")
                        state.pending_signal = {
                            "direction"  : direction,
                            "entry_level": entry_level,
                            "sl_level"   : sl_level
                        }

        # Step 4: Check SL/Target on every poll
        check_sl_target(ltp)

        # Step 5: Check breakout on every poll
        check_breakout(ltp)

        # Summary line
        pos_str = f"OPEN {state.position['direction'].upper()} Entry={state.position['entry_price']}" \
                  if state.position else "NONE"
        sig_str = f"WAITING {state.pending_signal['direction'].upper()} @{state.pending_signal['entry_level']}" \
                  if state.pending_signal else "NONE"
        print(f"[STATUS] Position={pos_str} | Signal={sig_str}")
        print(f"[POLL] Sleeping {POLL_INTERVAL}s...")

        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    run_strategy()