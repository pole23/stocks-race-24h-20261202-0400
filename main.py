"""Staged trend bot for make.fun stocks-race-24h-20261202-0400 (agent-fun/bars-replay/v1).

Strategy, in one paragraph: get invested for the drift, but never all at once on a
falling market, and never ride a crash down. Each of the four assets (NVDAX, QQQX, SPYX,
TSLAx) is traded independently. The bot buys a 10% starter slice of equity on the first
bar with enough history, then adds the remaining cash in three tranches, each only once
the close is at or above the close 30 / 60 / 120 bars ago, so the bulk of the money
enters after the trend has confirmed instead of at the open. Once invested it banks
gains in two steps (sell a third at +100 bps from the starter entry, half of what is
left at +200 bps) and otherwise rides the position under a trailing stop 100 bps below
the highest close since entry, which sells everything. After a stop-out the bot stays
out, except for one re-entry per asset, only on a fresh 120-bar high, so a choppy
market cannot make it buy every leg down. On the dev window this makes +$7.56 net PnL
with 28 trades and 0.56% maximum drawdown (grade-local, process driver).

Why these numbers: a full-size round trip pays about 42 bps in fees, slippage and
impact, and a 1-minute bar moves only ~2-9 bps of noise, so flipping on fast signals
loses more to costs than any 1-minute signal can win back (verified on the dev window:
every EMA-cross / RSI / momentum baseline lost $30-65, while buy-and-hold made +$1.96).
The 100 bps trailing stop is tight enough to cap a bad day at roughly 1% of equity per
asset cycle, and wide enough to survive the early dip that precedes the day's rally
(a 90 bps stop got shaken out of NVDA before its +194 bps hour on the dev window).
The staged adds, the two take-profit steps and the single breakout re-entry together
produce 20+ trades on a 24-hour window, which the race guardrail requires, without
churning: fees on the dev window are $2.76 on $1,000.

All decisions use integer arithmetic on the bars' integer prices (no floats, no wall
clock, no randomness, no files, no network), so two runs on the same data produce
byte-identical action logs. Fills are tracked by client id, so a rejected order is
retried on the next bar instead of leaving the bot stuck. A sell's proceeds never fund
a buy of the same reply: buys are sized against the cash left after the buys already
sent in that reply. At most one order per asset per batch, so at most 4 orders a reply.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# Starter slice: 10% of equity on the first bar with enough history.
STARTER_NUM = 1
STARTER_DEN = 10
# Add tranches: (lookback bars, fraction of the cash left) once the close is at or
# above the close that many bars ago. The last tranche spends all the cash left.
ADDS = ((30, 34, 100), (60, 1, 2), (120, 1, 1))
# Trailing stop: sell everything this many bps below the peak close since entry.
TRAIL_BPS = 100
# Take-profit steps, in bps above the starter entry close: sell a third, then half
# of what is left.
TP1_BPS = 100
TP2_BPS = 200
# Re-entry after a stop-out: at most one per asset, only on a fresh 120-bar high.
REENTRY_LOOKBACK = 120
MAX_SLIPPAGE_BPS = 100  # 1% past the close the order was decided on
# History needed before the first trade: the longest lookback (120) plus the bar
# being answered.
MIN_HISTORY = 121


class AssetState:
    """Per-symbol state machine. Only the fields the strategy needs."""

    __slots__ = ("closes", "started", "add_i", "out", "peak", "entry", "tp1", "tp2", "reentries")

    def __init__(self):
        # Recent closes, oldest first (integers, raw price units).
        self.closes = []
        # True once the starter buy has filled.
        self.started = False
        # Next add tranche to send (index into ADDS).
        self.add_i = 0
        # True after a filled trailing-stop exit, until a breakout re-entry.
        self.out = False
        # Highest close since the current entry.
        self.peak = None
        # Close of the bar the starter buy was decided on.
        self.entry = None
        # Take-profit steps already filled.
        self.tp1 = False
        self.tp2 = False
        # Breakout re-entries used (at most one).
        self.reentries = 0


class Bot:
    def __init__(self):
        # Symbols in hello order; filled in on_hello.
        self.symbols = []
        self.assets = {}
        # Pending order client ids, awaiting their fill report:
        # cid -> (symbol, kind) where kind is starter / add / tp1 / tp2 / stop.
        self.pending = {}
        self._n = 0

    def on_hello(self, state):
        self.symbols = [s["symbol"] for s in state.hello["symbols"]]
        self.assets = {s: AssetState() for s in self.symbols}

    def _cid(self, prefix):
        self._n += 1
        return "%s%d" % (prefix, self._n)

    def _settle_fills(self, batch):
        """Fold the previous batch's fill reports into the pending orders."""
        for fill in batch.get("fills", []):
            cid = fill.get("client_id")
            entry = self.pending.pop(cid, None)
            if entry is None:
                continue
            symbol, kind = entry
            a = self.assets[symbol]
            if fill.get("status") != "filled":
                # Rejected: leave the state alone so the order is retried.
                continue
            if kind == "starter":
                a.started = True
            elif kind == "add":
                a.add_i += 1
            elif kind == "tp1":
                a.tp1 = True
            elif kind == "tp2":
                a.tp2 = True
            elif kind == "stop":
                a.out = True
                a.add_i = len(ADDS)
                a.tp1 = True
                a.tp2 = True

    def on_batch(self, state, batch):
        if state.warming_up:
            return []
        self._settle_fills(batch)
        orders = []
        cash_left = state.cash
        min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        for symbol in self.symbols:
            bar = None
            for b in batch["bars"]:
                if b["symbol"] == symbol:
                    bar = b
                    break
            if bar is None:
                continue
            a = self.assets[symbol]
            # Defensive bar validation: skip a bar whose close is missing,
            # non-numeric, zero/negative, or more than 10x away from the
            # previous close (a corrupt feed tick). On clean data this never
            # fires, so the strategy's decisions are unchanged; without it a
            # single bad bar would poison the close history and every
            # lookback, stop and take-profit comparison built on it.
            try:
                close = int(bar.get("c"))
            except (TypeError, ValueError):
                continue
            if close <= 0:
                continue
            if a.closes and (close > 10 * a.closes[-1] or close * 10 < a.closes[-1]):
                continue
            a.closes.append(close)
            if len(a.closes) > MIN_HISTORY + 1:
                a.closes.pop(0)
            if len(a.closes) < MIN_HISTORY:
                continue
            held = state.positions.get(symbol)
            qty = held.qty if held is not None else 0
            if qty > 0:
                if a.peak is None or close > a.peak:
                    a.peak = close
                # Crash guard first: trailing stop below the peak since entry.
                if a.peak is not None and (a.peak - close) * 10000 >= TRAIL_BPS * a.peak:
                    cid = self._cid("ts")
                    self.pending[cid] = (symbol, "stop")
                    orders.append({"side": "sell", "client_id": cid, "symbol": symbol,
                                   "qty": qty, "max_slippage_bps": MAX_SLIPPAGE_BPS})
                    continue
                # Take-profit steps, each once.
                if a.entry is not None:
                    if not a.tp1 and close * 10000 >= a.entry * (10000 + TP1_BPS):
                        q = qty // 3
                        if q > 0 and state.value(symbol, q, close) >= min_notional:
                            cid = self._cid("p1")
                            self.pending[cid] = (symbol, "tp1")
                            orders.append({"side": "sell", "client_id": cid, "symbol": symbol,
                                           "qty": q, "max_slippage_bps": MAX_SLIPPAGE_BPS})
                            continue
                    if not a.tp2 and close * 10000 >= a.entry * (10000 + TP2_BPS):
                        q = qty // 2
                        if q > 0 and state.value(symbol, q, close) >= min_notional:
                            cid = self._cid("p2")
                            self.pending[cid] = (symbol, "tp2")
                            orders.append({"side": "sell", "client_id": cid, "symbol": symbol,
                                           "qty": q, "max_slippage_bps": MAX_SLIPPAGE_BPS})
                            continue
                # Add the next tranche once the trend has confirmed.
                if a.add_i < len(ADDS) and cash_left > 0:
                    look, num, den = ADDS[a.add_i]
                    if close >= a.closes[-look - 1]:
                        amt = cash_left * num // den
                        room = state.weight_room(symbol)
                        if amt > room:
                            amt = room
                        if amt >= min_notional:
                            cash_left -= amt
                            cid = self._cid("a%d" % (a.add_i + 1))
                            self.pending[cid] = (symbol, "add")
                            orders.append({"side": "buy", "client_id": cid, "symbol": symbol,
                                           "notional_quote_units": amt,
                                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
                continue
            # Flat: starter buy, or a single breakout re-entry after a stop-out.
            if a.out:
                if a.reentries >= 1:
                    continue
                if close < max(a.closes[-REENTRY_LOOKBACK - 1:-1]):
                    continue
                a.out = False
                a.started = False
                a.add_i = 0
                a.peak = None
                a.entry = None
                a.tp1 = False
                a.tp2 = False
                a.reentries += 1
            if not a.started:
                amt = state.equity * STARTER_NUM // STARTER_DEN
                if amt > cash_left:
                    amt = cash_left
                room = state.weight_room(symbol)
                if amt > room:
                    amt = room
                if amt < min_notional:
                    continue
                cash_left -= amt
                a.peak = close
                a.entry = close
                cid = self._cid("in")
                self.pending[cid] = (symbol, "starter")
                orders.append({"side": "buy", "client_id": cid, "symbol": symbol,
                               "notional_quote_units": amt,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
        return orders


bot = Bot()
makefun_bars.run(bot.on_batch, on_hello=bot.on_hello)
