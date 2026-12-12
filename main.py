"""Dip-sniper pump.fun paper bot (fresh build, 2026-12-12).

Different bet from a momentum chaser: new pump.fun coins usually spike on the
first buys and then bleed. This bot waits for that first spike to exhaust —
price at least 25% below the highest mark seen since creation while real
quote reserves still hold at least 2 SOL — and only then takes a small
0.06 SOL ticket, at most 20 open at once. The exit ladder is tighter than a
trend rider's because a bounce is a rental, not a marriage: sell everything
at +55%, stop out at -30%, and if a position first gains 20% then gives back
half the gain, leave. Slippage capped at 10%. Deterministic by construction:
no clock, no randomness, dict insertion order only.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
STAKE = SOL * 6 // 100          # 0.06 SOL per ticket
MIN_RESERVE = SOL * 2           # real quote reserves >= 2 SOL after the dip
MAX_OPEN = 20
SLIP = 1000                     # 10% max slippage

high_price = {}    # mint -> highest curve price seen since creation
best_ratio = {}    # mint -> best value/cost ratio seen while held
decided = set()    # mints bought or passed for good


def price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def on_batch(state, batch):
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    slots = min(MAX_OPEN, caps["max_open_positions"]) - state.committed_position_count()
    orders = []

    def room():
        return len(orders) < caps["max_orders_per_batch"]

    # --- exits: take the bounce, cut the bleed ---
    for mint, holding in list(state.positions.items()):
        if not room():
            break
        p = price(state.curves.get(mint))
        if p is None or holding.cost_lamports <= 0 or holding.token_amount <= 0:
            continue
        ratio = holding.token_amount * p / holding.cost_lamports
        best_ratio[mint] = max(best_ratio.get(mint, ratio), ratio)
        give_back = best_ratio[mint] >= 1.20 and ratio <= 1.0 + (best_ratio[mint] - 1.0) / 2
        if ratio >= 1.55 or ratio <= 0.70 or give_back:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SLIP})
            best_ratio.pop(mint, None)

    # --- entries: buy the exhausted spike, not the spike ---
    for event in batch["events"]:
        mint = event["mint"]
        curve = state.curves.get(mint)
        p = price(curve)
        if p is None or curve.complete:
            continue
        high_price[mint] = max(high_price.get(mint, p), p)
        if mint in decided or mint in state.positions:
            continue
        if curve.real_quote_reserves < MIN_RESERVE:
            continue
        if p > high_price[mint] * 0.75:
            continue
        decided.add(mint)
        cap = state.max_buy_lamports(mint)
        amount = min(cap, STAKE)
        if amount < SOL // 50 or slots <= 0 or not room() or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": SLIP})
        free -= amount + tx
        slots -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
