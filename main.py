#!/usr/bin/env python3
"""Contrarian Tilt, Fully Invested — Solana 1H bar paper sprint.

Protocol: bars-replay/v1 over stdin/stdout JSON lines. A hello
message describes the universe, capital, fees and caps; each batch
carries hourly bars, fills and the account snapshot; the reply is
a list of buy/sell orders for that bar.

Strategy in one paragraph: the benchmark is a fully invested
equal-weight hold, so sitting in cash is the fastest way to fall
behind in a rally. This bot therefore deploys about 99% of equity
on the first tradable bar and stays there, earning or losing only
on allocation. Every eight bars it scores each symbol by a blend
of its 6h/12h/24h moves less a volatility penalty, then targets
weights proportional to exp(-16 * score): hourly crypto overshoots
and partially reverts, so recent winners are trimmed and laggards
topped up. A 2.2% no-trade band keeps fees and slippage from
eating the tilt, sells are sent a bar before the buys they fund
(same-reply proceeds cannot fund buys), an 18% drawdown halves
every position and pauses rebalancing for twelve bars, and a
late rotation guarantees the minimum trade count. Deterministic:
no clock, no randomness, no environment, no network.
"""

import json
import math
import sys

EXPOSURE = 0.99          # fraction of equity kept invested
REBALANCE_GAP = 8        # bars between tilt rebalances
TILT_STRENGTH = 16.0     # exponent scale on the contrarian score
VOL_WEIGHT = 0.25        # volatility penalty inside the score
BAND = 0.022             # no-trade band, fraction of equity
CAP_MARGIN = 0.005       # stay this far under the weight cap
DRAWDOWN_LIMIT = 0.18    # de-risk past this fall from peak
PAUSE_LENGTH = 12        # bars of no rebalancing after de-risking
SLIPPAGE = 800           # max_slippage_bps on every order
SCORE_LIMIT = 0.08       # clamp scores before exponentiating
HISTORY = 200            # closes retained per symbol


