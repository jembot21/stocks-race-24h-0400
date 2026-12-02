"""Pace Machine Stocks: deterministic agent-fun/bars-replay/v1 client."""

import json
import sys
from collections import deque
from dataclasses import dataclass, field


SYMBOLS = ("NVDAX", "QQQX", "SPYX", "TSLAX")


@dataclass
class Lot:
    qty: int = 0
    price: int = 0
    seq: int = 0
    bar: int = 0


@dataclass
class Market:
    qty_scale: int
    price_scale: int
    fast: float = 0.0
    slow: float = 0.0
    close: int = 0
    bars: int = 0
    peak: int = 0
    ready: bool = True
    closed_seq: int = -1
    core: Lot = field(default_factory=Lot)
    scalp: Lot = field(default_factory=Lot)

    def update(self, close, seq):
        self.close = close
        self.bars += 1
        if self.bars == 1:
            self.fast = self.slow = float(close)
        else:
            self.fast += (close - self.fast) * (2 / 16)
            self.slow += (close - self.slow) * (2 / 41)
        if self.core.qty:
            self.peak = max(self.peak, close)
        elif not self.ready and seq > self.closed_seq and self.spread <= 0:
            self.ready = True

    @property
    def spread(self):
        return (self.fast / self.slow - 1) * 10000 if self.slow else 0.0


