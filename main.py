"""Pump.fun 6h paper sprint bot: smaller probes, tighter exits.

The final is six hours of fresh pump.fun bonding-curve replay, ranked
on net PnL in SOL. A prize needs PnL above zero after fees (about
1.25% a side plus a fixed tx fee), at least 20 coins round-tripped at
0.01 SOL or more, and drawdown under 50%. Most new coins die; a few
run hard for minutes. So this bot never marries a coin:

- Entry only on evidence: a young coin whose price is already up at
  least 25% from its first trade, with at least 6 trades, net buy flow
  in the recent tape, real SOL in the curve (so the size cap allows a
  real stake), and no single huge sell in the last trades. Chasing a
  coin that already multiplied is refused: above 4x the first price
  the easy part is gone and the exit liquidity is other people's.
- Size is a probe, not a bet: 0.08 SOL at most, and never more than
  the curve's per-order cap. Five slots, so worst case about 0.4 SOL
  of the 10 SOL stack is ever in the market.
- Exits are mechanical: +55% take-profit, a trailing stop 15% under
  the best price seen since entry, a hard -22% stop, or 750 slots
  (about five minutes) without the trade working. Any big sell on a
  held coin also ends it at once.
- Guardrail pacing: if round trips lag the pace needed for 20 coins,
  the entry bar lowers step by step (smaller rise, fewer trades) so
  the bot still qualifies; it never lowers the stake below the
  0.01 SOL round-trip floor.

Wire protocol (agent-fun/replay/v2) is spoken directly: one JSON line
in per message (hello, batch, done), one reply line per batch echoing
its seq. Everything is deterministic: no clock, no randomness, dict
insertion order only.
"""

import json
import sys

LAMPORTS = 1_000_000_000

STAKE = 60_000_000            # 0.06 SOL probe: smaller, more shots in 6h
MIN_STAKE = 12_000_000        # above the 0.01 SOL round-trip floor
SLIPPAGE_BPS = 1200           # 12%: tighter for the 6h window, fills still matter
ENTRY_RISE = 1.20             # price vs first trade
ENTRY_RISE_MAX = 4.0          # do not chase a coin already up 4x
MIN_TRADES = 6
MIN_REAL_SOL = 1_500_000_000  # 1.5 SOL real reserve: cap allows ~0.015+
TAKE_PROFIT = 1.45
TRAIL = 0.88                  # exit 12% under the best price since entry:
                              # fees take ~2.5% of a round trip, so a wider
                              # trail gives back too much of a small win
STOP = 0.82                   # hard stop at -18%: cut losers faster in 6h
MAX_HOLD_SLOTS = 600          # ~4 minutes at 0.4s slots; a coin that has
                              # not moved by then is usually dead weight
                              # blocking one of only five slots
BIG_SELL_SOL = 0.8            # a sell this size on a held coin ends it
YOUNG_SLOTS = 4500            # only enter coins created within ~30 min
TARGET_ROUND_TRIPS = 24       # guardrail is 20; keep a margin
WINDOW_SLOTS = 54_000         # six hours of 0.4s slots, roughly


class Coin:
    __slots__ = ("created", "first_price", "price", "trades", "real_sol",
                 "complete", "recent", "entered_slot", "entry_price",
                 "best_price", "decided")

    def __init__(self, slot):
        self.created = slot
        self.first_price = 0.0
        self.price = 0.0
        self.trades = 0
        self.real_sol = 0
        self.complete = False
        self.recent = []        # (is_buy, sol) of the last trades
        self.entered_slot = None
        self.entry_price = 0.0
        self.best_price = 0.0
        self.decided = False    # bought once already; never re-enter


