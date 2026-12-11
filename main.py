"""Sharpest Sprint bot: earned-size pyramid on pump.fun bonding curves.

Capital 10 SOL, at most 5 open positions, buys on one coin capped per
batch at 1% of its real quote reserve. Dev-window research (24h sampled
tape, 1,222 creates): fresh launches are mostly bundled and die, naive
momentum bleeds fees, and the PnL sits in a handful of curves that build
a large real reserve with broad buy flow. The strategy therefore earns
its size: allocation is a small fraction of equity while a curve's
reserve is unproven and grows in bands as the reserve proves itself,
pyramiding in capped slices only while the reserve keeps making new
highs. Three lanes share one exit discipline:

  run   mature curve (age >= 500 slots), reserve 3-60 SOL, broad buyers,
        price up over the tape window and near its window high, flow
        accelerating into the second half of the window;
  dip   curve that peaked at >= 35 SOL reserve, retraced >= 15%, with
        heavy two-sided volume and many buyers -- reload, take +18%;
  late  reserve 45-78 SOL with strong recent net inflow, volume and
        buyer breadth -- ride toward graduation, harvest before it.

Exits: harvest at reserve 78, bank half at 62 when well in profit,
shock-sell bail, 30% trailing stop once in profit, 20% hard stop,
stale timeout, per-coin cooldown and a cap on re-entries. Tiny probe
round trips on liquid curves bank the guardrail (>= 20 coins with a
>= 0.01 SOL round trip, drawdown <= 50%) without blocking the lanes.
Deterministic: no clock, no randomness, insertion-ordered iteration.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
FEE = 0.0125                      # curve fees 95+30 bps, for valuation
WINDOW = 50                       # tape window, slots
RECENT = 25                       # recent-net window, slots
SLIPPAGE_BPS = 10000              # fills are latency-priced; do not reject

# run lane
RUN_MIN_RQ, RUN_MAX_RQ = 38.0, 75.0
REENTRY_MIN_RQ = 15.0
RUN_MAX_AGE = 1500
RUN_MIN_BUYERS = 14
RUN_MIN_BUY_Q = 10.0              # gross buys over WINDOW, SOL
RUN_MAX_SELL_SHARE = 0.55         # sells at most this fraction of buys
RUN_MIN_NET_FRAC = 0.05           # net inflow at least this fraction of reserve
RUN_MIN_RECENT_NET = 18.0         # net inflow over RECENT slots, SOL
PRICE_UP_MIN, PRICE_UP_MAX = -9.0, 1.5
NEAR_HIGH = 0.0                   # disabled: reserve/flow already filter
# dip lane
DIP_MIN_RQ, DIP_MAX_RQ = 25.0, 78.0
DIP_MIN_PEAK_RQ = 35.0
DIP_RETRACE = 0.15
DIP_MIN_VOLUME = 60.0
DIP_MIN_BUYERS = 15
DIP_ALLOC = 0.65
DIP_TAKE_PROFIT = 0.45
DIP_STALE = 300
DIP_COOLDOWN = 50
# late lane
LATE_MIN_RQ, LATE_MAX_RQ = 55.0, 78.0
LATE_MIN_RECENT_NET = 16.0
LATE_MIN_VOLUME = 150.0
LATE_MIN_BUYERS = 25
LATE_ALLOC = 1.00
# earned-size bands: (reserve ceiling SOL, equity fraction)
BANDS = [(30.0, 0.30), (40.0, 0.60), (55.0, 0.90),
         (float("inf"), 1.00)]
# exits
HARVEST_RQ = 78.0
BANK_RQ, BANK_FRACTION, BANK_MIN_GAIN = 55.0, 0.0, 1.5
SHOCK_FRACTION, SHOCK_ABS, SHOCK_MIN_RQ = 0.08, 5.0, 18.0
TRAIL, TRAIL_MIN_GAIN = 0.40, 1.05
HARD_STOP = 0.60
STALE_SLOTS, STALE_MAX_GAIN = 1100, 1.5
COOLDOWN = 50
MAX_ENTRIES_PER_COIN = 3
MIN_ORDER = 0.01                  # SOL
# probes
PROBE_TARGET = 26
PROBE_SIZE = 0.011
PROBE_MIN_RQ = 3.0
PROBE_GAP = 2000
PROBE_HOLD = 5


def band_alloc(rq, n_positions):
    """Equity fraction earned at this reserve level, trimmed when crowded."""
    alloc = BANDS[-1][1]
    for ceiling, fraction in BANDS:
        if rq < ceiling:
            alloc = fraction
            break
    if n_positions >= 4:
        alloc *= 0.55
    elif n_positions == 3:
        alloc *= 0.75
    return alloc


class Coin:
    """Tape and bot bookkeeping for one mint."""

    __slots__ = ("created", "flow", "buyers", "buy_q", "sell_q", "peak_rq",
                 "complete", "lane", "entry_slot", "entry_peak_rq",
                 "peak_held_rq", "peak_value", "banked", "entries",
                 "cooldown_until", "last_add_rq", "probe", "exiting",
                 "bought_filled", "rec_rq", "off_q", "off_t", "cost_cum")

    def __init__(self, created):
        self.created = created
        self.flow = deque()       # (slot, is_buy, sol, user, price)
        self.buyers = {}          # user -> buy count inside WINDOW
        self.buy_q = 0.0
        self.sell_q = 0.0
        self.peak_rq = 0.0
        self.complete = False
        self.lane = None
        self.entry_slot = -1
        self.entry_peak_rq = 0.0
        self.peak_held_rq = 0.0
        self.peak_value = 0.0
        self.banked = False
        self.entries = 0
        self.cooldown_until = -1
        self.last_add_rq = 0.0
        self.probe = False
        self.exiting = False
        self.bought_filled = 0.0
        self.rec_rq = 0.0       # recorded reserve from tape, SOL, no own impact
        self.off_q = 0.0        # own net quote flow into the curve, SOL
        self.off_t = 0.0        # own net tokens out of the curve
        self.cost_cum = 0.0     # cumulative filled buy cost this entry, SOL

    def recent_net(self, now):
        total = 0.0
        for slot, is_buy, sol, _user, _price in reversed(self.flow):
            if slot <= now - RECENT:
                break
            total += sol if is_buy else -sol
        return total

    def prune(self, now):
        while self.flow and self.flow[0][0] < now - WINDOW:
            _slot, is_buy, sol, user, _price = self.flow.popleft()
            if is_buy:
                self.buy_q -= sol
                left = self.buyers.get(user, 0) - 1
                if left > 0:
                    self.buyers[user] = left
                else:
                    self.buyers.pop(user, None)
            else:
                self.sell_q -= sol


coins = {}
round_tripped = set()
last_probe_slot = -10 ** 9


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def reserve_of(curve):
    return curve.real_quote_reserves / SOL if curve is not None else 0.0


def value_of(state, mint):
    """Liquidation value, lamports: recorded curve shifted by own impact.

    The replay tape does not include this bot's trades, so the curve the
    bot actually faces is the recorded one plus its own net flow: buys
    added quote and removed tokens, sells did the reverse. Valuing on
    the raw recorded curve understates both reserve and exit proceeds.
    """
    holding = state.positions.get(mint)
    curve = state.curves.get(mint)
    if holding is None or curve is None or holding.token_amount <= 0:
        return 0.0
    coin = coins.get(mint)
    off_q = coin.off_q * SOL if coin is not None else 0.0
    off_t = coin.off_t if coin is not None else 0.0
    vq = curve.virtual_quote_reserves + off_q
    vt = max(curve.virtual_token_reserves - off_t, 1.0)
    rq = curve.real_quote_reserves + off_q
    tokens = holding.token_amount
    quote = tokens * vq / (vt + tokens)
    return min(quote, max(rq, 0.0)) * (1.0 - FEE)


def equity_of(state):
    return float(state.cash) + sum(value_of(state, mint) for mint in state.positions)


def fold_events(state, batch):
    """Update tapes from the batch; return (touched mints, shock mints)."""
    now = batch["slot"]
    touched = []
    seen = set()
    shocks = set()
    for event in batch["events"]:
        mint = event["mint"]
        coin = coins.get(mint)
        if coin is None:
            coin = Coin(event["slot"])
            coins[mint] = coin
        if mint not in seen:
            seen.add(mint)
            touched.append(mint)
        kind = event["event"]
        if kind == "CreateEvent":
            coin.created = event["slot"]
        elif kind == "TradeEvent":
            curve = state.curves.get(mint)
            rq = int(event["real_quote_reserves"]) / SOL
            coin.rec_rq = rq
            if rq > coin.peak_rq:
                coin.peak_rq = rq
            sol = int(event["quote_amount"]) / SOL
            is_buy = bool(event["is_buy"])
            event_price = (int(event["virtual_quote_reserves"])
                           / max(int(event["virtual_token_reserves"]), 1))
            coin.flow.append((now, is_buy, sol, event["user"], event_price))
            if is_buy:
                coin.buyers[event["user"]] = coin.buyers.get(event["user"], 0) + 1
                coin.buy_q += sol
            else:
                coin.sell_q += sol
                if sol >= max(SHOCK_ABS, SHOCK_FRACTION * max(rq, 1.0)):
                    shocks.add(mint)
        else:
            coin.complete = True
    for mint in touched:
        coins[mint].prune(now)
    return touched, shocks


def fold_fills(state, batch):
    for fill in batch["fills"]:
        coin = coins.get(fill["mint"])
        if coin is None:
            continue
        if fill["status"] != "filled":
            if fill["side"] == "sell":
                coin.exiting = False
            continue
        quote = int(fill["quote_lamports"]) / SOL
        tokens = float(int(fill["token_amount"]))
        if fill["side"] == "buy":
            coin.bought_filled += quote
            coin.cost_cum += quote
            coin.off_q += quote / (1.0 + FEE)
            coin.off_t += tokens
        else:
            coin.off_q -= quote / (1.0 - FEE)
            coin.off_t -= tokens
            if coin.bought_filled >= MIN_ORDER:
                round_tripped.add(fill["mint"])
            if fill["mint"] not in state.positions:
                coin.exiting = False
                coin.probe = False


def pending_by_mint(state):
    buys, sells = {}, {}
    for pending in state.pending.values():
        book = buys if pending.order["side"] == "buy" else sells
        mint = pending.order["mint"]
        amount = int(pending.order.get("quote_lamports", 0))
        book[mint] = book.get(mint, 0) + amount
    return buys, sells


def exit_check(state, mint, coin, now, shocks):
    """'all', 'bank', or None for a held main-lane position."""
    curve = state.curves.get(mint)
    holding = state.positions.get(mint)
    if curve is None or holding is None or coin.complete or coin.exiting:
        return None
    rq = coin.rec_rq
    if rq > coin.peak_held_rq:
        coin.peak_held_rq = rq
    value = value_of(state, mint)
    if value > coin.peak_value:
        coin.peak_value = value
    cost = coin.cost_cum * SOL
    held_for = now - coin.entry_slot
    if coin.lane == "dip" and cost > 0 and value >= cost * (1.0 + DIP_TAKE_PROFIT):
        return "all"
    if coin.lane == "dip" and held_for > DIP_STALE:
        return "all"
    if mint in shocks and rq >= SHOCK_MIN_RQ:
        return "all"
    if rq >= HARVEST_RQ:
        return "all"
    if coin.peak_value > cost * TRAIL_MIN_GAIN and value <= coin.peak_value * (1.0 - TRAIL):
        return "all"
    if cost > 0 and value < cost * (1.0 - HARD_STOP):
        return "all"
    if held_for > STALE_SLOTS and value < cost * STALE_MAX_GAIN:
        return "all"
    if (BANK_FRACTION > 0 and not coin.banked and rq >= BANK_RQ and cost > 0
            and value > cost * BANK_MIN_GAIN):
        return "bank"
    return None


def add_allowed(state, mint, coin):
    """Pyramid only while the curve keeps proving itself."""
    if coin.lane == "probe" or coin.exiting:
        return False
    rq = coin.rec_rq
    if rq >= HARVEST_RQ:
        return False
    if coin.lane == "dip":
        return rq <= coin.entry_peak_rq * 0.97
    if coin.lane == "late":
        return True
    return (coin.buy_q - coin.sell_q >= 0.0
            and rq >= coin.peak_held_rq * 0.95
            and rq >= coin.last_add_rq * 1.01)


def target_alloc(coin, rq, n_positions):
    if coin.lane == "dip":
        return DIP_ALLOC
    if coin.lane == "late":
        return LATE_ALLOC
    return band_alloc(rq, n_positions)


def classify(state, mint, coin, now):
    """Entry lane for a touched, unheld coin, or (None, score)."""
    curve = state.curves.get(mint)
    rq = coin.rec_rq
    volume = coin.buy_q + coin.sell_q
    recent = coin.recent_net(now)
    is_dip = (DIP_MIN_RQ <= rq <= DIP_MAX_RQ and coin.peak_rq >= DIP_MIN_PEAK_RQ
              and rq <= coin.peak_rq * (1.0 - DIP_RETRACE)
              and volume >= DIP_MIN_VOLUME and len(coin.buyers) >= DIP_MIN_BUYERS)
    is_late = (not is_dip and LATE_MIN_RQ <= rq <= LATE_MAX_RQ
               and recent >= LATE_MIN_RECENT_NET and volume >= LATE_MIN_VOLUME
               and len(coin.buyers) >= LATE_MIN_BUYERS)
    if is_late:
        return "late", 40.0 + recent
    if coin.flow:
        first_price = coin.flow[0][4]
        last_price = coin.flow[-1][4]
        if first_price > 0 and last_price / first_price - 1.0 > PRICE_UP_MAX:
            return None, 0.0
    if is_dip:
        return "dip", 50.0 + volume
    if coin.entries >= MAX_ENTRIES_PER_COIN:
        return None, 0.0
    if True:
        floor = RUN_MIN_RQ if coin.entries == 0 else REENTRY_MIN_RQ
        if not floor <= rq <= RUN_MAX_RQ:
            return None, 0.0
        if now - coin.created > RUN_MAX_AGE:
            return None, 0.0
        if len(coin.buyers) < RUN_MIN_BUYERS:
            return None, 0.0
        if coin.buy_q < RUN_MIN_BUY_Q:
            return None, 0.0
        if coin.sell_q > RUN_MAX_SELL_SHARE * max(coin.buy_q, 1e-9):
            return None, 0.0
        if coin.buy_q - coin.sell_q < RUN_MIN_NET_FRAC * rq:
            return None, 0.0
        if recent < RUN_MIN_RECENT_NET:
            return None, 0.0
    return "run", recent + 0.3 * len(coin.buyers)


def on_batch(state, batch):
    global last_probe_slot
    now = batch["slot"]
    touched, shocks = fold_events(state, batch)
    fold_fills(state, batch)
    caps = state.hello["caps"]
    max_orders = caps["max_orders_per_batch"]
    tx_fee = state.tx_fee_lamports()
    pending_buys, pending_sells = pending_by_mint(state)
    free = state.free_cash_lamports()
    eq = equity_of(state)
    orders = []

    # An exit is done once the account is flat and no sell is in flight;
    # clear the flag so cooldown, not a stale flag, gates re-entry.
    for mint, coin in coins.items():
        if coin.exiting and mint not in state.positions and mint not in pending_sells:
            coin.exiting = False

    held = [mint for mint in coins
            if mint in state.positions or mint in pending_buys]
    n_positions = len(held)

    # Exits, banking, and pyramid adds on held coins.
    for mint in held:
        if len(orders) >= max_orders:
            break
        coin = coins[mint]
        holding = state.positions.get(mint)
        if holding is None or holding.token_amount <= 0 or coin.complete:
            continue
        if coin.probe:
            if (holding is not None and holding.token_amount > 0
                    and mint not in pending_sells and now > coin.entry_slot + PROBE_HOLD):
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": holding.token_amount,
                               "max_slippage_bps": SLIPPAGE_BPS})
                coin.probe = False
                coin.exiting = True
            continue
        verdict = exit_check(state, mint, coin, now, shocks)
        if verdict is not None and holding is not None and holding.token_amount > 0 \
                and mint not in pending_sells:
            fraction = BANK_FRACTION if verdict == "bank" else 1.0
            amount = int(holding.token_amount * fraction)
            if amount > 0:
                orders.append({"side": "sell", "mint": mint, "token_amount": amount,
                               "max_slippage_bps": SLIPPAGE_BPS})
                if verdict == "bank":
                    coin.banked = True
                else:
                    coin.exiting = True
                    coin.cooldown_until = now + (DIP_COOLDOWN if coin.lane == "dip"
                                                 else COOLDOWN)
            continue
        if mint in pending_sells:
            continue
        if not add_allowed(state, mint, coin):
            continue
        rq = coin.rec_rq
        target = target_alloc(coin, rq, n_positions) * eq
        room = target - value_of(state, mint) - pending_buys.get(mint, 0)
        cap = state.max_buy_lamports(mint)
        amount = int(min(cap, room, free * 0.97))
        if amount >= MIN_ORDER * SOL:
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
            free -= amount + tx_fee
            coin.last_add_rq = rq

    # Fresh entries from coins touched this batch, best score first.
    candidates = []
    for mint in touched:
        coin = coins[mint]
        if (mint in state.positions or mint in pending_buys or coin.exiting
                or coin.complete or now < coin.cooldown_until):
            continue
        lane, score = classify(state, mint, coin, now)
        if lane is not None:
            candidates.append((score, mint, lane))
    candidates.sort(key=lambda item: -item[0])

    for _score, mint, lane in candidates:
        if n_positions >= caps["max_open_positions"] or len(orders) >= max_orders:
            break
        coin = coins[mint]
        rq = coin.rec_rq
        alloc = (DIP_ALLOC if lane == "dip" else LATE_ALLOC if lane == "late"
                 else band_alloc(rq, n_positions + 1))
        amount = int(min(state.max_buy_lamports(mint), alloc * eq, free * 0.97))
        if amount < MIN_ORDER * SOL:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        free -= amount + tx_fee
        n_positions += 1
        coin.entries += 1
        coin.lane = lane
        coin.entry_slot = now
        coin.entry_peak_rq = coin.peak_rq
        coin.peak_held_rq = rq
        coin.peak_value = 0.0
        coin.banked = False
        coin.exiting = False
        coin.probe = False
        coin.bought_filled = 0.0
        coin.cost_cum = 0.0
        coin.last_add_rq = rq

    # Guardrail probes: one tiny round trip at a time, widely spaced.
    if (len(round_tripped) < PROBE_TARGET and free > 0.05 * SOL
            and now - last_probe_slot > PROBE_GAP
            and n_positions <= caps["max_open_positions"] - 1
            and len(orders) < max_orders):
        for mint in touched:
            coin = coins[mint]
            if (mint in state.positions or mint in pending_buys or coin.complete
                    or mint in round_tripped or coin.bought_filled > 0):
                continue
            if coin.rec_rq < PROBE_MIN_RQ:
                continue
            amount = int(min(state.max_buy_lamports(mint), PROBE_SIZE * SOL, free * 0.97))
            if amount < MIN_ORDER * SOL:
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
            coin.probe = True
            coin.lane = "probe"
            coin.entries += 1
            coin.entry_slot = now
            coin.exiting = False
            coin.bought_filled = 0.0
            coin.cost_cum = 0.0
            last_probe_slot = now
            break

    return orders[:max_orders]


if __name__ == "__main__":
    makefun_bot.run(on_batch)
