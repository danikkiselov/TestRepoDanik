#!/usr/bin/env python3
"""Trading 212 bridge for the day-trader skills.

Reads the account (cash, positions, pending orders, history) through the
official Trading 212 Public API, and sends an order only when trader-broker
has recorded the user's yes for that exact order today (trader-risk PASS +
explicit yes). Practice (demo) account by default.

API: https://docs.trading212.com/api (v0, beta, Invest and Stocks ISA only).
Auth: HTTP Basic, API key as the username and API secret as the password,
from T212_API_KEY / T212_API_SECRET. Without them a placeholder is sent so a
proxy that injects the saved credential can replace it.

Stdlib only, Python 3.8+.
"""
import argparse
import base64
import importlib.util
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

HOSTS = {"demo": "https://demo.trading212.com", "live": "https://live.trading212.com"}
HERE = os.path.dirname(os.path.abspath(__file__))
TICKET_PY = os.path.join(HERE, "..", "trader-broker", "ticket.py")
INSTRUMENTS_MAX_AGE = 24 * 3600
TIF = {"day": "DAY", "gtc": "GOOD_TILL_CANCEL"}


class T212Error(Exception):
    pass


# ---------------------------------------------------------------- helpers

def read_json(path, default=None):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_json(path, data):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def num(v, nd=2):
    if v is None:
        return "-"
    return "{:,.{}f}".format(float(v), nd)


def load_ticket():
    spec = importlib.util.spec_from_file_location("ticket", TICKET_PY)
    if spec is None or not os.path.exists(TICKET_PY):
        raise T212Error("trader-broker/ticket.py not found next to this skill")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def environment(cfg):
    env = str(cfg.get("t212_env", "demo")).lower()
    if env not in HOSTS:
        raise T212Error('t212_env in trader/config.json must be "demo" or "live", not %r' % env)
    if env == "live" and cfg.get("paper", True):
        raise T212Error('t212_env is "live" but "paper" is still true in trader/config.json. '
                        "Going live is the user's own decision: they set both themselves.")
    return env


# ---------------------------------------------------------------- HTTP

class Client:
    def __init__(self, env):
        self.env = env
        self.base = HOSTS[env]
        key = os.environ.get("T212_API_KEY")
        secret = os.environ.get("T212_API_SECRET")
        pair = "%s:%s" % (key, secret) if key and secret else "placeholder:placeholder"
        self.auth = "Basic " + base64.b64encode(pair.encode("utf-8")).decode("ascii")

    def call(self, method, path, body=None, retry_get=True):
        url = self.base + path
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", self.auth)
        req.add_header("Accept", "application/json")
        req.add_header("User-Agent", "day-trader-skill-t212/1.0")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else None
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", "replace")[:400]
            if e.code == 429 and method == "GET" and retry_get:
                reset = e.headers.get("x-ratelimit-reset")
                wait = 5
                if reset and reset.isdigit():
                    wait = max(1, min(60, int(reset) - int(time.time()) + 1))
                time.sleep(wait)
                return self.call(method, path, body, retry_get=False)
            hint = {
                401: "bad or missing API key/secret for the %s account" % self.env,
                403: "this API key lacks the permission (scope) this call needs: %s" % text,
                408: "Trading 212 timed out",
                429: "rate limit hit; wait and try again",
            }.get(e.code, text)
            raise T212Error("%s %s -> HTTP %d: %s" % (method, path, e.code, hint))
        except urllib.error.URLError as e:
            raise T212Error("could not reach %s: %s" % (self.base, e.reason))


# ---------------------------------------------------------------- instruments

def instruments(client, cache):
    doc = read_json(cache)
    if doc and doc.get("env") == client.env and time.time() - doc.get("fetched", 0) < INSTRUMENTS_MAX_AGE:
        return doc["items"]
    items = client.call("GET", "/api/v0/equity/metadata/instruments") or []
    write_json(cache, {"env": client.env, "fetched": time.time(), "items": items})
    return items


