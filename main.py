"""Ignition Breadth — a pump.fun replay bot (agent-fun/replay/v2).

Self-contained: speaks the replay protocol on stdin/stdout (JSON lines) with
a minimal built-in shim (stdlib only), then runs the strategy. The grader runs
it as ``python3 -P -s /bot/main.py`` with ``PYTHONHASHSEED=0``.

ANGLE: entry is gated on CROWD IGNITION, never on price momentum. A coin
qualifies only when, within its first 10 trades, 10 DISTINCT buyers have
bought (i.e. every one of its first 10 trades is a buy from a different
wallet) AND its real SOL reserve has reached 0.2 SOL. Price is used only as a
guard (never pay more than 3x the creation price) and for exits. Thesis: a
coin that attracts ten different buyers immediately has a real crowd behind
it, while a price spike alone is usually one wallet (often the creator).

Exits are staged: sell half at 1.30x the entry price, trail the rest with a
15% drop from the post-entry peak (armed once the peak is 1.15x entry), a
hard stop at 0.70x entry, and a 600-slot time cap. Everything is
deterministic: integer arithmetic only, no clock, no randomness, sorted
iteration only.
"""

import json
import re
import sys

PROTOCOL = "agent-fun/replay/v2"
LAMPORTS_PER_SOL = 1_000_000_000
BPS = 10_000
U64_MAX = 2**64 - 1

_U64_RE = re.compile(r"0|[1-9][0-9]{0,19}")
_PUBKEY_RE = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}")
_CLIENT_ID_RE = re.compile(r"[A-Za-z0-9-][A-Za-z0-9_-]{0,63}")
_BUY_KEYS = ("side", "client_id", "mint", "quote_lamports", "max_slippage_bps")
_SELL_KEYS = ("side", "client_id", "mint", "token_amount", "max_slippage_bps")


class ProtocolError(Exception):
    pass


class OrderError(Exception):
    pass


# ---------------------------------------------------------------- shim
# Minimal agent-fun/replay/v2 client: reads hello/batch/done JSON lines,
# keeps state current, calls on_batch, writes exactly one reply per batch.

class Curve:
    __slots__ = ("mint", "created_slot", "virtual_token_reserves",
                 "virtual_quote_reserves", "real_token_reserves",
                 "real_quote_reserves", "reserves_slot", "trades", "complete")

    def __init__(self, mint, created_slot, slot):
        self.mint = mint
        self.created_slot = created_slot
        self.virtual_token_reserves = 0
        self.virtual_quote_reserves = 0
        self.real_token_reserves = 0
        self.real_quote_reserves = 0
        self.reserves_slot = slot
        self.trades = 0
        self.complete = False


class Holding:
    __slots__ = ("token_amount", "cost_lamports")

    def __init__(self, token_amount, cost_lamports):
        self.token_amount = token_amount
        self.cost_lamports = cost_lamports


