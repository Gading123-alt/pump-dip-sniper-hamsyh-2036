#!/usr/bin/env python3
"""Patient pump.fun replay bot: buy proven strength, rent the rest.

The expensive mistake in this market is paying 1.25% twice to learn
that a coin launched four minutes ago has no buyers. So the main book
only opens a position when a coin has already done the hard part:
15 SOL sitting in the real reserve, price up at least 80% from its
first print, six or more separate buyers, and sell flow still smaller
than buy flow. It then lets winners run to +160% instead of clipping
them early, because the whole distribution lives in the right tail.

The guardrail book is deliberately boring: 0.05 SOL tickets on active
coins, tight exits, and it stops opening new coins after 26 distinct
ones. Its job is the 20-round-trip minimum, not profit.

Every exit is decided before entry: take profit, stop loss, time
stop, trailing stop after a 40% run, or the creator selling. If none
of those has happened, the bot does nothing, which is most batches.
"""

import json
import sys

SOL = 1_000_000_000
MAIN = {
    "min_real": 15 * SOL, "min_momentum": 0.80, "max_momentum": 3.40,
    "max_age": 4500, "size": 700_000_000, "take": 1.60, "stop": 0.45,
    "hold": 12000, "slippage": 950,
}
RENTAL = {
    "min_real": 3 * SOL, "min_momentum": 0.05, "max_momentum": 1.30,
    "max_age": 7500, "size": 50_000_000, "take": 0.28, "stop": 0.16,
    "hold": 1500, "slippage": 650,
}
RENTAL_COIN_CAP = 26
SMALLEST_ORDER = 12_000_000


def fresh_coin(slot, creator):
    return {
        "born": slot, "creator": creator, "trades": 0, "buy": 0,
        "sell": 0, "buyers": set(), "open_price": None, "price": None,
        "real": 0, "done": False, "creator_sold": False,
    }


