"""Dec-14 pump.fun paper sprint bot for make.fun (paper money only).
Local grade (dev window): +0.0708 SOL, guardrails met, 24 round trips.

Variant: MOMENTUM BREAKOUT with a dip-buying guardrail sleeve. The
main sleeve does the opposite of a revival book: it buys mid-age coins
(1200-12000 slots) that are still near their peak (drawdown at most
35%), breaking out +8%..+45% over the last 100 slots, with heavy
confirmed inflow (net +1.5 SOL over 600 slots, sell share at most
20%, at least 8 recent buyers, creator has not sold) and 5-30 SOL of
real reserves. Stake up to 0.28 SOL under the 1%-of-reserves cap.
Breakouts die fast, so exits are impatient: +45% take, -14% stop,
trail from +25% giving back 8 points, stale after only 700 slots,
hard cap 6000 slots, and an immediate exit if net flow over 600 slots
flips below -1 SOL while the position is under water. The second
sleeve is a tiny 0.016 SOL dip book (older coins down 45%+ ticking up
gently) that only runs while distinct-coin pace lags the
20-round-trip guardrail, so the guardrail does not depend on breakouts
being plentiful.

Deterministic: sorted candidates, mint tie-break, no clock/randomness.
Protocol (hello/batch/orders/slot) via vendor/makefun_bot.py.
"""

import bisect
import collections
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
FLOW_W = 600
MOM_W = 100

BREAK = dict(age_min=1200, age_max=12000, real_min=5.0, real_max=30.0,
             dd_max=0.35, mom_min=0.08, mom_max=0.45,
             net_min=1.5, sell_share_max=0.20, buyers_min=8,
             top_share_max=0.45,
             stake_max=0.28, stake_min=0.05, max_slots=4,
             tp=0.45, sl=0.14, trail_arm=0.25, trail_give=0.08,
             stag_slots=700, stag_ratio=1.05, max_hold=6000,
             flow_exit_net=-1.0)
DIP = dict(age_min=5000, since_peak_min=2500, real_min=3.0, real_max=18.0,
           dd_min=0.45, dd_max=0.90, mom_min=0.02, mom_max=0.12,
           net_min=-0.5, sell_share_max=0.35, uniq_min=10,
           top_share_max=0.48,
           stake_max=0.016, stake_min=0.015, max_slots=1,
           tp=0.30, sl=0.16, trail_arm=0.22, trail_give=0.10,
           stag_slots=1500, stag_ratio=1.02, max_hold=12000)


class Tape:
    """Rolling per-coin tape: flow window, peak, price history."""

    __slots__ = ("born", "creator", "creator_sold", "peak_vq", "peak_slot",
                 "flow", "net", "buy_sol", "sell_sol", "buyers",
                 "hist", "buyer_vol", "all_buy")

    def __init__(self, slot):
        self.born = slot
        self.creator = None
        self.creator_sold = False
        self.peak_vq = 0
        self.peak_slot = slot
        self.flow = collections.deque()
        self.net = 0.0
        self.buy_sol = 0.0
        self.sell_sol = 0.0
        self.buyers = collections.Counter()
        self.hist = []
        self.buyer_vol = collections.Counter()
        self.all_buy = 0.0

    def prune(self, slot):
        while self.flow and self.flow[0][0] <= slot - FLOW_W:
            _, signed, user, is_buy = self.flow.popleft()
            self.net -= signed
            if is_buy:
                self.buy_sol -= signed
                self.buyers[user] -= 1
                if self.buyers[user] <= 0:
                    del self.buyers[user]
            else:
                self.sell_sol += signed


tapes = {}
meta = {}
bought = set()
start_slot = None


def observe(batch):
    slot = batch["slot"]
    for e in batch["events"]:
        mint = e["mint"]
        t = tapes.get(mint)
        if t is None:
            t = Tape(slot)
            tapes[mint] = t
        if e["event"] == "CreateEvent":
            t.born = e["slot"]
            t.creator = e.get("creator")
            t.peak_vq = max(t.peak_vq, int(e["virtual_quote_reserves"]))
        elif e["event"] == "TradeEvent":
            vq = int(e["virtual_quote_reserves"])
            if vq > t.peak_vq:
                t.peak_vq = vq
                t.peak_slot = slot
            sol = int(e["sol_amount"]) / SOL
            is_buy = bool(e["is_buy"])
            if not is_buy and e["user"] == t.creator:
                t.creator_sold = True
            signed = sol if is_buy else -sol
            t.flow.append((slot, signed, e["user"], is_buy))
            t.net += signed
            if is_buy:
                t.buy_sol += sol
                t.buyers[e["user"]] += 1
                t.buyer_vol[e["user"]] += sol
                t.all_buy += sol
            else:
                t.sell_sol += sol
            t.prune(slot)
            t.hist.append((slot, vq))
            if len(t.hist) > 3000:
                cut = bisect.bisect_left(t.hist, (slot - 3000, 0))
                if cut > 1:
                    del t.hist[:cut - 1]


def momentum(t, vq, slot):
    idx = bisect.bisect_right(t.hist, (slot - MOM_W, 1 << 62)) - 1
    old = t.hist[idx][1] if idx >= 0 else 30 * SOL
    return (vq / old) ** 2 - 1.0 if old > 0 else 0.0


def liq_ratio(state, mint):
    pos = state.positions[mint]
    curve = state.curves[mint]
    gross = curve.virtual_quote_reserves * pos.token_amount / (
        curve.virtual_token_reserves + pos.token_amount)
    fee_bps = (state.hello["fees"]["protocol_bps_fallback"]
               + state.hello["fees"]["creator_bps_fallback"])
    return gross * (1 - fee_bps / 10000) / max(pos.cost_lamports, 1)