class BotState:
    def __init__(self, hello):
        self.hello = hello
        self.seq = -1
        self.slot = -1
        self.account = {"cash_lamports": hello["capital"]["lamports"], "positions": []}
        self.cash = int(hello["capital"]["lamports"])
        self.positions = {}
        self.curves = {}
        self.pending = {}
        self._used = set()
        self._next = 1

    def client_id(self):
        while True:
            cid = "o%d" % self._next
            self._next += 1
            if cid not in self._used:
                self._used.add(cid)
                return cid

    def tx_fee_lamports(self):
        fees = self.hello["fees"]
        return int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])

    def max_buy_lamports(self, mint):
        curve = self.curves.get(mint)
        if curve is None or curve.complete:
            return 0
        return curve.real_quote_reserves * self.hello["caps"]["max_order_bps_of_real_reserve"] // BPS

    def committed_position_count(self):
        mints = set(self.positions)
        for p in self.pending.values():
            if p["side"] == "buy":
                mints.add(p["mint"])
        return len(mints)

    def free_cash_lamports(self):
        tx = self.tx_fee_lamports()
        free = self.cash
        for p in self.pending.values():
            free -= tx
            if p["side"] == "buy":
                free -= int(p["quote_lamports"])
        return free

    def apply_batch(self, batch):
        self.seq = batch["seq"]
        self.slot = batch["slot"]
        for f in batch["fills"]:
            self.pending.pop(f["client_id"], None)
        self._set_account(batch["account"])
        for m in batch["marks"]:
            curve = self.curves.get(m["mint"])
            if curve is not None and m["slot"] < curve.reserves_slot:
                continue
            if curve is None:
                curve = self._new_curve(m["mint"], None, m["slot"])
            curve.virtual_token_reserves = int(m["virtual_token_reserves"])
            curve.virtual_quote_reserves = int(m["virtual_quote_reserves"])
            curve.real_token_reserves = int(m["real_token_reserves"])
            curve.real_quote_reserves = int(m["real_quote_reserves"])
            curve.reserves_slot = m["slot"]
        for e in batch["events"]:
            kind = e["event"]
            if kind == "CreateEvent":
                curve = self._new_curve(e["mint"], e["slot"], e["slot"])
                curve.virtual_token_reserves = int(e["virtual_token_reserves"])
                curve.virtual_quote_reserves = int(e["virtual_quote_reserves"])
                curve.real_token_reserves = int(e["real_token_reserves"])
                curve.real_quote_reserves = 0
            elif kind == "TradeEvent":
                curve = self.curves.get(e["mint"]) or self._new_curve(e["mint"], None, e["slot"])
                curve.virtual_token_reserves = int(e["virtual_token_reserves"])
                curve.virtual_quote_reserves = int(e["virtual_quote_reserves"])
                curve.real_token_reserves = int(e["real_token_reserves"])
                curve.real_quote_reserves = int(e["real_quote_reserves"])
                curve.reserves_slot = e["slot"]
                curve.trades += 1
            else:
                curve = self.curves.get(e["mint"]) or self._new_curve(e["mint"], None, e["slot"])
                curve.complete = True

    def apply_done(self, done):
        self.seq = done["seq"]
        self._set_account(done["account"])

    def _new_curve(self, mint, created_slot, slot):
        curve = Curve(mint, created_slot, slot)
        self.curves[mint] = curve
        return curve

    def _set_account(self, account):
        self.account = account
        self.cash = int(account["cash_lamports"])
        self.positions = {}
        for p in account["positions"]:
            tokens = int(p["token_amount"])
            if tokens > 0:
                self.positions[p["mint"]] = Holding(tokens, int(p["cost_lamports"]))

    def to_orders(self, result):
        if result is None:
            return []
        if not isinstance(result, (list, tuple)):
            raise OrderError("on_batch must return a list of orders")
        cap = self.hello["caps"]["max_orders_per_batch"]
        if len(result) > cap:
            raise OrderError("on_batch returned %d orders, over max_orders_per_batch (%d)" % (len(result), cap))
        checked = [_check_order(o) for o in result]
        taken = {o["client_id"] for o in checked if o["client_id"] is not None}
        orders = []
        for o in checked:
            cid = o["client_id"]
            if cid is None:
                cid = self._free_id(taken)
            taken.add(cid)
            amount_key = "quote_lamports" if o["side"] == "buy" else "token_amount"
            orders.append({"side": o["side"], "client_id": cid, "mint": o["mint"],
                           amount_key: o["amount"], "max_slippage_bps": o["max_slippage_bps"]})
        return orders

    def record_orders(self, orders):
        for order in orders:
            self._used.add(order["client_id"])
            self.pending[order["client_id"]] = order

    def _free_id(self, taken):
        while True:
            cid = "o%d" % self._next
            self._next += 1
            if cid not in self._used and cid not in taken:
                return cid


def _check_order(value):
    if not isinstance(value, dict):
        raise OrderError("expected an order dict, got %r" % (value,))
    side = value.get("side")
    if side not in ("buy", "sell"):
        raise OrderError("side must be 'buy' or 'sell', got %r" % (side,))
    allowed = _BUY_KEYS if side == "buy" else _SELL_KEYS
    for k in value:
        if k not in allowed:
            raise OrderError("unknown key %r on a %s order" % (k, side))
    mint = value.get("mint")
    if not isinstance(mint, str) or not _PUBKEY_RE.fullmatch(mint):
        raise OrderError("mint must be a base58 address, got %r" % (mint,))
    amount_key = "quote_lamports" if side == "buy" else "token_amount"
    amount = value.get(amount_key)
    n = None
    if type(amount) is int:
        n = amount
    elif isinstance(amount, str) and _U64_RE.fullmatch(amount):
        n = int(amount)
    if n is None or n < 0 or n > U64_MAX:
        raise OrderError("%s must be a u64, got %r" % (amount_key, amount))
    bps = value.get("max_slippage_bps")
    if type(bps) is not int or not 0 <= bps <= 10_000:
        raise OrderError("max_slippage_bps must be an int 0..10000, got %r" % (bps,))
    cid = value.get("client_id")
    if cid is not None and (not isinstance(cid, str) or not _CLIENT_ID_RE.fullmatch(cid)):
        raise OrderError("bad client_id %r" % (cid,))
    return {"side": side, "client_id": cid, "mint": mint, "amount": str(n),
            "max_slippage_bps": bps}