class Bot:
    def __init__(self, hello):
        self.caps = hello["caps"]
        fees = hello["fees"]
        self.tx_fee = int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])
        self.cash = int(hello["capital"]["lamports"])
        self.coins = {}
        self.positions = {}     # mint -> token_amount
        self.pending = {}       # client_id -> (side, mint, quote)
        self.round_trips = 0
        self.bought = set()
        self.start_slot = None
        self.seq_no = 0

    # -- state folding -------------------------------------------------
    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = self.coins[mint] = Coin(slot)
        return c

    @staticmethod
    def price_of(event):
        vt = int(event["virtual_token_reserves"])
        vq = int(event["virtual_quote_reserves"])
        return vq / vt if vt else 0.0

    def apply(self, batch):
        slot = batch["slot"]
        if self.start_slot is None:
            self.start_slot = slot
        for fill in batch["fills"]:
            sent = self.pending.pop(fill["client_id"], None)
            if sent and fill.get("status") == "filled" and sent[0] == "sell":
                if sent[1] in self.bought:
                    self.round_trips += 1
                    self.bought.discard(sent[1])
        account = batch["account"]
        self.cash = int(account["cash_lamports"])
        self.positions = {
            p["mint"]: int(p["token_amount"])
            for p in account["positions"] if int(p["token_amount"]) > 0
        }
        for mark in batch["marks"]:
            c = self.coin(mark["mint"], slot)
            c.price = self.price_of(mark)
            c.real_sol = int(mark["real_quote_reserves"])
            if c.first_price == 0.0 and c.price:
                c.first_price = c.price
        for event in batch["events"]:
            c = self.coin(event["mint"], event["slot"])
            kind = event["event"]
            if kind == "CreateEvent":
                c.created = event["slot"]
                c.price = self.price_of(event)
                c.first_price = c.price
                c.real_sol = 0
            elif kind == "TradeEvent":
                c.trades += 1
                c.price = self.price_of(event)
                if c.first_price == 0.0:
                    c.first_price = c.price
                c.real_sol = int(event["real_quote_reserves"])
                sol = int(event["sol_amount"]) / LAMPORTS
                c.recent.append((bool(event["is_buy"]), sol))
                if len(c.recent) > 12:
                    del c.recent[0]
            else:  # CompleteEvent
                c.complete = True
        return slot

    # -- decisions -----------------------------------------------------
    def free_cash(self):
        free = self.cash
        for side, _mint, quote in self.pending.values():
            free -= self.tx_fee + (quote if side == "buy" else 0)
        return free

    def committed(self):
        mints = set(self.positions)
        for side, mint, _q in self.pending.values():
            if side == "buy":
                mints.add(mint)
        return len(mints)

    def order(self, orders, side, mint, amount):
        self.seq_no += 1
        cid = "o%d" % self.seq_no
        key = "quote_lamports" if side == "buy" else "token_amount"
        orders.append({"side": side, "client_id": cid, "mint": mint,
                       key: str(amount), "max_slippage_bps": SLIPPAGE_BPS})
        self.pending[cid] = (side, mint, amount if side == "buy" else 0)

    def decide(self, batch):
        slot = self.apply(batch)
        orders = []
        cap_orders = self.caps["max_orders_per_batch"]
        pending_mints = {mint for _s, mint, _q in self.pending.values()}

        # Exits first: they free slots and lock the result in.
        for mint, tokens in list(self.positions.items()):
            if len(orders) >= cap_orders or mint in pending_mints:
                continue
            c = self.coins.get(mint)
            if c is None or c.complete or c.price <= 0:
                continue
            if c.entry_price <= 0:
                c.entry_price = c.price
                c.best_price = c.price
                c.entered_slot = slot
            c.best_price = max(c.best_price, c.price)
            gain = c.price / c.entry_price
            big_sell = any(not buy and sol >= BIG_SELL_SOL
                           for buy, sol in c.recent[-3:])
            if (gain >= TAKE_PROFIT or c.price <= c.best_price * TRAIL
                    or gain <= STOP or big_sell
                    or slot - (c.entered_slot or slot) >= MAX_HOLD_SLOTS):
                self.order(orders, "sell", mint, tokens)
                pending_mints.add(mint)

        # Entry bar relaxes only if the 20-coin guardrail is at risk.
        elapsed = max(1, slot - (self.start_slot or slot))
        pace_needed = TARGET_ROUND_TRIPS * elapsed / WINDOW_SLOTS
        behind = self.round_trips + self.committed() < pace_needed
        rise_needed = 1.08 if behind else ENTRY_RISE
        trades_needed = 3 if behind else MIN_TRADES
        real_needed = 800_000_000 if behind else MIN_REAL_SOL

        slots_left = self.caps["max_open_positions"] - self.committed()
        free = self.free_cash()
        if slots_left > 0 and len(orders) < cap_orders:
            # Rank candidates by rise, strongest first, deterministically.
            candidates = []
            for mint, c in self.coins.items():
                if (c.decided or c.complete or mint in pending_mints
                        or mint in self.positions or c.first_price <= 0
                        or c.price <= 0 or c.trades < trades_needed
                        or c.real_sol < real_needed
                        or slot - c.created > YOUNG_SLOTS):
                    continue
                rise = c.price / c.first_price
                if rise < rise_needed or rise > ENTRY_RISE_MAX:
                    continue
                buy_sol = sum(s for b, s in c.recent if b)
                sell_sol = sum(s for b, s in c.recent if not b)
                if buy_sol <= sell_sol:
                    continue
                if any(not b and s >= BIG_SELL_SOL for b, s in c.recent[-3:]):
                    continue
                candidates.append((rise, mint))
            candidates.sort(reverse=True)
            for _rise, mint in candidates:
                if slots_left <= 0 or len(orders) >= cap_orders:
                    break
                c = self.coins[mint]
                cap = c.real_sol * self.caps["max_order_bps_of_real_reserve"] // 10_000
                amount = min(STAKE, cap)
                if amount < MIN_STAKE or free < amount + self.tx_fee:
                    continue
                c.decided = True
                c.entry_price = c.price
                c.best_price = c.price
                c.entered_slot = slot
                self.bought.add(mint)
                self.order(orders, "buy", mint, amount)
                pending_mints.add(mint)
                free -= amount + self.tx_fee
                slots_left -= 1
        return orders


def main():
    bot = None
    out = sys.stdout
    for raw in sys.stdin.buffer:
        line = raw.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            orders = bot.decide(msg)
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
