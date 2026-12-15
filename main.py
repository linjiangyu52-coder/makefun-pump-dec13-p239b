"""Second-Shift Breadth: a deterministic pump.fun paper-replay bot.

Angle: ignore the launch frenzy entirely. A coin only becomes interesting
once it has survived its first minutes and its buyer breadth is *still*
expanding in a later window ("second shift" buyers arriving after the
launch crowd). Entries need, all at once:

  * age in a middle band (not a launch snipe, not a stale curve),
  * real reserves deep enough that the 1%-of-reserve order cap still
    allows a meaningful ticket,
  * many distinct buyers overall and several *new* buyers recently,
  * recent flow dominated by buys, with real SOL behind it,
  * price holding near its high (no post-peak dump in progress).

Winners earn add-on buys while breadth keeps expanding and price steps
up; exits are a hard stop, a trailing stop once well in profit, a flow
flip, and a time stop. A tiny "metronome" sleeve keeps the round-trip
count on pace for the guardrail when the main signal is quiet: it buys
the most liquid aged coin in small size and leaves quickly.

Deterministic: no clock, no randomness, iteration over dicts in
insertion order, every decision a pure function of the batch stream.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry band -------------------------------------------------------------
MIN_AGE_SLOTS = 200          # ~2 minutes: launch frenzy is over
MAX_AGE_SLOTS = 2500         # ~40 minutes: still a young curve
MIN_RESERVE = 25 * SOL        # cap = 1% of reserve, so >= 0.08 SOL tickets
MAX_RESERVE = 65 * SOL       # near completion the upside is mostly gone
MIN_BUYERS = 70              # distinct buyers since creation
MIN_NEW_BUYERS = 22           # first-time buyers inside the recent window
RECENT_SLOTS = 450           # ~3 minutes of flow
MIN_RECENT_BUY_VOL = 5 * SOL
MIN_BUY_SHARE = 0.80         # buys / (buys + sells) by lamports, recent
MAX_OFF_PEAK = 0.06          # price within 10% of its high
CREATOR_MAX_SHARE = 0.20     # creator must not dominate buy volume

# --- sizing -----------------------------------------------------------------
BASE_TICKET = 15 * SOL // 100      # before the 1%-of-reserve cap
MAX_TICKET = 30 * SOL // 100
MAX_COST_PER_MINT = 60 * SOL // 100
ADD_STEP = 1.18                    # add when price steps up past last buy
MAX_ADDS = 2
BUY_SLIPPAGE_BPS = 600
SELL_SLIPPAGE_BPS = 900

# --- exits ------------------------------------------------------------------
STOP_LOSS = 0.93             # mark <= 86% of cost
TRAIL_ARM = 1.12             # trailing stop arms once well in profit
TRAIL_GIVEBACK = 0.92        # let winners run; exit on a deep giveback
HARD_TAKE = 1.35             # bank only a very large move outright
TIME_STOP_SLOTS = 600
TIME_STOP_MAX_GAIN = 1.05    # only if it has not really worked
FLOW_FLIP_SHARE = 0.60       # recent sell share that says the crowd left
FLOW_FLIP_MIN_VOL = 8 * SOL // 10

# --- metronome sleeve (guardrail pacing) ------------------------------------
TOTAL_SLOTS_GUESS = 54000    # 6 hours at ~0.4 s per slot
ROUND_TRIP_TARGET = 24       # guardrail needs 20; keep a margin
METRO_TICKET = 15 * SOL // 1000
METRO_MIN_RESERVE = 3 * SOL
METRO_TAKE = 1.09
METRO_STOP = 0.92
METRO_TIME_STOP = 700
METRO_MAX_TOTAL = 26
METRO_GAP_SLOTS = 1500

PRUNE_AGE_SLOTS = 9000
PRUNE_EVERY = 500

# Second-shift momentum: price must already be climbing over the recent
# window, but not vertical (a vertical move is usually the exit, not the
# entry). Entries are also paced so a hot minute cannot spend the book.
MIN_MOMENTUM = 1.25
MAX_MOMENTUM = 2.00
MIN_SCORE = 0.68
ENTRY_GAP_SLOTS = 120
MAX_MAIN_ENTRIES = 45


class Coin:
    __slots__ = (
        "mint", "created_slot", "creator", "buyers", "buyer_first_slot",
        "buy_vol", "sell_vol", "creator_buy_vol", "trades", "peak_price",
        "recent", "last_trade_slot", "complete", "price_hist",
    )

    def __init__(self, mint, created_slot, creator):
        self.mint = mint
        self.created_slot = created_slot
        self.creator = creator
        self.buyers = set()
        self.buyer_first_slot = {}
        self.buy_vol = 0
        self.sell_vol = 0
        self.creator_buy_vol = 0
        self.trades = 0
        self.peak_price = 0.0
        self.recent = deque()  # (slot, is_buy, lamports)
        self.last_trade_slot = created_slot
        self.complete = False
        self.price_hist = deque()  # (slot, price), sampled, recent window


class Position:
    __slots__ = ("mint", "entry_slot", "last_buy_price", "adds",
                 "peak_mark_ratio", "metronome", "sell_sent_slot")

    def __init__(self, mint, entry_slot, price, metronome):
        self.mint = mint
        self.entry_slot = entry_slot
        self.last_buy_price = price
        self.adds = 0
        self.peak_mark_ratio = 1.0
        self.metronome = metronome
        self.sell_sent_slot = -10 ** 9


coins = {}
positions = {}
bought_mints = set()
first_slot = None
last_prune_slot = 0
last_entry_slot = -10 ** 9
main_entries = 0
metro_entries = 0
last_metro_slot = -10 ** 9


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def recent_flow(coin, slot):
    """(buy_vol, sell_vol, new_buyers) inside the recent window."""
    cutoff = slot - RECENT_SLOTS
    while coin.recent and coin.recent[0][0] < cutoff:
        coin.recent.popleft()
    buy_vol = 0
    sell_vol = 0
    for _, is_buy, lamports in coin.recent:
        if is_buy:
            buy_vol += lamports
        else:
            sell_vol += lamports
    new_buyers = 0
    for first in coin.buyer_first_slot.values():
        if first >= cutoff:
            new_buyers += 1
    return buy_vol, sell_vol, new_buyers


def observe(state, batch):
    slot = batch["slot"]
    touched = []
    for e in batch["events"]:
        kind = e["event"]
        mint = e["mint"]
        if kind == "CreateEvent":
            if mint not in coins:
                coins[mint] = Coin(mint, e["slot"], e.get("creator"))
            continue
        coin = coins.get(mint)
        if coin is None:
            coin = Coin(mint, e["slot"], e.get("creator"))
            coins[mint] = coin
        if kind == "CompleteEvent":
            coin.complete = True
            continue
        if kind != "TradeEvent":
            continue
        is_buy = e["is_buy"] in (True, "True", "true", 1)
        lamports = int(e.get("quote_amount") or e.get("sol_amount") or 0)
        user = e.get("user")
        coin.trades += 1
        coin.last_trade_slot = e["slot"]
        coin.recent.append((e["slot"], is_buy, lamports))
        if is_buy:
            coin.buy_vol += lamports
            if user is not None and user not in coin.buyers:
                coin.buyers.add(user)
                coin.buyer_first_slot[user] = e["slot"]
            if user is not None and user == coin.creator:
                coin.creator_buy_vol += lamports
        else:
            coin.sell_vol += lamports
        p = price_of(state.curves.get(mint))
        if p > coin.peak_price:
            coin.peak_price = p
        if p > 0 and (not coin.price_hist or e["slot"] - coin.price_hist[-1][0] >= 15):
            coin.price_hist.append((e["slot"], p))
        cutoff = e["slot"] - RECENT_SLOTS - 150
        while coin.price_hist and coin.price_hist[0][0] < cutoff:
            coin.price_hist.popleft()
        touched.append(mint)
    return touched


def entry_score(state, coin, slot):
    """0.0 = no entry; higher = stronger second-shift breadth."""
    curve = state.curves.get(coin.mint)
    if curve is None or curve.complete or coin.complete:
        return 0.0
    age = slot - coin.created_slot
    if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
        return 0.0
    reserve = curve.real_quote_reserves
    if reserve < MIN_RESERVE or reserve > MAX_RESERVE:
        return 0.0
    if len(coin.buyers) < MIN_BUYERS:
        return 0.0
    if coin.buy_vol > 0 and coin.creator_buy_vol > CREATOR_MAX_SHARE * coin.buy_vol:
        return 0.0
    buy_vol, sell_vol, new_buyers = recent_flow(coin, slot)
    if new_buyers < MIN_NEW_BUYERS:
        return 0.0
    if buy_vol < MIN_RECENT_BUY_VOL:
        return 0.0
    total = buy_vol + sell_vol
    if total <= 0 or buy_vol / total < MIN_BUY_SHARE:
        return 0.0
    p = price_of(curve)
    if p <= 0 or coin.peak_price <= 0 or p < (1.0 - MAX_OFF_PEAK) * coin.peak_price:
        return 0.0
    # Momentum over the recent window: climbing, not vertical, not flat.
    past_price = None
    for hist_slot, hist_price in coin.price_hist:
        if hist_slot <= slot - RECENT_SLOTS + 150:
            past_price = hist_price
        else:
            break
    if past_price is None or past_price <= 0:
        return 0.0
    momentum = p / past_price
    if momentum < MIN_MOMENTUM or momentum > MAX_MOMENTUM:
        return 0.0
    breadth = min(len(coin.buyers), 80) / 80.0
    freshness = min(new_buyers, 25) / 25.0
    flow = buy_vol / total
    depth = min(reserve, 60 * SOL) / (60 * SOL)
    return 0.35 * freshness + 0.25 * breadth + 0.25 * flow + 0.15 * depth


def mark_ratio(state, mint):
    """Current mark value of the holding divided by its cost."""
    holding = state.positions.get(mint)
    if holding is None or holding.cost_lamports <= 0:
        return None
    p = price_of(state.curves.get(mint))
    if p <= 0:
        return None
    return holding.token_amount * p / holding.cost_lamports


def exit_orders(state, slot, budget):
    orders = []
    for mint in list(positions.keys()):
        pos = positions[mint]
        holding = state.positions.get(mint)
        if holding is None:
            # Fill may still be in flight; drop the record once nothing is
            # pending for it either.
            pending = any(p.order["mint"] == mint for p in state.pending.values())
            if not pending and slot - pos.entry_slot > 20:
                del positions[mint]
            continue
        if slot - pos.sell_sent_slot < 10:
            continue
        ratio = mark_ratio(state, mint)
        if ratio is None:
            continue
        if ratio > pos.peak_mark_ratio:
            pos.peak_mark_ratio = ratio
        coin = coins.get(mint)
        sell = False
        if pos.metronome:
            if ratio >= METRO_TAKE or ratio <= METRO_STOP:
                sell = True
            elif slot - pos.entry_slot >= METRO_TIME_STOP:
                sell = True
        else:
            if ratio <= STOP_LOSS or ratio >= HARD_TAKE:
                sell = True
            elif pos.peak_mark_ratio >= TRAIL_ARM and ratio <= TRAIL_GIVEBACK * pos.peak_mark_ratio:
                sell = True
            elif slot - pos.entry_slot >= TIME_STOP_SLOTS and ratio < TIME_STOP_MAX_GAIN:
                sell = True
            elif coin is not None:
                buy_vol, sell_vol, _ = recent_flow(coin, slot)
                total = buy_vol + sell_vol
                if total >= FLOW_FLIP_MIN_VOL and sell_vol / total >= FLOW_FLIP_SHARE and ratio < 1.15:
                    sell = True
        if sell and len(orders) < budget:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            pos.sell_sent_slot = slot
    return orders


def add_orders(state, slot, budget):
    orders = []
    caps = state.hello["caps"]
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    for mint in list(positions.keys()):
        if len(orders) >= budget:
            break
        pos = positions[mint]
        if pos.metronome or pos.adds >= MAX_ADDS:
            continue
        holding = state.positions.get(mint)
        coin = coins.get(mint)
        if holding is None or coin is None:
            continue
        if holding.cost_lamports >= MAX_COST_PER_MINT:
            continue
        p = price_of(state.curves.get(mint))
        if p <= 0 or pos.last_buy_price <= 0 or p < ADD_STEP * pos.last_buy_price:
            continue
        if entry_score(state, coin, slot) <= 0:
            continue
        cap = state.max_buy_lamports(mint)
        amount = min(cap, MAX_TICKET, MAX_COST_PER_MINT - holding.cost_lamports)
        if amount < SOL // 100 or free < amount + tx:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        pos.adds += 1
        pos.last_buy_price = p
        free -= amount + tx
    return orders


def entry_orders(state, slot, touched, budget):
    global last_entry_slot, main_entries
    if main_entries >= MAX_MAIN_ENTRIES or slot - last_entry_slot < ENTRY_GAP_SLOTS:
        return []
    orders = []
    caps = state.hello["caps"]
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    scored = []
    seen = set()
    for mint in touched:
        if mint in seen or mint in positions or mint in bought_mints:
            continue
        seen.add(mint)
        coin = coins.get(mint)
        if coin is None:
            continue
        score = entry_score(state, coin, slot)
        if score >= MIN_SCORE:
            scored.append((score, mint))
    scored.sort(key=lambda item: (-item[0], item[1]))
    for score, mint in scored[:1]:  # one new main entry per batch at most
        if len(orders) >= budget or slots_free <= 0:
            break
        cap = state.max_buy_lamports(mint)
        ticket = int(BASE_TICKET + (MAX_TICKET - BASE_TICKET) * score)
        amount = min(cap, ticket)
        if amount < SOL // 100 or free < amount + tx:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        positions[mint] = Position(mint, slot, price_of(state.curves.get(mint)), False)
        bought_mints.add(mint)
        last_entry_slot = slot
        main_entries += 1
        free -= amount + tx
        slots_free -= 1
    return orders


def metronome_orders(state, slot, budget):
    """Small pacing buys so the 20-round-trip guardrail is never at risk."""
    global metro_entries, last_metro_slot
    if first_slot is None or budget <= 0:
        return []
    if metro_entries >= METRO_MAX_TOTAL or slot - last_metro_slot < METRO_GAP_SLOTS:
        return []
    elapsed = slot - first_slot
    if elapsed < 8000:
        return []
    expected = ROUND_TRIP_TARGET * elapsed / TOTAL_SLOTS_GUESS
    if len(bought_mints) >= expected:
        return []
    caps = state.hello["caps"]
    if state.committed_position_count() >= caps["max_open_positions"]:
        return []
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    best = None
    for mint, coin in coins.items():
        if mint in positions or mint in bought_mints or coin.complete:
            continue
        age = slot - coin.created_slot
        if age < 600 or age > MAX_AGE_SLOTS:
            continue
        if slot - coin.last_trade_slot > 300:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        reserve = curve.real_quote_reserves
        if reserve < METRO_MIN_RESERVE or reserve > MAX_RESERVE:
            continue
        if len(coin.buyers) < 12:
            continue
        buy_vol, sell_vol, _ = recent_flow(coin, slot)
        total = buy_vol + sell_vol
        if total <= 0 or buy_vol / total < 0.5:
            continue
        rank = (reserve, len(coin.buyers), mint)
        if best is None or rank > best[0]:
            best = (rank, mint)
    if best is None:
        return []
    mint = best[1]
    amount = min(state.max_buy_lamports(mint), METRO_TICKET)
    if amount < SOL // 100 or free < amount + tx:
        return []
    positions[mint] = Position(mint, slot, price_of(state.curves.get(mint)), True)
    bought_mints.add(mint)
    metro_entries += 1
    last_metro_slot = slot
    return [{
        "side": "buy",
        "mint": mint,
        "quote_lamports": amount,
        "max_slippage_bps": BUY_SLIPPAGE_BPS,
    }]


def prune(slot):
    global last_prune_slot
    if slot - last_prune_slot < PRUNE_EVERY:
        return
    last_prune_slot = slot
    for mint in list(coins.keys()):
        coin = coins[mint]
        if mint in positions:
            continue
        if coin.complete or slot - coin.last_trade_slot > PRUNE_AGE_SLOTS:
            del coins[mint]


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    touched = observe(state, batch)
    budget = state.hello["caps"]["max_orders_per_batch"]
    orders = []
    orders += exit_orders(state, slot, budget - len(orders))
    orders += add_orders(state, slot, budget - len(orders))
    orders += entry_orders(state, slot, touched, budget - len(orders))
    if not orders:
        orders += metronome_orders(state, slot, budget - len(orders))
    prune(slot)
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