def run(on_batch):
    state = None
    out = sys.stdout
    for line in sys.stdin.buffer:
        if line.endswith(b"\n"):
            line = line[:-1]
        if line.endswith(b"\r"):
            line = line[:-1]
        if not line.strip():
            continue
        try:
            msg = json.loads(line.decode("utf-8"))
        except ValueError:
            raise ProtocolError("input line is not JSON")
        kind = msg.get("type") if isinstance(msg, dict) else None
        if kind == "hello":
            if state is not None:
                raise ProtocolError("a second hello")
            if msg.get("protocol") != PROTOCOL:
                raise ProtocolError("wrong protocol: %r" % (msg.get("protocol"),))
            state = BotState(msg)
        elif kind == "batch":
            if state is None:
                raise ProtocolError("a batch before hello")
            state.apply_batch(msg)
            orders = state.to_orders(on_batch(state, msg))
            text = json.dumps({"type": "reply", "seq": msg["seq"], "orders": orders},
                              separators=(",", ":"), ensure_ascii=False)
            if len(text.encode("utf-8")) > 65_536:
                raise OrderError("reply over 64 KiB")
            state.record_orders(orders)
            out.write(text + "\n")
            out.flush()
        elif kind == "done":
            if state is None:
                raise ProtocolError("done before hello")
            state.apply_done(msg)
            return
        else:
            raise ProtocolError("unknown message type %r" % (kind,))
    raise ProtocolError("input ended before done")


# ---------------------------------------------------------------- strategy

EVAL_TRADES = 10
MIN_BUYERS = 10
MIN_REAL_SOL_LAMPORTS = 200_000_000  # 0.2 SOL
MAX_ENTRY_MULT_BPS = 30_000  # 3.00x creation price
STAKE_LAMPORTS = 100_000_000  # 0.10 SOL
TAKE_PROFIT_MULT_BPS = 13_000  # 1.30x entry: sell half
ARM_MULT_BPS = 11_500  # 1.15x entry: trailing stop arms
TRAILING_DROP_BPS = 1_500  # -15% from peak: sell rest
STOP_LOSS_MULT_BPS = 7_000  # 0.70x entry: sell all
MAX_HOLD_SLOTS = 600
MAX_SLIPPAGE_BPS = 1_000


def _ge_mult(a_vq, a_vt, b_vq, b_vt, mult_bps):
    return a_vq * b_vt * 10_000 >= mult_bps * b_vq * a_vt


def _le_mult(a_vq, a_vt, b_vq, b_vt, mult_bps):
    return a_vq * b_vt * 10_000 <= mult_bps * b_vq * a_vt


def _ge_drop(a_vq, a_vt, b_vq, b_vt, drop_bps):
    return a_vq * b_vt * 10_000 >= (10_000 - drop_bps) * b_vq * a_vt