def resolve_ticker(symbol, items):
    """US symbol (TSLA) -> Trading 212 ticker (TSLA_US_EQ). A full T212 ticker passes through."""
    s = symbol.upper()
    by_ticker = {i.get("ticker"): i for i in items}
    if s in by_ticker:
        return by_ticker[s]
    cands = [i for i in items if str(i.get("shortName", "")).upper() == s
             and i.get("type") in ("STOCK", "ETF")]
    us = [i for i in cands if str(i.get("ticker", "")).endswith("_US_EQ")]
    if us:
        return us[0]
    if len(cands) == 1:
        return cands[0]
    if cands:
        raise T212Error("%s matches several instruments: %s. Pass the exact Trading 212 ticker."
                        % (s, ", ".join(i["ticker"] for i in cands[:8])))
    raise T212Error("no Trading 212 instrument for %s (try: t212.py find %s)" % (s, s))


# ---------------------------------------------------------------- order translation

def requests_for(order, t212_ticker):
    """trader-budget's Alpaca-shaped order -> the Trading 212 calls.
    Trading 212 has no bracket orders: the entry goes first, the stop-loss is
    a separate sell stop once the entry has filled (`protect`)."""
    side = str(order.get("side", "")).lower()
    qty = float(order.get("qty") or 0)
    if qty <= 0:
        raise T212Error("the order has no share quantity (orders by dollar amount are not supported by the API)")
    if side not in ("buy", "sell"):
        raise T212Error("order side must be buy or sell")
    signed = qty if side == "buy" else -qty
    typ = str(order.get("type", "market")).lower()
    tif = TIF.get(str(order.get("time_in_force", "day")).lower())
    if tif is None:
        raise T212Error("time_in_force %r has no Trading 212 equivalent (day or gtc only)"
                        % order.get("time_in_force"))
    if typ == "market":
        entry = ("/api/v0/equity/orders/market", {"ticker": t212_ticker, "quantity": signed,
                                                  "extendedHours": bool(order.get("extended_hours", False))})
    elif typ == "limit":
        entry = ("/api/v0/equity/orders/limit", {"ticker": t212_ticker, "quantity": signed,
                                                 "limitPrice": float(order["limit_price"]), "timeValidity": tif})
    elif typ == "stop":
        entry = ("/api/v0/equity/orders/stop", {"ticker": t212_ticker, "quantity": signed,
                                                "stopPrice": float(order["stop_price"]), "timeValidity": tif})
    elif typ == "stop_limit":
        entry = ("/api/v0/equity/orders/stop_limit", {"ticker": t212_ticker, "quantity": signed,
                                                      "stopPrice": float(order["stop_price"]),
                                                      "limitPrice": float(order["limit_price"]),
                                                      "timeValidity": tif})
    else:
        raise T212Error("order type %r is not supported by Trading 212's API" % typ)
    stop = None
    if side == "buy" and order.get("stop_loss_stop_price") is not None:
        stop = ("/api/v0/equity/orders/stop", {"ticker": t212_ticker, "quantity": -qty,
                                               "stopPrice": float(order["stop_loss_stop_price"]),
                                               "timeValidity": "DAY"})
    return entry, stop


# ---------------------------------------------------------------- state

def log_append(path, rec):
    st = read_json(path, {"records": []})
    st["records"].append(rec)
    write_json(path, st)


def placed_today(path, fp, today, what):
    st = read_json(path, {"records": []})
    return [r for r in st["records"] if r.get("fingerprint") == fp and r.get("date") == today
            and r.get("what") == what and r.get("status") == "sent"]


def approved_order(a, cfg, require_yes=True):
    tk = load_ticket()
    doc = read_json(a.orders)
    if doc is None:
        raise T212Error("no %s: run /trader-budget first" % a.orders)
    orders = doc.get("orders", doc) if isinstance(doc, dict) else doc
    if not 1 <= a.index <= len(orders):
        raise T212Error("there is no order %d (there are %d)" % (a.index, len(orders)))
    order = orders[a.index - 1]
    now = tk.parse_now(None)
    today = tk.to_eastern(now).date().isoformat()
    fp = tk.fingerprint(order)
    risk = read_json(a.risk)
    rv, why = tk.risk_verdict(risk, fp, today)
    if rv is None or rv.get("verdict") != "PASS":
        raise T212Error("trader-risk has not passed this exact order today (%s). Run /trader-risk."
                        % (why if rv is None else "verdict " + str(rv.get("verdict"))))
    rec = tk.latest(tk.load_state(a.state), fp, today)
    if require_yes and (not rec or rec.get("status") != "approved"):
        raise T212Error("no recorded yes for order %d today. Show it with ticket.py show, ask the user, "
                        "and record their reply with ticket.py approve first." % a.index)
    return order, fp, today, tk


