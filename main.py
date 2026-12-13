"""Disciplined momentum bot for the pump.fun 6h paper replay (10 SOL paper).

Idea: fresh pump.fun curves are mostly bundled launches that get dumped, so this bot
only buys *mature* curves whose recent tape shows broad, accelerating buy pressure:
net SOL inflow over a short window, several distinct buyers (no single whale carrying
the move), price rising but not already vertical, and sitting near its window high.
The first buy is a small probe of the signal; size is pyramided in only while the
position is green and inflow continues, so false starts cost little and runners get
size. Every position has a hard stop-loss, a trailing stop once it has run, a
flow-fade exit (net selling over a short window), and a time limit.

Guardrail insurance: the contest needs round trips of >=0.01 SOL on >=20 coins.
Momentum trades usually cover that; if the distinct-coin count lags a pace line
over the 6h window, the bot runs tiny 0.02 SOL probe round trips on liquid curves
(buy, sell as soon as the buy lands) until it is back on pace. Probe drag is about
0.0007 SOL per coin in fees, cheap insurance against ranking below every qualifier.

Deterministic: no clock, no randomness, iteration only over insertion-ordered dicts
fed by the batch stream. Sells go out at wide slippage (getting out matters more
than the last percent); buys cap slippage at 15%.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
FEE = 0.0125  # protocol + creator fee share taken on each fill

# Entry signal
WINDOW = 30            # slots of tape judged for entry
MIN_NET_SOL = 3.0      # net buy SOL (buys - sells) inside the window
MIN_BUYS = 8           # buy trades inside the window
MIN_BUYERS = 8         # distinct buying wallets inside the window
MAX_BUYER_SHARE = 0.5  # largest wallet's share of window buy SOL
MIN_UP = 0.15          # price rise across the window, lower bound
MAX_UP = 0.6           # ... and upper bound (already vertical = someone else's exit)
NEAR_HIGH = 0.94       # last price at least this share of the window high
MIN_AGE = 800          # slots since CreateEvent before entry is allowed
MIN_RQ_SOL = 8.0       # curve real SOL reserve bounds at entry
MAX_RQ_SOL = 40.0
# Sizing
STAKE_SOL = 1.2        # total SOL into one position, pyramided
INITIAL_SOL = 0.05     # first buy
ADD_SOL = 0.25         # each add-on buy while green and inflow holds
MIN_BUY_SOL = 0.012    # smallest buy worth sending (also clears the 0.01 round-trip bar)
MAX_MAIN = 3           # momentum positions at once (5th slot stays free for probes)
MAX_EXPOSURE_SOL = 3.6  # cost across all positions at once (drawdown guard)
BUY_SLIP_BPS = 1500
# Exits
STOP_LOSS = 0.12       # sell whole if close value <= cost * (1 - STOP_LOSS)
TRAIL = 0.30           # sell whole if value falls this far from its peak...
TRAIL_ARM = 0.10       # ...once peak reached cost * (1 + TRAIL_ARM)
FADE_WINDOW = 20       # slots judged for flow fade
FADE_NET_SOL = -0.8    # exit when net flow over the fade window is below this
MAX_HOLD = 1200        # slots held at most (~12 min)
COOLDOWN = 600         # slots before the same curve may be re-entered
MAX_ENTRIES = 1        # entries per curve over the run
# Guardrail probes
TARGET_COINS = 24      # distinct round-trip coins to stay safely above the 20 bar
PACE_SLOTS = 20000     # reach the target by this many slots into the 6h window
PROBE_SOL = 0.02

tapes = {}       # mint -> {"created": slot|None, "trades": [(slot, is_buy, sol, user, price)], "entries": n, "last_exit": slot}
held = {}        # mint -> {"opened", "peak", "invested", "exiting", "filled", "probe"}
my_coins = set()  # mints with a filled buy >= 0.01 SOL (round-trip candidates)
first_slot = None


def tape_of(mint):
    t = tapes.get(mint)
    if t is None:
        t = {"created": None, "trades": [], "entries": 0, "last_exit": -10**12}
        tapes[mint] = t
    return t


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def close_value_sol(state, mint):
    """What selling the whole position now would return, fees deducted (SOL)."""
    pos = state.positions.get(mint)
    curve = state.curves.get(mint)
    if pos is None or curve is None or pos.token_amount <= 0:
        return 0.0
    vt = curve.virtual_token_reserves
    vq = curve.virtual_quote_reserves
    if vt <= 0 or vq <= 0:
        return 0.0
    gross = vq * pos.token_amount / (vt + pos.token_amount)
    return gross * (1 - FEE) / SOL


def window_stats(t, now, window):
    """(net_sol, buys, buyers, max_share, start_price, high, last, net_old, net_new)"""
    start = now - window
    mid = now - window / 2
    buy_sol = sell_sol = net_old = net_new = 0.0
    buys = 0
    start_price = -1.0
    high = last = 0.0
    by_user = {}
    for slot, is_buy, sol, user, price in t["trades"]:
        if slot <= start:
            start_price = price
            continue
        if start_price < 0:
            start_price = price
        signed = sol if is_buy else -sol
        if slot <= mid:
            net_old += signed
        else:
            net_new += signed
        if is_buy:
            buy_sol += sol
            buys += 1
            by_user[user] = by_user.get(user, 0.0) + sol
        else:
            sell_sol += sol
        if price > high:
            high = price
        last = price
    top = max(by_user.values()) if by_user else 0.0
    share = top / buy_sol if buy_sol > 0 else 1.0
    return (buy_sol - sell_sol, buys, len(by_user), share,
            start_price, high, last, net_old, net_new)


def entry_ok(t, now, rq_sol):
    if rq_sol < MIN_RQ_SOL or rq_sol > MAX_RQ_SOL:
        return False
    if t["created"] is None or now - t["created"] < MIN_AGE:
        return False
    if t["entries"] >= MAX_ENTRIES or now - t["last_exit"] < COOLDOWN:
        return False
    net, buys, buyers, share, start_price, high, last, net_old, net_new = \
        window_stats(t, now, WINDOW)
    if buys < MIN_BUYS or buyers < MIN_BUYERS or net < MIN_NET_SOL:
        return False
    if share > MAX_BUYER_SHARE or start_price <= 0 or last <= 0:
        return False
    up = last / start_price - 1
    if up < MIN_UP or up > MAX_UP:
        return False
    if last < high * NEAR_HIGH:
        return False
    if net_new <= 0 or net_new < 0.8 * net_old:
        return False
    return True


def on_batch(state, batch):
    global first_slot
    now = state.slot
    if first_slot is None:
        first_slot = now
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    orders = []

    # Fold the batch into tapes; note our own filled buys for the coin count.
    for f in batch["fills"]:
        if f["side"] == "buy" and f["status"] == "filled":
            my_coins.add(f["mint"])
            h = held.get(f["mint"])
            if h is not None:
                h["filled"] = True
    for e in batch["events"]:
        mint = e["mint"]
        t = tape_of(mint)
        if e["event"] == "CreateEvent":
            t["created"] = e["slot"]
        elif e["event"] == "TradeEvent":
            curve = state.curves.get(mint)
            price = price_of(curve) if curve is not None else 0.0
            t["trades"].append((e["slot"], bool(e["is_buy"]),
                                int(e["sol_amount"]) / SOL, e["user"], price))
            # Keep a little more than the widest window we judge.
            cutoff = now - max(WINDOW, FADE_WINDOW) - 10
            while t["trades"] and t["trades"][0][0] < cutoff and len(t["trades"]) > 2:
                t["trades"].pop(0)

    def room():
        return len(orders) < caps["max_orders_per_batch"]

    def send_buy(mint, sol_amount):
        nonlocal free
        amount = int(sol_amount * SOL)
        cap = state.max_buy_lamports(mint)
        amount = min(amount, cap)
        if amount < int(MIN_BUY_SOL * SOL) or free < amount + tx or not room():
            return 0
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIP_BPS})
        free -= amount + tx
        return amount

    def send_sell_all(mint):
        nonlocal free
        pos = state.positions.get(mint)
        if pos is None or pos.token_amount <= 0 or not room() or free < tx:
            return False
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": pos.token_amount,
                       "max_slippage_bps": 10_000})
        free -= tx
        return True

    # 1) Exits and probe round trips first: freeing slots matters more than entries.
    for mint in list(held):
        h = held[mint]
        curve = state.curves.get(mint)
        pos = state.positions.get(mint)
        if curve is not None and curve.complete:
            del held[mint]
            continue
        if pos is None or pos.token_amount <= 0:
            # Buy still in flight (or rejected and gone): drop stale records.
            pending_buy = any(p.order["side"] == "buy" and p.order["mint"] == mint
                              for p in state.pending.values())
            if not pending_buy and not h["filled"]:
                del held[mint]
            elif h["exiting"] and not pending_buy:
                del held[mint]
                tape_of(mint)["last_exit"] = now
            continue
        if h["exiting"]:
            continue
        if h["probe"]:
            if send_sell_all(mint):
                h["exiting"] = True
            continue
        value = close_value_sol(state, mint)
        cost = pos.cost_lamports / SOL
        if value > h["peak"]:
            h["peak"] = value
        t = tape_of(mint)
        fade_net = window_stats(t, now, FADE_WINDOW)[0]
        exit_now = (
            (cost > 0 and value <= cost * (1 - STOP_LOSS))
            or (h["peak"] >= cost * (1 + TRAIL_ARM) and value <= h["peak"] * (1 - TRAIL))
            or fade_net < FADE_NET_SOL
            or now - h["opened"] >= MAX_HOLD
        )
        if exit_now and send_sell_all(mint):
            h["exiting"] = True

    # 2) Pyramid into green momentum positions while inflow holds.
    exposure = sum(p.cost_lamports for p in state.positions.values()) / SOL
    for mint, h in list(held.items()):
        if h["probe"] or h["exiting"] or h["invested"] >= STAKE_SOL:
            continue
        if exposure >= MAX_EXPOSURE_SOL:
            break
        pos = state.positions.get(mint)
        if pos is None or pos.token_amount <= 0:
            continue
        cost = pos.cost_lamports / SOL
        value = close_value_sol(state, mint)
        if cost <= 0 or value < cost * 1.02:
            continue
        if now - h.get("last_add", h["opened"]) < 40:
            continue
        if window_stats(tape_of(mint), now, WINDOW)[0] < 0:
            continue
        want = min(ADD_SOL, STAKE_SOL - h["invested"])
        sent = send_buy(mint, want)
        if sent:
            h["invested"] += sent / SOL
            h["last_add"] = now
            exposure += sent / SOL

    # 3) New momentum entries on curves that traded this batch.
    main_open = sum(1 for h in held.values() if not h["probe"])
    seen = []
    for e in batch["events"]:
        if e["event"] == "TradeEvent" and e["mint"] not in seen:
            seen.append(e["mint"])
    for mint in seen:
        if main_open >= MAX_MAIN or exposure >= MAX_EXPOSURE_SOL:
            break
        if mint in held or mint in state.positions:
            continue
        if state.committed_position_count() + len(
                [o for o in orders if o["side"] == "buy"]) >= caps["max_open_positions"]:
            break
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        rq_sol = curve.real_quote_reserves / SOL
        t = tape_of(mint)
        if not entry_ok(t, now, rq_sol):
            continue
        sent = send_buy(mint, INITIAL_SOL)
        if sent:
            held[mint] = {"opened": now, "peak": 0.0, "invested": sent / SOL,
                          "exiting": False, "filled": False, "probe": False}
            t["entries"] += 1
            main_open += 1
            exposure += sent / SOL

    # 4) Guardrail probes if distinct-coin pace lags.
    elapsed = now - first_slot
    pace_target = TARGET_COINS * min(1.0, elapsed / PACE_SLOTS)
    probe_open = any(h["probe"] for h in held.values())
    if (len(my_coins) < pace_target and not probe_open
            and state.committed_position_count()
            + len([o for o in orders if o["side"] == "buy"]) < caps["max_open_positions"]):
        for mint in seen:
            if mint in held or mint in state.positions or mint in my_coins:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.real_quote_reserves / SOL < 10.0:
                continue
            sent = send_buy(mint, PROBE_SOL)
            if sent:
                held[mint] = {"opened": now, "peak": 0.0, "invested": sent / SOL,
                              "exiting": False, "filled": False, "probe": True}
                break

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