class SharpestBot:
    def __init__(self):
        self.coins = {}
        self.open_book = {}
        self.awaiting_buy = set()
        self.awaiting_sell = set()
        self.touched = set()
        self.cash = 10 * SOL
        self.serial = 0

    def ticket(self, label):
        self.serial += 1
        return "%s%d" % (label, self.serial)

    def coin_for(self, mint, slot, creator=None):
        coin = self.coins.get(mint)
        if coin is None:
            coin = fresh_coin(slot, creator)
            self.coins[mint] = coin
        if creator and not coin["creator"]:
            coin["creator"] = creator
        return coin

    def ingest_event(self, event):
        mint = event.get("mint")
        if not mint:
            return
        slot = int(event.get("slot") or 0)
        kind = event.get("event")
        coin = self.coin_for(mint, slot, event.get("creator"))
        if kind == "CompleteEvent":
            coin["done"] = True
            return
        if kind != "TradeEvent":
            return
        quote = int(event["virtual_quote_reserves"])
        token = int(event["virtual_token_reserves"])
        if quote <= 0 or token <= 0:
            return
        coin["price"] = quote / token
        if coin["open_price"] is None:
            coin["open_price"] = coin["price"]
        coin["real"] = int(event["real_quote_reserves"])
        coin["trades"] += 1
        amount = int(event["sol_amount"])
        if event.get("is_buy"):
            coin["buy"] += amount
            coin["buyers"].add(event.get("user"))
        else:
            coin["sell"] += amount
            if event.get("user") == coin["creator"] and coin["creator"]:
                coin["creator_sold"] = True

    def ingest_marks(self, marks):
        for mark in marks or []:
            token = int(mark["virtual_token_reserves"])
            if token <= 0 or not mark.get("mint"):
                continue
            coin = self.coin_for(mark["mint"], int(mark.get("slot") or 0))
            coin["price"] = int(mark["virtual_quote_reserves"]) / token
            if coin["open_price"] is None:
                coin["open_price"] = coin["price"]
            coin["real"] = int(mark["real_quote_reserves"])

    def ingest_fills(self, fills):
        for fill in fills or []:
            mint = fill.get("mint")
            if fill.get("side") == "buy":
                self.awaiting_buy.discard(mint)
                if fill.get("status") != "filled":
                    self.open_book.pop(mint, None)
                    self.touched.discard(mint)
            else:
                self.awaiting_sell.discard(mint)
                if fill.get("status") == "filled":
                    self.open_book.pop(mint, None)

    def book_for(self, coin, slot):
        if coin["done"] or coin["creator_sold"]:
            return None
        if not coin["price"] or not coin["open_price"]:
            return None
        total_flow = coin["buy"] + coin["sell"]
        if total_flow <= 0:
            return None
        if coin["buy"] - coin["sell"] <= 0.20 * total_flow:
            return None
        if coin["sell"] > 0.60 * max(1, coin["buy"]):
            return None
        age = slot - coin["born"]
        momentum = coin["price"] / coin["open_price"] - 1.0
        if (age <= MAIN["max_age"] and coin["trades"] >= 8
                and len(coin["buyers"]) >= 6
                and coin["real"] >= MAIN["min_real"]
                and MAIN["min_momentum"] <= momentum <= MAIN["max_momentum"]):
            return "main"
        if (len(self.touched) < RENTAL_COIN_CAP
                and age <= RENTAL["max_age"] and coin["trades"] >= 15
                and len(coin["buyers"]) >= 9
                and coin["real"] >= RENTAL["min_real"]
                and RENTAL["min_momentum"] <= momentum <= RENTAL["max_momentum"]):
            return "rental"
        return None

    def exit_due(self, mint, slot):
        book = self.open_book.get(mint)
        coin = self.coins.get(mint)
        if book is None or coin is None or not coin["price"]:
            return False
        if not book["entry"]:
            # Position first seen through the account snapshot: adopt the
            # current mark as its reference instead of dividing by air.
            book["entry"] = coin["price"]
            book["peak"] = coin["price"]
            return coin["done"] or coin["creator_sold"]
        if coin["done"] or coin["creator_sold"]:
            return True
        rules = MAIN if book["kind"] == "main" else RENTAL
        book["peak"] = max(book["peak"], coin["price"])
        change = coin["price"] / book["entry"] - 1.0
        if change >= rules["take"] or change <= -rules["stop"]:
            return True
        if slot - book["slot"] >= rules["hold"]:
            return True
        return (book["peak"] > book["entry"] * 1.40
                and coin["price"] < book["peak"] * 0.70)

    def answer(self, batch):
        slot = int(batch.get("slot") or 0)
        account = batch.get("account") or {}
        if account.get("cash_lamports") is not None:
            self.cash = int(account["cash_lamports"])
        held = {row["mint"]: row for row in account.get("positions") or []}
        for event in batch.get("events") or []:
            self.ingest_event(event)
        self.ingest_marks(batch.get("marks"))
        self.ingest_fills(batch.get("fills"))

        orders = []
        for mint, row in held.items():
            if mint not in self.open_book:
                coin = self.coins.get(mint)
                self.open_book[mint] = {
                    "kind": "rental", "slot": slot,
                    "entry": coin["price"] if coin else None,
                    "peak": coin["price"] if coin and coin["price"] else 0,
                }
            if mint in self.awaiting_sell:
                continue
            if self.exit_due(mint, slot):
                orders.append({
                    "side": "sell", "client_id": self.ticket("out"),
                    "mint": mint,
                    "token_amount": str(row["token_amount"]),
                    "max_slippage_bps": 950,
                })
                self.awaiting_sell.add(mint)

        room = 5 - len(held) - len(self.awaiting_buy) + len(self.awaiting_sell)
        ranked = []
        for mint, coin in self.coins.items():
            if mint in held or mint in self.awaiting_buy:
                continue
            kind = self.book_for(coin, slot)
            if kind:
                ranked.append((0 if kind == "main" else 1,
                               -coin["real"], -len(coin["buyers"]), mint, kind))
        ranked.sort()
        for _, _, _, mint, kind in ranked:
            if room <= 0 or len(orders) >= 16:
                break
            rules = MAIN if kind == "main" else RENTAL
            coin = self.coins[mint]
            size = min(rules["size"], int(coin["real"] * 0.009),
                       int(self.cash * 0.30))
            if size < SMALLEST_ORDER:
                continue
            orders.append({
                "side": "buy", "client_id": self.ticket(kind),
                "mint": mint, "quote_lamports": str(size),
                "max_slippage_bps": rules["slippage"],
            })
            self.awaiting_buy.add(mint)
            self.open_book[mint] = {
                "kind": kind, "slot": slot, "entry": coin["price"],
                "peak": coin["price"],
            }
            self.touched.add(mint)
            self.cash -= size
            room -= 1
        return orders[:16]


def run():
    bot = SharpestBot()
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            message = json.loads(raw)
        except ValueError:
            continue
        kind = message.get("type")
        if kind == "hello":
            lamports = (message.get("capital") or {}).get("lamports")
            if lamports is not None:
                bot.cash = int(lamports)
        elif kind == "batch":
            reply = {"type": "reply", "seq": message.get("seq", 0),
                     "orders": bot.answer(message)}
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    run()
