---
name: trader-signals
description: >-
  Telegram Signal Checker. Takes a file of trading signals copied from
  Telegram groups (markdown tables with ticker, side, entry, stop, target,
  date and time, author, claimed result), checks each one against real
  hourly prices (free Yahoo data: crypto, gold and index futures, stocks),
  works out whether it filled and whether the stop or the target came
  first, and keeps a scoreboard per author: win rate, average result,
  share of signals with a stop, and where the author's claimed result does
  not match the prices. Re-ingesting a newer file adds only new signals.
  Never places orders. Use when the user says "check these signals",
  "Telegram signals", "Falcon", "who to follow", "is this trader any good",
  "проверь сигналы", "рейтинг авторов", or sends a signals file.
---

# trader-signals

Signals from chats are ideas, not orders. This skill measures who in a
group is actually right before anyone copies them.

`${CLAUDE_SKILL_DIR}` is this skill's folder.

```bash
S="${CLAUDE_SKILL_DIR}/signals.py"
python3 "$S" ingest "Falcon сигналы.md" --asof 2026-12-16   # date the file was made ("сегодня")
python3 "$S" check                                          # verify against prices
python3 "$S" list [--author Artem]                          # each signal + verdict
python3 "$S" report [--json]                                # scoreboard per author
```

Times are read as Amsterdam time (`--tz` to change). State is kept in
`trader/signals/ledger.json`; run `ingest` with each new weekly file and
then `check`, and old signals keep their verdicts.

## Input

Markdown tables whose header row names the columns (Russian or English):
Тикер, Направление, Вход, Стоп, Цель, Дата и время, Автор, Результат.
Entry may be a zone `64.24–64.50`, an actual fill `(вошли 64.37)`, `выше
364.85` or a single price. "не указан" and "не видно" mean empty.

## How a signal is judged

- **Fill**: the stated fill price, or the first hourly bar that trades into
  the entry zone (mid of zone) within 48 hours; otherwise `not_filled`.
- **Exit**: the first bar after the fill that touches the stop or the
  target (first target if several). Both in one bar counts as the stop.
- `unverifiable`: no direction, no entry or neither stop nor target.
- `no_data`: Yahoo has no such coin. The author's own claim is then shown
  in the "Заявл" column, unverified.
- `symbol_mismatch`: Yahoo's coin with that ticker trades at a different
  price, so it is another coin. Map it in `trader/signals/symbols.json`,
  e.g. `{"HYPE": "HYPE32196-USD"}`, reset the signal and re-check.
- Gold, oil and indices are checked on futures (`GC=F`, `NQ=F`), close to
  but not equal to the spot price the author used: marked "≈".

## Reading the scoreboard for the user

- Fewer than 20 closed signals per author: say the result is preliminary.
- A signal without a stop is a red flag on its own; say so.
- Win rate alone means nothing: compare it to the break-even rate set by
  the stop/target distance (stop 2%, target 3% needs about 40%).
- Crypto futures, shorts and leverage cannot be copied on Trading 212
  Invest; say which signals the user could actually trade.
- A crypto ticker can share a name with a stock (VVV/USDT is the Venice
  token, VVV on Trading 212 is Valvoline). Never mix them.
- Any trade idea taken from here still goes through trader-risk and the
  user's yes like any other.