class Trader:
    """Stateful bars-replay/v1 participant."""

    def __init__(self, hello):
        self.meta = {row["symbol"]: row for row in hello["symbols"]}
        self.warmup = int(hello.get("warmup_bars") or 0)
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.caps = hello["caps"]
        self.fees = hello["fees"]
        self.history = {name: [] for name in self.meta}
        self.last_raw = {}
        self.cash_units = int(hello["capital"]["quote_units"])
        self.equity_units = self.cash_units
        self.holdings = {}
        self.peak = 0.0
        self.filled = 0
        self.sent = 0
        self.serial = 1
        self.deployed = False
        self.quiet_until = -1
        self.pending_buys = None

    # -- unit helpers -------------------------------------------------
    def dollars(self, units):
        return units / float(10 ** self.quote_scale)

    def price(self, name):
        raw = self.last_raw.get(name)
        if raw is None:
            return None
        return raw / float(10 ** self.meta[name]["price_scale"])

    def position_value(self, name):
        qty = self.holdings.get(name, 0)
        px = self.price(name)
        if not qty or px is None:
            return 0.0
        return qty / float(10 ** self.meta[name]["qty_scale"]) * px

    # -- scoring ------------------------------------------------------
    def score(self, name):
        closes = self.history[name]
        if len(closes) < 7:
            return None
        latest = closes[-1]

        def change(span):
            anchor = closes[-1 - span] if len(closes) > span else closes[0]
            return latest / anchor - 1.0

        drift = 0.45 * change(6) + 0.35 * change(12) + 0.20 * change(24)
        window = closes[-25:]
        steps = [math.log(window[i] / window[i - 1])
                 for i in range(1, len(window))]
        vol = 0.01
        if len(steps) > 2:
            mean = sum(steps) / len(steps)
            vol = math.sqrt(
                sum((step - mean) ** 2 for step in steps) / len(steps))
        return drift - VOL_WEIGHT * vol

    def target_weights(self, scores):
        """Softmax of negative scores, water-filled under the cap."""
        cap = self.caps["max_weight_bps"] / 10000.0 - CAP_MARGIN
        pull = {}
        for name, value in scores.items():
            clipped = max(-SCORE_LIMIT, min(SCORE_LIMIT, value))
            pull[name] = math.exp(-TILT_STRENGTH * clipped)
        weights = {}
        pool = list(pull)
        room = EXPOSURE
        while pool and room > 1e-9:
            total = sum(pull[name] for name in pool)
            trial = {name: room * pull[name] / total for name in pool}
            capped = [name for name in pool if trial[name] >= cap]
            if not capped:
                weights.update(trial)
                break
            for name in capped:
                weights[name] = cap
                room -= cap
            pool = [name for name in pool if name not in capped]
        return weights

    # -- order plumbing -----------------------------------------------
    def make_sell(self, orders, selling, name, fraction):
        qty = self.holdings.get(name, 0)
        if not qty or name in selling:
            return
        amount = qty if fraction >= 0.999 else int(qty * fraction)
        if amount <= 0:
            return
        selling.add(name)
        orders.append({"side": "sell", "symbol": name,
                       "qty": str(amount),
                       "max_slippage_bps": SLIPPAGE})

    def seal(self, orders, limit):
        trimmed = orders[:limit]
        for order in trimmed:
            order["client_id"] = "o%d" % self.serial
            self.serial += 1
        self.sent += len(trimmed)
        return trimmed

    # -- main step ------------------------------------------------------
    def handle_batch(self, batch):
        for bar in batch.get("bars", []):
            name = bar["symbol"]
            if name not in self.meta:
                continue
            raw = int(bar["c"])
            self.last_raw[name] = raw
            px = raw / float(10 ** self.meta[name]["price_scale"])
            if px > 0:
                series = self.history[name]
                series.append(px)
                if len(series) > HISTORY:
                    series.pop(0)
        self.filled += sum(1 for fill in batch.get("fills", [])
                           if fill.get("status") == "filled")
        account = batch["account"]
        self.cash_units = int(account["cash_quote_units"])
        self.equity_units = int(account["equity_quote_units"])
        self.holdings = {row["symbol"]: int(row["qty"])
                         for row in account["positions"]}

        seq = int(batch["seq"])
        if seq < self.warmup:
            return []
        bar_no = seq - self.warmup
        equity = self.dollars(self.equity_units)
        if equity <= 0:
            return []
        self.peak = max(self.peak, equity)
        drawdown = 1.0 - equity / self.peak if self.peak else 0.0
        order_cap = int(self.caps["max_orders_per_bar"])
        min_notional = int(self.fees["min_notional_quote_units"])
        orders = []
        selling = set()

        if drawdown > DRAWDOWN_LIMIT and self.holdings \
                and bar_no >= self.quiet_until:
            for name in list(self.holdings):
                self.make_sell(orders, selling, name, 0.5)
            self.quiet_until = bar_no + PAUSE_LENGTH
            self.pending_buys = None
            return self.seal(orders, order_cap)

        priced = [name for name in self.meta if name in self.last_raw]

        def gather_scores():
            found = {}
            for name in priced:
                value = self.score(name)
                if value is not None:
                    found[name] = value
            return found

        buys = []
        if not self.deployed:
            self.deployed = True
            scores = gather_scores()
            if priced and len(scores) == len(priced):
                weights = self.target_weights(scores)
            else:
                share = EXPOSURE / max(1, len(priced))
                weights = {name: share for name in priced}
            buys = [(name, weight * equity)
                    for name, weight in weights.items()]
        elif self.pending_buys is not None:
            buys = self.pending_buys
            self.pending_buys = None
        elif bar_no >= self.quiet_until and bar_no >= REBALANCE_GAP \
                and bar_no % REBALANCE_GAP == 0:
            scores = gather_scores()
            if scores:
                targets = self.target_weights(scores)
                for name in list(self.holdings):
                    if name not in targets:
                        self.make_sell(orders, selling, name, 1.0)
                for name, goal in targets.items():
                    current = self.position_value(name) / equity
                    gap = goal - current
                    if gap > BAND:
                        buys.append((name, gap * equity))
                    elif gap < -BAND and current > 0:
                        self.make_sell(orders, selling, name,
                                       min(0.95, -gap / current))
                if bar_no >= 48 and self.filled + self.sent < 8 \
                        and not buys and not orders:
                    ranked = sorted(scores.items(), key=lambda kv: kv[1])
                    weakest, strongest = ranked[0][0], ranked[-1][0]
                    if weakest != strongest:
                        buys = [(weakest, 0.02 * equity)]
                        strong_share = \
                            self.position_value(strongest) / equity
                        if strong_share > 0.03:
                            self.make_sell(orders, selling, strongest,
                                           0.02 / strong_share)
                if orders and buys:
                    self.pending_buys = buys
                    buys = []

        # Keep a half-percent cash buffer so fees on the buys
        # themselves cannot push the account below zero.
        cash = self.dollars(self.cash_units) * 0.995
        weight_cap = self.caps["max_weight_bps"] / 10000.0 - CAP_MARGIN
        planned = sum(max(0.0, amount) for _, amount in buys)
        scale = cash / planned if planned > cash > 0 else 1.0
        for name, amount in buys:
            if len(orders) >= order_cap or name in selling:
                continue
            headroom = weight_cap * equity - self.position_value(name)
            spend = min(amount * scale, cash, headroom)
            if spend <= 0:
                continue
            units = int(spend * float(10 ** self.quote_scale))
            if units < min_notional:
                continue
            orders.append({"side": "buy", "symbol": name,
                           "notional_quote_units": str(units),
                           "max_slippage_bps": SLIPPAGE})
            cash -= self.dollars(units)
        return self.seal(orders, order_cap)


def serve(stream_in, stream_out):
    trader = None
    for raw_line in stream_in:
        line = raw_line.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            trader = Trader(message)
        elif kind == "batch" and trader is not None:
            reply = {"type": "reply", "seq": message["seq"],
                     "orders": trader.handle_batch(message)}
            stream_out.write(json.dumps(reply) + "\n")
            stream_out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    serve(sys.stdin, sys.stdout)