# ---------------------------------------------------------------- commands

def cmd_account(a, c, cfg):
    s = c.call("GET", "/api/v0/equity/account/summary") or {}
    cash = s.get("cash") or {}
    inv = s.get("investments") or {}
    cur = s.get("currency", "")
    print("Trading 212 %s account %s, currency %s" % (c.env.upper(), s.get("id", "?"), cur))
    print("  total value          %s" % num(s.get("totalValue")))
    print("  cash to trade        %s" % num(cash.get("availableToTrade")))
    print("  reserved for orders  %s" % num(cash.get("reservedForOrders")))
    print("  cash in pies         %s" % num(cash.get("inPies")))
    print("  invested (cost)      %s" % num(inv.get("totalCost")))
    print("  invested (now)       %s" % num(inv.get("currentValue")))
    print("  unrealised P/L       %s" % num(inv.get("unrealizedProfitLoss")))
    print("  realised P/L (all)   %s" % num(inv.get("realizedProfitLoss")))
    if cur and cur != "USD":
        print("Note: the account is in %s. Limits in trader/config.json are compared as plain numbers; "
              "keep them in %s too." % (cur, cur))
    return s


def cmd_positions(a, c, cfg):
    pos = c.call("GET", "/api/v0/equity/positions") or []
    if not pos:
        print("No open positions.")
    for p in pos:
        ins = p.get("instrument") or {}
        w = p.get("walletImpact") or {}
        print("%-14s %10s sh  avg %s  now %s %s  value %s  P/L %s %s" % (
            ins.get("ticker"), num(p.get("quantity"), 4), num(p.get("averagePricePaid")),
            num(p.get("currentPrice")), ins.get("currency", ""), num(w.get("currentValue")),
            num(w.get("unrealizedProfitLoss")), w.get("currency", "")))
    if a.write:
        s = c.call("GET", "/api/v0/equity/account/summary") or {}
        pf = {"source": "trading212-%s" % c.env, "as_of": utc_now(), "currency": s.get("currency"),
              "cash": (s.get("cash") or {}).get("availableToTrade", 0), "positions": []}
        for p in pos:
            ins = p.get("instrument") or {}
            t = str(ins.get("ticker", ""))
            sym = t[:-6] if t.endswith("_US_EQ") else t
            w = p.get("walletImpact") or {}
            pf["positions"].append({"ticker": sym, "t212_ticker": t, "shares": p.get("quantity"),
                                    "lots": [{"id": sym + "-t212", "date": str(p.get("createdAt", ""))[:10],
                                              "shares": p.get("quantity"), "cost": w.get("totalCost")}]})
        write_json(a.portfolio, pf)
        print("Wrote %s (cash %s %s, %d positions)." % (a.portfolio, num(pf["cash"]), pf["currency"] or "",
                                                         len(pf["positions"])))


def cmd_orders(a, c, cfg):
    rows = c.call("GET", "/api/v0/equity/orders") or []
    if not rows:
        print("No pending orders.")
    for o in rows:
        print("id %s  %s %s qty %s  limit %s stop %s  %s  status %s" % (
            o.get("id"), o.get("type"), o.get("ticker"), o.get("quantity"), o.get("limitPrice", "-"),
            o.get("stopPrice", "-"), o.get("timeValidity", ""), o.get("status")))