class Bot:
    def __init__(self, hello):
        self.warmup = int(hello.get("warmup_bars", 0))
        capital = hello.get("capital", {})
        self.quote_unit = 10 ** int(capital.get("quote_scale", hello.get("quote_scale", 6)))
        self.minimum = max(self.quote_unit, int(hello.get("fees", {}).get("min_notional_quote_units", 0)))
        self.core_minimum = max(100 * self.quote_unit, self.minimum)
        self.scalp_size = 110 * self.quote_unit
        universe = hello.get("universe", hello.get("symbols", []))
        if isinstance(universe, list):
            universe = {item["symbol"]: item for item in universe}
        self.markets = {
            symbol: Market(int(universe[symbol]["qty_scale"]), int(universe[symbol]["price_scale"]))
            for symbol in SYMBOLS
        }
        self.trades = deque((self.warmup - 240 + 12 * i for i in range(20)), maxlen=20)

    def value(self, symbol, qty, price):
        market = self.markets[symbol]
        return qty * price * self.quote_unit // 10 ** (market.qty_scale + market.price_scale)

    def pace_due(self, seq):
        for index, filled_seq in enumerate(self.trades):
            needed = index + 1
            service = (needed // 2) * 6 + (1 if needed % 2 else 0) + 7
            if filled_seq + 240 - seq <= service:
                return True
        return False

    def fills(self, fills, seq):
        for fill in fills:
            if fill.get("status") != "filled":
                continue
            client_id = fill["client_id"]
            if not client_id.startswith("_"):
                self.trades.append(seq)
            symbol = fill["symbol"]
            if symbol not in self.markets:
                continue
            market = self.markets[symbol]
            kind = client_id.split("-", 1)[0]
            if client_id.startswith("_") or kind == "all":
                if market.core.qty:
                    market.ready = False
                    market.closed_seq = seq
                market.core = Lot()
                market.scalp = Lot()
                market.peak = 0
                continue
            if kind not in ("core", "scalp"):
                continue
            lot = getattr(market, kind)
            qty = int(fill["qty"])
            if fill["side"] == "buy":
                price = int(fill["price"])
                total = lot.qty + qty
                lot.price = (lot.price * lot.qty + price * qty) // total
                lot.qty = total
                lot.seq = seq
                lot.bar = market.bars + 1
                if kind == "core":
                    market.peak = price
            else:
                lot.qty = max(0, lot.qty - qty)
                if kind == "core" and lot.qty == 0:
                    market.ready = False
                    market.closed_seq = seq
                    market.peak = 0

    @staticmethod
    def positions(account):
        positions = account.get("positions", {})
        if isinstance(positions, list):
            return {item["symbol"]: int(item["qty"]) for item in positions}
        return {
            symbol: int(value["qty"] if isinstance(value, dict) else value)
            for symbol, value in positions.items()
        }

    def batch(self, message):
        seq = int(message["seq"])
        self.fills(message.get("fills", []), seq)
        bars = {bar["symbol"]: bar for bar in message["bars"]}
        for symbol in SYMBOLS:
            if symbol in bars:
                self.markets[symbol].update(int(bars[symbol]["c"]), seq)
        orders = []
        reply = {"type": "reply", "seq": message["seq"], "orders": orders}
        if seq < self.warmup:
            return reply
        account = message["account"]
        positions = self.positions(account)
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        due = self.pace_due(seq)
        selling = set()
        # Include this reply's buys in the per-symbol exposure check.
        exposure = {
            symbol: self.value(symbol, positions.get(symbol, 0), self.markets[symbol].close)
            for symbol in SYMBOLS
        }

        def sell(symbol, kind, qty):
            if qty <= 0 or len(orders) >= 16:
                return
            orders.append({"side": "sell", "symbol": symbol,
                           "client_id": f"{kind}-{symbol}-{seq}", "qty": str(qty),
                           "max_slippage_bps": 10000})
            selling.add(symbol)

        def buy(symbol, kind, amount, slippage):
            nonlocal cash
            if (amount > cash or len(orders) >= 16
                    or exposure[symbol] + amount > equity * 5000 // 10000):
                return False
            orders.append({"side": "buy", "symbol": symbol,
                           "client_id": f"{kind}-{symbol}-{seq}",
                           "notional_quote_units": str(amount),
                           "max_slippage_bps": slippage})
            cash -= amount
            exposure[symbol] += amount
            return True

        # Sell decisions precede buys; their proceeds are never spent here.
        for symbol in SYMBOLS:
            market = self.markets[symbol]
            if symbol not in bars or not market.core.qty:
                continue
            stop = (market.close * 10000 <= market.peak * 9910
                    or market.close * 10000 <= market.core.price * 9910)
            funding = due and not market.scalp.qty and cash < self.scalp_size
            if market.spread < -15 or stop or funding:
                sell(symbol, "all", positions.get(symbol, 0))

        for symbol in SYMBOLS:
            market = self.markets[symbol]
            if symbol not in bars or symbol in selling or not market.scalp.qty:
                continue
            if (market.bars - market.scalp.bar >= 4
                    or market.close * 10000 >= market.scalp.price * 10045):
                total = positions.get(symbol, 0)
                qty = min(total, market.scalp.qty)
                remainder = total - qty
                if remainder and self.value(symbol, remainder, market.close) < self.minimum:
                    sell(symbol, "all", total)
                else:
                    sell(symbol, "scalp", qty)

        for symbol in SYMBOLS:
            market = self.markets[symbol]
            if (symbol in bars and symbol not in selling and not market.core.qty
                    and market.ready and market.spread > 15):
                amount = equity * 4400 // 10000
                if amount >= self.core_minimum:
                    buy(symbol, "core", amount, 500)

        if due and self.scalp_size >= self.minimum:
            for symbol in SYMBOLS:
                market = self.markets[symbol]
                if symbol in bars and symbol not in selling and not market.scalp.qty:
                    if buy(symbol, "scalp", self.scalp_size, 10000):
                        break
        return reply


def main():
    bot = None
    for line in sys.stdin:
        message = json.loads(line)
        kind = message["type"]
        if kind == "hello" and bot is None:
            bot = Bot(message)
        elif kind == "batch" and bot is not None:
            print(json.dumps(bot.batch(message), separators=(",", ":")), flush=True)
        elif kind == "done" and bot is not None:
            return
        else:
            raise ValueError("Unexpected protocol message")


if __name__ == "__main__":
    main()
