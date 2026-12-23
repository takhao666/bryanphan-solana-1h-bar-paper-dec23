#!/usr/bin/env python3
"""Solana 1H bar paper sprint bot (bars-replay/v1, stdin/stdout JSON lines).

Ranking is net PnL over a 72h forward window versus a fully invested
equal-weight buy-and-hold baseline, with a minimum trade count and a
max-drawdown guardrail. Cash drag is the surest way to lose to that
baseline in a rally, so this bot holds roughly 99% exposure across the
whole universe from the first tradable bar and earns its edge only
from cross-sectional allocation.

The tilt is contrarian: every 8 bars each symbol is scored on its
recent 6h/12h/24h move (weighted toward the shorter horizon) minus a
volatility penalty, and target weights go as exp(-K * score). Hourly
crypto moves overshoot in both directions and partially revert, so
recent winners are trimmed and laggards topped up. A 2.5%-of-equity
no-trade band keeps fees, slippage and pool impact from eating the
tilt; sells go out first and the buys they fund wait one bar, because
same-reply sell proceeds cannot fund buys. Past an 18% drawdown from
peak equity, half of every position is sold and rebalancing pauses
12 bars. A late-window rotation guarantees the minimum trade count.

Fully deterministic: no clock, randomness, environment or network.
Pure Python standard library.
"""
import json
import math
import sys