def cmd_history(a, c, cfg):
    doc = c.call("GET", "/api/v0/equity/history/orders?limit=%d" % max(1, min(50, a.limit))) or {}
    items = doc.get("items", [])
    if not items:
        print("No order history.")
    for it in items:
        o = it.get("order", it)
        f = it.get("fill") or {}
        print("%s  %s %s qty %s  status %s  fill %s @ %s" % (
            str(o.get("createdAt", ""))[:19], o.get("type"), o.get("ticker"), o.get("quantity"),
            o.get("status"), f.get("quantity", "-"), f.get("price", "-")))


def cmd_find(a, c, cfg):
    q = a.query.upper()
    items = instruments(c, a.cache)
    hits = [i for i in items if q in str(i.get("ticker", "")).upper() or q == str(i.get("shortName", "")).upper()
            or q in str(i.get("name", "")).upper()]
    for i in hits[:20]:
        print("%-16s %-8s %-6s %s" % (i.get("ticker"), i.get("type"), i.get("currencyCode"), i.get("name")))
    if not hits:
        print("Nothing matches %s." % a.query)


def describe(path, body):
    kind = path.rsplit("/", 1)[-1]
    side = "BUY" if body["quantity"] > 0 else "SELL"
    extra = []
    if "limitPrice" in body:
        extra.append("limit %s" % body["limitPrice"])
    if "stopPrice" in body:
        extra.append("stop %s" % body["stopPrice"])
    if "timeValidity" in body:
        extra.append(body["timeValidity"])
    return "%s %s %s, %s %s" % (side, abs(body["quantity"]), body["ticker"], kind, " ".join(extra))


def cmd_preview(a, c, cfg):
    doc = read_json(a.orders)
    if doc is None:
        raise T212Error("no %s: run /trader-budget first" % a.orders)
    orders = doc.get("orders", doc) if isinstance(doc, dict) else doc
    if not 1 <= a.index <= len(orders):
        raise T212Error("there is no order %d" % a.index)
    order = orders[a.index - 1]
    ins = resolve_ticker(order["symbol"], instruments(c, a.cache))
    entry, stop = requests_for(order, ins["ticker"])
    print("Trading 212 %s account. Order %d would be sent as:" % (c.env.upper(), a.index))
    print("  1. now:              %s" % describe(*entry))
    print("     POST %s %s" % (entry[0], json.dumps(entry[1])))
    if stop:
        print("  2. after it fills:   %s  (t212.py protect --index %d)" % (describe(*stop), a.index))
        print("     POST %s %s" % (stop[0], json.dumps(stop[1])))
    if order.get("take_profit_limit_price") is not None:
        print("  Target %s: Trading 212 has no bracket orders, so the target is watched by /trader-alerts "
              "and closed with its own sell ticket." % order["take_profit_limit_price"])


def cmd_place(a, c, cfg):
    order, fp, today, tk = approved_order(a, cfg)
    if placed_today(a.log, fp, today, "entry"):
        raise T212Error("order %d was already sent today. The API is not idempotent: check "
                        "t212.py orders / history instead of sending it again." % a.index)
    ins = resolve_ticker(order["symbol"], instruments(c, a.cache))
    entry, stop = requests_for(order, ins["ticker"])
    rec = {"at": utc_now(), "date": today, "env": c.env, "index": a.index, "fingerprint": fp,
           "what": "entry", "path": entry[0], "body": entry[1]}
    try:
        res = c.call("POST", entry[0], entry[1])
    except T212Error as e:
        rec.update(status="failed", error=str(e))
        log_append(a.log, rec)
        raise T212Error("%s\nNot retried. Record it: ticket.py result --index %d --status failed --note \"...\""
                        % (e, a.index))
    rec.update(status="sent", order_id=(res or {}).get("id"), response=res)
    log_append(a.log, rec)
    print("SENT to Trading 212 %s: %s" % (c.env.upper(), describe(*entry)))
    print("  order id %s, status %s" % ((res or {}).get("id"), (res or {}).get("status")))
    print("Next: t212.py history / positions to see the fill, then "
          "ticket.py result --index %d --status placed --broker-id %s --filled-qty Q --filled-price P"
          % (a.index, (res or {}).get("id")))
    if stop:
        print("Then put the stop-loss in: t212.py protect --index %d" % a.index)


