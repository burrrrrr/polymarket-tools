# Reward farmer

`farm/reward_farmer.py` farms the liquidity rewards on the markets you approved
with the screener. It runs as a daemon. Every cycle it reads each market's
order book, plans the orders it wants resting, compares them with the orders
it has, and cancels or places the difference.

It is a dry run by default. A dry run reads live public data (books, market
records, and your positions) but sends nothing and needs no private key. It
keeps a simulated order set that never fills, so you can watch orders being
placed once and then held or replaced as the book moves. `--live` signs and
posts real orders.

Both modes publish what the farmer does to `farm_state`, `farmer_status`,
`farm_events`, and `farm_mids` in `farm.db`, so a dry run shows up in the
console the same way a live run does. A dry run still never writes to `markets`.

```bash
python -m farm.reward_farmer                       # dry run on farm.db, forever
python -m farm.reward_farmer --once                # one dry-run cycle, then exit
python -m farm.reward_farmer --db scratch.db       # dry run on another database
python -m farm.reward_farmer --live                # real orders
python -m farm.reward_farmer --live --keep-orders  # Ctrl+C leaves the orders resting
python -m farm.reward_farmer --live --key-stdin    # the wallet key is piped in
```

The farmer also records each quoting market's favorite book to
`farm_books.db`, beside `farm.db`, every five minutes. `farm/farm_books.py` owns
that file, and no other process writes it.

A cycle prints a market's summary line only when it differs from the last
one printed for that market, then one line per action. A market resting
unchanged stays quiet:

```text
[16:36:06] some-market: QUOTING mid 96.9c Q1 308.1 Q2 308.1 | bid 94.9c net $3.12/day | hold 0 cancel 0 place 2
[16:36:06]   PLACE  FAV_BID    94.9c x    526.87  score 0.585  some-market
[16:36:06]   PLACE  LONG_BID    0.1c x    735.88  score 0.419  some-market
[16:36:11] some-market: QUOTING mid 96.9c Q1 308.1 Q2 308.1 | bid 94.9c net $3.12/day | hold 2 cancel 0 place 0
```

`score` is the per-share reward score at the current midpoint. `Q1` and `Q2`
are the planned score on each side. Polymarket pays on the smaller one. The
`bid ... net` part is the favorite bid chosen and its net per day, or why
there is none, such as `no fill history yet` or `no favorite bid pays: best
net -$0.12/day at 93.8c`.

A thread beside the main loop reads each approved market's fill history, so a
cycle never waits on those reads. It reads a market as soon as the farmer
manages it, then every hour, and again at once when `min_fav` changes. Until
that read lands, the farmer keeps valuing the market on the history it has,
read at the old `min_fav`, so the change cancels no favorite bid. It
reads one market at a time: the markets with no history yet first, and the
markets that are quoting before the rest. The hour runs from each market's
own read, not from the start of the pass. A failed read keeps the last
history and is retried after two minutes. A restart keeps the histories the
last run stored, however old, so the orders the last run left resting stay
while the reader reads every market again. Until a market's first history
lands, the farmer places no favorite bid there, and only the exits rest. A
read that found no midpoints counts as no history. The farmer values fills on
the fill prior the last scan stored, read again every cycle.

## The four slots

Above a 0.90 midpoint Polymarket pays only for two-sided liquidity:
min(Q_one, Q_two). Q_one sums favorite bids and longshot asks. Q_two sums
favorite asks and longshot bids. The farmer can rest one order in each of
four slots per market:

| Slot | Order | Side | Purpose |
| --- | --- | --- | --- |
| `FAV_BID` | Buy the favorite | Q_one | The main quote. It rests at the price and size with the best net of its fill cost (see [The fill-cost model](pricing.md#the-fill-cost-model)), never above your `p_true` minus `--ev-margin` (or the book midpoint on a market [that follows the book](#markets-without-a-p_true)), never over the market's capital, and only when that net beats what the orders earn without it. Uses cash. |
| `LONG_ASK` | Sell the longshot | Q_one | Sells longshot shares from an unwanted fill. Priced at the mirror of the favorite bid, so it scores the same, and never under their average cost plus `--min-capture`. |
| `FAV_ASK` | Sell the favorite | Q_two | Exits favorite shares above their average cost plus `--min-capture`, which frees the capital again. |
| `LONG_BID` | Buy the longshot | Q_two | Exists only to make Q_one count. It rests at the cheapest price that balances Q_one, 0.1c on most markets, and never where a fill would give a favorite buyer over 20% a year. [The longshot bid](pricing.md#the-longshot-bid) has the rule. |

Q_two comes from the covered `FAV_ASK` first, and only the remainder from the
naked `LONG_BID`.

The two asks rest for as few as 5 shares, the smallest order the CLOB takes,
so the shares a partial fill leaves always have an exit. An ask under the
market's reward minimum scores nothing, and the plan counts none of it toward
Q_one or Q_two.

The farmer never buys at market. All inventory comes from passive fills of
these orders.

## Market lifecycle

Each market is in one of seven states:

- `QUOTING`: orders rest as planned.
- `COOLDOWN`: the favorite's ask fell by `--drop-threshold` within
  `--drop-window` seconds. The ask is the price at which the favorite's asks
  add up to three reward minimums, so one minimum-size lot that comes and
  goes on a thin book does not move it. The bids come down for `--cooldown`
  seconds, or until an `end_cooldown` command ends the cooldown (see
  [Pausing, settings, and stopping](#pausing-settings-and-stopping)). A
  falling offer is sellers repricing the favorite down. Only the ask counts,
  because a bid that leaves looks the same whether it was cancelled or sold
  into. When a bid leaves, the farmer keeps quoting and re-plans against the
  bids that remain.
- `BELOW_RANGE`: the midpoint is below `--min-fav`. The bids come down.
  Quoting resumes once the midpoint is 0.5c above `--min-fav`.
- `SOLE_BID`: you set `sole_bid = 1` on a market with a `p_true`, and no other bid
  supports a favorite bid. That means one of three things. The midpoint
  without the farmer's own orders is below `--min-fav`. Or no price within
  `--max-lead` of the best other bid scores. Or the midpoint is too low for
  a longshot bid to balance a favorite bid: under a 90c midpoint with a 6.5c
  band a longshot bid scores only above 3.5c, which near the end date offers
  a favorite buyer more than the 20% a year limit. On a thin book the first
  two happen when one maker's bid leaves, and the third on a wide spread.
  Without the flag the market goes `BELOW_RANGE` or rests no favorite bid.
  With it, the favorite bid stays as the only bid in the reward band:

  - Polymarket's midpoint is then halfway between the farmer's bid and the
    best ask. The bid rests two ticks above the lowest price whose midpoint
    keeps the longshot bid inside the band. In a book with a 97c ask and a
    5.5c band, a 0.1c longshot bid scores above a 94.4c midpoint, so the
    lowest price is 91.9c and the bid rests at 92.1c.
  - With no other maker scoring, any score on both sides earns the whole
    pool, so the bid sits as low as still pays. It uses all of the market's
    capital. The farmer does not value its fills: every sale into the book
    fills this bid.
  - A longshot bid already resting stays as it rests, whatever it costs or
    covers, if it is at the lowest tick or offers a favorite buyer under 7% a
    year. One resting anywhere else is replaced: normal quoting can leave it
    near the 20% a year limit, and around that the favorite bid would sit
    cents lower than a sole bid should. With none to keep, one goes to the
    lowest tick with the whole naked budget.
  - The longshot bid moves up only when the favorite bid cannot rest its two
    ticks above the lowest paying price. That happens when the ask is too
    low, and when the EV cap or the ask would hold the bid at the highest
    price it may have. Each tick the longshot bid rises lets the favorite bid
    rest two ticks lower. It goes to the highest price that still offers a
    favorite buyer under 7% a year, sized with the naked budget, and no
    higher than keeps the midpoint above 90c. Under a 94c ask in the book
    above, 100 days from the end date, the longshot bid goes to 1.8c and the
    favorite bid to 91.7c. A longshot fill costs at most the naked budget,
    while the favorite bid carries the capital. This 7% is the sole bid's
    own limit. The 5% free zone of normal quoting is unchanged.
  - When no longshot price leaves the favorite bid its two ticks, the bid
    rests at its cap around the kept or cheapest longshot bid that works.
  - A favorite bid already resting stays from the lowest paying price up to
    1c above the target. The target rises a tick for each tick the ask falls.
  - The bid never goes above `p_true` minus `--ev-margin` and never crosses
    an ask. If no price fits, the market leaves `SOLE_BID` and the other
    checks apply.

  It lasts as long as no other bid returns. An ask drop still starts a
  `COOLDOWN`, and a pause, a naked-leg pause or a longshot fill's cooldown
  ends it. When the other bids support a favorite bid again, the market
  waits until they have done so for five minutes without a break, then
  quotes as usual. Support that returns on a thin book mostly leaves again
  within minutes, and each switch replaces both bids, which score nothing
  for about 30 seconds each time. The sole orders keep resting and scoring
  through the wait. If the returned bids leave the sole bid outside the
  band, there is nothing to hold and the market quotes as usual at once. A
  restart does not carry the wait over.
- `PAUSED`: you set `paused = 1` on the market. The farmer's orders come down. When
  you clear it, the market goes through the checks above again, so it can go
  straight to `COOLDOWN` or `BELOW_RANGE` instead of `QUOTING`.
- `UNREWARDED`: the total reward listing pays the market under $1 a day, or
  the market left the listing. Its own CLOB record keeps showing the old
  rate after rewards end, so only the listing counts. The bids come down,
  but the farmer keeps managing the market. When the listing pays it $1 a
  day again, the market goes through the checks above,
  the pause included, and quotes again unless one of them holds it. This
  check wins over a pause.
- `RETIRED`: the market closed or stopped accepting orders, you no longer
  approve it, it reached its end date minus `--expiry-buffer-days`, or Gamma
  shows it is already decided (its event closed, a resolution was
  proposed, or a V2 market's resolution status left `active`; checked once
  a minute). The farmer's orders are cancelled. In live mode the
  database row becomes `retired` with a note. A row you rejected keeps its
  `rejected` status. Retirement wins over a pause. If you approve a retired
  market again after the farmer has seen it unapproved, the farmer manages it
  afresh, from a new lifecycle state through the same checks, so an expired
  market retires again at once. A dry run that retires a market leaves its
  row `approved`, so that market stays retired until you retire it and
  approve it again.

`COOLDOWN`, `BELOW_RANGE` and `UNREWARDED` take down the two bids only. The
exits of shares the farmer holds, `FAV_ASK` and `LONG_ASK`, stay resting,
priced as in any plan: they only sell inventory, at or above its cost plus
`--min-capture`, and a sale frees its capital whatever stopped the quoting.
`PAUSED` and `RETIRED` take down every order.

Every cycle the farmer re-reads the approved rows, their controls, the
settings, and the commands from `farm.db`. A new approval, a rejection, a
pause, or a setting therefore takes effect within one `--interval`. The farmer
reads positions every 60 seconds and every market's Gamma record (reward terms,
tick, trading status) every 5 minutes, in batched requests on a thread of its
own, and a newly approved market's at once.

## Markets without a p_true

`p_true` is your view of the favorite. Leave it NULL and the market follows
the book. Each cycle its `p_true` is the adjusted midpoint of the favorite
book without the farmer's own orders, and the favorite bid goes no higher.
No `--ev-margin` applies: the margin is a buffer on a view, and the
[fill-cost model](pricing.md#the-fill-cost-model) already charges what a
fill at that price costs, valued at the midpoint.

- A one-sided book has no midpoint, so the market rests no favorite bid that
  cycle. Its exits rest as they do in any one-sided book.
- The market never enters `SOLE_BID`, whatever `sole_bid` says.
- The farmer prints its `p_true` as `market`.

## Pausing, settings, and stopping

The console (or any process with write access to `farm.db`) controls a
running farmer through the database. Per-market controls are columns on
`markets` that hold a level, not one-off commands. Setting one twice does
the same as setting it once, and a farmer that restarts reads the same level.

- `paused = 1` puts the market in `PAUSED`, which cancels its orders. Set it
  back to 0 to resume.
- `naked_paused = 1` takes down the `LONG_BID` for as long as it stays set,
  the same way a longshot fill does for `--naked-cooldown` seconds. The
  favorite bid shrinks to whatever the covered `FAV_ASK` still balances.
- `capital_usd` replaces `--capital` for that market only. NULL uses
  `--capital`.
- `end_date_override` (an ISO time) replaces the market's listed end date
  while it is earlier, for a market that resolves on an event before its
  deadline. The farmer prices the longshot bid, values fills, sets order
  expiry and retires the market by it, from the next cycle. NULL uses the
  listed end date, and a scan never changes it.
- `sole_bid = 1` lets the market enter `SOLE_BID` (see
  [Market lifecycle](#market-lifecycle)). Set it only on a market you are
  near certain of. A market with no `p_true` never enters `SOLE_BID`.
- To retire a market, set its `status` to `retired`. To cancel everything,
  set `paused = 1` on every approved market.

The `settings` table overrides the farmer's command-line options. The
command-line flags give the defaults, and each row replaces one of them
while it exists.

- **Keys.** The keys are the option names with underscores, and the seconds
  options end in `_s`: `capital`, `max_lead`, `ask_offset`, `min_capture`,
  `ev_margin`, `min_fav`, `min_low_score`, `keep_ratio`, `hurdle_rate`,
  `drop_threshold`, `drop_window_s`, `cooldown_s`, `naked_cooldown_s`,
  `free_cap_usd`, and `expiry_buffer_days`. Each value is a JSON number.
- **Bad values.** `farm_db.put_setting` refuses an unknown key or an
  out-of-range value. A bad row written another way is ignored, with an
  `ALERT` event.
- **Changes.** When the effective config changes, the farmer logs a
  `SETTINGS` event with the old and new values. A changed setting moves the
  targets at once, but a resting order that still passes the keep checks
  below stays where it is.
- **Retired settings.** Opening the database deletes their rows:
  `fav_target_score`, from before fill-cost pricing, `depth_haircut`,
  `fill_lookback_days` and `sweep_prior_weight`, from before fill histories,
  and `stuck_share`, from before the ask's sales were measured.

To stop the farmer, insert a `stop` row into `commands`. The farmer reads it
on its next cycle, stamps `consumed_at` and `result`, and shuts down the same
way as on Ctrl+C. A stop sent while no farmer runs is marked expired when the
next farmer starts, so it does not stop that farmer.

To end a market's cooldown early, insert an `end_cooldown` row into
`commands` with the payload `{"condition_id": "<id>"}`. This is a command and
not a column because a cooldown lives only in the running farmer, and a
restart clears it. On its next cycle the farmer sets a market in `COOLDOWN`
back to `QUOTING`, logs a `PHASE` event that says the operator ended it, and
forgets the asks it saw before, so the drop that started the cooldown cannot
start it again. A further drop still can. The market then goes through the
other lifecycle checks in the same cycle, so it can land in `BELOW_RANGE`,
`PAUSED`, `UNREWARDED`, or `RETIRED` instead. For a market that is not in
`COOLDOWN`, or that the farmer does not manage, the farmer changes nothing
and writes the reason in `result`. Like a stop, the command is marked expired
if no farmer was running when it was sent.

## Safety mechanisms

- Every order is post-only, so a fill is always a maker fill.
- Every order is good-till-date. It expires at the market's end date (or
  its earlier `end_date_override`) minus `--expiry-buffer-days`, even if
  the farmer dies.
- The favorite bid never prices above `p_true - --ev-margin`, or above the
  book midpoint on a market with no `p_true`.
- `--capital` caps each market's favorite exposure. Favorite shares already
  held count against it at cost. The favorite bid rests at the size at or
  under what is left that nets the most.
- The approved budget caps the naked longshot leg outside the free zone,
  `--free-cap` caps a bid in it where the budget is less, and no longshot
  bid rests where a fill would give a favorite buyer over 20% a year.
  [The longshot bid](pricing.md#the-longshot-bid) has the rules.
- A longshot fill (the farm's longshot shares went up) prints an `ALERT` and
  pauses the longshot bid for `--naked-cooldown` seconds. Without it, the
  favorite bid shrinks to whatever the covered favorite ask still balances.
  In live mode a longshot buy of your own does not pause it.
- An order that is still close to its target stays in place. It must sit on
  the current tick, score at least `--keep-ratio` of the target, keep a size
  within -20% and +25% of the target, and stay within the price cap or
  budget. A longshot bid resting free of the budget is held to `--free-cap`
  instead, or the budget when that is more, and a lower cap replaces one
  over it at the next cycle. Otherwise it is replaced. A favorite bid is
  judged by its net as
  it rests, at its own price and size, instead of its score and the target's
  size. It stays while its price is still a candidate, its net trails the
  best bid's by no more than `1 - --keep-ratio` of it (or $0.02/day, if
  more), it beats the orders without it, the naked budget still balances at
  least 80% of it, and it is no more than 25% over the capital left. This
  keeps queue position and avoids churning orders on every small move of the
  midpoint. A longshot ask is judged by its price instead of its score. One
  priced over its target is replaced, because the bids ahead of it in the
  favorite book fill first. One priced under its target stays.
- An order the CLOB rejects, such as a post-only cross or an unfunded bid,
  backs off that market's slot for 30 seconds. Each further rejection doubles
  the wait, up to 15 minutes, and an accepted order resets it. The backoff is
  logged once per rejection. While any slot is backed off, the farmer reads
  the wallet's cash every 30 seconds. When the cash has risen, it clears every
  backoff so the slots retry at once, and a retry the CLOB rejects backs off
  again from 30 seconds.
- In live mode, Ctrl+C, SIGTERM, a `stop` command, or a crash cancels the
  farmer's orders on the managed markets before the farmer exits. Your own
  orders there keep resting. A normal `--once`
  exit leaves the orders resting. So do Ctrl+C and SIGTERM under
  `--keep-orders`, and a `stop` command that asks to keep the orders. Orders
  left that way rest unmanaged until the farmer starts again: no cooldowns,
  retirement, or fill handling, and they expire only at their good-till-date.
  The next start adopts the ones still close to their targets and replaces
  the rest.

## Positions and existing orders

The farmer reads your positions from the public data API for
`POLYMARKET_FUNDER_ADDRESS` in `.env`, once a minute. It splits each token's
holdings in two:

- The farm's inventory is the shares the farmer's own orders bought and have
  not sold. Only those shares are offered through `FAV_ASK` or `LONG_ASK`, or
  count against the capital and budget.
- The baseline is the rest: the shares you held before the farmer managed the
  market, and the shares you bought there by hand since. The farmer never
  sells them.

At startup it prints a `holding` line with your holdings, the baseline, and
the farm's share for every managed market where you have a position.

### Your fills and the farmer's

A live farmer also reads the account's trades from the CLOB, one market at
a time. A trade names the order it filled, so the farmer can tell its own
fills from yours: a fill is the farmer's when the order's id is in the
`farmer_orders` table. It asks for a market's trades without the account's
address, because the CLOB can answer `500` to that.

- Each market has a farm ledger, the `farm_fav` and `farm_long` columns of
  `markets`. A fill of a farmer bid adds its shares to the ledger, and a fill
  of a farmer ask takes them out.
- After every read the baseline is your holdings minus the ledger. It goes
  into `baseline_fav` and `baseline_long`.
- A fill of your own order moves nothing. It adds a `MANUAL_FILL` event, and
  it is never a `FILL`, so it sets no exit price, pauses no longshot bid, and
  rests no ask. A buy of yours raises the baseline once the data API shows
  the shares.
- One exception lowers the ledger. If you sell more of a token than the
  baseline of the last positions read, the rest of the sale came out of the
  farm's shares.
- The ledger counts a farmer fill when the trade is matched. If the chain
  later fails the trade, the next read takes the fill back.

A positions read asks for the trades of a market only when it needs them:

- Its holdings are not its baseline plus its ledger, so a fill may have
  moved them.
- A fill on it may still be undone by the chain.
- An earlier read needed its trades and did not get them.

So a fill, the farmer's or yours, counts at the positions read that shows
it, and a read where every market's holdings add up makes no call to the
CLOB. One read asks for at most 3 markets, the ones asked least recently
first. The rest wait for the next read, a minute later.

The CLOB shows a trade at once and the data API shows the shares some
seconds later. So a `FILL` shows when the data API shows the shares.

A market's ledger seeds with the farm's inventory as it stood: your holdings
above the saved baseline. Seeding makes no call to the CLOB.

- A market with no farmer order, neither an id in `farmer_orders` nor one
  resting, seeds at its first positions read. It counts the market's trades
  from then on, since no farmer fill can come before its first order.
- A market with a farmer order seeds once its holdings have stayed the same
  across positions reads for 5 minutes. It counts the market's trades from
  the first read of those 5 minutes on. A fill matched earlier shows in the
  holdings within that time, and a change in the holdings starts the 5
  minutes again. Until it seeds, the market is unsynced.

A market you approve again after it retired is seeded again. So is a market
whose ledger is saved without its cursor.

A market whose trades are not read at a positions read is unsynced for that
read: its trades failed or it waited for the cap. The farmer keeps quoting.
Until its trades read again, a rise in its holdings counts as yours and a
fall comes off the farm's inventory. The next good read counts the trades it
missed, each one once. A trade laid out in a way the farmer cannot read
does the same. Other markets are not affected.

Each failed read of a market's trades logs a `Warning` that names the
market. Three in a row add an `ALERT` for that market, and one more follows
every hour while they keep failing. The farmer logs `trades read again`
with the market when they return. Act on the `ALERT`: while it lasts, a
fill of a farmer bid on that market counts as your shares, so the farmer
rests no exit on it and does not count it against `--capital`.

The ledgers, the baselines, and each market's cursor (the `farmer.fills`
row of `settings`, keyed by market) are saved in one transaction. A restart
or a crash therefore counts every fill once. A market whose holdings moved
while the farmer was down is asked at the first read after a start, from
its saved cursor. A market's cursor is deleted when it retires.

The farmer also lowers a ledger that is above your holdings of the token
down to them, once no buy of that token has matched for 15 minutes. The data
API shows every buy by then, so the ledger was counting shares the farm no
longer has. It takes the larger of your holdings at the last two positions
reads, so one read that comes back empty or partial lowers nothing. The
farmer logs the market and both numbers when it does. After a start it waits
15 minutes before the first such check.

Four cases can count shares of yours as the farm's:

- A market's trades cannot be read, a farmer ask fills, and you buy the
  same token by hand before they read again. Your buy hides the sale until
  then.
- A farmer bid's fill is counted and the chain then fails the trade. The
  shares stay in the ledger until the read that shows the failure.
- A farmer ask fills whole before its id was saved, because its post timed
  out and no listing showed the order. The fill reads as a sale of yours.
- You sell more of a token by hand than your own shares while the baseline
  is still too high, because an earlier sale has not reached the data API.
  The ledger keeps the farm shares you sold until the 15-minute check
  lowers it. That is the second read that shows the lower holdings, when no
  buy of the token matched in the 15 minutes before. If you buy that token by
  hand before the check, the
  farm counts up to that many of the new shares as its own, and the check
  cannot tell.

In every other case an error leaves farm shares with you. They show as a
baseline above your own shares, and the farmer does not sell them. One such
case: you buy a token by hand and sell it again before the data API shows
the buy, and the sale reads as a sale of farm shares.

A dry run reads no trades and keeps no ledger. It takes your holdings as the
baseline the first time it sees a market, lowers the baseline when your
holdings drop below it, and treats the shares above it as the farm's. It
keeps all of that in memory only.

### Check the trade layout

Polymarket's docs show a trade your account took. They do not show a trade
that filled one of your resting orders, which is the kind every farmer fill
is. `polymarket/trades.py` assumes that such a trade lists your order in its
`maker_orders`, with your address as `maker_address`, the shares as
`matched_amount`, and the order's own `side`, `price`, and `asset_id`.

Before you run a farmer with this code live, check that on real trades:

```
python -m analysis.trades_dump --hours 72 --show 3
```

It reads the wallet key as the farmer does, places and cancels nothing,
opens `farm.db` read-only, and writes no file. It prints the trades of the
last 72 hours as the CLOB sent them, each followed by the fills read from it.
Addresses print as `ME` or `OTHER`, `owner` and `transaction_hash` are
removed, and order ids are cut short, so you can paste the output.

The layout holds when all of these are true:

- The summary says `0 trades unreadable`.
- Each `MAKER` trade shows a `maker_orders` entry with `"maker_address":
  "ME"`.
- Under a trade you recognise, such as a farmer bid that filled, the line
  `-> maker fill` has that order's side, its price, and its size in shares.
- The line `Maker fills on the farmer's orders` counts at least one fill, if
  a farmer order filled in those hours. It compares each fill's order id with
  the ids in `farmer_orders` and in the `FILL` and `CANCEL` events.

If a line says `unreadable`, a fill's size is in dollars, or no fill is on a
farmer order although the farmer filled, do not start the live farmer.
Correct `parse_trades` first. It is the only code that knows the layout.

### Restart after the update

Restart the console and the farmer. No rows are dropped.

- The console must run this code before the farmer writes its first
  `MANUAL_FILL` event, or its Activity page fails on the new event kind.
- Opening `farm.db` adds the `farm_fav` and `farm_long` columns. The first
  read of each market seeds its ledger from the farm's inventory as it is
  now, so shares the farm already holds stay the farm's. That includes any
  share of yours an earlier version counted as a farm fill. To hand such
  shares back, stop the farmer and set the market's `baseline_fav` to your
  own share count before the first start.
- An order id now stays in `farmer_orders` for 15 minutes after the order
  leaves the listing, and longer while its market's trades cannot be read
  or a fill of it can still be undone. A stop leaves the ids of the orders
  it cancelled there, and the next start removes them.

Approximation: the data API reports one average price per token, blended
across baseline and farm shares. The farmer uses that blended average as the
farm inventory's cost, for the `FAV_ASK` exit floor and the capital and budget
caps. When your earlier shares cost more or less than the farm's fills, the
exit floor is off by that difference.

In live mode the farmer manages only the orders it placed. An open order on
a managed market's tokens is the farmer's when its id is in the
`farmer_orders` table of `farm.db`, or when it expires at the second the
farmer signs that market's orders with: the end date (or its
`end_date_override`) minus `--expiry-buffer-days`. The farmer saves the id of
each order the CLOB accepts, and of each order it first recognises by that
expiration, so an order stays its own after the market's end date or the
buffer changes. It deletes an id 15 minutes after the order is no longer
listed as open, once its market's trades are read and no fill of it can be
undone.

It keeps its orders that match a slot target and cancels the rest. Every
other order on the market, such as one you placed there by hand, is yours.
The farmer never cancels or plans around it, but it still takes your
orders out of the favorite book before it prices, as it does its own. An
open order the farmer cannot read (no price or no id) is not cancelled at a
stop. It never reads or touches orders on markets it does not manage.

## Key options

| Option | Default | Meaning |
| --- | --- | --- |
| `--db` | `farm.db` in the data directory | SQLite file written by the screener. See [Where the databases live](../README.md#where-the-databases-live) |
| `--live` | off | Sign and post real orders |
| `--key-stdin` | off | Live only. Read the wallet key from one line of standard input, not from the environment or Bitwarden |
| `--once` | off | Run one cycle and exit |
| `--keep-orders` | off | Live only. Ctrl+C and SIGTERM leave the managed orders resting instead of cancelling them. A crash still cancels them. Not with `--heartbeat` |
| `--interval` | 5 | Seconds between cycles |
| `--capital` | 500 | Most USD a market's favorite bid may be, held favorite shares included at cost. The farmer rests the size at or under it that nets the most |
| `--max-lead` | 0.005 | Most the favorite bid may sit above the best bid already in the book. 0 joins it |
| `--ask-offset` | 0.01 | Favorite ask distance above the midpoint |
| `--min-capture` | 0.005 | Favorite ask and longshot ask minimum above the shares' average cost |
| `--ev-margin` | 0.02 | The favorite bid stays at or below `p_true` minus this. A market with no `p_true` has no margin |
| `--min-fav` | 0.90 | Stop quoting below this favorite midpoint |
| `--min-low-score` | 0.10 | The longshot bid never sits above the cheapest price scoring this per share |
| `--keep-ratio` | 0.8 | Keep an order that scores at least this share of its target, a favorite bid that nets, at its own price and size, at least this share of the best bid's |
| `--hurdle-rate` | 0.40 | Yearly return capital must beat; a filled share costs its price minus what it sells for, discounted at this rate over the weeks the sale takes |
| `--drop-threshold` | 0.03 | Fall in the favorite's ask, where its asks add up to three reward minimums, that starts a cooldown |
| `--drop-window` | 60 | Seconds over which that fall is measured |
| `--cooldown` | 600 | Seconds without orders after an ask drop |
| `--naked-cooldown` | 3600 | Seconds without a longshot bid after a longshot fill |
| `--free-cap` | 300 | Most USD a longshot bid in the free zone may cost where the market's naked budget is less. 0 leaves the budget alone to limit every price |
| `--expiry-buffer-days` | 7 | Retire this many days before the end date |
| `--heartbeat` | off | Live only. See the warning below |

## The heartbeat warning

`--heartbeat` posts a heartbeat to Polymarket every 5 seconds. If the
heartbeats then stop for 10 seconds, because the farmer crashed, the network
dropped, or the machine slept, Polymarket cancels **all** open orders owned by
these API credentials. That may include orders placed by your other tools.
Polymarket does not document whether the scope is the API key or the whole
account. Without `--heartbeat`, a dead farmer leaves its orders resting until
their good-till-date expiry.

This is an open risk, not a settled fact. Leave `--heartbeat` off until the
scope is confirmed:

- Polymarket's own pages describe the scope two ways. The "Manage Orders"
  page says a lapse cancels all open orders "owned by those CLOB API
  credentials". The "Send heartbeat" reference page says "for the user".
- Every process here signs in with the same API key. `connect` in
  `polymarket/client.py` derives it from the wallet key, for the farmer, the
  worker, and the scoring probe alike. So a lapse could cancel the orders a
  restore or a watch placed, and orders you placed by hand, along with the
  farmer's.
- Before anyone turns `--heartbeat` on, the farmer needs an API key of its
  own, and the scope needs a test on a second, throwaway account. The code
  has no option for a separate key yet.
- Do not test the scope on the main account. If the scope is the whole
  account, the test itself cancels every open order.

`--heartbeat` and `--keep-orders` cannot be combined, because Polymarket
cancels the orders 10 seconds after the heartbeats stop.

## Going live

1. Run a scan and approve the markets you want, with your `--p-true` and
   `--budget` for each. Pass `--follow-market` in place of `--p-true` to let a market follow
   the book.
2. Run a dry run on the same database and read the output for a few cycles.
   Check the prices, sizes, and the `holding` lines.
3. Make sure the wallet holds enough USDC. At startup the live farmer compares
   your collateral balance with the favorite bids it plans and warns if the
   balance is short.
4. Start `python -m farm.reward_farmer --live`. It checks the region it
   connects from and does not start from a place where Polymarket rejects new
   orders. It then reads the wallet key from the environment or from
   Bitwarden, and locks the vault again as soon as the key is read (see
   [Where the wallet key comes from](../README.md#where-the-wallet-key-comes-from)).
   Leave `--heartbeat` off.
5. Stop it with Ctrl+C or a `stop` command, which cancel the orders on the
   managed markets.

A live start first checks the region this machine connects from and prints
the result, as the worker does. From a place where Polymarket rejects new
orders it prints `Not started: a live farmer would place orders from here.
Start it without --live for a dry run.` and exits with status 1, before it
reads any key. A dry run checks no region.

## The farm.db contract

`farm/farm_db.py` owns the schema and every SQL statement the tools run against
`farm.db`. Opening the file migrates an older one in place: missing columns
are added with `ALTER TABLE` and missing tables are created, so opening it
twice changes nothing. The file runs in WAL mode with a 5-second busy
timeout, because the farmer and the console write at the same time.

Each column has exactly one writer process. The module docstring of
`farm/farm_db.py` lists every table with its writer and its purpose.

`farm_events` holds changes only: `PLACE`, `CANCEL`, `FILL`, `MANUAL_FILL`,
`PHASE`, `ALERT`, `REJECT`, `BACKOFF`, `RETIRE`, `START`, `STOP`, and
`SETTINGS`. At
startup the farmer deletes the events older than 30 days and the `farm_mids`
samples older than 7 days. A live farmer fetches `rewards_daily`, your reward
earnings per market per day, every 10 minutes.

The one exception to one writer per column: the live farmer retires a market
by changing `status` from `approved` to `retired` and writing a `note`, in a
single conditional `UPDATE`. A status you already changed is never
overwritten.

A `FILL` event comes from a change in the farm's inventory. Its price is the
price of the order that rested in that slot at the previous cycle, and its
`data` says so. A `MANUAL_FILL` event is a fill of your own order on a
managed market, read from the CLOB's trades by a live farmer. It carries the
trade's own price and size, and its `data` has the order id, the trade id,
and whether your order was the taker.

`scoring_pct` and `rewards_daily` come from authenticated reward endpoints
whose response fields Polymarket does not document. The farmer reads them
defensively, logs a warning when the shape does not match, and keeps
farming.