TARGET_EXPOSURE = 0.99
REBALANCE_EVERY = 8
TILT_K = 16.0
VOL_PENALTY = 0.25
NO_TRADE_BAND = 0.025
CAP_HEADROOM = 0.005
DRAWDOWN_TRIP = 0.18
PAUSE_BARS = 12
SLIPPAGE_BPS = 800
SCORE_CLAMP = 0.08


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.warmup = int(hello.get("warmup_bars") or 0)
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.closes = {s: [] for s in self.symbols}
        self.latest_raw = {}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}
        self.peak_equity = 0.0
        self.fills_seen = 0
        self.orders_sent = 0
        self.next_id = 1
        self.entered = False
        self.paused_until = -1
        self.deferred_buys = None

    def to_usd(self, units):
        return units / (10 ** self.quote_scale)

    def held_usd(self, symbol):
        qty = self.positions.get(symbol, 0)
        raw = self.latest_raw.get(symbol)
        if not qty or raw is None:
            return 0.0
        meta = self.symbols[symbol]
        price = raw / (10 ** meta["price_scale"])
        return qty / (10 ** meta["qty_scale"]) * price

    def score_of(self, symbol):
        series = self.closes[symbol]
        if len(series) < 7:
            return None
        last = series[-1]

        def move(bars):
            anchor = series[-1 - bars] if len(series) > bars else series[0]
            return last / anchor - 1.0

        momentum = 0.45 * move(6) + 0.35 * move(12) + 0.20 * move(24)
        window = series[-25:]
        rets = [math.log(window[i] / window[i - 1]) for i in range(1, len(window))]
        vol = 0.01
        if len(rets) > 2:
            mean = sum(rets) / len(rets)
            vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))
        return momentum - VOL_PENALTY * vol

    def tilted_weights(self, scores):
        cap = self.hello["caps"]["max_weight_bps"] / 10000.0 - CAP_HEADROOM
        appetite = {
            s: math.exp(-TILT_K * max(-SCORE_CLAMP, min(SCORE_CLAMP, sc)))
            for s, sc in scores.items()
        }
        weights = {}
        undecided = list(appetite)
        exposure_left = TARGET_EXPOSURE
        while undecided and exposure_left > 1e-9:
            total = sum(appetite[s] for s in undecided)
            share = {s: exposure_left * appetite[s] / total for s in undecided}
            over = [s for s in undecided if share[s] >= cap]
            if not over:
                weights.update(share)
                break
            for s in over:
                weights[s] = cap
                exposure_left -= cap
            undecided = [s for s in undecided if s not in over]
        return weights

    def on_batch(self, batch):
        for bar in batch.get("bars", []):
            sym = bar["symbol"]
            if sym not in self.symbols:
                continue
            raw = int(bar["c"])
            self.latest_raw[sym] = raw
            price = raw / (10 ** self.symbols[sym]["price_scale"])
            if price > 0:
                series = self.closes[sym]
                series.append(price)
                if len(series) > 200:
                    series.pop(0)
        self.fills_seen += sum(
            1 for f in batch.get("fills", []) if f.get("status") == "filled"
        )
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {p["symbol"]: int(p["qty"]) for p in account["positions"]}

        seq = int(batch["seq"])
        if seq < self.warmup:
            return []
        bar_no = seq - self.warmup
        equity_usd = self.to_usd(self.equity)
        if equity_usd <= 0:
            return []
        self.peak_equity = max(self.peak_equity, equity_usd)
        drawdown = 1.0 - equity_usd / self.peak_equity if self.peak_equity else 0.0
        max_orders = int(self.hello["caps"]["max_orders_per_bar"])
        min_notional = int(self.hello["fees"]["min_notional_quote_units"])

        orders = []
        selling = set()

        def queue_sell(symbol, fraction):
            qty = self.positions.get(symbol, 0)
            if not qty or symbol in selling:
                return
            sell_qty = qty if fraction >= 0.999 else int(qty * fraction)
            if sell_qty <= 0:
                return
            selling.add(symbol)
            orders.append(
                {"side": "sell", "symbol": symbol, "qty": str(sell_qty),
                 "max_slippage_bps": SLIPPAGE_BPS}
            )

        def finish(out):
            out = out[:max_orders]
            for order in out:
                order["client_id"] = f"o{self.next_id}"
                self.next_id += 1
            self.orders_sent += len(out)
            return out

        if drawdown > DRAWDOWN_TRIP and self.positions and bar_no >= self.paused_until:
            for symbol in list(self.positions):
                queue_sell(symbol, 0.5)
            self.paused_until = bar_no + PAUSE_BARS
            self.deferred_buys = None
            return finish(orders)

        priced = [s for s in self.symbols if s in self.latest_raw]

        def collect_scores():
            scores = {}
            for s in priced:
                sc = self.score_of(s)
                if sc is not None:
                    scores[s] = sc
            return scores

        buys = []
        if not self.entered:
            self.entered = True
            scores = collect_scores()
            if priced and len(scores) == len(priced):
                weights = self.tilted_weights(scores)
            else:
                weights = {s: TARGET_EXPOSURE / max(1, len(priced)) for s in priced}
            buys = [(s, w * equity_usd) for s, w in weights.items()]
        elif self.deferred_buys is not None:
            buys = self.deferred_buys
            self.deferred_buys = None
        elif bar_no >= self.paused_until and bar_no >= REBALANCE_EVERY and bar_no % REBALANCE_EVERY == 0:
            scores = collect_scores()
            if scores:
                targets = self.tilted_weights(scores)
                for symbol in list(self.positions):
                    if symbol not in targets:
                        queue_sell(symbol, 1.0)
                for symbol, target in targets.items():
                    current = self.held_usd(symbol) / equity_usd
                    gap = target - current
                    if gap > NO_TRADE_BAND:
                        buys.append((symbol, gap * equity_usd))
                    elif gap < -NO_TRADE_BAND and current > 0:
                        queue_sell(symbol, min(0.95, -gap / current))
                if bar_no >= 48 and self.fills_seen + self.orders_sent < 8 and not buys and not orders:
                    ranked = sorted(scores.items(), key=lambda kv: kv[1])
                    weakest, strongest = ranked[0][0], ranked[-1][0]
                    if weakest != strongest:
                        buys = [(weakest, 0.02 * equity_usd)]
                        strong_w = self.held_usd(strongest) / equity_usd
                        if strong_w > 0.03:
                            queue_sell(strongest, 0.02 / strong_w)
                if orders and buys:
                    self.deferred_buys = buys
                    buys = []

        cash_usd = self.to_usd(self.cash) * 0.995
        weight_cap = self.hello["caps"]["max_weight_bps"] / 10000.0 - CAP_HEADROOM
        planned = sum(max(0.0, usd) for _, usd in buys)
        scale = cash_usd / planned if planned > cash_usd > 0 else 1.0
        for symbol, usd in buys:
            if len(orders) >= max_orders or symbol in selling:
                continue
            cap_room = weight_cap * equity_usd - self.held_usd(symbol)
            spend = min(usd * scale, cash_usd, cap_room)
            if spend <= 0:
                continue
            units = int(spend * (10 ** self.quote_scale))
            if units < min_notional:
                continue
            orders.append(
                {"side": "buy", "symbol": symbol,
                 "notional_quote_units": str(units),
                 "max_slippage_bps": SLIPPAGE_BPS}
            )
            cash_usd -= self.to_usd(units)
        return finish(orders)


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
            orders = bot.on_batch(msg)
            sys.stdout.write(
                json.dumps({"type": "reply", "seq": msg["seq"], "orders": orders}) + "\n"
            )
            sys.stdout.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