def cmd_protect(a, c, cfg):
    # The entry already went through every gate; its stop-loss only needs that entry on the log.
    order, fp, today, tk = approved_order(a, cfg, require_yes=False)
    if not placed_today(a.log, fp, today, "entry"):
        raise T212Error("order %d's entry was not sent through t212.py today" % a.index)
    if placed_today(a.log, fp, today, "stop"):
        raise T212Error("the stop-loss for order %d was already sent today (t212.py orders shows it)" % a.index)
    ins = resolve_ticker(order["symbol"], instruments(c, a.cache))
    _, stop = requests_for(order, ins["ticker"])
    if not stop:
        raise T212Error("order %d has no stop-loss price" % a.index)
    held = 0.0
    for p in c.call("GET", "/api/v0/equity/positions") or []:
        if (p.get("instrument") or {}).get("ticker") == ins["ticker"]:
            held = float(p.get("quantityAvailableForTrading", p.get("quantity", 0)) or 0)
    want = -stop[1]["quantity"]
    if held + 1e-9 < want:
        raise T212Error("only %s %s held and free to sell; the entry may not have filled yet. "
                        "Check t212.py history and try again." % (held, ins["ticker"]))
    rec = {"at": utc_now(), "date": today, "env": c.env, "index": a.index, "fingerprint": fp,
           "what": "stop", "path": stop[0], "body": stop[1]}
    try:
        res = c.call("POST", stop[0], stop[1])
    except T212Error as e:
        rec.update(status="failed", error=str(e))
        log_append(a.log, rec)
        raise
    rec.update(status="sent", order_id=(res or {}).get("id"), response=res)
    log_append(a.log, rec)
    print("STOP-LOSS SENT (%s): %s, order id %s" % (c.env.upper(), describe(*stop), (res or {}).get("id")))


def cmd_cancel(a, c, cfg):
    c.call("DELETE", "/api/v0/equity/orders/%d" % a.id)
    log_append(a.log, {"at": utc_now(), "env": c.env, "what": "cancel", "order_id": a.id, "status": "sent"})
    print("Cancel sent for order %d (%s)." % (a.id, c.env.upper()))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--config", default="trader/config.json")
    ap.add_argument("--env", choices=["demo", "live"],
                    help="read-only commands only: look at this account without changing the config")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def files(p):
        p.add_argument("--orders", default="trader/orders.json")
        p.add_argument("--risk", default="trader/state/risk.json")
        p.add_argument("--state", default="trader/state/broker.json")
        p.add_argument("--log", default="trader/state/t212.json")
        p.add_argument("--cache", default="trader/state/t212-instruments.json")

    sub.add_parser("account")
    p = sub.add_parser("positions")
    p.add_argument("--write", action="store_true", help="write trader/portfolio.json")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    sub.add_parser("orders")
    p = sub.add_parser("history")
    p.add_argument("--limit", type=int, default=20)
    p = sub.add_parser("find")
    p.add_argument("query")
    p.add_argument("--cache", default="trader/state/t212-instruments.json")
    for name in ("preview", "place", "protect"):
        p = sub.add_parser(name)
        p.add_argument("--index", type=int, required=True)
        files(p)
    p = sub.add_parser("cancel")
    p.add_argument("--id", type=int, required=True)
    p.add_argument("--log", default="trader/state/t212.json")

    a = ap.parse_args(argv)
    try:
        cfg = read_json(a.config, {}) or {}
        env = environment(cfg)
        if a.env and a.env != env:
            if a.cmd not in ("account", "positions", "orders", "history", "find"):
                raise T212Error("--env works with read-only commands only; orders follow t212_env in the config")
            if getattr(a, "write", False):
                raise T212Error("--env with --write is refused: trader/portfolio.json follows the config's account")
            env = a.env
        c = Client(env)
        {"account": cmd_account, "positions": cmd_positions, "orders": cmd_orders, "history": cmd_history,
         "find": cmd_find, "preview": cmd_preview, "place": cmd_place, "protect": cmd_protect,
         "cancel": cmd_cancel}[a.cmd](a, c, cfg)
    except T212Error as e:
        print("ERROR: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
