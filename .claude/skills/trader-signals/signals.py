#!/usr/bin/env python3
"""Telegram signal checker: ingest signal tables, verify them against real
prices, and rate each author. Standard library only; reads free Yahoo chart
data. Never places orders.

  signals.py ingest FILE.md [--asof YYYY-MM-DD] [--tz Europe/Amsterdam]
  signals.py check                     # verify open signals against prices
  signals.py report [--json]           # per-author scoreboard
  signals.py list [--author NAME]      # every signal with its verdict

State lives in trader/signals/ledger.json (gitignored with trader/).
Symbol overrides: trader/signals/symbols.json, e.g. {"HYPE": "HYPE32196-USD"}.
"""
import argparse, datetime as dt, hashlib, json, os, re, sys, time, urllib.request
from zoneinfo import ZoneInfo

ROOT = os.environ.get("TRADER_DIR", "trader")
DIR = os.path.join(ROOT, "signals")
LEDGER = os.path.join(DIR, "ledger.json")
SYMBOLS = os.path.join(DIR, "symbols.json")
UA = {"User-Agent": "Mozilla/5.0"}
FILL_WINDOW_H = 48        # an unfilled limit zone expires after this
MAX_HOLD_D = 14           # stop checking a filled signal after this

MONTHS = {"янв": 1, "фев": 2, "мар": 3, "апр": 4, "мая": 5, "май": 5, "июн": 6,
          "июл": 7, "авг": 8, "сен": 9, "окт": 10, "ноя": 11, "дек": 12,
          "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7,
          "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
COLS = {"ticker": ("тикер", "ticker", "инструмент", "symbol"),
        "side": ("направление", "side", "direction"),
        "entry": ("вход", "entry"),
        "stop": ("стоп", "stop", "sl"),
        "target": ("цель", "target", "tp", "тейк"),
        "when": ("дата", "date", "time", "время"),
        "author": ("автор", "author"),
        "claimed": ("результат", "result", "итог")}
KNOWN = {"XAU": "GC=F", "XAUUSD": "GC=F", "GOLD": "GC=F", "XAG": "SI=F",
         "XAGUSD": "SI=F", "NASDAQ100": "NQ=F", "NASDAQ": "NQ=F", "NAS100": "NQ=F",
         "US100": "NQ=F", "SPX": "ES=F", "SP500": "ES=F", "US500": "ES=F",
         "DOW": "YM=F", "US30": "YM=F", "OIL": "CL=F", "WTI": "CL=F",
         "BRENT": "BZ=F", "EURUSD": "EURUSD=X", "GBPUSD": "GBPUSD=X"}
CRYPTO_QUOTES = ("USDT", "USDC", "USD", "PERP")


def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


# ---------- parsing ----------
def numbers(text):
    """All numbers in a cell; '43 704.9' and '43,704.9' are one number."""
    t = re.sub(r"(?<=\d)[ \u00a0\u202f](?=\d{3}\b)", "", text or "")
    t = re.sub(r"(?<=\d),(?=\d{3}\b)", "", t)
    return [float(x.replace(",", ".")) for x in re.findall(r"\d+(?:[.,]\d+)?", t)]


def parse_entry(cell):
    c = (cell or "").lower()
    m = re.search(r"(?:вошли|entered|filled)\s*([\d \u00a0.,]+)", c)
    if m and numbers(m.group(1)):
        return {"kind": "filled", "price": numbers(m.group(1))[0]}
    base = re.sub(r"\(.*?\)", "", c)
    n = numbers(base)
    if not n:
        return None
    if re.search(r"выше|above|пробой|break", base):
        return {"kind": "above", "price": n[0]}
    if re.search(r"ниже|below", base):
        return {"kind": "below", "price": n[0]}
    if len(n) >= 2:
        return {"kind": "zone", "lo": min(n[:2]), "hi": max(n[:2])}
    return {"kind": "price", "price": n[0]}


def parse_level(cell):
    c = (cell or "").lower()
    if not c or re.search(r"не указ|нет|none|n/a|безубыт|breakeven|хай|high|высот", c):
        return None
    n = numbers(c)
    return n[0] if n else None


def parse_side(cell):
    c = (cell or "").lower()
    if re.search(r"long|лонг|buy|покуп", c):
        return 1
    if re.search(r"short|шорт|sell|продаж", c):
        return -1
    return 0


def parse_when(cell, asof, tz):
    c = (cell or "").lower().replace("«", "").replace("»", "")
    hm = re.search(r"(\d{1,2}):(\d{2})", c)
    h, mi = (int(hm.group(1)), int(hm.group(2))) if hm else (12, 0)
    if "сегодня" in c or "today" in c:
        d = asof
    elif "вчера" in c or "yesterday" in c:
        d = asof - dt.timedelta(days=1)
    else:
        m = re.search(r"(\d{1,2})[\s.]*([a-zа-я]{3})", c)
        if not m or m.group(2) not in MONTHS:
            m2 = re.search(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?", c)
            if not m2:
                return None
            day, mon = int(m2.group(1)), int(m2.group(2))
        else:
            day, mon = int(m.group(1)), MONTHS[m.group(2)]
        year = asof.year if mon <= asof.month else asof.year - 1
        d = dt.date(year, mon, day)
    return dt.datetime(d.year, d.month, d.day, h, mi, tzinfo=tz)


def yahoo_symbol(ticker, overrides):
    raw = re.sub(r"\(.*?\)", "", ticker).strip().upper()
    key = re.sub(r"[^A-Z0-9]", "", raw)
    base = key
    for q in CRYPTO_QUOTES:
        if key.endswith(q) and len(key) > len(q):
            base = key[: -len(q)]
            break
    for k in (raw, key, base):
        if k in overrides:
            return overrides[k]
        if k in KNOWN:
            return KNOWN[k]
    if "/" in raw or base != key or base in ("BTC", "ETH", "SOL", "XRP", "XMR", "XLM", "DOGE"):
        return f"{base}-USD"
    return base  # plain stock ticker


def parse_tables(text):
    """Yield (section_title, row_dict) for each markdown table row."""
    section, header = "", None
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("#"):
            section, header = s.lstrip("#").strip(), None
            continue
        if not s.startswith("|"):
            header = None
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
            continue
        low = [c.lower() for c in cells]
        if header is None:
            header = {}
            for i, c in enumerate(low):
                for key, names in COLS.items():
                    if key not in header.values() and any(c.startswith(n) for n in names):
                        header[i] = key
                        break
            if "ticker" not in header.values():
                header = None
            continue
        yield section, {header[i]: cells[i] for i in header if i < len(cells)}


def ingest(path, asof, tz):
    ledger = load(LEDGER, {"signals": {}})
    overrides = load(SYMBOLS, {})
    with open(path, encoding="utf-8") as f:
        text = f.read()
    added = dup = 0
    for section, row in parse_tables(text):
        author = row.get("author", "").strip()
        if not author or re.search(r"не видно|unknown", author, re.I):
            author = "?"
        when = parse_when(row.get("when", ""), asof, tz)
        sig = {"source": section, "file": os.path.basename(path),
               "ticker": row.get("ticker", "").strip(),
               "symbol": yahoo_symbol(row.get("ticker", ""), overrides),
               "side": parse_side(row.get("side")),
               "entry": parse_entry(row.get("entry")),
               "stop": parse_level(row.get("stop")),
               "target": parse_level(row.get("target")),
               "targets_all": numbers(row.get("target", "")),
               "when": when.isoformat() if when else None,
               "author": author, "claimed": row.get("claimed", "").strip(),
               "raw": row, "status": "new"}
        key = "|".join(str(x) for x in (sig["ticker"].upper(), sig["side"], sig["when"],
                                        author, row.get("entry", "")))
        sid = hashlib.sha1(key.encode()).hexdigest()[:10]
        if sid in ledger["signals"]:
            ledger["signals"][sid]["claimed"] = sig["claimed"] or ledger["signals"][sid]["claimed"]
            dup += 1
            continue
        sig["status"] = classify_static(sig)
        ledger["signals"][sid] = sig
        added += 1
    save(LEDGER, ledger)
    print(f"Добавлено сигналов: {added}, уже были: {dup}. Ledger: {LEDGER}")


def classify_static(sig):
    if not sig["side"] or not sig["when"]:
        return "unverifiable"
    if not sig["entry"]:
        return "unverifiable"
    if sig["stop"] is None and sig["target"] is None:
        return "unverifiable"
    return "pending"


# ---------- prices ----------
_cache = {}


def bars(symbol, start, end):
    """Hourly OHLC bars [(utc_dt, o, h, l, c)] from Yahoo."""
    k = (symbol, int(start.timestamp()) // 3600, int(end.timestamp()) // 3600)
    if k in _cache:
        return _cache[k]
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
           f"?interval=1h&period1={int(start.timestamp())}&period2={int(end.timestamp())}")
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=20) as r:
            j = json.load(r)
        res = j["chart"]["result"][0]
        q = res["indicators"]["quote"][0]
        out = [(dt.datetime.fromtimestamp(t, dt.timezone.utc), o, h, l, c)
               for t, o, h, l, c in zip(res.get("timestamp", []), q["open"], q["high"],
                                        q["low"], q["close"]) if h is not None and l is not None]
    except Exception as e:  # noqa: BLE001
        print(f"  ! нет данных для {symbol}: {e}", file=sys.stderr)
        out = None
    _cache[k] = out
    time.sleep(0.4)
    return out


def evaluate(sig, now):
    t0 = dt.datetime.fromisoformat(sig["when"]).astimezone(dt.timezone.utc)
    t0h = t0.replace(minute=0, second=0, microsecond=0)
    end = min(now, t0 + dt.timedelta(days=MAX_HOLD_D))
    data = bars(sig["symbol"], t0h, end + dt.timedelta(hours=1))
    if data is None:
        return {"status": "no_data"}
    data = [b for b in data if b[0] >= t0h]
    side, e = sig["side"], sig["entry"]
    ref = e.get("price") or (e["lo"] + e["hi"]) / 2
    if data and not 0.6 <= data[0][4] / ref <= 1.6:
        # Yahoo's coin with this ticker trades at another price: a different coin
        return {"status": "symbol_mismatch", "yahoo_price": data[0][4]}
    fill_px, fill_i = None, None
    if e["kind"] == "filled":
        fill_px, fill_i = e["price"], 0
    for i, (ts, o, h, l, c) in enumerate(data):
        if fill_px is not None:
            break
        if ts > t0h + dt.timedelta(hours=FILL_WINDOW_H):
            break
        if e["kind"] == "zone" and l <= e["hi"] and h >= e["lo"]:
            fill_px, fill_i = (e["lo"] + e["hi"]) / 2, i
        elif e["kind"] == "price" and l <= e["price"] <= h:
            fill_px, fill_i = e["price"], i
        elif e["kind"] == "above" and h >= e["price"]:
            fill_px, fill_i = e["price"], i
        elif e["kind"] == "below" and l <= e["price"]:
            fill_px, fill_i = e["price"], i
    if fill_px is None:
        expired = now - t0 > dt.timedelta(hours=FILL_WINDOW_H)
        return {"status": "not_filled" if expired else "pending"}
    stop, tgt = sig["stop"], sig["target"]
    # sanity: levels must sit on the right side of the entry
    if stop is not None and (stop - fill_px) * side >= 0:
        stop = None
    if tgt is not None and (tgt - fill_px) * side <= 0:
        tgt = None
    out = {"fill": round(fill_px, 6)}
    for ts, o, h, l, c in data[fill_i:]:
        hit_stop = stop is not None and ((l <= stop) if side > 0 else (h >= stop))
        hit_tgt = tgt is not None and ((h >= tgt) if side > 0 else (l <= tgt))
        if hit_stop or hit_tgt:
            px = stop if hit_stop else tgt   # both in one bar: count the stop
            out.update(status="stop" if hit_stop else "target", exit=px,
                       exit_time=ts.isoformat(), ambiguous=hit_stop and hit_tgt,
                       pct=round((px - fill_px) / fill_px * 100 * side, 2))
            return out
    last = data[-1][4] if data else fill_px
    out.update(status="open", last=last, pct=round((last - fill_px) / fill_px * 100 * side, 2))
    if now - t0 > dt.timedelta(days=MAX_HOLD_D):
        out["status"] = "expired"
    return out


def check():
    ledger = load(LEDGER, {"signals": {}})
    now = dt.datetime.now(dt.timezone.utc)
    n = 0
    for sid, sig in ledger["signals"].items():
        if sig["status"] in ("unverifiable", "stop", "target", "not_filled", "expired",
                             "symbol_mismatch"):
            continue
        sig.update(evaluate(sig, now))
        sig["checked_at"] = now.isoformat()
        n += 1
    save(LEDGER, ledger)
    print(f"Проверено сигналов: {n}")


# ---------- reporting ----------
def claimed_kind(text):
    t = (text or "").lower()
    if re.search(r"цель|тейк|take|\btp\b|профит", t):
        return "target"
    if re.search(r"стоп|stop|\bsl\b|убыт", t):
        return "stop"
    return None


def report(as_json=False):
    ledger = load(LEDGER, {"signals": {}})
    by = {}
    for sig in ledger["signals"].values():
        a = by.setdefault(sig["author"], {"signals": 0, "with_stop": 0, "verifiable": 0,
                                          "wins": 0, "losses": 0, "open": 0, "not_filled": 0,
                                          "sum_pct": 0.0, "mismatch": 0,
                                          "claimed_w": 0, "claimed_l": 0})
        a["signals"] += 1
        a["with_stop"] += sig.get("stop") is not None
        if sig["status"] not in ("unverifiable", "no_data", "symbol_mismatch"):
            a["verifiable"] += 1
        else:
            ck = claimed_kind(sig.get("claimed"))
            a["claimed_w"] += ck == "target"
            a["claimed_l"] += ck == "stop"
        if sig["status"] == "target":
            a["wins"] += 1
        elif sig["status"] == "stop":
            a["losses"] += 1
        elif sig["status"] in ("open", "pending", "expired"):
            a["open"] += 1
        elif sig["status"] == "not_filled":
            a["not_filled"] += 1
        if sig["status"] in ("stop", "target"):
            a["sum_pct"] += sig.get("pct", 0)
            ck = claimed_kind(sig.get("claimed"))
            if ck and ck != sig["status"]:
                a["mismatch"] += 1
    rows = []
    for name, a in sorted(by.items(), key=lambda kv: -kv[1]["sum_pct"]):
        closed = a["wins"] + a["losses"]
        a["win_rate"] = round(a["wins"] / closed * 100) if closed else None
        a["avg_pct"] = round(a["sum_pct"] / closed, 2) if closed else None
        a["sum_pct"] = round(a["sum_pct"], 2)
        a["author"] = name
        rows.append(a)
    if as_json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
        return
    print(f"{'Автор':<14}{'Сигн':>5}{'Стоп%':>6}{'Пров':>5}{'+':>4}{'−':>4}{'Откр':>5}"
          f"{'Win%':>6}{'Ср.%':>7}{'Сумма%':>8}{'Расх':>5}{'Заявл':>7}")
    for a in rows:
        sp = round(a["with_stop"] / a["signals"] * 100)
        print(f"{a['author'][:13]:<14}{a['signals']:>5}{sp:>6}{a['verifiable']:>5}{a['wins']:>4}"
              f"{a['losses']:>4}{a['open']:>5}{str(a['win_rate'] or '-'):>6}"
              f"{str(a['avg_pct'] if a['avg_pct'] is not None else '-'):>7}{a['sum_pct']:>8}"
              f"{a['mismatch']:>5}{str(a['claimed_w']) + '+/' + str(a['claimed_l']) + '-':>7}")
    print("\nСтоп% — доля сигналов со стопом. Пров — можно проверить по ценам. "
          "Расх — итог автора не совпал с ценами.\n"
          "Заявл — итоги, которые автор заявил, но цены для проверки нет (верить на слово).\nМеньше 20 закрытых сделок — выводы предварительные.")


def list_signals(author=None):
    ledger = load(LEDGER, {"signals": {}})
    for sid, s in sorted(ledger["signals"].items(), key=lambda kv: kv[1].get("when") or ""):
        if author and s["author"] != author:
            continue
        side = {1: "LONG", -1: "SHORT", 0: "?"}[s["side"]]
        extra = f" {s['pct']:+}%" if "pct" in s else ""
        if s["symbol"].endswith("=F"):
            extra += " (по фьючерсу, ≈)"
        print(f"{sid} {(s.get('when') or '?')[:16]} {s['author'][:12]:<12} {s['ticker'][:14]:<14}"
              f"{side:<6} {s['symbol']:<12} {s['status']}{extra}  | автор: {s.get('claimed') or '-'}")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("ingest")
    i.add_argument("file")
    i.add_argument("--asof", help="date the file was made (for 'сегодня'); default today")
    i.add_argument("--tz", default="Europe/Amsterdam")
    sub.add_parser("check")
    r = sub.add_parser("report")
    r.add_argument("--json", action="store_true")
    l = sub.add_parser("list")
    l.add_argument("--author")
    a = p.parse_args()
    if a.cmd == "ingest":
        tz = ZoneInfo(a.tz)
        asof = dt.date.fromisoformat(a.asof) if a.asof else dt.datetime.now(tz).date()
        ingest(a.file, asof, tz)
    elif a.cmd == "check":
        check()
    elif a.cmd == "report":
        report(a.json)
    else:
        list_signals(a.author)


if __name__ == "__main__":
    main()
