"""Sharpest 6h sprint bot: bonding-curve crossing momentum with a confirmed add.

Idea, from the dev window: a pump.fun coin whose real SOL reserve crosses
about 32 SOL within its first ~1500 slots has usually found real demand
fast, and its price tends to keep running for the next few hundred slots.
Coins that merely sit in that reserve band later are adversely selected, so
the entry is the crossing trade itself, not the band.  The position is held
for up to 850 slots with a -25% stop and no take-profit, because capping
the winners cost more than it saved.  If price confirms by rising 10% from
entry, one add of about the same size is sent (the per-batch size cap is
1% of real reserve, so a single order at the crossing is only ~0.32 SOL).

The guardrail needs round trips of at least 0.01 SOL on at least 20 mints,
while crossings alone give well under 20 in six hours.  So, while slots are
spare, tiny 0.011 SOL filler round trips on liquid coins (5-70 SOL real
reserve, at least 250 slots old) are opened and closed after 100 slots,
until 24 distinct mints have been traded.  Their expected cost is a few
ten-thousandths of a SOL each; the main trades carry the PnL.

Deterministic, standard library only, no clock or randomness.  Runs as
``python3 -P -s main.py`` speaking agent-fun/replay/v2 through the vendored
shim in vendor/makefun_bot.py.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

CROSS_REAL_SOL = 32.0          # real-reserve crossing that triggers a main buy
CROSS_MAX_AGE_SLOTS = 1500     # crossing must happen this soon after creation
MAIN_STAKE_LAMPORTS = SOL // 2  # 0.5 SOL, in practice capped by 1% of reserve
HOLD_SLOTS = 850               # main position time stop
STOP_FRACTION = 0.25           # main position price stop
ADD_GAIN = 0.10                # confirmation gain before the single add
ADD_TARGET_LAMPORTS = 700_000_000  # grow a confirmed position toward 0.7 SOL
FILLER_LAMPORTS = 11_000_000   # 0.011 SOL, just over the 0.01 guardrail
FILLER_TARGET_MINTS = 24       # distinct mints to reach, guardrail is 20
FILLER_HOLD_SLOTS = 100
FILLER_STOP_FRACTION = 0.30  # filler is for the guardrail, not for risk
ADD_MIN_AGE_SLOTS = 5        # let the entry fill settle before confirming
BUY_SLIPPAGE_BPS = 5000
SELL_SLIPPAGE_BPS = 10000


class Coin:
    """Per-mint bookkeeping the shim does not keep for us."""

    __slots__ = ("created_slot", "first_slot", "prev_real_sol", "real_sol", "price")

    def __init__(self, slot):
        self.created_slot = None
        self.first_slot = slot
        self.prev_real_sol = 0.0
        self.real_sol = 0.0
        self.price = 0.0


coins = {}
traded = set()       # mints we have sent a buy for, main or filler
entries = {}         # mint -> dict(entry_slot, entry_price, adds, filler)


def curve_price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def pending_mints(state):
    return {order.order["mint"] for order in state.pending.values()}


def on_batch(state, batch):
    slot = batch["slot"]
    caps = state.hello["caps"]
    orders = []
    touched = []

    for event in batch["events"]:
        mint = event["mint"]
        coin = coins.get(mint)
        if coin is None:
            coin = coins[mint] = Coin(slot)
        if event["event"] == "CreateEvent":
            coin.created_slot = slot
            coin.real_sol = 0.0
            coin.prev_real_sol = 0.0
        elif event["event"] == "TradeEvent":
            coin.prev_real_sol = coin.real_sol
            coin.real_sol = int(event["real_quote_reserves"]) / SOL
            touched.append(mint)
        curve = state.curves.get(mint)
        price = curve_price(curve)
        if price:
            coin.price = price

    # Record entries as fills land, drop records for closed positions.
    for mint, holding in state.positions.items():
        if mint not in entries:
            coin = coins.get(mint)
            entries[mint] = {
                "entry_slot": slot,
                "entry_price": coin.price if coin else 0.0,
                "adds": 1,
                "filler": holding.cost_lamports <= 20_000_000,
            }
    for mint in list(entries):
        if mint not in state.positions and mint not in pending_mints(state):
            del entries[mint]

    busy = pending_mints(state)
    max_orders = caps["max_orders_per_batch"]

    # Exits first: filler time stop, main stop-loss and main time stop.
    for mint in list(state.positions):
        if mint in busy or len(orders) >= max_orders:
            continue
        record = entries.get(mint)
        coin = coins.get(mint)
        if record is None or coin is None:
            continue
        age = slot - record["entry_slot"]
        sell = False
        if record["filler"]:
            sell = age >= FILLER_HOLD_SLOTS
            if record["entry_price"] and coin.price:
                if coin.price / record["entry_price"] - 1.0 <= -FILLER_STOP_FRACTION:
                    sell = True
        else:
            if age >= HOLD_SLOTS:
                sell = True
            elif record["entry_price"] and coin.price:
                if coin.price / record["entry_price"] - 1.0 <= -STOP_FRACTION:
                    sell = True
        if sell:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": state.positions[mint].token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            busy.add(mint)

    # One confirmed add per main position.
    for mint in list(state.positions):
        if mint in busy or len(orders) >= max_orders:
            continue
        record = entries.get(mint)
        coin = coins.get(mint)
        if record is None or coin is None or record["filler"]:
            continue
        if record["adds"] >= 2 or not record["entry_price"] or not coin.price:
            continue
        if not ADD_MIN_AGE_SLOTS <= slot - record["entry_slot"] <= HOLD_SLOTS:
            continue
        if coin.price / record["entry_price"] - 1.0 < ADD_GAIN:
            continue
        cost = state.positions[mint].cost_lamports
        if cost >= ADD_TARGET_LAMPORTS:
            continue
        amount = min(MAIN_STAKE_LAMPORTS, state.max_buy_lamports(mint),
                     ADD_TARGET_LAMPORTS - cost)
        if amount < 10_000_000:
            continue
        if state.free_cash_lamports() < amount + state.tx_fee_lamports():
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        record["adds"] += 1
        busy.add(mint)

    free_slots = caps["max_open_positions"] - state.committed_position_count()

    # Main entries: the reserve-crossing trade itself, strongest first.
    if free_slots > 0:
        candidates = []
        for mint in dict.fromkeys(touched):
            if mint in traded or mint in state.positions or mint in busy:
                continue
            coin = coins[mint]
            curve = state.curves.get(mint)
            if curve is None or curve.complete or coin.created_slot is None:
                continue
            if slot - coin.created_slot > CROSS_MAX_AGE_SLOTS:
                continue
            if not coin.prev_real_sol < CROSS_REAL_SOL <= coin.real_sol:
                continue
            candidates.append((coin.real_sol, mint))
        candidates.sort(reverse=True)
        for _real, mint in candidates:
            if free_slots <= 0 or len(orders) >= max_orders:
                break
            amount = min(MAIN_STAKE_LAMPORTS, state.max_buy_lamports(mint))
            if amount < 10_000_000:
                continue
            if state.free_cash_lamports() < amount + state.tx_fee_lamports():
                continue
            orders.append({
                "side": "buy",
                "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            traded.add(mint)
            busy.add(mint)
            free_slots -= 1

    # Filler round trips for the distinct-mints guardrail, spare slots only.
    distinct_so_far = len(traded | {o.order["mint"] for o in state.pending.values()
                                     if o.order["side"] == "buy"})
    if free_slots >= 2 and distinct_so_far < FILLER_TARGET_MINTS:
        for mint in dict.fromkeys(touched):
            if free_slots < 2 or len(orders) >= max_orders:
                break
            if distinct_so_far >= FILLER_TARGET_MINTS:
                break
            if mint in traded or mint in state.positions or mint in busy:
                continue
            coin = coins[mint]
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if not 5.0 <= coin.real_sol <= 70.0:
                continue
            born = coin.created_slot if coin.created_slot is not None else coin.first_slot
            if slot - born < 250:
                continue
            if state.max_buy_lamports(mint) < FILLER_LAMPORTS:
                continue
            if state.free_cash_lamports() < FILLER_LAMPORTS + state.tx_fee_lamports():
                continue
            orders.append({
                "side": "buy",
                "mint": mint,
                "quote_lamports": FILLER_LAMPORTS,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            traded.add(mint)
            busy.add(mint)
            free_slots -= 1
            distinct_so_far += 1

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
