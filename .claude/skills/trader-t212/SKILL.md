---
name: trader-t212
description: >-
  Trading 212 broker. Reads the user's Trading 212 Invest or Stocks ISA
  account through the official Trading 212 Public API (cash, total value,
  open positions with P/L, pending orders, order history, instrument search)
  and writes trader/portfolio.json for trader-budget and trader-risk. Sends
  an order only after trader-risk passed it and trader-broker recorded the
  user's yes for that one order, and practice (demo) account by default.
  Trading 212 has no bracket orders, so the entry goes first and the
  stop-loss follows as its own sell stop once the entry has filled. Use when
  the user says "Trading 212", "T212", "my Trading 212 account", "what do I
  hold", "my balance", "my positions", "my orders", "place it on Trading 212",
  "set my stop on Trading 212", "cancel my order", or after /trader-broker
  records a yes and the broker is trading212.
---

# trader-t212

The Trading 212 bridge. Reading the account is free and safe. Sending an
order is the only thing in this pack that touches money, so it waits for the
same gates as trader-broker: trader-risk PASS on that exact order today, the
user's explicit yes recorded by `ticket.py approve`, and Claude Code's own
permission prompt (the repo's `.claude/settings.json` keeps `place`,
`protect` and `cancel` on "ask").

`${CLAUDE_SKILL_DIR}` below is this skill's folder (where this SKILL.md lives).

```bash
python3 "${CLAUDE_SKILL_DIR}/t212.py" account                 # cash, value, P/L
python3 "${CLAUDE_SKILL_DIR}/t212.py" positions               # open positions
python3 "${CLAUDE_SKILL_DIR}/t212.py" positions --write       # -> trader/portfolio.json
python3 "${CLAUDE_SKILL_DIR}/t212.py" orders                  # pending orders
python3 "${CLAUDE_SKILL_DIR}/t212.py" history --limit 20      # past orders and fills
python3 "${CLAUDE_SKILL_DIR}/t212.py" find TSLA               # Trading 212 ticker (TSLA_US_EQ)
python3 "${CLAUDE_SKILL_DIR}/t212.py" preview --index 1       # what order 1 would send
python3 "${CLAUDE_SKILL_DIR}/t212.py" place --index 1         # send the entry (gated)
python3 "${CLAUDE_SKILL_DIR}/t212.py" protect --index 1       # send the stop-loss after the fill
python3 "${CLAUDE_SKILL_DIR}/t212.py" cancel --id 123456      # cancel a pending order
python3 "${CLAUDE_SKILL_DIR}/t212.py" --env live account      # peek at the other account, read-only
```

## Setup (once)

1. In the Trading 212 app, switch to the **Practice** account first, then
   generate an API key (Trading 212 Help Centre: "Trading 212 API key";
   the menu can move between app versions). Give it the permissions it needs:
   account data, portfolio and history to read; orders execute only if the
   user wants Claude to send orders. The app shows an **API key** and an
   **API secret**. Practice and real-money accounts have separate keys.
2. **Keys never go in the chat.** In a cloud session Claude asks for them
   with its secure credential form (host `demo.trading212.com`, type
   username/password: key as the username, secret as the password); the
   proxy adds them to each request. On a computer, set the environment
   variables `T212_API_KEY` and `T212_API_SECRET`. If the user pastes a key
   anyway, tell them to delete that message and revoke the key in the app.
3. In `trader/config.json` set `"broker": "trading212"`. `"t212_env"` is
   `"demo"` unless the user changes it. Real money needs both
   `"t212_env": "live"` and `"paper": false`, written by the user themselves,
   plus a separate credential for `live.trading212.com`. Claude never flips them.
4. Check it: `t212.py account` must say DEMO and show the practice balance.

## Steps: a trade

1. `/trader-scanner`, `/trader-news`, `/trader-entry`, `/trader-exit`,
   `/trader-timemachine` as usual.
2. `t212.py positions --write` so trader-budget sizes from the real cash.
3. `/trader-budget`, then `/trader-risk`.
4. `t212.py preview --index 1` and `ticket.py show` together: one order, in
   plain words, with the account (DEMO or LIVE) named. Ask "Place this order?
   Reply yes or no."
5. `ticket.py approve --index 1 --reply "<their reply word for word>"`. Ignore
   the place_stock_order JSON it prints; that is for Alpaca.
6. `t212.py place --index 1`. Claude Code asks permission; the user allows it.
   Never retry a failed or unclear send: the API is not idempotent, so check
   `t212.py orders` and `history` first.
7. When `history` shows the fill: `ticket.py result --index 1 --status placed
   --broker-id <id> --filled-qty Q --filled-price P`, then
   `t212.py protect --index 1` for the stop-loss (DAY, a sell stop).
8. `/trader-alerts add --from-plan` watches the target and the flat-by time.
   At the target or by `flat_by`: `t212.py cancel --id <stop id>` first (the
   stop holds the shares), then `ticket.py flatten`, `/trader-risk`, the
   user's yes, `t212.py place --index 1` for the sell.

## What it reads and writes

| file | what |
| --- | --- |
| `trader/config.json` | `t212_env`, `paper`, the limits |
| `trader/orders.json`, `trader/state/risk.json`, `trader/state/broker.json` | the order, its PASS and the user's yes |
| `trader/portfolio.json` | written by `positions --write` |
| `trader/state/t212.json` | every request sent: entry, stop, cancel, with responses |
| `trader/state/t212-instruments.json` | the instrument list, cached a day (the API allows 1 call per 50 s) |

## Limits of the Trading 212 API (beta, read 2026-12-09)

- Invest and Stocks ISA accounts only. No CFD.
- Orders are in the account's main currency; multi-currency is not supported.
  If the account is in EUR or GBP, the limits in `trader/config.json` are in
  that currency too.
- Market, limit, stop and stop-limit orders by share quantity; a sell is a
  negative quantity. No bracket, no order by amount, no quotes endpoint
  (prices come from /trader-alerts).
- Rate limits per account: positions 1/s, account summary 1/5 s, pending
  orders 1/5 s, limit and stop orders 1/2 s, market orders 50/min,
  history 20/min, instruments 1/50 s.

## What it never does

- Never sends an order without a PASS and a recorded yes for that order today,
  and never two orders on one yes.
- Never sends from a scheduled or background task.
- Never switches to the live account, never asks for, reads or repeats keys.
- Never retries an order request on its own.

## Safety

- Education and tooling, not financial advice. A PASS is a rules check, not a recommendation.
- Practice account by default. Going live is the user's own decision, in their own config.
- Most beginners who day trade lose money. Start on the practice account and stay there until the
  plan has been followed for weeks.
