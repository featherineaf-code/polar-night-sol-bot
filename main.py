"""Polar-night momentum bot for the hourly Solana bars replay.

Speaks agent-fun/bars-replay/v1 on stdin/stdout: hello, then one batch per
hour, one reply per batch echoing its seq. Strategy: every four bars, rank
the universe by blended 12h/48h momentum minus a volatility penalty, hold
the top two positive names near the weight cap, and sit in cash when nothing
trends up. A position that falls 6% below its cost is cut at once.
"""

import json
import math
import sys

REBALANCE_EVERY = 4
HOLD = 2
STOP_LOSS = 0.94
SLIPPAGE_BPS = 250


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = hello.get("warmup_bars", 0)
        self.closes = {name: [] for name in self.symbols}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}
        self.counter = 0

    def value(self, symbol, qty):
        closes = self.closes[symbol]
        if not closes or qty <= 0:
            return 0
        meta = self.symbols[symbol]
        scale = 10 ** (meta["qty_scale"] + meta["price_scale"] - self.quote_scale)
        return qty * closes[-1] // scale

    def score(self, symbol):
        closes = self.closes[symbol]
        if len(closes) < 13:
            return None
        now = closes[-1]
        fast = now / closes[-13] - 1.0
        slow = now / closes[-49] - 1.0 if len(closes) >= 49 else fast
        rets = [math.log(closes[i] / closes[i - 1]) for i in range(len(closes) - 11, len(closes))]
        mean = sum(rets) / len(rets)
        vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))
        trend = 0.65 * fast + 0.35 * slow
        return trend - 1.5 * vol

    def order(self, side, symbol, amount):
        self.counter += 1
        key = "notional_quote_units" if side == "buy" else "qty"
        return {
            "side": side,
            "client_id": "o%d" % self.counter,
            "symbol": symbol,
            key: str(amount),
            "max_slippage_bps": SLIPPAGE_BPS,
        }

    def decide(self, seq):
        if seq < self.warmup:
            return []
        orders = []
        # Cut losers immediately, whatever the rebalance clock says.
        stopped = set()
        for symbol, held in list(self.positions.items()):
            worth = self.value(symbol, held["qty"])
            if held["cost"] > 0 and worth < STOP_LOSS * held["cost"]:
                orders.append(self.order("sell", symbol, held["qty"]))
                stopped.add(symbol)
        if seq % REBALANCE_EVERY != 0:
            return orders
        ranked = []
        for symbol in self.symbols:
            s = self.score(symbol)
            if s is not None and s > 0:
                ranked.append((s, symbol))
        ranked.sort(reverse=True)
        targets = {symbol for _, symbol in ranked[:HOLD]}
        for symbol, held in list(self.positions.items()):
            if symbol not in targets and symbol not in stopped:
                orders.append(self.order("sell", symbol, held["qty"]))
        if not targets:
            return orders
        cap_bps = self.hello["caps"]["max_weight_bps"]
        per_name = min(cap_bps, 9500 // len(targets))
        budget = self.cash
        for symbol in sorted(targets):
            held = self.positions.get(symbol)
            have = self.value(symbol, held["qty"]) if held else 0
            want = per_name * self.equity // 10000
            spend = min(want - have, budget)
            if spend > 0:
                orders.append(self.order("buy", symbol, spend))
                budget -= spend
        return orders[: self.hello["caps"]["max_orders_per_bar"]]

    def on_batch(self, batch):
        for bar in batch["bars"]:
            self.closes[bar["symbol"]].append(int(bar["c"]))
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: {"qty": int(p["qty"]), "cost": int(p["cost_quote_units"])}
            for p in account["positions"]
        }
        return self.decide(batch["seq"])


def main():
    bot = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            reply = {"type": "reply", "seq": msg["seq"], "orders": bot.on_batch(msg)}
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
