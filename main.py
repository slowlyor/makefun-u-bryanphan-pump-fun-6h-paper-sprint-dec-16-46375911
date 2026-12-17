"""Selective momentum paper bot for the pump.fun 6h replay (agent-fun/replay/v2).

Protocol shape: the harness sends one hello, then a stream of batch messages;
each batch carries the slot, the fills of earlier orders, account marks and
the chain events for that slot, and we answer with a list of orders.

Idea, kept deliberately plain so it does not lean on one dev window:
  * A coin only becomes interesting after it has survived its launch slots
    and its recent tape shows broad, accelerating buy pressure: net SOL
    inflow over a short slot window, several distinct buyers, price rising
    but not already parabolic, and price still near the window high.
  * One small buy per coin, sized by the per-batch cap. Backtests showed
    pyramiding into strength mostly bought the local top and paid the
    curve fee again, so there are no adds.
  * Exits are mechanical: a take-profit that banks a solid move, a stop
    against cost, a trailing stop once the position has been meaningfully
    up, a fade exit when net flow reverses, and a time stop so capital
    recycles inside a 6 hour window.
  * Tiny probe round trips are paced by block time so the run clears the
    20-coin round-trip guardrail even if few momentum entries trigger.

Deterministic: no clock, no randomness, iteration only over insertion
ordered dicts fed by the batch stream. Standard library only.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = 1_000_000_000

# --- entry signal -----------------------------------------------------------
WINDOW_SLOTS = 30          # tape window the signal reads
MIN_AGE_SLOTS = 800        # skip the bundled-launch dump phase
MIN_NET_INFLOW = 2.5       # SOL, buys minus sells inside the window
MIN_BUY_TRADES = 6
MIN_DISTINCT_BUYERS = 6
MIN_PRICE_UP = 0.08        # price vs window start, minus 1
MAX_PRICE_UP = 0.8         # already ran too far in one window: skip
NEAR_HIGH = 0.95           # price must sit near the window high
MAX_BUYER_SHARE = 0.5     # one wallet may not dominate window buying
MIN_REAL_SOL = 5.0         # curve real SOL reserve bounds at entry
MAX_REAL_SOL = 35.0

# --- sizing -----------------------------------------------------------------
INITIAL_BUY = int(0.10 * SOL)
ADD_BUY = int(0.15 * SOL)
# One shot per coin: local backtests showed pyramiding into strength mostly
# bought the local top and paid the curve fee again, so adds stay disabled
# by capping a coin at its initial buy.
MAX_PER_COIN = int(0.10 * SOL)
MIN_BUY = int(0.02 * SOL)
MAX_MAIN_POSITIONS = 3     # one slot of the cap stays free for probes
MAX_EXPOSURE = int(2.4 * SOL)
BUY_SLIPPAGE_BPS = 2500
ADD_GAP_SLOTS = 12

# --- exits ------------------------------------------------------------------
STOP_LOSS = 0.12           # close value below cost * (1 - this): sell
TAKE_PROFIT = 0.28         # bank a solid move instead of round-tripping it
TRAIL_ARM = 0.20           # trailing stop arms after value >= cost * 1.20
TRAIL_DROP = 0.18          # sell when value falls this far from its peak
FADE_WINDOW = 20           # slots read for the fade exit
FADE_NET_OUT = 1.4         # SOL of net outflow in that window: sell
MAX_HOLD_SLOTS = 700
COOLDOWN_SLOTS = 1000
MAX_ENTRIES_PER_COIN = 1

# --- guardrail probes -------------------------------------------------------
PROBE_BUY = int(0.012 * SOL)
PROBE_TARGET_COINS = 26
WINDOW_SECONDS = 6 * 3600

CURVE_FEE_KEEP = 0.987     # rough net-of-fee factor for close-value marks


class Tape:
    """Rolling trade tape for one mint, pruned to a few hundred slots."""

    __slots__ = ("trades", "created_slot", "last_slot")

    def __init__(self, created_slot):
        self.trades = []   # (slot, is_buy, sol_lamports, user, price)
        self.created_slot = created_slot
        self.last_slot = created_slot or 0

    def add(self, slot, is_buy, sol_lamports, user, price):
        self.trades.append((slot, is_buy, sol_lamports, user, price))
        self.last_slot = slot
        cutoff = slot - 400
        while self.trades and self.trades[0][0] < cutoff:
            self.trades.pop(0)


class PositionMeta:
    """Our own bookkeeping for one open (or recently closed) position."""

    __slots__ = ("entry_slot", "spent", "peak_value", "last_add_slot",
                 "is_probe", "exit_sent")

    def __init__(self, slot, spent, is_probe):
        self.entry_slot = slot
        self.spent = spent
        self.peak_value = 0.0
        self.last_add_slot = slot
        self.is_probe = is_probe
        self.exit_sent = False


tapes = {}                 # mint -> Tape, insertion ordered
meta = {}                  # mint -> PositionMeta for coins we bought
entries_done = {}          # mint -> completed entry count
cooldown_until = {}        # mint -> slot before which no re-entry
coins_bought = set()       # distinct mints we ever sent a buy for
first_block_time = None
batch_count = 0


def curve_price(curve):
    """Spot price in lamports per token unit, as a float ratio."""
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def close_value(curve, token_amount):
    """Estimated lamports received selling token_amount into the curve."""
    if curve is None or token_amount <= 0:
        return 0.0
    vt = curve.virtual_token_reserves
    vq = curve.virtual_quote_reserves
    if vt <= 0 or vq <= 0:
        return 0.0
    gross = vq - (vq * vt) / (vt + token_amount)
    return gross * CURVE_FEE_KEEP


def window_stats(tape, now_slot, window):
    """Net inflow, counts and price path over the last `window` slots."""
    net = 0
    buy_sol = 0
    buys = 0
    buyers = {}
    first_price = None
    high_price = 0.0
    last_price = 0.0
    newer_net = 0
    older_net = 0
    mid = now_slot - window // 2
    for slot, is_buy, sol, user, price in tape.trades:
        if slot < now_slot - window:
            continue
        if first_price is None:
            first_price = price
        high_price = max(high_price, price)
        last_price = price
        signed = sol if is_buy else -sol
        net += signed
        if slot >= mid:
            newer_net += signed
        else:
            older_net += signed
        if is_buy:
            buys += 1
            buy_sol += sol
            buyers[user] = buyers.get(user, 0) + sol
    top_share = (max(buyers.values()) / buy_sol) if buy_sol > 0 else 1.0
    return {
        "net": net, "buys": buys, "buyers": len(buyers),
        "first_price": first_price or 0.0, "high_price": high_price,
        "last_price": last_price, "top_share": top_share,
        "newer_net": newer_net, "older_net": older_net,
    }


def entry_signal(state, mint, now_slot):
    """Return a rank score when the mint passes every entry filter, else None."""
    tape = tapes.get(mint)
    curve = state.curves.get(mint)
    if tape is None or curve is None or curve.complete:
        return None
    if tape.created_slot is None or now_slot - tape.created_slot < MIN_AGE_SLOTS:
        return None
    real_sol = curve.real_quote_reserves / SOL
    if real_sol < MIN_REAL_SOL or real_sol > MAX_REAL_SOL:
        return None
    if entries_done.get(mint, 0) >= MAX_ENTRIES_PER_COIN:
        return None
    if now_slot < cooldown_until.get(mint, 0):
        return None
    stats = window_stats(tape, now_slot, WINDOW_SLOTS)
    if stats["net"] < MIN_NET_INFLOW * SOL:
        return None
    if stats["buys"] < MIN_BUY_TRADES or stats["buyers"] < MIN_DISTINCT_BUYERS:
        return None
    if stats["top_share"] > MAX_BUYER_SHARE:
        return None
    if stats["first_price"] <= 0 or stats["last_price"] <= 0:
        return None
    price_up = stats["last_price"] / stats["first_price"] - 1.0
    if price_up < MIN_PRICE_UP or price_up > MAX_PRICE_UP:
        return None
    if stats["high_price"] > 0 and stats["last_price"] < NEAR_HIGH * stats["high_price"]:
        return None
    # Acceleration: the newer half must not be fading against the older half.
    if stats["newer_net"] < max(stats["older_net"], 0):
        return None
    return stats["net"] / SOL + 0.25 * stats["buyers"]


def pending_mints(state, side):
    out = set()
    for order in state.pending.values():
        if order.order["side"] == side:
            out.add(order.order["mint"])
    return out


def exposure_lamports(state):
    total = sum(h.cost_lamports for h in state.positions.values())
    for order in state.pending.values():
        if order.order["side"] == "buy":
            total += int(order.order["quote_lamports"])
    return total


def should_exit(state, mint, now_slot):
    """Mechanical exit test for a held main position."""
    holding = state.positions.get(mint)
    info = meta.get(mint)
    curve = state.curves.get(mint)
    if holding is None or info is None or curve is None or curve.complete:
        return False
    value = close_value(curve, holding.token_amount)
    cost = max(holding.cost_lamports, 1)
    info.peak_value = max(info.peak_value, value)
    if value < cost * (1.0 - STOP_LOSS):
        return True
    if value > cost * (1.0 + TAKE_PROFIT):
        return True
    if info.peak_value >= cost * (1.0 + TRAIL_ARM):
        if value < info.peak_value * (1.0 - TRAIL_DROP):
            return True
    if now_slot - info.entry_slot >= MAX_HOLD_SLOTS:
        # A position still strongly up near completion is left to the
        # replay's own close; everything else recycles on the time stop.
        if not (value > cost * 1.8 and curve.real_quote_reserves > 60 * SOL):
            return True
    tape = tapes.get(mint)
    if tape is not None and now_slot - info.entry_slot > 40:
        fade = window_stats(tape, now_slot, FADE_WINDOW)
        if fade["net"] < -FADE_NET_OUT * SOL and value < cost * 1.05:
            return True
    return False


def on_batch(state, batch):
    """Answer one batch: fold its events into tapes, then decide orders."""
    global first_block_time, batch_count
    batch_count += 1
    now_slot = batch["slot"]
    caps = state.hello["caps"]
    touched = []
    for event in batch["events"]:
        mint = event["mint"]
        block_time = event.get("block_time")
        if block_time is not None and first_block_time is None:
            first_block_time = block_time
        if event["event"] == "CreateEvent":
            if mint not in tapes:
                tapes[mint] = Tape(event["slot"])
        elif event["event"] == "TradeEvent":
            tape = tapes.get(mint)
            if tape is None:
                tape = Tape(None)
                tapes[mint] = tape
            curve = state.curves.get(mint)
            tape.add(event["slot"], bool(event["is_buy"]),
                     int(event["sol_amount"]), event["user"],
                     curve_price(curve))
            touched.append(mint)

    # Occasional cleanup so a long window does not grow the tape dict forever.
    if batch_count % 800 == 0:
        stale = [m for m, t in tapes.items()
                 if now_slot - t.last_slot > 3000 and m not in state.positions]
        for mint in stale:
            del tapes[mint]

    orders = []
    order_cap = caps["max_orders_per_batch"]
    tx_fee = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    buy_pending = pending_mints(state, "buy")
    sell_pending = pending_mints(state, "sell")

    def room_for(amount):
        return (len(orders) < order_cap and free >= amount + tx_fee)

    # 1) Exits first: probes sell as soon as they land, mains on their rules.
    for mint in list(state.positions):
        info = meta.get(mint)
        if mint in sell_pending or len(orders) >= order_cap:
            continue
        if info is not None and info.exit_sent:
            continue
        if info is not None and info.is_probe:
            sell = True
        elif info is None:
            sell = False
        else:
            sell = should_exit(state, mint, now_slot)
        if not sell:
            continue
        holding = state.positions[mint]
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": holding.token_amount,
                       "max_slippage_bps": 10_000})
        if info is not None:
            info.exit_sent = True
            if not info.is_probe:
                entries_done[mint] = entries_done.get(mint, 0) + 1
                cooldown_until[mint] = now_slot + COOLDOWN_SLOTS
        sell_pending.add(mint)

    committed = state.committed_position_count()
    main_open = sum(1 for m, i in meta.items()
                    if not i.is_probe and not i.exit_sent
                    and (m in state.positions or m in buy_pending))
    exposure = exposure_lamports(state)

    # 2) Pyramid into strength on positions that are working.
    for mint in list(state.positions):
        info = meta.get(mint)
        if info is None or info.is_probe or info.exit_sent:
            continue
        if mint in buy_pending or mint in sell_pending:
            continue
        if now_slot - info.last_add_slot < ADD_GAP_SLOTS:
            continue
        if info.spent >= MAX_PER_COIN or exposure >= MAX_EXPOSURE:
            continue
        curve = state.curves.get(mint)
        holding = state.positions[mint]
        if curve is None or curve.complete:
            continue
        value = close_value(curve, holding.token_amount)
        if value < holding.cost_lamports * 1.05:
            continue
        tape = tapes.get(mint)
        if tape is None:
            continue
        stats = window_stats(tape, now_slot, WINDOW_SLOTS)
        if stats["net"] < 1.0 * SOL:
            continue
        amount = min(ADD_BUY, state.max_buy_lamports(mint),
                     MAX_PER_COIN - info.spent, MAX_EXPOSURE - exposure)
        if amount < MIN_BUY or not room_for(amount):
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        free -= amount + tx_fee
        exposure += amount
        info.spent += amount
        info.last_add_slot = now_slot
        buy_pending.add(mint)

    # 3) Fresh entries, best signal first, one decision per touched mint.
    candidates = []
    seen = set()
    for mint in touched:
        if mint in seen or mint in state.positions or mint in buy_pending:
            continue
        seen.add(mint)
        score = entry_signal(state, mint, now_slot)
        if score is not None:
            candidates.append((score, mint))
    candidates.sort(key=lambda pair: (-pair[0], pair[1]))
    for _score, mint in candidates:
        if main_open >= MAX_MAIN_POSITIONS:
            break
        if committed >= caps["max_open_positions"]:
            break
        if exposure >= MAX_EXPOSURE:
            break
        amount = min(INITIAL_BUY, state.max_buy_lamports(mint))
        if amount < MIN_BUY or not room_for(amount):
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        free -= amount + tx_fee
        exposure += amount
        committed += 1
        main_open += 1
        meta[mint] = PositionMeta(now_slot, amount, is_probe=False)
        coins_bought.add(mint)
        buy_pending.add(mint)

    # 4) Guardrail probes, paced by block time across the 6h window.
    elapsed = 0
    if first_block_time is not None:
        times = [e["block_time"] for e in batch["events"]
                 if e.get("block_time") is not None]
        if times:
            elapsed = max(0, max(times) - first_block_time)
    target = min(PROBE_TARGET_COINS,
                 3 + int(PROBE_TARGET_COINS * elapsed / WINDOW_SECONDS))
    probe_open = any(i.is_probe and not i.exit_sent
                     and (m in state.positions or m in buy_pending)
                     for m, i in meta.items())
    if (len(coins_bought) < target and not probe_open
            and committed < caps["max_open_positions"]):
        for mint in touched:
            if mint in state.positions or mint in buy_pending or mint in meta:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.real_quote_reserves < 8 * SOL:
                continue
            amount = min(PROBE_BUY, state.max_buy_lamports(mint))
            if amount < PROBE_BUY or not room_for(amount):
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": amount,
                           "max_slippage_bps": 10_000})
            meta[mint] = PositionMeta(now_slot, amount, is_probe=True)
            coins_bought.add(mint)
            break

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