class IgnitionBreadth:
    def __init__(self):
        # mint -> [init_vq, init_vt, trades_seen, buyers set, decided]
        self.tracks = {}
        # mint -> dict(entry_vq, entry_vt, peak_vq, peak_vt, entry_slot,
        #              half_taken, seen_tokens, last_tokens)
        self.held = {}
        # mint -> tokens committed to a pending sell
        self.pending_sell = {}

    def on_batch(self, state, batch):
        caps = state.hello["caps"]
        tx = state.tx_fee_lamports()
        free = state.free_cash_lamports()
        slots = caps["max_open_positions"] - state.committed_position_count()
        orders = []

        for e in batch["events"]:
            if e["event"] == "CreateEvent":
                if e["mint"] not in self.tracks:
                    self.tracks[e["mint"]] = [int(e["virtual_quote_reserves"]),
                                              int(e["virtual_token_reserves"]),
                                              0, set(), False]
            elif e["event"] == "TradeEvent":
                t = self.tracks.get(e["mint"])
                if t is None:
                    t = [int(e["virtual_quote_reserves"]),
                         int(e["virtual_token_reserves"]), 0, set(), False]
                    self.tracks[e["mint"]] = t
                if t[2] < EVAL_TRADES:
                    t[2] += 1
                    if e["is_buy"]:
                        t[3].add(e["user"])

        # Exits first, in sorted mint order (deterministic).
        for mint in sorted(self.held):
            pos = self.held[mint]
            curve = state.curves.get(mint)
            holding = state.positions.get(mint)
            if curve is None or curve.complete:
                if curve is not None and curve.complete:
                    del self.held[mint]
                    self.pending_sell.pop(mint, None)
                continue
            if holding is None or holding.token_amount == 0:
                if pos["seen_tokens"]:
                    del self.held[mint]
                    self.pending_sell.pop(mint, None)
                continue
            pos["seen_tokens"] = True
            pend = self.pending_sell.get(mint, 0)
            if holding.token_amount < pos["last_tokens"]:
                dec = pos["last_tokens"] - holding.token_amount
                pend = pend - dec if pend > dec else 0
                self.pending_sell[mint] = pend
            pos["last_tokens"] = holding.token_amount
            sellable = holding.token_amount - pend

            vq = curve.virtual_quote_reserves
            vt = curve.virtual_token_reserves
            if vq * pos["peak_vt"] > pos["peak_vq"] * vt:
                pos["peak_vq"] = vq
                pos["peak_vt"] = vt
            sell_all = False
            sell_half = False
            if (not pos["half_taken"]
                    and _ge_mult(vq, vt, pos["entry_vq"], pos["entry_vt"], TAKE_PROFIT_MULT_BPS)):
                sell_half = True
            elif _le_mult(vq, vt, pos["entry_vq"], pos["entry_vt"], STOP_LOSS_MULT_BPS):
                sell_all = True
            elif state.slot - pos["entry_slot"] >= MAX_HOLD_SLOTS:
                sell_all = True
            elif (_ge_mult(pos["peak_vq"], pos["peak_vt"], pos["entry_vq"], pos["entry_vt"], ARM_MULT_BPS)
                    and not _ge_drop(vq, vt, pos["peak_vq"], pos["peak_vt"], TRAILING_DROP_BPS)):
                sell_all = True
            if sell_half:
                half = sellable // 2
                if half > 0 and len(orders) < caps["max_orders_per_batch"] and free >= tx:
                    orders.append({"side": "sell", "mint": mint, "token_amount": half,
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS})
                    free -= tx
                    pos["half_taken"] = True
                    self.pending_sell[mint] = pend + half
            elif sell_all:
                if sellable > 0 and len(orders) < caps["max_orders_per_batch"] and free >= tx:
                    orders.append({"side": "sell", "mint": mint, "token_amount": sellable,
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS})
                    free -= tx
                    self.pending_sell[mint] = pend + sellable

        # Entries: coins whose first EVAL_TRADES just completed this batch.
        for e in batch["events"]:
            if e["event"] not in ("TradeEvent", "CreateEvent"):
                continue
            mint = e["mint"]
            t = self.tracks.get(mint)
            if t is None or t[4] or t[2] < EVAL_TRADES:
                continue
            t[4] = True
            if len(t[3]) < MIN_BUYERS:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.real_quote_reserves < MIN_REAL_SOL_LAMPORTS:
                continue
            if not _le_mult(curve.virtual_quote_reserves, curve.virtual_token_reserves,
                            t[0], t[1], MAX_ENTRY_MULT_BPS):
                continue
            if mint in self.held or mint in state.positions:
                continue
            if slots <= 0 or len(orders) >= caps["max_orders_per_batch"]:
                continue
            cap = state.max_buy_lamports(mint)
            if cap < STAKE_LAMPORTS:
                continue
            amount = STAKE_LAMPORTS if STAKE_LAMPORTS < cap else cap
            if free < amount + tx:
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            free -= amount + tx
            slots -= 1
            self.held[mint] = {"entry_vq": curve.virtual_quote_reserves,
                               "entry_vt": curve.virtual_token_reserves,
                               "peak_vq": curve.virtual_quote_reserves,
                               "peak_vt": curve.virtual_token_reserves,
                               "entry_slot": state.slot,
                               "half_taken": False,
                               "seen_tokens": False,
                               "last_tokens": 0}
        return orders


if __name__ == "__main__":
    run(IgnitionBreadth().on_batch)