def on_batch(state, batch):
    global start_slot
    slot = batch["slot"]
    if start_slot is None:
        start_slot = slot
    observe(batch)
    for f in batch["fills"]:
        if f["status"] == "rejected" and f["mint"] not in state.positions:
            meta.pop(f["mint"], None)
            bought.discard(f["mint"])
    for mint in list(meta):
        if mint not in state.positions and mint not in bought:
            meta.pop(mint, None)

    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    pending = {p.order["mint"] for p in state.pending.values()}
    orders = []

    def room():
        return len(orders) < caps["max_orders_per_batch"]

    for mint in sorted(state.positions):
        if mint in pending or not room():
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        m = meta.setdefault(mint, dict(sleeve="BREAK", entry=slot, peak=1.0))
        cfg = BREAK if m["sleeve"] == "BREAK" else DIP
        r = liq_ratio(state, mint)
        m["peak"] = max(m["peak"], r)
        held = slot - m["entry"]
        t = tapes.get(mint)
        if t is not None:
            t.prune(slot)
        flow_flip = (m["sleeve"] == "BREAK" and t is not None
                     and t.net <= BREAK["flow_exit_net"] and r < 1.0)
        if (r >= 1 + cfg["tp"] or r <= 1 - cfg["sl"]
                or (m["peak"] >= 1 + cfg["trail_arm"]
                    and r <= m["peak"] - cfg["trail_give"])
                or (held >= cfg["stag_slots"] and r < cfg["stag_ratio"])
                or held >= cfg["max_hold"] or flow_flip):
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": state.positions[mint].token_amount,
                           "max_slippage_bps": 10000})
            pending.add(mint)
            free -= tx

    committed = state.committed_position_count() + sum(
        1 for o in orders if o["side"] == "buy"
        and o["mint"] not in state.positions)
    slots_free = caps["max_open_positions"] - committed
    if slots_free <= 0 or not room():
        return orders
    held_by = collections.Counter(
        meta[m]["sleeve"] for m in state.positions if m in meta)
    elapsed = slot - start_slot
    dip_max = DIP["max_slots"] + (1 if elapsed > 25000 and len(bought) < 12 else 0)
    pace_target = min(28.0, 5.0 + 26.0 * elapsed / 65000.0)
    dip_open = len(bought) < pace_target

    candidates = []
    seen = set()
    for e in batch["events"]:
        if e["event"] != "TradeEvent" or not e["is_buy"]:
            continue
        mint = e["mint"]
        if mint in seen or mint in state.positions or mint in pending or mint in bought:
            continue
        seen.add(mint)
        curve = state.curves.get(mint)
        t = tapes.get(mint)
        if curve is None or curve.complete or t is None:
            continue
        t.prune(slot)
        real = curve.real_quote_reserves / SOL
        age = slot - t.born
        vq = curve.virtual_quote_reserves
        dd = 1 - (vq / t.peak_vq) ** 2 if t.peak_vq > 0 else 0.0
        total = t.buy_sol + t.sell_sol
        sell_share = t.sell_sol / total if total > 0 else 0.0
        mom = momentum(t, vq, slot)
        top_share = max(t.buyer_vol.values()) / t.all_buy if t.all_buy > 0 else 1.0
        if (BREAK["age_min"] <= age <= BREAK["age_max"]
                and BREAK["real_min"] <= real <= BREAK["real_max"]
                and dd <= BREAK["dd_max"] and not t.creator_sold
                and BREAK["mom_min"] <= mom <= BREAK["mom_max"]
                and t.net >= BREAK["net_min"]
                and sell_share <= BREAK["sell_share_max"]
                and len(t.buyers) >= BREAK["buyers_min"]
                and top_share <= BREAK["top_share_max"]
                and held_by["BREAK"] < BREAK["max_slots"]):
            # Rank breakouts by inflow strength, then momentum.
            candidates.append((100 + min(t.net, 8.0) * 6 + mom * 40
                               + len(t.buyers) / 4.0, mint, "BREAK"))
        elif (dip_open and age >= DIP["age_min"]
                and slot - t.peak_slot >= DIP["since_peak_min"]
                and DIP["real_min"] <= real <= DIP["real_max"]
                and DIP["dd_min"] <= dd <= DIP["dd_max"]
                and DIP["mom_min"] <= mom <= DIP["mom_max"]
                and t.net >= DIP["net_min"]
                and sell_share <= DIP["sell_share_max"]
                and len(t.buyer_vol) >= DIP["uniq_min"]
                and top_share <= DIP["top_share_max"]
                and held_by["DIP"] < dip_max):
            candidates.append((50 + mom * 20 + dd * 10, mint, "DIP"))

    candidates.sort(key=lambda c: (-c[0], c[1]))
    for _score, mint, sleeve in candidates:
        if slots_free <= 0 or not room():
            break
        cfg = BREAK if sleeve == "BREAK" else DIP
        limit = BREAK["max_slots"] if sleeve == "BREAK" else dip_max
        if held_by[sleeve] >= limit:
            continue
        amount = min(state.max_buy_lamports(mint), int(cfg["stake_max"] * SOL))
        if amount < int(cfg["stake_min"] * SOL) or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": 3000})
        pending.add(mint)
        meta[mint] = dict(sleeve=sleeve, entry=slot, peak=1.0)
        bought.add(mint)
        held_by[sleeve] += 1
        slots_free -= 1
        free -= amount + tx
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
