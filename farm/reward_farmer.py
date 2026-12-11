#!/usr/bin/env python3
"""
Polymarket Liquidity-Reward Farmer

Farms Polymarket liquidity rewards on the markets a human approved with
`python -m farm.reward_screener approve`. It runs as a daemon: every few seconds it reads
the favorite's order book, works out the orders it wants resting, compares
them with the orders it has, and cancels or places the difference. By default
it is a dry run that prints what it would do; `--live` signs and posts.

Above a 0.90 midpoint Polymarket only pays for two-sided liquidity. A maker's
score is min(Q_one, Q_two), where Q_one sums favorite bids and longshot asks
and Q_two sums favorite asks and longshot bids, each order weighted by
S(v, s) = ((v - s) / v)^2 at distance s from the midpoint inside the max
spread v. Score is sampled once a minute and the pool is paid daily. So the
farmer rests on both sides, in four slots per market:

  FAV_BID   favorite BUY, Q_one, uses cash. A fill holds capital until
            FAV_ASK sells it, which takes weeks and longer the more shares
            are held, or until the market resolves first. So it costs the
            price less, discounted at the hurdle rate over that hold, what
            the share sells for: the ask the fill would leave resting, never
            credited over p_true, and p_true for what is unsold at
            resolution (farm/fill_cost.py has the measurements). The bid rests at
            the price in the band, and the size at or under the market's
            capital, whose rewards net of expected fills (from the market's
            fill history, shrunk toward the last scan's cross-market prior)
            are highest, never above p_true minus a margin, and only when
            that net beats the orders without it. A bid with more than
            reward_screener.DEPTH_FREE_SHARES bid above it is charged no
            fills, so it rests at all of the capital left. Until the
            market's history is read it does not rest at all. p_true is
            the operator's view of the favorite, or none: a market without
            one follows the book, and its p_true each cycle is the midpoint
            of the book without our orders, with no margin under it
            (FarmMarket.worth, ev_cap). A one-sided book rests it no bid.
  LONG_ASK  longshot SELL, Q_one, covered by longshot shares. Sells off
            longshot inventory from an unwanted fill, at the mirror of the
            favorite bid so it scores the same, and never under its average
            cost plus --min-capture: it sells for a profit or waits.
  FAV_ASK   favorite SELL, Q_two, covered by favorite shares. Exits favorite
            inventory above its average cost and frees the capital again.
  LONG_BID  longshot BUY, Q_two, naked. It exists only to make Q_one count.
            A fill of it at price q sells the favorite at 1 - q, so its
            zones go by the annual return that gives a favorite buyer who
            holds to the end date (reward_screener.fill_return). Under
            FREE_RETURN almost no buyer takes it, and the bid is sized to
            cover the rest of Q_one up to --free-cap USD, or the market's
            naked_budget_usd when that is more, so long as a share costs at
            most FREE_MAX_COST for each unit of its score. It takes the
            cheapest such price, 0.1c on most markets, unless a cheaper
            price covers within the budget. A sweep fills it all the same,
            so where covering there costs over the cap a dearer free price
            that covers for less takes its place, and with none the bid
            rests the cap and the favorite bid shrinks. From FREE_RETURN up
            it takes the cheapest price whose covering size fits the
            budget, less longshot shares held, and never one above the
            cheapest price scoring --min-low-score. Over MAX_RETURN it does
            not rest at all: such a bid is one convergence fills. Once a
            longshot bid has filled, the budget less the shares held limits
            every price until LONG_ASK has sold them. And a price is free
            of the budget only once it has passed its test on every cycle
            for FREE_DWELL_S: a midpoint that flickers across the test would
            flip the plan, and the favorite bid's size with it, as often as
            it crossed.

Q_two comes from the covered FAV_ASK first and only the remainder from the
naked LONG_BID. When the budget leaves the LONG_BID short of Q_one, the
favorite bid shrinks to match: score on one side beyond the other earns
nothing and only ties up capital.

The farmer never buys at market. Every order is post-only, so any fill is a
maker fill that captures spread, and every order is GTD, expiring at the
market's end date minus the expiry buffer (7 days), when the market retires.

Each market has a lifecycle, advanced every cycle by `step_state`:

  QUOTING      orders rest as planned.
  COOLDOWN     the favorite's ask, read where its asks add up to three reward
               minimums, fell fast; quotes come down for a while, because
               sellers repricing the favorite down is how a bid gets
               filled right before the news arrives. A bid leaving never
               cools down: it looks the same cancelled or sold into, and the
               plan just follows the bids that remain.
  BELOW_RANGE  the midpoint fell under --min-fav, where the strategy does not
               apply; it resumes a little above the threshold.
  SOLE_BID     on a market a human opted in (markets.sole_bid) with a p_true
               of their own, no other bid
               supports a favorite bid: the midpoint without our orders is
               under --min-fav, or no price within --max-lead of the best
               other bid rests a favorite bid a longshot bid can balance
               (supported). Instead of going BELOW_RANGE or resting no
               favorite bid, the market rests sole_bid_target's orders: the
               favorite bid just above the lowest price that keeps the
               longshot bid scoring, and the longshot bid as it rests, or
               higher, up to SOLE_BID_FREE_RETURN a year, when the favorite
               bid cannot rest its full lead around it.
               With no other maker scoring, that earns the whole pool. It lasts
               until the other bids have supported a favorite bid again for
               five minutes without a break, an ask drop cools the market
               down, or the orders cannot rest.
  PAUSED      a human paused the market (markets.paused). It leaves the
               moment the flag clears and goes through the checks above.
               When resuming would quote, the orders it would place are
               published to farm_state as a preview and never sent.
  UNREWARDED   the total reward listing pays the market under MIN_POOL a day,
               or not at all; its own market record keeps showing the old
               rate after rewards end.
               Checked before the pause. When rewards return it goes through
               the pause and the checks above.
  RETIRED      market closed or not accepting orders, no longer approved, or
               the expiry buffer reached. Terminal, and checked before the
               rewards and the pause. A market a human approves again
               after the farmer saw it unapproved starts over from QUOTING
               with fresh runtime state, through the same checks.

Every state but QUOTING and SOLE_BID wants no bids, so the same reconcile step that
maintains quotes also cancels them. COOLDOWN, BELOW_RANGE and UNREWARDED leave
the two exits resting, priced as in any plan: they only sell inventory, at or
over its exit floor. PAUSED and RETIRED take down every order. Separately, a longshot fill (longshot
shares went up) pauses the naked LONG_BID for --naked-cooldown seconds, and
with it the favorite bid it was balancing; markets.naked_paused does the same
for as long as a human leaves it set.

farm.db is the control surface (see farm/farm_db.py). Every cycle the farmer
re-reads the approved markets with their pause flags and capital, the
settings that override its command-line config, and any stop command, so a
change in the console takes effect within one interval. It publishes what it
is doing to farm_state, farmer_status, farm_events, and (one sample per market
per minute) farm_mids, in dry run and live alike; only live mode writes to
markets (retirement, baselines). Each quoting market's favorite book goes to
farm_books.db beside farm.db every five minutes, on a thread of its own (see
farm/farm_books.py).

The farmer acts only on the orders it placed. A listed order on a managed
market's tokens is the farmer's when its id is in farm.db's farmer_orders or
it expires at the second the farmer signs that market's orders with
(expires_at); every other order there is the user's own. The user's orders
are still taken out of the favorite book before it is priced, as the
farmer's are, and counted in the published book's `ours`, but the farmer
never plans around or cancels them.
Each accepted post saves its id, and each listing saves the id of an order
it recognised by expiration alone, so an order stays the farmer's after its
market's expires_at moves. An id a listing no longer shows stays on record
for UNLISTED_GRACE_S, while its market's trades are behind, and while a fill
of it may still fail.

Stopping cancels the farmer's live orders on the managed markets, whether by
a stop command, Ctrl+C, SIGTERM, or a crash; only a finished --once run
leaves them resting. A stop command asking to keep orders, or Ctrl+C and
SIGTERM under --keep-orders, leaves them resting too. Until the next start they are
unmanaged: no cooldowns, retirement, or fill handling. The next start adopts
the ones still close to target and replaces the rest; a market no longer
approved by then is not managed, and its orders rest until they expire.
--heartbeat cannot keep orders: Polymarket cancels them 10s after the
heartbeats stop.

The farmer never sells shares its own orders did not buy. A dry run has no
trades to read: the first time it sees a market it takes the holdings as the
baseline, lowers the baseline whenever the holdings drop below it, and farms
the shares above it. A live farmer keeps a farm ledger for each market: the
shares that fills of its own orders bought and have not sold. It reads a
market's fills from the CLOB's trade listing of that market, asked without
the account's address (polymarket/trades.py), and tells its own from the
user's by the order ids in farmer_orders. The baseline is then the holdings
the ledger does not explain, and the farm's inventory is the holdings above
the baseline, so a share the user bought by hand on a managed market is
never the farm's. Such a fill is logged as a MANUAL_FILL. A manual buy moves
no fill event, fill mid or pause; a manual sale shows as a farm ASK fill only
where it took farm shares, or while its trades are unread.

A positions read asks the trades only of the markets that need them
(trades_to_ask): one whose holdings are not its baseline plus its ledger,
one with a fill the chain may still undo, and one whose trades an earlier
read needed and did not read (behind). So a fill counts at the positions
read that shows it, and a read whose holdings all add up makes no call. At
most MAX_TRADE_ASKS markets are asked a read, the ones asked least lately
first; the rest wait a read. A market whose trades are not read, failed or
waiting, is unsynced for that read: a rise in its holdings stays the user's
until a fill explains it, and a fall comes off the farm. A market's ledger
seeds with the farm's inventory under the dry run's rule, without a call
(seed_from): at once, counting its trades from then, when it has no farmer
order on record or resting; else once its holdings have held still for
SEED_STILL_S, counting from the first read of that span. Until then it is
unsynced. The ledgers, the baselines and
each market's cursor (the settings row farmer.fills) are saved together, so
a restart counts every fill once, and holdings that moved while the farmer
was down get their market asked from its cursor. A fill of the user's that
sold farm shares can be missed while the positions lag the trades, so once
a token has had no buy for QUIET_S a ledger above its holdings at two
positions reads in a row is lowered to them. A market whose trades fail
UNREAD_ALERT_READS asks in a row alerts, and then at most once an hour. One
approximation remains: the data API reports one average price per token,
blended across baseline and farm shares, and the farmer uses it as the farm
inventory's cost for the exit floor and the capital and budget caps.

A place the CLOB rejects (a post-only cross, an unfunded bid) backs off that
market's slot for 30 seconds, doubling on each further rejection up to 15
minutes, and resets on the next accepted place.

Reconciling keeps an existing order when it is still close enough to target
(same price grid, most of the target score, size within -20%/+25%) instead of
replacing it on every wiggle of the midpoint. A favorite bid is held to most
of the best bid's net instead of the score, valued as it rests at its own
price and size, and the orders that balance it are planned around the bid
that stays rather than the target. A longshot bid is kept while it covers
keep_ratio of the score it balances, up to twice it where the naked budget
limits it above the lowest tick, and up to five times it anywhere while the
shares beyond the need cost $25 or less,
at a price no higher than target or within two ticks of the min-score price,
not once its price has come to offer more than MAX_RETURN a year, and not
while it costs over --free-cap and the naked budget both, free or not. A
favorite ask more than two ticks under its target is replaced although it
scores more, so it follows a target that rises. A longshot ask priced over
its target is replaced at once, and one priced under it always stays: its
fills are wanted, and the bids priced ahead of it in the favorite book fill
first. Replacing an order loses its queue
position, costs two API calls, and scores nothing for the ~30 seconds before
Polymarket starts scoring the new order, so this hysteresis matters.

Planning, reconciling, and the lifecycle are pure functions; the daemon around
them only fetches, executes, and logs.

Usage:
  python -m farm.reward_farmer                      # dry run, forever
  python -m farm.reward_farmer --db scratch.db --once
  python -m farm.reward_farmer --live               # sign and post real orders
  python -m farm.reward_farmer --live --keep-orders # Ctrl+C leaves orders resting
  python -m farm.reward_farmer --live --key-stdin   # the wallet key is piped in

A live run first checks where it connects from, as polymarket.region
describes, and does not start from a place whose new orders Polymarket
rejects. It then reads the wallet key from the environment or the Bitwarden
vault, as polymarket.keys describes, and asks for the vault's master password
when the vault is locked. --key-stdin reads the key itself from one line of
standard input instead, for a machine with no vault.

--db defaults to farm.db in the data directory (see data_dir.py): the
directory POLYMARKET_DATA_DIR names, or the repo directory.
"""

import argparse
import getpass
import json
import math
import os
import signal
import sqlite3
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from enum import Enum
from types import MappingProxyType
from typing import NamedTuple, Optional

import httpx
from dotenv import load_dotenv

import data_dir
from farm import farm_books, farm_db, fill_cost
from farm.exit_value import TAPE_ROWS_FARMER, tape_from_json, tape_to_json
from farm.farm_db import EventKind, FillCursor, stamp
from py_clob_client_v2.clob_types import (
    AssetType,
    BalanceAllowanceParams,
    OrderType,
    PartialCreateOrderOptions,
    PostOrdersV2Args,
)

from farm.reward_screener import (
    DEFAULT_FREE_CAP,
    TWO_SIDED_ABOVE,
    Outlook,
    QuoteValue,
    Read,
    Skip,
    Zones,
    _make_output_safe,
    adjust_levels,
    adjusted_mid,
    best_price,
    created_mid,
    fav_bid_candidates,
    fav_ceiling,
    fetch_gamma,
    fetch_levels,
    fetch_read,
    fetch_total_rates,
    fill_return,
    floor_to_tick,
    free_zone_open,
    load_prior,
    longshot_bid,
    over_max_return,
    q_min,
    resolution_signal,
    round_size_down,
    score,
    sized_without_budget,
    price_offering,
    tick_decimals,
    value_quote,
)
from polymarket import exchange, region
from polymarket.books import Levels
from polymarket.gamma import GAMMA_REQUEST_LIMIT, request_markets
from polymarket.hosts import DATA_API_HOST
from polymarket.http import RATE_LIMIT_RETRIES, chunks, get_pages
from polymarket.orders import Side
from polymarket.parse import as_float, parse_time
from polymarket.trades import FillState, UnreadableTrade, fetch_fills

BUY, SELL = "BUY", "SELL"

# A BELOW_RANGE market resumes this far above --min-fav, so a midpoint
# hovering at the threshold does not flap the quotes on and off.
RESUME_MARGIN = 0.005

# A sole bid (sole_bid_target) rests this many ticks above the lowest price
# that keeps the longshot bid scoring. At that price itself the longshot
# share scores next to nothing, and one tick off the ask would end it.
SOLE_BID_LEAD_TICKS = 2
# A sole bid ends once the other makers' bids have supported a favorite bid
# for this long without a break (support_held). Support that returns on a
# thin book leaves again within 5 minutes nine times in ten (1,056 spells,
# 2026-10-09 to 12), and each round trip replaces both bids, which score
# nothing for ~30 seconds each time. Holding on costs only a lower share.
SOLE_BID_EXIT_S = 300
# Where a sole-bid plan may rest its longshot bid above the lowest tick: a
# fill offers the favorite buyer under this a year. Wider than FREE_RETURN,
# which also frees a bid of the naked budget: here naked_room always caps it.
SOLE_BID_FREE_RETURN = 0.07
# A favorite bid resting up to this far above that target stays the sole
# bid. The target moves a tick for each tick of the ask, and a replacement
# scores nothing for ~30 seconds with no other maker scoring.
SOLE_BID_KEEP_ABOVE = 0.01

# The fractions of the capital left that a favorite bid is planned at.
SIZE_LADDER = (1.0, 0.75, 0.5, 0.25, 0.125)

# An order whose size left this band around the target gets replaced.
KEEP_SIZE_RANGE = (0.8, 1.25)

# A longshot bid above its market's lowest tick covering more than this multiple
# of the score it balances gets replaced, so a kept bid cannot ratchet up to
# the whole naked budget where a fill costs real money. At the lowest tick it
# stays: at 0.1c the extra cover costs cents, and on a 1c tick one tick of
# mid moves the cover by more than this multiple. A bid free of the budget
# stays too while it costs at most the free cap, or the budget if more: it
# cost at most FREE_MAX_COST a unit of the score it was sized for, and a
# smaller one in its place would save part of that for 30 seconds unscored.
# Near the band edge, where the dearer free prices sit, a tick of mid moves
# the cover by a third to a half, so such a bid would be replaced often.
# Over the cap it goes whatever it covers: a sweep fills a free bid too, and
# the cap is the most the operator will lose to one.
LONG_COVER_MAX = 2.0
# Those two exemptions hold while the midpoint swings a tick or so. A bid sized
# near the band edge, where a share scores almost nothing, covers 10 to 75
# times the need once the favorite midpoint rises: live, 93 bids rested $2,837
# over their plans, and a 0.1c bid of $219 balanced what $8 would. Score is
# min(Q_one, Q_two), so the excess earns nothing and all of it fills in a
# sweep. Any longshot bid covering more than LONG_COVER_FAR times the need is
# replaced, at any tick and free or not, once the shares beyond the need cost
# more than FAR_COVER_MIN_USD: under that, the 30 seconds a replacement scores
# nothing are worth more than the shares.
LONG_COVER_FAR = 5.0
FAR_COVER_MIN_USD = 25.0

# How long a price must have passed its test for the free zone, on every
# cycle, before the naked budget leaves a bid there alone (steady_mid). One
# cycle that fails puts the price back under the budget at once. Live, a
# 107-share bid coming and going moved what one market's 0.1c share scored
# between 0.0008 and 0.0053 every few cycles, and its favorite bid flipped
# between all and a quarter of its capital 17 times in seven minutes.
FREE_DWELL_S = 600

# farm_mids samples further apart than this, or a last one older than this at
# start, do not vouch for the midpoint in between. They are due every
# MID_SAMPLE_S.
FREE_SEED_GAP_S = 180

# A longshot bid priced over target stays while it is within this many ticks
# of the cheapest price scoring min_low_score, which moves a tick with each
# tick of mid: the cheapest covering price swings with a two-tick wobble.
LONG_PRICE_SLACK_TICKS = 2

# A favorite ask priced under target stays while it is within this many
# ticks of it: the target moves a tick with each tick of mid, and a cheaper
# ask out-scores it, so score alone never lifts an ask to a dearer target.
ASK_PRICE_SLACK_TICKS = 2

# The CLOB lists some orders one size step (0.01 share) under the size placed,
# so a cover check exact to the share would replace them every cycle.
SIZE_STEP = 0.01

# The smallest order the CLOB takes. An exit rests down to this size, under
# the reward minimum too, so a partial fill never strands what it leaves.
ORDER_MIN_SHARES = 5.0

# A resting favorite bid stays while its net trails the best bid's by no
# more than this, in $/day, or (1 - keep_ratio) of the best net if larger.
NET_KEEP_SLACK_USD = 0.02

# An ask drop is measured where the asks add up to this many reward minimums.
DROP_DEPTH = 3

POSITIONS_S = 60
MARKET_INFO_S = 300
MARKET_INFO_RETRY_S = 60
MARKET_INFO_TICK_S = 5
HISTORY_S = 3600
HISTORY_RETRY_S = 120
HISTORY_TICK_S = 15
# A restart takes a stored buy tape up to this old: past HISTORY_S, because a
# market is due the moment its hour is up and the reader, one market at a
# time, can be minutes behind.
TAPE_SEED_S = HISTORY_S + 600
RESOLUTION_S = 60
TOTAL_RATES_S = 300
REWARDS_S = 600
CASH_S = 30
PRUNE_S = 600
MID_SAMPLE_S = 60
# farm_mids read back this far for the mid before a fill.
FILL_MID_LOOKBACK_S = 600
# A fill still unsettled after this long no longer holds the trades cursor
# back. The chain settles or fails a match within minutes.
SETTLE_MAX_S = 3600
# A token no buy has matched on for this long has every buy in its positions,
# so a ledger above the holdings counts shares the farm does not have
# (healed_ledger).
QUIET_S = 900
UNLISTED_GRACE_S = QUIET_S
MAX_TRADE_ASKS = 3
# A market with a farmer order seeds its ledger once its holdings have held
# still this long; the positions show a fill well within it (seed_from).
SEED_STILL_S = 300
UNREAD_ALERT_READS = 3
UNREAD_ALERT_S = 3600
HEARTBEAT_S = 5
# Stopping waits this long for the book recorder to write its last batch.
BOOKS_JOIN_S = 10

# A rejected place waits this long before the slot tries again, doubling on
# each further rejection up to the cap.
BACKOFF_START_S = 30
BACKOFF_MAX_S = 900

# Most orders the CLOB accepts in one batch POST.
POST_BATCH_LIMIT = 15
POSITIONS_PAGE = 500


def log(message):
    stamp = datetime.now().strftime("%H:%M:%S")
    print(f"[{stamp}] {message}", flush=True)


def cents(price, tick):
    return f"{price * 100:.{max(1, tick_decimals(tick) - 2)}f}c"


def signed_usd(value):
    return f"-${-value:.2f}" if value < 0 else f"${value:.2f}"


# ---------------------------------------------------------------------------
# Domain types
# ---------------------------------------------------------------------------

class Role(Enum):
    FAV = "favorite"
    LONG = "longshot"


class QSide(Enum):
    ONE = "Q_one"
    TWO = "Q_two"


class Slot(Enum):
    """The four orders a market can rest: (token role, side, score side)."""

    FAV_BID = (Role.FAV, BUY, QSide.ONE)
    LONG_ASK = (Role.LONG, SELL, QSide.ONE)
    FAV_ASK = (Role.FAV, SELL, QSide.TWO)
    LONG_BID = (Role.LONG, BUY, QSide.TWO)

    @property
    def role(self):
        return self.value[0]

    @property
    def side(self):
        return self.value[1]

    @property
    def q_side(self):
        return self.value[2]


SLOT_BY_ROLE_SIDE = {(slot.role, slot.side): slot for slot in Slot}


class FarmMarket(NamedTuple):
    condition_id: str
    slug: str
    question: str
    end_date: datetime
    neg_risk: bool
    tick: float
    fav_token_id: str
    fav_outcome: str
    rate_per_day: float
    v: float
    min_size: float
    long_token_id: str
    # The operator's view of the favorite, or None: the market follows the book.
    p_true: Optional[float]
    naked_budget_usd: float
    expires_at: datetime
    capital: float
    # What decides where the longshot bid may rest (reward_screener.Zones): an
    # observation, not a term. years_left is read with the terms each cycle.
    # steady_mid is the farmer's own, set each cycle from its watch of the
    # midpoint (Managed.mid_watch), and None without that evidence.
    zones: Zones
    paused: bool = False
    naked_paused: bool = False
    sole_bid: bool = False
    # The adjusted midpoint of this cycle's book without our orders, set by
    # with_book_mid; None before a book is read and in a one-sided book.
    book_mid: Optional[float] = None
    # Whether the market's outcomes are named by position id (exchange.by_position).
    by_position: bool = False

    @property
    def worth(self):
        """What a favorite share is worth to the plan: the operator's p_true,
        else this cycle's book midpoint, else None, and then no favorite bid
        rests."""
        return self.book_mid if self.p_true is None else self.p_true

    def token(self, role):
        return self.fav_token_id if role is Role.FAV else self.long_token_id

    def role_of(self, token_id):
        return {self.fav_token_id: Role.FAV, self.long_token_id: Role.LONG}.get(token_id)

    @property
    def label(self):
        return self.slug or self.question[:50]


class Position(NamedTuple):
    fav_shares: float = 0.0
    fav_avg: float = 0.0
    long_shares: float = 0.0
    long_avg: float = 0.0


class Intent(NamedTuple):
    slot: Slot
    token_id: str
    side: str
    price: float
    size: float
    score: float


class LiveOrder(NamedTuple):
    id: str
    slot: Slot
    token_id: str
    side: str
    price: float
    size_remaining: float


class Listed(NamedTuple):
    """One market's open orders on the account: the farmer's and the user's."""
    farmer: list
    manual: list

    @property
    def account(self):
        return self.farmer + self.manual


NOTHING_RESTING = MappingProxyType({})


class FavChoice(NamedTuple):
    """How the favorite bid was priced. best is the QuoteValue of the bid
    chosen, or None with the reason there is none. resting maps the id of
    each favorite bid resting to the QuoteValue of the orders planned around
    it as it rests, at its own price and size; a bid no plan can rest, off
    the candidate prices or with nothing to balance it, has no entry.
    baseline_per_day is what the plan with no favorite bid earns."""

    best: Optional[QuoteValue] = None
    resting: MappingProxyType = NOTHING_RESTING
    baseline_per_day: float = 0.0
    reason: str = ""


class Target(NamedTuple):
    """The orders wanted, and the midpoint they were scored against.

    mid is the size-adjusted midpoint after our own quotes join the book, or
    None when the book is one-sided and nothing can be planned. sole_kept is
    None in every plan but sole_bid_target's, which names there the resting
    bids it was planned around: those stay and every other bid is replaced.
    """

    mid: Optional[float]
    intents: list
    fav: FavChoice = FavChoice()
    sole_kept: Optional[frozenset] = None


class Cancel(NamedTuple):
    order_ids: tuple


class Place(NamedTuple):
    intent: Intent


class Baseline(NamedTuple):
    """The wallet's shares that are not the farm's; it never sells them."""

    fav: float
    long: float


class FarmLedger(NamedTuple):
    """Shares the farmer's own orders bought and have not sold. A fill of an
    order in farmer_orders moves it; the user's sale past the baseline
    (moved_ledger) and a quiet token's holdings (healed_ledger) can only
    lower it."""

    fav: float
    long: float


class LastBuy(NamedTuple):
    """When the latest buy of each token matched, the farmer's or the user's.
    Before one is read it is when this run began managing the market: an
    earlier buy may not be in the positions yet."""

    fav: datetime
    long: datetime


class Unread(NamedTuple):
    """One market's asks in a row for its trades that read none, and when
    they last alerted."""

    reads: int = 0
    alerted_at: Optional[datetime] = None


class MarketTrades(NamedTuple):
    condition_id: str
    held: Position
    baseline: Optional[Baseline]
    ledger: Optional[FarmLedger]
    cursor: Optional[FillCursor]
    asked_at: Optional[datetime]


class FillRead(NamedTuple):
    """One market's good trades read: its fills not yet counted, split by
    whose order filled, and the cursor that has counted them. A fill among
    them that failed takes back its earlier count."""

    mine: list
    yours: list
    cursor: FillCursor


class Unlisted(NamedTuple):
    """The market of a farmer order id on record that the listing no longer
    shows, and since when."""

    condition_id: str
    since: datetime


class Backoff(NamedTuple):
    until: datetime
    delay_s: float
    attempts: int = 1


class Phase(Enum):
    QUOTING = "QUOTING"
    COOLDOWN = "COOLDOWN"
    BELOW_RANGE = "BELOW_RANGE"
    SOLE_BID = "SOLE_BID"
    PAUSED = "PAUSED"
    UNREWARDED = "UNREWARDED"
    RETIRED = "RETIRED"


# The phases that take the bids down and leave the exits resting: a sale of
# inventory at or over its exit floor buys nothing and frees its capital,
# whatever stopped the quoting. A pause and a retirement take down every order.
EXITS_REST = (Phase.COOLDOWN, Phase.BELOW_RANGE, Phase.UNREWARDED)


class State(NamedTuple):
    phase: Phase
    until: Optional[datetime] = None
    reason: str = ""

    def __str__(self):
        detail = self.reason
        if self.until is not None:
            detail += f" until {self.until.astimezone():%H:%M:%S}"
        return f"{self.phase.value} ({detail.strip()})" if detail else self.phase.value


class Observation(NamedTuple):
    """What step_state and naked_allowed see of a market in one cycle.

    mid is the adjusted midpoint and ask is the price at which the asks add
    up to DROP_DEPTH reward minimums, both in the book without our orders;
    recent_asks holds (time, ask) from earlier cycles. paused and naked_paused
    are the human's flags on the market row; naked_cooldown_until is set by
    the farmer after a longshot fill. sole_bid says the market opted in, no
    other bid supports a favorite bid, and sole_bid_target has orders to rest.
    """

    mid: Optional[float]
    ask: Optional[float]
    recent_asks: tuple
    rewards_active: bool
    accepting_orders: bool
    closed: bool
    approved: bool
    expires_at: datetime
    paused: bool = False
    naked_paused: bool = False
    naked_cooldown_until: Optional[datetime] = None
    resolution: Optional[str] = None
    sole_bid: bool = False


class MarketInfo(NamedTuple):
    """Gamma's market record: tokens, reward terms, and trading status."""

    token_ids: tuple
    v: float
    min_size: float
    tick: float
    neg_risk: bool
    accepting_orders: bool
    closed: bool
    by_position: bool


class FarmConfig(NamedTuple):
    capital: float
    max_lead: float
    ask_offset: float
    min_capture: float
    ev_margin: float
    min_fav: float
    min_low_score: float
    keep_ratio: float
    drop_threshold: float
    drop_window_s: float
    cooldown_s: float
    naked_cooldown_s: float
    free_cap_usd: float
    expiry_buffer_days: float
    hurdle_rate: float


# ---------------------------------------------------------------------------
# Planning (pure)
# ---------------------------------------------------------------------------

def ceil_to_tick(price, tick):
    return round(math.ceil(round(price / tick, 6)) * tick, tick_decimals(tick))


def on_tick(price, tick):
    return abs(price / tick - round(price / tick)) < 1e-6


def order_score(slot, price, mid, v):
    """Per-share score of an order in `slot` at `price`, given the favorite mid."""
    token_mid = mid if slot.role is Role.FAV else 1 - mid
    distance = token_mid - price if slot.side == BUY else price - token_mid
    return score(v, distance)


def sized_score(slot, price, size, mid, fm):
    """Per-share score of an order of `size` shares: order_score, or nothing
    under the reward minimum, where Polymarket scores no order."""
    return order_score(slot, price, mid, fm.v) if size >= fm.min_size else 0.0


def ev_cap(fm, cfg):
    """Highest favorite bid the market's worth allows, or None without one.

    Under an operator's p_true it keeps the EV margin, a buffer on a view. A
    market following the book is capped at its midpoint itself: the fill
    model charges what a fill there costs."""
    if fm.p_true is not None:
        return floor_to_tick(fm.p_true - cfg.ev_margin, fm.tick)
    return None if fm.book_mid is None else floor_to_tick(fm.book_mid, fm.tick)


def with_book_mid(fm, book):
    """fm with book_mid read from this cycle's favorite book without our orders."""
    return fm._replace(book_mid=adjusted_mid(book.bids, book.asks, fm.min_size))


def exit_floor(position, fm, cfg):
    """Lowest price a FAV_ASK may sell at: average cost plus the capture."""
    return ceil_to_tick(position.fav_avg + cfg.min_capture, fm.tick)


def long_exit_floor(position, fm, cfg):
    """Lowest price a LONG_ASK may sell at: average cost plus the capture."""
    return ceil_to_tick(position.long_avg + cfg.min_capture, fm.tick)


def capital_room(fm, position):
    """USD of favorite bid the capital still allows after favorite shares held, at cost."""
    return max(0.0, fm.capital - position.fav_shares * position.fav_avg)


def naked_room(fm, position):
    """USD of longshot bid the budget still allows after longshot shares held,
    at cost. A bid sized without the budget (free_of_budget) may cost up to
    the farmer's free_cap_usd instead, when that is more."""
    return max(0.0, fm.naked_budget_usd - position.long_shares * position.long_avg)


class MidWatch(NamedTuple):
    """A market's midpoint, in the book without our orders, over the dwell:
    since when every cycle has had one, and the (time, midpoint) of each
    cycle of the last FREE_DWELL_S."""

    since: datetime
    mids: tuple


def watch_mid(watch, book_mid, at):
    """The watch after a cycle at `at` whose book without our orders has the
    midpoint book_mid. A one-sided book has none and ends the watch."""
    if book_mid is None:
        return None
    if watch is None:
        return MidWatch(at, ((at, book_mid),))
    kept = tuple((t, mid) for t, mid in watch.mids if (at - t).total_seconds() <= FREE_DWELL_S)
    return watch._replace(mids=kept + ((at, book_mid),))


def steady_mid(watch, now):
    """The lowest midpoint of the last FREE_DWELL_S, or None unless the
    midpoint has been watched that long. A price is free of the naked budget
    only if it passes its test there too (sized_without_budget). A longshot
    share scores least against the lowest favorite midpoint, so the test has
    then passed on every cycle of the dwell, and one cycle that fails it
    counts at once and for the whole dwell after.

    The midpoint is the book's without our orders, the one the lifecycle
    watches. A favorite bid of ours only lifts the midpoint a plan scores
    against, so a share scores no less in the plan than here. A favorite ask
    of ours under the book's can lower it, and the plan's own test then
    holds the price to the budget."""
    if watch is None or (now - watch.since).total_seconds() < FREE_DWELL_S:
        return None
    return min((mid for t, mid in watch.mids if (now - t).total_seconds() <= FREE_DWELL_S),
               default=None)


def seeded_watch(samples, now):
    """The watch at start, from the market's farm_mids samples: (time, book
    midpoint), oldest first. A gap over FREE_SEED_GAP_S between samples
    starts the watch again, and a last sample older than that is no evidence
    at all, so a market the farmer has not watched starts with its free zone
    closed."""
    watch = last = None
    for at, book_mid in samples:
        if last is not None and (at - last).total_seconds() > FREE_SEED_GAP_S:
            watch = None
        watch, last = watch_mid(watch, book_mid, at), at
    if last is None or (now - last).total_seconds() > FREE_SEED_GAP_S:
        return None
    return watch


def long_zones(fm, position):
    """The zones this market's longshot bid is planned and kept by: fm.zones,
    with the free zone closed while longshot shares rest an exit
    (free_zone_open)."""
    if free_zone_open(position.long_shares, fm.min_size):
        return fm.zones
    return fm.zones._replace(steady_mid=None)


def free_of_budget(price, mid, fm, position):
    """Whether the naked budget leaves a longshot bid of this market at price
    alone this cycle, scored against the favorite midpoint mid
    (sized_without_budget). The one test the plan, the keep rule and the
    console's figures share."""
    return sized_without_budget(price, order_score(Slot.LONG_BID, price, mid, fm.v), fm.v,
                                long_zones(fm, position))


def mirror(price, tick):
    """The longshot price equivalent to a favorite price, and vice versa."""
    return round(1 - price, tick_decimals(tick))


def plan_long_ask_price(fm, levels, fav_price, position, cfg):
    """Longshot ask at the mirror of the favorite bid, or of the highest one allowed
    when there is none; None when the book leaves no favorite bid to mirror. With no
    favorite bid the exit takes the most fill-prone price: its fills are wanted.
    Never under long_exit_floor: a dearer longshot ask is a lower bid in the
    favorite book, so the floor cannot make it cross."""
    if fav_price is None:
        fav_price = fav_ceiling(levels, fm.tick, fm.min_size, cfg.max_lead)
    if fav_price is None:
        return None
    return max(mirror(fav_price, fm.tick), long_exit_floor(position, fm, cfg))


def plan_fav_ask_price(fm, levels, book_mid, position, cfg, fill_mid=None):
    """Favorite ask above both the midpoint and our cost, or None if it would cross.

    The midpoint is the one before the fill the inventory came from when that
    is higher. fill_cost.SOLD is the share of a fill this ask sold, so a
    change to the rule here calls for a new measurement there.
    """
    tick = fm.tick
    anchor = max(book_mid, fill_mid or 0.0)
    price = max(
        ceil_to_tick(anchor + max(cfg.ask_offset, tick), tick),
        exit_floor(position, fm, cfg),
    )
    best_bid = levels.bids[0][0] if levels.bids else None
    if best_bid is not None:
        price = max(price, ceil_to_tick(best_bid + tick, tick))
    price = min(price, round(1 - tick, tick_decimals(tick)))
    if best_bid is not None and price <= best_bid + 1e-9:
        return None
    return price


def quotes_at(fm, levels, position, cfg, naked_allowed, fav_price, fav_size=None,
              fill_mid=None):
    """The orders this market would rest with its favorite bid at fav_price, or
    with no favorite bid when fav_price is None, scored against the mid they create.
    The favorite ask prices off fill_mid per plan_fav_ask_price.

    `levels` is the favorite book without our own resting orders. The bid
    starts at fav_size, or at all of capital_room without one. Sizes are
    balanced so Q_two covers Q_one: covered FAV_ASK first, then the naked
    LONG_BID, at the cheapest free price that covers the rest within
    cfg.free_cap_usd, or else at the cheapest price that covers the rest
    within the budget, no higher than the min_low_score price
    (longshot_bid), then the favorite bid
    shrinks to whatever Q_two reached. While longshot shares rest an exit the
    budget limits every price (long_zones), so a filled bid cannot grow the
    next one. No LONG_BID rests at a price offering over MAX_RETURN a year
    (fm.zones): when the prices under it cannot cover, the favorite bid
    shrinks or goes the same way.
    The LONG_BID is re-derived when the favorite bid is dropped, because the
    cheapest covering price depends on what it must cover. A bid that ends
    below the reward minimum size is dropped, because an order that does not
    score is risk without reward; the two asks are exits and stay regardless,
    down to ORDER_MIN_SHARES, scoring nothing under the reward minimum.
    """
    book_mid = adjusted_mid(levels.bids, levels.asks, fm.min_size)
    if book_mid is None:
        return Target(None, [])
    tick, v = fm.tick, fm.v

    fav_bid = None
    if fav_price is not None and fav_size is None:
        fav_size = round_size_down(capital_room(fm, position) / fav_price)
    if fav_price is not None:
        fav_bid = fav_price, fav_size
    long_ask = fav_ask = None
    if position.long_shares >= ORDER_MIN_SHARES:
        long_ask = plan_long_ask_price(fm, levels, fav_price, position, cfg)
    if position.fav_shares >= ORDER_MIN_SHARES:
        fav_ask = plan_fav_ask_price(fm, levels, book_mid, position, cfg, fill_mid)

    our_bids = [(fav_bid[0], fav_bid[1])] if fav_bid and fav_bid[1] > 0 else []
    if long_ask is not None:
        our_bids.append((mirror(long_ask, tick), position.long_shares))
    our_asks = [(fav_ask, position.fav_shares)] if fav_ask is not None else []
    quoted = adjust_levels(levels, bids=our_bids, asks=our_asks)
    mid = adjusted_mid(quoted.bids, quoted.asks, fm.min_size)

    intents = {}

    def add(slot, price, size, slot_score):
        intents[slot] = Intent(
            slot, fm.token(slot.role), slot.side, price, round_size_down(size), slot_score
        )

    if long_ask is not None:
        add(Slot.LONG_ASK, long_ask, position.long_shares,
            sized_score(Slot.LONG_ASK, long_ask, position.long_shares, mid, fm))
    if fav_ask is not None:
        add(Slot.FAV_ASK, fav_ask, position.fav_shares,
            sized_score(Slot.FAV_ASK, fav_ask, position.fav_shares, mid, fm))

    fav_score = order_score(Slot.FAV_BID, fav_bid[0], mid, v) if fav_bid else 0.0
    fav_size = fav_bid[1] if fav_score > 0 else 0.0

    def q(slot):
        intent = intents.get(slot)
        return intent.score * intent.size if intent else 0.0

    q_one_exits, q_two_covered = q(Slot.LONG_ASK), q(Slot.FAV_ASK)

    def long_bid(q_one):
        if not naked_allowed:
            return None
        return longshot_bid(levels, mid, v, tick, fm.min_size, q_one - q_two_covered,
                            naked_room(fm, position), cfg.min_low_score,
                            long_zones(fm, position), cfg.free_cap_usd)

    low = long_bid(q_one_exits + fav_score * fav_size)
    q_two = q_two_covered + (low.score * low.size if low else 0.0)
    if fav_score > 0 and q_one_exits + fav_score * fav_size > q_two:
        fav_size = round_size_down(max(0.0, q_two - q_one_exits) / fav_score)
    if fav_size < fm.min_size:
        fav_size = 0.0
        low = long_bid(q_one_exits)

    if fav_size > 0:
        add(Slot.FAV_BID, fav_bid[0], fav_size, fav_score)
    if low:
        add(Slot.LONG_BID, low.price, low.size, low.score)
    return Target(mid, [intents[slot] for slot in Slot if slot in intents])


def live_rate(fm, total_rates):
    """The market's daily pool: the live total, sponsored rewards included, else
    the rate of the scan it was approved from."""
    rate = total_rates.get(fm.condition_id) if total_rates else None
    return fm.rate_per_day if rate is None else rate


def market_outlook(fm, total_rates, history, prior, cfg, now, any_floor=False):
    """The Outlook a favorite bid on this market is valued with: fills from its
    history shrunk toward prior, or prior alone without a history.

    any_floor values a history read at another min_fav as a reader with that
    floor would. The farmer asks for it: a min_fav change leaves every history
    at the old floor until the reader replaces it, minutes later, and dropping
    them would cancel every favorite bid for that long."""
    floor = history.floor if any_floor and history is not None else cfg.min_fav
    return Outlook(live_rate(fm, total_rates), fill_cost.years_until(fm.end_date, now),
                   fill_cost.fill_curve(history, prior, floor), cfg.hurdle_rate)


def fill_exit_price(fm, levels, position, cfg, bid, fill_mid=None):
    """The favorite ask the farmer would rest once `bid` fills: on the
    inventory with the bid's shares added at its price, anchored at the mid
    before the fill, the book's now, or fill_mid when higher, as
    plan_fav_ask_price takes them. None if that ask would cross."""
    book_mid = adjusted_mid(levels.bids, levels.asks, fm.min_size)
    shares = position.fav_shares + bid.size
    filled = position._replace(fav_shares=shares, fav_avg=(
        position.fav_shares * position.fav_avg + bid.size * bid.price) / shares)
    return plan_fav_ask_price(fm, levels, book_mid, filled, cfg, fill_mid)


def value_of(target, fm, levels, position, cfg, outlook, fill_mid=None):
    """value_quote of a planned set of orders, its favorite bid included, a
    fill adding to the favorite shares the position holds and sold at its
    fill_exit_price."""
    by = {i.slot: i for i in target.intents}
    bid = by.get(Slot.FAV_BID)
    capital = sum(i.price * i.size for slot, i in by.items() if slot.side == BUY)
    sale_price = bid and fill_exit_price(fm, levels, position, cfg, bid, fill_mid)
    return value_quote(levels, target.mid, fm.v, fm.min_size,
                       q_min(*q_totals(target.intents), target.mid),
                       bid and (bid.price, bid.size), capital, fm.worth, outlook,
                       position.fav_shares, sale_price)


def target_orders(fm, levels, position, cfg, naked_allowed, outlook, bid_without_history=False,
                  fill_mid=None, resting=()):
    """The orders this market should rest, with the favorite bid at the price
    and size that earn the most net of what its fills cost.

    Every price from fav_bid_candidates, capped at ev_cap, is planned with
    quotes_at at each SIZE_LADDER fraction of capital_room that buys the
    reward minimum, and valued with value_quote on the plan as balanced. The
    capital is the most the bid may be: reward is a share of the pool, so
    each further share earns less, while a fill costs more a share the more
    inventory it leaves. The baseline is the plan with no favorite bid:
    nothing, or the exits alone. The best bid is quoted only when its net
    beats the baseline's reward, and a tie goes to the lower price, then to
    the smaller size. Fills not drawn from the market's own history quote the
    baseline, so real money is never bid on the prior alone, unless
    bid_without_history (a preview of a market the farmer has not read yet).

    Not every size is planned. A smaller bid at a price earns no more reward
    than a larger one there, and a fill never pays, so once a size's reward
    is under the best net found, no smaller size at its price can be chosen.
    Every price is valued at its full size first, which sets that bar high
    before any smaller size is tried. A price where the full size rests no
    bid rests no smaller one: the naked budget trims every size it cannot
    balance to the same bid.

    resting is the orders the market rests now. Each favorite bid among them
    at a candidate price is planned and valued the same way at its own price
    and size (FavChoice.resting), which is what keep_failure judges it by.
    """
    base = quotes_at(fm, levels, position, cfg, naked_allowed, None, fill_mid=fill_mid)
    if base.mid is None:
        return base._replace(fav=FavChoice(reason="one-sided book"))
    baseline = value_of(base, fm, levels, position, cfg, outlook, fill_mid).net_per_day

    def no_bid(reason):
        return base._replace(fav=FavChoice(baseline_per_day=baseline, reason=reason))

    if not outlook.fills.from_history and not bid_without_history:
        return no_bid("no fill history yet")
    cap = ev_cap(fm, cfg)
    if cap is None:
        return no_bid("no p_true or book midpoint")

    def valued(price, size):
        """(plan, its QuoteValue) with the favorite bid at price, starting at
        size, or None when the plan rests no favorite bid."""
        plan = quotes_at(fm, levels, position, cfg, naked_allowed, price, size, fill_mid)
        if any(i.slot is Slot.FAV_BID for i in plan.intents):
            return plan, value_of(plan, fm, levels, position, cfg, outlook, fill_mid)
        return None

    prices = fav_bid_candidates(levels, fm.v, fm.tick, fm.min_size, cfg.max_lead, cap)
    room = capital_room(fm, position)
    full = [valued(price, round_size_down(room / price)) for price in prices]
    bar = max((value.net_per_day for _, value in filter(None, full)), default=None)
    best = None
    for price, choice in zip(prices, full):
        smaller = (round_size_down(fraction * room / price) for fraction in SIZE_LADDER[1:])
        while choice:
            if best is None or choice[1].net_per_day >= best[1].net_per_day - 1e-12:
                best = choice
            bar = max(bar, choice[1].net_per_day)
            size = next(smaller, 0.0)
            if size < fm.min_size or choice[1].reward_per_day < bar - 1e-12:
                break
            choice = valued(price, size)
    if best is None:
        return no_bid("no scoring favorite bid")
    plan, value = best
    if value.net_per_day <= baseline:
        return no_bid(f"no favorite bid pays: best net {signed_usd(value.net_per_day)}/day at "
                      f"{cents(value.price, fm.tick)}")
    rested = {}
    for order in resting:
        price = round(order.price, tick_decimals(fm.tick))
        if order.slot is Slot.FAV_BID and price in prices:
            around = valued(price, order.size_remaining)
            if around:
                rested[order.id] = around[1]
    return plan._replace(fav=FavChoice(value, MappingProxyType(rested), baseline))


def supported(levels, fm, position, cfg, fill_mid=None):
    """Whether the other makers' bids support a favorite bid here: the book
    without our orders has a midpoint of at least min_fav, and at some price
    within max_lead of its best bid the plan rests a favorite bid (quotes_at,
    with the naked leg allowed).

    A plan rests none where no such price scores, and where the midpoint is
    too low for a longshot bid to balance it: under a 90c midpoint with a
    6.5c band a longshot bid scores only above 3.5c, which near the end date
    offers more than MAX_RETURN. What a favorite bid there would earn or
    cost is not asked: that is target_orders' to judge.
    """
    mid, cap = adjusted_mid(levels.bids, levels.asks, fm.min_size), ev_cap(fm, cfg)
    if mid is None or mid < cfg.min_fav or cap is None:
        return False
    prices = fav_bid_candidates(levels, fm.v, fm.tick, fm.min_size, cfg.max_lead, cap)
    return any(i.slot is Slot.FAV_BID for price in prices
               for i in quotes_at(fm, levels, position, cfg, True, price,
                                  fill_mid=fill_mid).intents)


def support_held(since, phase, now):
    """Whether support that has lasted since `since` (None for none) ends or
    forestalls a sole bid: at once for a market that is not one, and after
    SOLE_BID_EXIT_S without a break for one that is."""
    if since is None:
        return False
    return phase is not Phase.SOLE_BID or (now - since).total_seconds() >= SOLE_BID_EXIT_S


def sole_long_allowed(price, fm):
    """Whether a sole-bid plan may rest its longshot bid at price: where a
    fill offers the favorite buyer under SOLE_BID_FREE_RETURN a year, or at
    the lowest tick unless that offers over MAX_RETURN."""
    years_left = fm.zones.years_left
    if price <= fm.tick + 1e-9:
        return not over_max_return(price, years_left)
    return price < price_offering(SOLE_BID_FREE_RETURN, years_left)


def sole_bid_target(fm, levels, position, cfg, orders, fill_mid=None):
    """The orders a market that opted in (fm.sole_bid) rests while no other
    bid supports a favorite bid, or None when it cannot rest them.

    `levels` is the favorite book without our orders, and `orders` the ones
    resting. With no other bid in the band ours is the best bid, so the
    reward midpoint is halfway between it and the best ask, and with no other
    maker scoring, any score on both sides earns the whole pool. So the
    favorite bid goes as low as still pays (sole_bid_around), and the
    longshot bid decides how low that is: each tick it rests higher keeps it
    in the band down to a midpoint a tick lower, which a favorite bid two
    ticks lower makes.

    A longshot bid resting where sole_long_allowed stays as it rests,
    whatever it covers or costs, because its side needs only some score. One
    resting anywhere else is replaced: the plan before this one may have left
    it near MAX_RETURN, and around that the favorite bid sits cents lower
    than a sole bid should. With none to keep, one goes to the lowest tick
    with all of naked_room.

    The longshot bid moves up from there only when the favorite bid cannot
    rest its full SOLE_BID_LEAD_TICKS over the lowest paying price around it:
    under a low ask, or where ev_cap or the ask would hold the bid at the
    highest price it may have. It then goes to the highest price
    sole_long_allowed that naked_room buys min_size of and that keeps the
    midpoint over TWO_SIDED_ABOVE, where one-sided quotes earn nothing. The
    highest, because that leaves the favorite bid lowest, and the loss on a
    longshot fill is capped at naked_room while the favorite bid carries the
    capital. When no price gives the favorite bid its full lead, the plan
    settles for one that holds it at its cap, the kept or cheapest longshot
    bid first.
    """
    tick, decimals = fm.tick, tick_decimals(fm.tick)
    resting = next((o for o in orders if o.slot is Slot.LONG_BID and on_tick(o.price, tick)
                    and o.size_remaining >= fm.min_size
                    and sole_long_allowed(o.price, fm)), None)
    room = naked_room(fm, position)
    choices = []
    if resting is not None:
        choices.append((resting.price, resting.size_remaining, resting))
    elif sole_long_allowed(tick, fm) and round_size_down(room / tick) >= fm.min_size:
        choices.append((tick, round_size_down(room / tick), None))
    ticks = round(choices[0][0] / tick) if choices else 1
    top = ticks
    while sole_long_allowed(round((top + 1) * tick, decimals), fm):
        top += 1
    for n in range(top, ticks, -1):
        price = round(n * tick, decimals)
        if round_size_down(room / price) >= fm.min_size:
            choices.append((price, round_size_down(room / price), None))

    for full_lead in (True, False):
        for price, size, long in choices:
            target = sole_bid_around(fm, levels, position, cfg, orders, price, size, long,
                                     fill_mid, full_lead)
            if target is not None and (long is not None or price <= tick + 1e-9
                                       or target.mid > TWO_SIDED_ABOVE):
                return target
    return None


def sole_bid_around(fm, levels, position, cfg, orders, long_price, long_size, long,
                    fill_mid=None, full_lead=False):
    """sole_bid_target's plan around a longshot bid of long_size at
    long_price, which is the resting order `long` or a new one (None). None
    when no favorite bid can rest around it, and with full_lead when ev_cap
    or the ask would hold it under its full lead.

    The favorite bid rests SOLE_BID_LEAD_TICKS above the lowest price whose
    midpoint keeps that longshot bid inside the band, with all of
    capital_room, and never above ev_cap. Nothing here values its fills: the
    human opted the market in knowing that every sale into the book fills
    this bid. A favorite bid resting between the lowest scoring price and
    SOLE_BID_KEEP_ABOVE over the target stays, at any size the capital
    allows. The exits rest as in any plan, the favorite ask anchored at the
    midpoint the longshot bid needs.

    None when the market has no ev_cap, the book no ask of min_size, the
    favorite bid would cross, top ev_cap or leave the midpoint under
    min_fav, either bid would score nothing, or the capital buys less than
    min_size.
    """
    tick, v, decimals = fm.tick, fm.v, tick_decimals(fm.tick)
    best_ask, cap = best_price(levels.asks, fm.min_size), ev_cap(fm, cfg)
    if best_ask is None or cap is None:
        return None
    # The longshot bid scores while the favorite midpoint is above this.
    edge_mid = 1 - long_price - v

    fav_ask = None
    if position.fav_shares >= ORDER_MIN_SHARES:
        fav_ask = plan_fav_ask_price(fm, levels, edge_mid, position, cfg, fill_mid)
    # The longshot bid shows in the favorite book as an ask at its mirror,
    # and is the best ask when it rests inside the spread. An ask under the
    # reward minimum does not move the reward midpoint.
    ask = min(best_ask, mirror(long_price, tick))
    if fav_ask is not None and position.fav_shares >= fm.min_size:
        ask = min(ask, fav_ask)

    # A bid at p makes the midpoint (p + ask) / 2: over edge_mid above the
    # first price, and within v of the bid itself above the second.
    lowest = max(tick, round(
        floor_to_tick(max(2 * edge_mid - ask, ask - 2 * v), tick) + tick, decimals))
    ceiling = min(cap, floor_to_tick(min(levels.asks[0][0], ask) - tick, tick))
    price = round(lowest + SOLE_BID_LEAD_TICKS * tick, decimals)
    if price > ceiling + 1e-9:
        if full_lead:
            return None
        price = ceiling
    if price < lowest - 1e-9:
        return None

    room = capital_room(fm, position)
    highest = min(price + SOLE_BID_KEEP_ABOVE, ceiling)
    bid = next((o for o in orders if o.slot is Slot.FAV_BID and on_tick(o.price, tick)
                and lowest - 1e-9 <= o.price <= highest + 1e-9
                and o.size_remaining >= fm.min_size
                and o.price * o.size_remaining <= KEEP_SIZE_RANGE[1] * room + 1e-9), None)
    if bid is not None:
        price, size = bid.price, bid.size_remaining
    else:
        size = round_size_down(room / price)
        if size < fm.min_size:
            return None

    mid = created_mid(price, best_price(levels.bids, fm.min_size) or 0.0, ask)
    sized = {Slot.FAV_BID: (price, size), Slot.LONG_BID: (long_price, long_size)}
    if position.long_shares >= ORDER_MIN_SHARES:
        sized[Slot.LONG_ASK] = (plan_long_ask_price(fm, levels, price, position, cfg),
                                position.long_shares)
    if fav_ask is not None:
        sized[Slot.FAV_ASK] = fav_ask, position.fav_shares
    intents = {slot: Intent(slot, fm.token(slot.role), slot.side, at, round_size_down(shares),
                            sized_score(slot, at, shares, mid, fm))
               for slot, (at, shares) in sized.items()}
    if mid < cfg.min_fav or min(intents[Slot.FAV_BID].score, intents[Slot.LONG_BID].score) <= 1e-9:
        return None
    return Target(mid, [intents[slot] for slot in Slot if slot in intents],
                  FavChoice(reason="sole bid"),
                  frozenset(o.id for o in (bid, long) if o is not None))


def scan_sole_bid(market, levels, config, now):
    """sole_bid_target for a scan (reward_screener.assess_sole): (midpoint,
    favorite bid Intent, longshot bid Intent) on a reward_screener market
    with the capital, naked budget and min_fav of its ScreenConfig, from no
    position, or None when no sole bid can rest. A scan has no p_true, so
    only the ask caps the bid."""
    cfg = FarmConfig(
        capital=config.capital, max_lead=config.max_lead, min_fav=config.min_fav,
        min_low_score=config.min_low_score, expiry_buffer_days=config.expiry_buffer_days,
        hurdle_rate=config.hurdle_rate, ev_margin=0.0,
        # A plan from no position prices no exit and keeps no order.
        ask_offset=0.0, min_capture=0.0, keep_ratio=0.0, drop_threshold=0.0,
        drop_window_s=0.0, cooldown_s=0.0, naked_cooldown_s=0.0, free_cap_usd=config.free_cap)
    fm = FarmMarket(
        condition_id=market.condition_id, slug=market.slug, question=market.question,
        end_date=market.end_date, neg_risk=market.neg_risk, tick=market.tick,
        fav_token_id=market.fav_token_id, fav_outcome=market.fav_outcome,
        rate_per_day=market.rate_per_day, v=market.v, min_size=market.min_size,
        long_token_id="", p_true=1.0, naked_budget_usd=config.naked_budget,
        expires_at=market.end_date - timedelta(days=config.expiry_buffer_days),
        capital=config.capital, zones=Zones(fill_cost.years_until(market.end_date, now)),
        sole_bid=True)
    target = sole_bid_target(fm, levels, Position(), cfg, ())
    if target is None:
        return None
    by_slot = {i.slot: i for i in target.intents}
    return target.mid, by_slot[Slot.FAV_BID], by_slot[Slot.LONG_BID]


def keep_failure(order, intent, target, fm, position, cfg):
    """Why a resting order is not close enough to its target to leave alone, or None.

    A favorite bid is judged by the net of the orders planned around it as
    it rests (target.fav.resting) rather than by its score or the target's
    size: the net-best price moves a tick with every wiggle of the midpoint,
    while the net of the bid resting barely changes. It stays while that net
    is within the keep margin of the best net and above the baseline, the
    plan around it still rests at least 80% of it (a budget-trimmed bid's
    size moves a third between neighboring prices), and it is no more than
    25% over the capital left.
    A longshot bid is judged by the score it covers rather than its size: near
    the band edge a half-tick of mid moves its per-share score, and so the
    covering size, by a third. Score is min(Q_one, Q_two), so a shortfall
    loses that fraction of the score while over-coverage at 0.1c costs
    almost nothing. But a replacement scores nothing for about 30 seconds
    (Polymarket starts scoring an order ~30s after it is placed, measured
    live), and above a 0.90 mid that zeroes the whole market, so the bid is
    replaced only once it covers less than keep_ratio of the need. A bid
    priced over target stays within LONG_PRICE_SLACK_TICKS of the cheapest
    price scoring min_low_score, the fill-risk bound the plan prices under.
    The naked budget does not hold a bid while its price is free of it
    (free_of_budget). That bid stays whatever it covers, while it costs at
    most cfg.free_cap_usd or the budget, whichever is more. Over both it is
    replaced, free or not, so a bid sized before a lower cap comes down at
    the next cycle. Once the price is no longer free, because the midpoint
    dipped under its test, longshot shares rest an exit, or the nearing end
    date took the price out of the free zone, a bid over the budget is
    replaced by the plan's, once, and FREE_DWELL_S keeps the plan there.
    Neither exemption keeps a bid covering over LONG_COVER_FAR times the
    need whose shares beyond it cost over FAR_COVER_MIN_USD: a tick of mid
    moves the cover by a third to a half, but a rising favorite midpoint
    multiplies what a share sized near the band edge scores tenfold or more.
    A longshot bid whose price has come to offer the favorite buyer more
    than MAX_RETURN a year is replaced whatever it covers. Returns only rise
    as the end date nears, so a resting bid leaves each zone once, and the
    target that replaces it is priced by the same zones in the same cycle.
    A favorite ask is judged by score too, but one more than
    ASK_PRICE_SLACK_TICKS under target is replaced although it scores more.
    One under the reward minimum scores nothing, so it is judged by what its
    price would score at the minimum.
    A longshot ask is judged by price alone. Priced over target it is
    replaced however close its score: in the favorite book it is a bid, and
    every bid above it fills first, so the new order's place in the queue is
    ahead of the one given up. Priced under target it is ahead already and
    stays, whatever it scores against a midpoint planned without it. So the
    order only moves toward the front, and a target that wobbles moves it
    once, to its lowest, and no more. One under long_exit_floor is replaced
    all the same: a further longshot fill can lift the cost over it.
    In a sole-bid plan the two bids are judged by the plan alone: the ones
    it was planned around stay (target.sole_kept), and any other is replaced.
    """
    low, high = KEEP_SIZE_RANGE
    size = intent.size
    if (order.token_id, order.side) != (intent.token_id, intent.side):
        return "wrong token or side"
    if not on_tick(order.price, fm.tick):
        return "off the tick grid"
    if target.sole_kept is not None and order.side == BUY:
        return None if order.id in target.sole_kept else "off the sole-bid plan"
    if order.slot is Slot.FAV_BID:
        fav = target.fav
        value = fav.resting.get(order.id)
        if value is None:
            return "outside the bid candidates"
        size = value.size
        slack = max((1 - cfg.keep_ratio) * abs(fav.best.net_per_day), NET_KEEP_SLACK_USD)
        if (value.net_per_day < fav.best.net_per_day - slack
                or value.net_per_day <= fav.baseline_per_day):
            return "net below keep ratio"
    elif order.slot is Slot.LONG_BID:
        if over_max_return(order.price, fm.zones.years_left):
            return "over the return limit"
        need = intent.score * intent.size
        per_share = order_score(Slot.LONG_BID, order.price, target.mid, fm.v)
        covers = per_share * order.size_remaining
        under = round(order.price - (LONG_PRICE_SLACK_TICKS + 1) * fm.tick, tick_decimals(fm.tick))
        if order.price > intent.price + 1e-9 and under >= fm.tick - 1e-9 and (
                order_score(Slot.LONG_BID, under, target.mid, fm.v) >= cfg.min_low_score):
            return "above the target price"
        if covers + per_share * SIZE_STEP < cfg.keep_ratio * need - 1e-9:
            return "short of the cover needed"
        if (order.price > fm.tick + 1e-9 and covers > LONG_COVER_MAX * need + 1e-9
                and not free_of_budget(order.price, target.mid, fm, position)):
            return "over twice the cover needed"
        if covers > LONG_COVER_FAR * need + 1e-9 and order.price * (
                order.size_remaining - need / per_share) > FAR_COVER_MIN_USD + 1e-9:
            return "far over the cover needed"
    elif order.slot is Slot.FAV_ASK and order.price < (
            intent.price - ASK_PRICE_SLACK_TICKS * fm.tick - 1e-9):
        return "below the target price"
    elif order.slot is Slot.LONG_ASK:
        if order.price > intent.price + 1e-9:
            return "above the target price"
    elif order_score(order.slot, order.price, target.mid, fm.v) < cfg.keep_ratio * order_score(
            intent.slot, intent.price, target.mid, fm.v) - 1e-12:
        return "score below keep ratio"
    if order.slot is not Slot.LONG_BID and not (
            low * size - 1e-9 <= order.size_remaining <= high * size + 1e-9):
        return "size out of range"
    if order.slot is Slot.FAV_BID:
        cap = ev_cap(fm, cfg)
        if cap is None or order.price > cap + 1e-9:
            return "above the EV cap"
    if order.slot is Slot.FAV_BID and order.price * order.size_remaining > (
            high * capital_room(fm, position) + 1e-9):
        return "over the capital"
    if order.slot is Slot.FAV_ASK and order.price < exit_floor(position, fm, cfg) - 1e-9:
        return "below the exit floor"
    if order.slot is Slot.LONG_ASK and order.price < (
            long_exit_floor(position, fm, cfg) - 1e-9):
        return "below the exit floor"
    if order.slot is Slot.LONG_BID:
        cost, room = order.price * order.size_remaining, naked_room(fm, position)
        if cost > room + 1e-9 and not free_of_budget(order.price, target.mid, fm, position):
            return "over the naked budget"
        if cost > max(room, cfg.free_cap_usd) + 1e-9:
            return "over the free cap"
    return None


def around_kept_bid(target, orders, fm, levels, position, cfg, naked_allowed, fill_mid=None):
    """The target re-planned around the favorite bid reconcile will keep.

    The orders that balance a favorite bid must balance the one resting, not
    a target the hysteresis never places: the net-best price wobbles a tick
    between cycles, and a LONG_BID sized for it swings and gets replaced
    while the favorite bid it covers never moves. Unchanged when no favorite
    bid rests within keep, or the kept one already is the target, or the
    kept one cannot be balanced. target.fav stays the net-best choice.
    """
    intent = next((i for i in target.intents if i.slot is Slot.FAV_BID), None)
    if intent is None:
        return target
    kept = next((o for o in orders if o.slot is Slot.FAV_BID
                 and keep_failure(o, intent, target, fm, position, cfg) is None), None)
    if kept is None or (abs(kept.price - intent.price) < fm.tick / 2
                        and abs(kept.size_remaining - intent.size) < 0.005):
        return target
    around = quotes_at(fm, levels, position, cfg, naked_allowed, kept.price,
                       kept.size_remaining, fill_mid)
    if not any(i.slot is Slot.FAV_BID for i in around.intents):
        return target
    return around._replace(fav=target.fav)


def reconcile(target, live_orders, fm, position, cfg):
    """Cancels and places that turn the resting orders into the targets.

    Per slot, one resting order with no keep_failure survives; every other
    order in the slot is cancelled, and the target is placed if nothing
    survived.
    All cancels come first, so freed balance is available to the places.
    """
    targets = {intent.slot: intent for intent in target.intents}
    cancels, places = [], []
    for slot in Slot:
        orders = [o for o in live_orders if o.slot is slot]
        intent = targets.get(slot)
        kept = None
        if intent is not None:
            kept = next(
                (o for o in orders
                 if keep_failure(o, intent, target, fm, position, cfg) is None),
                None,
            )
            if kept is None:
                places.append(Place(intent))
        cancels.extend(o.id for o in orders if o is not kept)
    return ([Cancel(tuple(cancels))] if cancels else []) + places


# ---------------------------------------------------------------------------
# Lifecycle (pure)
# ---------------------------------------------------------------------------

RETIRE_CHECKS = (
    ("market closed", lambda obs, now: obs.closed),
    ("not accepting orders", lambda obs, now: not obs.accepting_orders),
    ("no longer approved", lambda obs, now: not obs.approved),
    ("expiry buffer reached", lambda obs, now: now >= obs.expires_at),
    ("event closed", lambda obs, now: obs.resolution == "event closed"),
    ("resolution proposed", lambda obs, now: obs.resolution == "resolution proposed"),
)


def drop_ask(asks, min_size):
    """Price at which the best-first asks add up to DROP_DEPTH * min_size, or None.

    Measured at depth rather than at the first min_size level, so a single
    reward-minimum lot coming and going on a thin book cannot move it.
    """
    need = DROP_DEPTH * min_size - 1e-9
    depth = 0.0
    for price, size in asks:
        depth += size
        if depth >= need:
            return price
    return None


def ask_dropped(recent_asks, ask, now, cfg):
    """Whether the drop ask fell by drop_threshold from any point in the window.

    Only the ask counts. A bid leaving looks the same whether it was cancelled
    or sold into, and the farmer re-plans against the bids that remain, while
    a falling offer is sellers repricing the favorite down. Asks too thin to
    read (no drop_ask) are sellers leaving, not repricing.
    """
    if ask is None:
        return False
    window =[a for t, a in recent_asks if (now - t).total_seconds() <= cfg.drop_window_s]
    return bool(window) and max(window) - ask >= cfg.drop_threshold - 1e-9


def step_state(state, obs, now, cfg):
    if state.phase is Phase.RETIRED:
        return state
    for reason, applies in RETIRE_CHECKS:
        if applies(obs, now):
            return State(Phase.RETIRED, reason=reason)
    if not obs.rewards_active:
        return State(Phase.UNREWARDED, reason="pool under $1/day")
    if obs.paused:
        return State(Phase.PAUSED, reason="paused by operator")
    if state.phase in (Phase.PAUSED, Phase.UNREWARDED):
        state = State(Phase.QUOTING)
    if obs.mid is None and not obs.sole_bid:
        return State(Phase.QUOTING) if state.phase is Phase.SOLE_BID else state
    if ask_dropped(obs.recent_asks, obs.ask, now, cfg):
        return State(Phase.COOLDOWN, now + timedelta(seconds=cfg.cooldown_s), "ask drop")
    if state.phase is Phase.COOLDOWN and now < state.until:
        return state
    if obs.sole_bid:
        return State(Phase.SOLE_BID)
    if obs.mid < cfg.min_fav:
        return State(Phase.BELOW_RANGE)
    if state.phase is Phase.BELOW_RANGE and obs.mid < cfg.min_fav + RESUME_MARGIN:
        return state
    return State(Phase.QUOTING)


def naked_allowed(obs, now):
    """Whether the naked LONG_BID may rest: not paused by a human or a recent fill."""
    if obs.naked_paused:
        return False
    return obs.naked_cooldown_until is None or now >= obs.naked_cooldown_until


def fill_events(previous, current):
    """[(slot that filled, shares)] implied by a change in position."""
    events = []
    for slot, before, after in (
        (Slot.FAV_BID, previous.fav_shares, current.fav_shares),
        (Slot.LONG_BID, previous.long_shares, current.long_shares),
    ):
        delta = round(after - before, 2)
        if delta > 0:
            events.append((slot, delta))
        elif delta < 0:
            sell = Slot.FAV_ASK if slot is Slot.FAV_BID else Slot.LONG_ASK
            events.append((sell, -delta))
    return events


def pre_fill_mid(samples, seen_at):
    """The book mid of the last (time, book_mid) sample a positions read or
    more before seen_at, the read that saw a fill: the fill came after the
    read before it. None without one."""
    cutoff = seen_at - timedelta(seconds=POSITIONS_S)
    before = [mid for at, mid in samples if mid is not None and at <= cutoff]
    return before[-1] if before else None


def held_fill_mid(fill_mid, book_mid, position, fm):
    """The fill mid while it still prices the exit: None once the farm holds
    too few favorite shares to rest an exit, or the mid is back at it."""
    if fill_mid is None or position.fav_shares < ORDER_MIN_SHARES:
        return None
    if book_mid is not None and book_mid >= fill_mid - 1e-9:
        return None
    return fill_mid


def ratchet_baseline(baseline, held):
    """Record the holdings on first sight, then only ever lower them.

    A manual sale below the baseline lowers it, so those shares do not stay
    reserved after they are gone.
    """
    if baseline is None:
        return Baseline(held.fav_shares, held.long_shares)
    return Baseline(min(baseline.fav, held.fav_shares), min(baseline.long, held.long_shares))


def farm_position(held, baseline):
    """The farm's own inventory: holdings above the baseline.

    The averages stay the wallet's, which blend baseline and farm shares;
    the data API has no per-lot cost.
    """
    return held._replace(
        fav_shares=round_size_down(max(0.0, held.fav_shares - baseline.fav)),
        long_shares=round_size_down(max(0.0, held.long_shares - baseline.long)),
    )


def new_fills(fills, cursor, now):
    """(the fills to count, the cursor that has counted them) of one
    market's trades read asked after cursor.after.

    A fill not counted before counts once, unless it failed. A counted fill
    that has failed since comes back, still FAILED, to be taken back once.
    The cursor waits a second before the oldest fill the chain may still
    undo, so the next read shows whether it failed; unsettled names the
    order of each fill the chain may still undo. With none it moves to a
    second before the newest fill. It
    keeps the keys of the counted fills from there on, so a fill read again
    is not counted again, whether or not the CLOB's `after` includes the
    second it names. A fill unsettled for over SETTLE_MAX_S holds it back no
    longer. The read answered, so the cursor is not behind.
    """
    counted, count = set(cursor.counted), []
    for fill in sorted(fills, key=lambda f: f.matched_at):
        failed = fill.state is FillState.FAILED
        if fill.key in counted and failed:
            counted.discard(fill.key)
            count.append(fill)
        elif fill.key not in counted and not failed:
            counted.add(fill.key)
            count.append(fill)
    stale = now - timedelta(seconds=SETTLE_MAX_S)
    unsettled = [f for f in fills if f.state is FillState.PENDING and f.matched_at > stale]
    resume = min((f.matched_at for f in unsettled),
                 default=max((f.matched_at for f in fills), default=None))
    after = cursor.after
    if resume is not None:
        after = max(after, int(resume.timestamp()) - 1)
    matched = {f.key: f.matched_at.timestamp() for f in fills}

    def read_again(key):
        return matched[key] >= after if key in matched else after == cursor.after

    return count, FillCursor(after, frozenset(filter(read_again, counted)),
                             frozenset(f.order_id for f in unsettled))


def fill_read(fills, cursor, fm, farmer_ids, now):
    """The FillRead of fm's trades read asked after cursor.after: the fills of
    its two tokens not yet counted (new_fills), a fill the farmer's when its
    order id is in farmer_ids."""
    tokens = (fm.fav_token_id, fm.long_token_id)
    count, cursor = new_fills([f for f in fills if f.token_id in tokens], cursor, now)
    return FillRead([f for f in count if f.order_id in farmer_ids],
                    [f for f in count if f.order_id not in farmer_ids], cursor)


def _explained(held, baseline, ledger):
    return (_shares(baseline.fav + ledger.fav) == _shares(held.fav_shares)
            and _shares(baseline.long + ledger.long) == _shares(held.long_shares))


def trades_to_ask(markets, cap=MAX_TRADE_ASKS):
    """(the condition ids a positions read asks the trades of, the ones that
    wait for the next read) of markets, MarketTrades.

    A market with a ledger is asked when its holdings are not its baseline
    plus its ledger, so a fill the trades have not shown may have moved
    them; when its cursor waits on a fill the chain may still undo; and when
    it is behind, an earlier read having needed its trades and not read
    them; or when it has no baseline. That covers a restart too: holdings
    that moved while the farmer was down are not explained. A market with
    no ledger is never asked: it seeds without a trades read
    (next_inventory). At most cap are asked, the ones
    asked least lately first, and the rest wait.
    """
    def wants(m):
        if m.ledger is None or m.cursor is None:
            return False
        return (m.cursor.behind or bool(m.cursor.unsettled) or m.baseline is None
                or not _explained(m.held, m.baseline, m.ledger))

    never = datetime.min.replace(tzinfo=timezone.utc)
    wanting = sorted(filter(wants, markets), key=lambda m: m.asked_at or never)
    return ([m.condition_id for m in wanting[:cap]],
            [m.condition_id for m in wanting[cap:]])


def _shares(amount):
    """A share count as the chain holds one: six decimals, never negative."""
    return max(0.0, round(amount, 6))


def _bought(fill):
    """The shares the fill added to the wallet, negative for a sale. A fill
    that failed after it was counted takes its shares back."""
    return (fill.shares * (1 if fill.side is Side.BUY else -1)
            * (-1 if fill.state is FillState.FAILED else 1))


def _oversold(fills, own):
    """The shares the user's fills of one token sold beyond their own, which
    numbered own before the first of them: each sale in the order it matched
    takes the user's shares first, and a buy between two sales adds to them."""
    taken = 0.0
    for fill in sorted(fills, key=lambda f: f.matched_at):
        change = _bought(fill)
        taken += max(0.0, -change - own)
        own = max(0.0, own + change)
    return taken


def seed_ledger(held, baseline):
    """The ledger of a market on its first trades read: the holdings above
    the baseline, which is what the farm held before it had a ledger."""
    kept = ratchet_baseline(baseline, held)
    return FarmLedger(_shares(held.fav_shares - kept.fav),
                      _shares(held.long_shares - kept.long))


def moved_ledger(ledger, mine, yours, baseline, fm):
    """The ledger after the fills of one trades read: mine of the farmer's
    orders, yours of the user's.

    A farmer buy adds its shares and a farmer sale takes them. The user's
    fills move nothing, with one exception that only lowers it: when they
    sold more of a token than the baseline, the user's own shares of it as
    the last positions read left them, the rest of the sale came out of the
    farm's.
    """
    def moved(farm, own, token_id):
        bought = sum(_bought(f) for f in mine if f.token_id == token_id)
        return _shares(farm + bought
                       - _oversold([f for f in yours if f.token_id == token_id], own))

    return FarmLedger(moved(ledger.fav, baseline.fav, fm.fav_token_id),
                      moved(ledger.long, baseline.long, fm.long_token_id))


def settled_baseline(baseline, held, ledger, synced):
    """The wallet's shares that are not the farm's: the holdings the ledger
    does not explain.

    synced says the ledger has counted the trades up to this positions read.
    When it has not, the baseline never falls: a rise in the holdings is the
    user's until a fill explains it, and a fall comes off the farm.
    """
    spare = Baseline(_shares(held.fav_shares - ledger.fav),
                     _shares(held.long_shares - ledger.long))
    if synced or baseline is None:
        return spare
    return Baseline(max(baseline.fav, spare.fav), max(baseline.long, spare.long))


def latest_buy(last_buy, fills, fm):
    """last_buy moved on by the buys among the fills of one trades read,
    whatever their owner or state."""
    def latest(at, token_id):
        return max([at, *(f.matched_at for f in fills
                          if f.token_id == token_id and f.side is Side.BUY)])

    return LastBuy(latest(last_buy.fav, fm.fav_token_id),
                   latest(last_buy.long, fm.long_token_id))


def healed_ledger(ledger, held, previous_held, last_buy, now):
    """The ledger, held to the holdings of each token no buy has matched on
    for QUIET_S.

    The positions show every buy by then, and a sale they do not show yet
    only leaves them higher. So a ledger above them counts shares the farm
    no longer has: ones the user sold by hand while the baseline was out of
    date (moved_ledger). A token with a later buy keeps its ledger, since a
    farmer buy may not be in the positions yet.

    The holdings are the larger of this positions read's and the one
    before's, previous_held. One read can come back empty or partial, and a
    ledger lowered to it would stay lowered. With no read before, the
    market's first in this run, nothing is lowered.
    """
    if previous_held is None:
        return ledger
    quiet = now - timedelta(seconds=QUIET_S)

    def healed(farm, shown, shown_before, bought_at):
        return min(farm, _shares(max(shown, shown_before))) if bought_at <= quiet else farm

    return FarmLedger(
        healed(ledger.fav, held.fav_shares, previous_held.fav_shares, last_buy.fav),
        healed(ledger.long, held.long_shares, previous_held.long_shares, last_buy.long))


def still_since(previous_held, since, held, now):
    """When the positions reads first showed the holdings as they are at now:
    since while they equal previous_held, the read before's, and now once
    they move."""
    if previous_held is None or since is None:
        return now
    same = ((held.fav_shares, held.long_shares)
            == (previous_held.fav_shares, previous_held.long_shares))
    return since if same else now


def seed_from(still, ordered, now):
    """When the trades of a market with no ledger are counted from if its
    ledger seeds at the positions read at now, or None while it waits.

    A market with no farmer order on record or resting (ordered false)
    seeds at once, from now: no farmer fill can predate its first order. One
    with such an order seeds once its holdings have held still since still
    for SEED_STILL_S, from still: a fill matched before then shows in the
    positions within that span, and moving them starts it again.
    """
    if not ordered:
        return now
    return still if (now - still).total_seconds() >= SEED_STILL_S else None


def next_inventory(ledger, baseline, held, farm, fills, fm, last_buy, now, previous_held):
    """(ledger, baseline, the ledger before healed_ledger lowered it) of a
    live market after the positions read at now.

    fills is the market's (farmer's fills, user's fills) since the ledger
    last counted, empty when the holdings needed no trades read
    (trades_to_ask), or None when they were not read. ledger is None until
    it seeds from the holdings, at a read seed_from allows, which passes
    fills; it takes no fills on top. Until then the farm's last position,
    farm, stands in for the ledger; it is None the first time the market's
    holdings are read. last_buy has the read's fills in it already, and
    previous_held is the holdings of the positions read before this one, or
    None.
    """
    if fills is None:
        known = ledger
        if known is None:
            known = (seed_ledger(held, baseline) if farm is None
                     else FarmLedger(farm.fav_shares, farm.long_shares))
        return ledger, settled_baseline(baseline, held, known, synced=False), ledger
    mine, yours = fills
    counted = (seed_ledger(held, baseline) if ledger is None
               else moved_ledger(ledger, mine, yours, baseline, fm))
    ledger = healed_ledger(counted, held, previous_held, last_buy, now)
    return ledger, settled_baseline(baseline, held, ledger, synced=True), counted


def another_unread(unread, now):
    """(unread after one more ask of a market's trades that read none,
    whether it alerts): the UNREAD_ALERT_READS-th ask in a row does, and
    then one every UNREAD_ALERT_S while they stay unread."""
    reads = unread.reads + 1
    due = reads >= UNREAD_ALERT_READS and (
        unread.alerted_at is None
        or (now - unread.alerted_at).total_seconds() >= UNREAD_ALERT_S)
    return Unread(reads, now if due else unread.alerted_at), due


def forgettable(unlisted, cursors, now):
    """The ids of unlisted, {order id: Unlisted}, that farm.db has no more
    use for under cursors, {condition id: FillCursor}. An id stays for
    UNLISTED_GRACE_S after a listing first stopped showing it, and after
    that while its market has a cursor that is behind or names its order in
    unsettled: a fill that fails is told as the farmer's only by this id."""
    cutoff = now - timedelta(seconds=UNLISTED_GRACE_S)

    def needed(order_id, condition_id):
        cursor = cursors.get(condition_id)
        return cursor is not None and (cursor.behind or order_id in cursor.unsettled)

    return [order_id for order_id, (condition_id, since) in unlisted.items()
            if since <= cutoff and not needed(order_id, condition_id)]


def next_backoff(previous, now):
    if previous is None:
        return Backoff(now + timedelta(seconds=BACKOFF_START_S), BACKOFF_START_S)
    delay = min(previous.delay_s * 2, BACKOFF_MAX_S)
    return Backoff(now + timedelta(seconds=delay), delay, previous.attempts + 1)


def without_backed_off(actions, backoffs, now):
    """Drop places into slots still waiting out a rejection."""
    def waiting(action):
        backoff = isinstance(action, Place) and backoffs.get(action.intent.slot)
        return bool(backoff) and now < backoff.until

    return [a for a in actions if not waiting(a)]


def collateral_usd(client):
    resp = client.get_balance_allowance(BalanceAllowanceParams(asset_type=AssetType.COLLATERAL))
    return int(resp["balance"]) / 1e6


def in_fav_book(order, fm):
    """(is a favorite bid, favorite price) where an order shows in the favorite book.

    A longshot order shows at the mirrored price on the opposite side, so a
    LONG_ASK is a favorite bid and a LONG_BID a favorite ask.
    """
    price = order.price if order.slot.role is Role.FAV else mirror(order.price, fm.tick)
    return order.slot.q_side is QSide.ONE, price


def strip_own(levels, orders, fm):
    """The favorite book without the account's resting orders, the farmer's
    and the user's own."""
    bids, asks = [], []
    for o in orders:
        is_bid, price = in_fav_book(o, fm)
        (bids if is_bid else asks).append((price, -o.size_remaining))
    return adjust_levels(levels, bids=bids, asks=asks)


# ---------------------------------------------------------------------------
# Observability (pure): what farm_state shows of a market
# ---------------------------------------------------------------------------

def q_totals(intents):
    q = {side: 0.0 for side in QSide}
    for intent in intents:
        q[intent.slot.q_side] += intent.score * intent.size
    return q[QSide.ONE], q[QSide.TWO]


def economics_view(fav):
    """The chosen favorite bid's economics per day, or None without one."""
    if fav.best is None:
        return None
    return {**fav.best._asdict(), "fill_cost_per_day": fav.best.fill_cost_per_day,
            "net_per_day": fav.best.net_per_day, "net_apr": fav.best.net_apr,
            "baseline_per_day": fav.baseline_per_day}


def slot_views(state, orders, target, preview, actions, backoffs, fm, position, cfg, history):
    """Per slot: the resting order, the target, and what this cycle decided.

    preview is what a paused market would place on resume; its intents show
    as the target with decision "preview" and are never acted on. FAV_BID
    also carries the economics of the bid chosen (or previewed) and the fill
    history behind them. LONG_BID carries, for the bid it rests once the
    cycle's actions land, the annual return a fill would give the favorite
    buyer and whether the naked budget leaves it alone (free_of_budget).
    """
    intents = {i.slot: i for i in target.intents}
    previews = {i.slot: i for i in preview.intents} if preview else {}
    cancelled = {i for a in actions if isinstance(a, Cancel) for i in a.order_ids}
    placing = {a.intent.slot for a in actions if isinstance(a, Place)}
    views = {}
    for slot in Slot:
        resting = [o for o in orders if o.slot is slot]
        kept = next((o for o in resting if o.id not in cancelled), None)
        shown = kept or (resting[0] if resting else None)
        intent = intents.get(slot)
        if intent is None and slot in previews and not resting:
            decision, reason = "preview", "would place on resume"
        elif intent is None:
            why = ("no target" if state.phase in (Phase.QUOTING, Phase.SOLE_BID)
                   else str(state))
            if slot is Slot.FAV_BID and state.phase is Phase.QUOTING and target.fav.reason:
                why = target.fav.reason
            decision, reason = ("cancel" if resting else "none"), why
        elif kept is not None:
            decision, reason = "hold", ""
        elif slot in placing and resting:
            decision = "replace"
            reason = keep_failure(resting[0], intent, target, fm, position, cfg)
        elif slot in placing:
            decision, reason = "place", ""
        else:
            decision = "backoff"
            reason = f"rejected; retry after {stamp(backoffs[slot].until)}"
        shown_intent = intent or previews.get(slot)
        views[slot.name] = {
            "order": shown and {"id": shown.id, "price": shown.price,
                                "size": shown.size_remaining},
            "target": shown_intent and {"price": shown_intent.price, "size": shown_intent.size,
                                        "score": shown_intent.score},
            "live_score": (order_score(slot, shown.price, target.mid, fm.v)
                           if shown and target.mid is not None else None),
            "decision": decision,
            "reason": reason,
        }
    fav = (preview or target).fav
    views[Slot.FAV_BID.name].update(
        economics=economics_view(fav), fav_reason=fav.reason,
        history=fill_cost.history_to_json(history) if history else None)
    low = views[Slot.LONG_BID.name]
    rests = farm_db.resting_order(low)
    offers = fill_return(rests[0], fm.zones.years_left) if rests else None
    low.update(
        fill_return=offers if offers is not None and math.isfinite(offers) else None,
        budget_free=bool(rests) and free_of_budget(rests[0], target.mid, fm, position))
    return views


def book_view(levels, orders, mid, fm):
    """Favorite-book levels inside the reward band, with our resting size at each.

    `size` is the CLOB's level size, which includes our orders in live mode
    and never includes the simulated ones of a dry run.
    """
    if mid is None:
        return {"bids": [], "asks": []}
    ours = {}
    for o in orders:
        key = in_fav_book(o, fm)
        ours[key] = ours.get(key, 0.0) + o.size_remaining

    def side(is_bid, entries):
        sizes = dict(entries)
        prices = set(sizes) | {p for b, p in ours if b == is_bid}
        inside = [p for p in prices if abs(p - mid) < fm.v]
        return [{"price": p, "size": sizes.get(p, 0.0), "ours": ours.get((is_bid, p), 0.0)}
                for p in sorted(inside, reverse=is_bid)]

    return {"bids": side(True, levels.bids), "asks": side(False, levels.asks)}


def position_view(held, baseline, farm):
    return {
        "wallet": {"fav": held.fav_shares, "long": held.long_shares},
        "baseline": {"fav": baseline.fav, "long": baseline.long},
        "farm": {"fav": farm.fav_shares, "long": farm.long_shares},
        "avg_cost": {"fav": held.fav_avg, "long": held.long_avg},
    }


def mid_sample(state):
    """The farm_mids row of a market's farm_state snapshot."""
    def price(slot):
        order = farm_db.resting_order(state.slots[slot.name])
        return order and order[0]

    return farm_db.MidSample(state.condition_id, state.updated_at, state.mid,
                             state.book_mid, price(Slot.FAV_BID), price(Slot.LONG_BID))


def naked_used(position, orders):
    """USD of the naked leg: longshot shares held at cost plus resting longshot bids."""
    resting = sum(o.price * o.size_remaining for o in orders if o.slot is Slot.LONG_BID)
    return position.long_shares * position.long_avg + resting


# ---------------------------------------------------------------------------
# External data -> domain types
# ---------------------------------------------------------------------------

def parse_market_info(entry):
    return MarketInfo(
        token_ids=tuple(str(t) for t in json.loads(entry.get("clobTokenIds") or "[]") if t),
        v=(as_float(entry.get("rewardsMaxSpread")) or 0) / 100,
        min_size=as_float(entry.get("rewardsMinSize")) or 0,
        tick=as_float(entry.get("orderPriceMinTickSize")) or 0.01,
        neg_risk=bool(entry.get("negRisk")),
        accepting_orders=bool(entry.get("acceptingOrders")),
        closed=bool(entry.get("closed")),
        by_position=exchange.by_position(entry.get("version")),
    )


MIN_POOL = 1.0


def rewards_active(info, condition_id, total_rates):
    """Whether the total listing, which leaves out markets paid only by
    sponsors, still pays the market at least MIN_POOL a day.

    The market record keeps its native rates after its rewards end, so only
    the listing decides. total_rates is None until the first fetch of the slow
    listing finishes, and a market is not pulled on a rate nobody has read yet.
    """
    if info.v <= 0:
        return False
    return total_rates is None or total_rates.get(condition_id, 0) >= MIN_POOL


def farm_market(row, info, cfg, now):
    """An approved DB row plus its market record as a FarmMarket, or Skip,
    with the time its end date (farm_db.farm_end_date) leaves at now."""
    market = json.loads(row["metrics"])["market"]
    fav = market["fav_token_id"]
    others = [t for t in info.token_ids if t != fav]
    if fav not in info.token_ids or len(others) != 1:
        return Skip("favorite token not in the market's two tokens")
    listed = parse_time(row["end_date"]) or parse_time(market["end_date"])
    end_date = farm_db.farm_end_date(listed, parse_time(row["end_date_override"]))
    return FarmMarket(
        condition_id=row["condition_id"],
        slug=row["slug"] or market["slug"],
        question=row["question"] or market["question"],
        end_date=end_date,
        neg_risk=info.neg_risk,
        tick=info.tick,
        fav_token_id=fav,
        fav_outcome=market["fav_outcome"],
        rate_per_day=market["rate_per_day"],
        v=info.v,
        min_size=info.min_size,
        long_token_id=others[0],
        p_true=row["p_true"],
        naked_budget_usd=row["naked_budget_usd"] or 0.0,
        expires_at=end_date - timedelta(days=cfg.expiry_buffer_days),
        capital=row["capital_usd"] if row["capital_usd"] is not None else cfg.capital,
        zones=Zones(fill_cost.years_until(end_date, now)),
        paused=bool(row["paused"]),
        naked_paused=bool(row["naked_paused"]),
        # A sole bid rests on the operator's view alone: a market following
        # the book has no price to hold it to while no other bid supports it.
        sole_bid=bool(row["sole_bid"]) and row["p_true"] is not None,
        by_position=info.by_position,
    )


def p_true_text(p_true):
    """A market's p_true as the farmer prints it: "market" for one following the book."""
    return "market" if p_true is None else f"{p_true:.3f}"


def position_for(fm, holdings):
    fav = holdings.get(fm.fav_token_id, (0.0, 0.0))
    long = holdings.get(fm.long_token_id, (0.0, 0.0))
    return Position(fav[0], fav[1], long[0], long[1])


def parse_open_order(entry, fm):
    """A CLOB open order on a managed market as a LiveOrder, or None."""
    token_id = str(entry.get("asset_id") or "")
    side = str(entry.get("side") or "").upper()
    role = fm.role_of(token_id)
    if role is None or side not in (BUY, SELL):
        return None
    price = as_float(entry.get("price"))
    remaining = ((as_float(entry.get("original_size")) or 0)
                 - (as_float(entry.get("size_matched")) or 0))
    if price is None or not entry.get("id"):
        return None
    return LiveOrder(
        id=entry["id"],
        slot=SLOT_BY_ROLE_SIDE[(role, side)],
        token_id=token_id,
        side=side,
        price=price,
        size_remaining=round(remaining, 2),
    )


def gtd_expiration(fm):
    return int(fm.expires_at.timestamp())


def placed_by_farmer(entry, fm, saved):
    """Whether a listed order on fm's tokens is the farmer's: its id is on
    record, or it expires at the second the farmer signs fm's orders with."""
    return entry.get("id") in saved or as_float(entry.get("expiration")) == gtd_expiration(fm)


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------

def fetch_market_infos(http, condition_ids, timeout=20):
    """{condition_id: MarketInfo} for every market Gamma returns.

    Gamma leaves closed markets out unless asked for closed markets alone, so
    each chunk is read twice, open and closed.
    """
    infos = {}
    for chunk in chunks(list(condition_ids), GAMMA_REQUEST_LIMIT):
        for closed in (False, True):
            for entry in request_markets(http, chunk, closed, timeout):
                if isinstance(entry, dict) and entry.get("conditionId"):
                    infos[str(entry["conditionId"])] = parse_market_info(entry)
    return infos


def fetch_holdings(http, user, timeout=30):
    """{token_id: (shares, avg_price)} for every position the user holds."""
    holdings = {}
    params = {"user": user, "limit": POSITIONS_PAGE, "sizeThreshold": 0}
    for page in get_pages(http, f"{DATA_API_HOST}/v2/positions", params, timeout):
        for p in page:
            size, avg = as_float(p.get("current_size")), as_float(p.get("avg_price"))
            if p.get("token_id") and size is not None:
                holdings[str(p["token_id"])] = (size, avg or 0.0)
    return holdings


def parse_reward_percentages(resp):
    """{condition_id: percent of the pool we earn} from /rewards/user/percentages.

    The endpoint is undocumented in the SDK; it is read as an object mapping
    condition ids to numbers, and anything else is a shape mismatch.
    """
    if not isinstance(resp, dict):
        raise ValueError(f"expected an object, got {type(resp).__name__}")
    parsed = {str(k): as_float(v) for k, v in resp.items()}
    return {k: v for k, v in parsed.items() if v is not None}


def parse_earnings(entries):
    """({condition_id: USD earned}, entries skipped) from /rewards/user.

    Each entry is read as {condition_id, earnings, asset_rate}, earnings in
    the reward asset and asset_rate its USD price (1 when absent).
    """
    if not isinstance(entries, list):
        raise ValueError(f"expected a list, got {type(entries).__name__}")
    totals, skipped = {}, 0
    for e in entries:
        earned = as_float(e.get("earnings")) if isinstance(e, dict) else None
        if earned is None or not e.get("condition_id"):
            skipped += 1
            continue
        rate = as_float(e.get("asset_rate"))
        cid = str(e["condition_id"])
        totals[cid] = totals.get(cid, 0.0) + earned * (1.0 if rate is None else rate)
    return totals, skipped


def row_baseline(row):
    if row["baseline_fav"] is None or row["baseline_long"] is None:
        return None
    return Baseline(row["baseline_fav"], row["baseline_long"])


def row_ledger(row):
    if row["farm_fav"] is None or row["farm_long"] is None:
        return None
    return FarmLedger(row["farm_fav"], row["farm_long"])


class TotalRates:
    """The total daily rate of every market with native rewards, sponsored pools
    included.

    The listing that has them takes about ten seconds to read, so a thread
    refreshes it while the main loop keeps quoting. `rates` is None until the
    first fetch lands and is replaced whole, never mutated.
    """

    def __init__(self, stop):
        self.rates = None
        self._stop = stop

    def run(self):
        while not self._stop.is_set():
            try:
                with httpx.Client() as http:
                    rates = fetch_total_rates(http)
                if rates:
                    self.rates = rates
            except Exception as e:
                log(f"Warning: total reward rates fetch failed ({e})")
            self._stop.wait(TOTAL_RATES_S)


class Want(NamedTuple):
    """A market whose read the farmer wants, and the floor to read it at."""

    fav_token_id: str
    floor: float
    label: str


class Histories:
    """Each active market's fill history and buy tape, read on a thread of
    its own: a read takes up to nine requests, and the main loop must not wait
    on them.

    wanted ({condition_id: Want}) is written by the main loop alone, read
    ({condition_id: Read}) by the reader alone once Farmer.start has seeded
    it; each is replaced whole, never mutated. A market is read once wanted,
    even if seeded, again every HISTORY_S, and at once when what is wanted of
    it changes. A failed read keeps the last one and retries after
    HISTORY_RETRY_S.

    The order of wanted is the order of reading, the markets with no read yet
    first: a pass over every market takes minutes, and the main loop lists
    the markets it is quoting first. Each read is made and stamped at its own
    time, so it is next due HISTORY_S after it, not after its pass began.
    """

    def __init__(self, stop, fetch, clock=lambda: datetime.now(timezone.utc)):
        self.wanted = {}
        self.read = {}
        self._due = {}
        self._stop = stop
        self._fetch = fetch
        self._clock = clock

    def refresh(self, http):
        """Read the wanted markets that are due, one at a time, until none
        is, publishing read after each, and forget the markets no longer
        wanted. wanted is looked at afresh before each read."""
        while not self._stop.is_set():
            wanted, now = self.wanted, self._clock()
            self.read = {cid: h for cid, h in self.read.items() if cid in wanted}
            self._due = {cid: due for cid, due in self._due.items() if cid in wanted}
            due_now = [cid for cid, want in wanted.items()
                       if cid not in self._due or now >= self._due[cid][0]
                       or self._due[cid][1] != want]
            if not due_now:
                return
            # min takes the first of equals, which keeps wanted's order.
            cid = min(due_now, key=lambda cid: cid in self.read)
            want = wanted[cid]
            try:
                read = self._fetch(http, cid, want.fav_token_id, now, want.floor)
            except Exception as e:
                log(f"Warning: fill history of {want.label} failed ({e})")
                self._due[cid] = now + timedelta(seconds=HISTORY_RETRY_S), want
                continue
            self.read = {**self.read, cid: read}
            self._due[cid] = now + timedelta(seconds=HISTORY_S), want

    def run(self):
        with httpx.Client() as http:
            while not self._stop.is_set():
                self.refresh(http)
                self._stop.wait(HISTORY_TICK_S)


class MarketInfos:
    """Each wanted market's record, read on a thread of its own: the records
    come in batched Gamma requests, and the main loop must not wait on them.

    wanted (a frozenset of condition ids) is written by the main loop alone,
    read ({condition_id: MarketInfo}) by the reader alone; each is replaced
    whole, never mutated. Every wanted market is read in one fetch every
    MARKET_INFO_S, and at once when a market joins wanted. A failed fetch
    keeps the last records and retries after MARKET_INFO_RETRY_S; a market a
    fetch leaves out keeps its last record.
    """

    def __init__(self, stop, fetch):
        self.wanted = frozenset()
        self.read = {}
        self._due = None
        self._read_for = frozenset()
        self._stop = stop
        self._fetch = fetch

    def refresh(self, http, now):
        """Read every wanted market if due or one joined, and forget the
        markets no longer wanted."""
        wanted = self.wanted
        self.read = {cid: info for cid, info in self.read.items() if cid in wanted}
        self._read_for &= wanted
        fresh = self._due is not None and now < self._due
        if not wanted or (fresh and wanted <= self._read_for):
            return
        self._read_for = wanted
        try:
            infos = self._fetch(http, wanted)
        except Exception as e:
            log(f"Warning: market data fetch failed ({e})")
            self._due = now + timedelta(seconds=MARKET_INFO_RETRY_S)
            return
        missing = wanted - infos.keys()
        if missing:
            log(f"Warning: Gamma left out {len(missing)} wanted markets "
                f"({', '.join(sorted(missing))}); keeping their last data")
        self.read = {**self.read, **{cid: infos[cid] for cid in wanted - missing}}
        self._due = now + timedelta(seconds=MARKET_INFO_S)

    def run(self):
        with httpx.Client() as http:
            while not self._stop.is_set():
                self.refresh(http, datetime.now(timezone.utc))
                self._stop.wait(MARKET_INFO_TICK_S)


# ---------------------------------------------------------------------------
# Daemon
# ---------------------------------------------------------------------------

class Managed:
    """One approved market's runtime: its plan inputs, lifecycle, and last view."""

    def __init__(self, fm, info, baseline, ledger, now):
        self.fm = fm
        self.info = info
        self.baseline = baseline
        self.ledger = ledger
        self.last_buy = LastBuy(now, now)
        self.backoffs = {}
        self.approved = True
        self.state = State(Phase.QUOTING)
        self.recent_asks = deque()
        # The midpoint over the dwell (watch_mid), None while unwatched.
        self.mid_watch = None
        self.naked_paused_until = None
        self.fill_mid = None
        # Since when the book has supported a favorite bid without a break,
        # on a market that opted into a sole bid (support_held).
        self.supported_since = None
        self.held = self.held_since = None
        self.asked_at = None
        self.unread = Unread()
        self.position = None
        self.orders = []
        self.sim_orders = []
        self.snapshot = None
        self.mid_sampled_at = None
        self.book_sampled_at = None
        self.last_summary = None


class Plan(NamedTuple):
    """One market's cycle, planned and reported, waiting to be executed."""
    managed: Managed
    levels: Levels
    book_mid: Optional[float]
    target: Target
    preview: Optional[Target]
    orders: list
    actions: list
    account: list


class Farmer:
    def __init__(self, args, cfg, client=None):
        self.args = args
        self.base_cfg = self.cfg = cfg
        self.client = client
        self.live = client is not None
        self.http = httpx.Client()
        self.db = farm_db.open_db(args.db)
        self.markets = {}
        self.skips = {}
        self.setting_errors = {}
        self.events = []
        self.mids = []
        self.book_samples = []
        self.scoring = {}
        self.positions_at = self.rewards_at = self.resolutions_at = self.prune_at = 0.0
        self.cash_at = 0.0
        self.cash_usd = None
        self.resolutions = {}
        self.started_at = self.last_cycle_at = datetime.now(timezone.utc)
        self.sim_ids = 0
        self.stop = threading.Event()
        self.stop_reason = None
        self.keep_orders = False
        self.total_rates = TotalRates(self.stop)
        self.infos = MarketInfos(self.stop, fetch_market_infos)
        self.histories = Histories(self.stop, fetch_read)
        self.books = farm_books.BookRecorder(farm_books.books_path(args.db), self.stop, log)
        self.saved_tapes = {}
        self.prior = fill_cost.DEFAULT_PRIOR
        self.user = os.getenv("POLYMARKET_FUNDER_ADDRESS")
        self.cursors, self.saved_cursors = {}, {}
        self.unsaved = set()
        self.unlisted = {}

    def active(self):
        return [m for m in self.markets.values() if m.state.phase is not Phase.RETIRED]

    def emit(self, kind, line, condition_id=None, slot=None, price=None, size=None,
             score=None, data=None):
        """Log a change and queue it for farm_events."""
        log(line)
        self.events.append(farm_db.Event(
            datetime.now(timezone.utc), kind, line.strip(), condition_id,
            slot.name if slot else None, price, size, score, data,
        ))

    def flush(self, stopped_at=None):
        """Publish the queued events and the status; farm_state and the buy
        tapes read since the last flush too unless stopping."""
        states = None
        if stopped_at is None:
            states = [m.snapshot for m in self.markets.values() if m.snapshot]
            self.save_tapes()
            self.books.put(self.book_samples)
            self.book_samples = []
        status = farm_db.FarmerStatus(
            mode="live" if self.live else "dry",
            pid=os.getpid(),
            started_at=self.started_at,
            last_cycle_at=self.last_cycle_at,
            interval_s=self.args.interval,
            heartbeat=self.live and self.args.heartbeat,
            managed=len(self.active()),
            config=self.cfg._asdict(),
            stopped_at=stopped_at,
        )
        farm_db.publish(self.db, status, states, self.events, self.mids)
        self.events, self.mids = [], []

    def save_tapes(self):
        """Save each tape the reader replaced since the last save; a tape
        changes only when a read lands, hourly, so most flushes save none."""
        reads = self.histories.read
        for cid, read in reads.items():
            if read.tape is not None and read.tape is not self.saved_tapes.get(cid):
                farm_db.save_buys(self.db, cid, read.tape.read_at,
                                  tape_to_json(read.tape, TAPE_ROWS_FARMER))
        self.saved_tapes = {cid: read.tape for cid, read in reads.items()}

    def start(self):
        now = datetime.now(timezone.utc)
        expired = farm_db.expire_commands(self.db, now)
        mode = "LIVE" if self.live else "DRY RUN (no orders are sent)"
        self.emit(EventKind.START,
                  f"Reward farmer: {mode}; db {self.args.db}, every {self.args.interval:g}s",
                  data={"pid": os.getpid(), "commands_expired": expired})
        self.read_controls(now)
        if self.live:
            self.cursors = farm_db.load_fill_cursors(self.db)
            self.saved_cursors = dict(self.cursors)
        # The first records are read here, before the reader thread starts, so
        # the first cycle (all of a --once run) manages the markets.
        self.infos.refresh(self.http, now)
        self.reload(now)
        self.seed_histories(now)
        self.seed_watches(now)
        self.refresh_positions(now)
        self.positions_at = time.monotonic() + POSITIONS_S
        if not self.markets:
            log(f"No approved markets in {self.args.db}; waiting for approvals")
        if self.live:
            self.check_collateral()
        self.flush()

    def seed_watches(self, now):
        """Take each market's watch of its midpoint from its farm_mids samples
        of the last run, so a restart keeps the bids that run sized without
        the budget where the midpoint held, and puts back under the budget
        the ones where it did not."""
        since = now - timedelta(seconds=FREE_DWELL_S + FREE_SEED_GAP_S)
        for managed in self.markets.values():
            samples = farm_db.read_mids(self.db, managed.fm.condition_id, since)
            managed.mid_watch = seeded_watch([(s.at, s.book_mid) for s in samples], now)

    def seed_histories(self, now):
        """Take each wanted market's history from its farm_state row, however
        old, and its buy tape from fav_buys while fresh, so the first cycle
        keeps the favorite bids the last run left resting instead of
        cancelling them until the reader gets round to it. A history spans
        weeks of fills, so one a restart's downtime old prices nearly the same
        bids; the reader replaces it within minutes. A history seeds without a
        tape."""

        def fresh(tape):
            return tape is not None and now - tape.read_at < timedelta(seconds=TAPE_SEED_S)

        stored, tapes = farm_db.read_farm_states(self.db), farm_db.read_buys(self.db)
        histories = {cid: fill_cost.history_from_json(
                         stored[cid].slots.get(Slot.FAV_BID.name, {}).get("history"))
                     for cid in self.histories.wanted if cid in stored}
        reads = {}
        for cid, history in histories.items():
            if history is not None:
                tape = tape_from_json(tapes.get(cid))
                reads[cid] = Read(history, tape if fresh(tape) else None)
        self.histories.read = reads
        self.saved_tapes = {cid: read.tape for cid, read in reads.items()}

    def history(self, fm):
        """The market's last fill history read, or None."""
        read = self.histories.read.get(fm.condition_id)
        return read and read.history

    def shutdown(self, reason, cancel):
        """Stop the threads and publish the stop, cancelling the live orders if asked."""
        if self.live and cancel:
            self.cancel_managed()
        self.stop.set()
        kept = self.live and not cancel and not self.args.heartbeat
        self.emit(EventKind.STOP, f"Stopped: {reason}" + ("; orders left resting" if kept else ""),
                  data={"reason": reason, "orders_kept": kept})
        try:
            self.flush(stopped_at=datetime.now(timezone.utc))
        except Exception as e:
            log(f"Warning: writing the stop to {self.args.db} failed ({e})")
        self.db.close()
        self.http.close()
        self.books.join(BOOKS_JOIN_S)

    def read_controls(self, now):
        """Commands, settings, the fill prior, and approved markets, re-read
        from the DB every cycle."""
        for command in farm_db.pending_commands(self.db):
            if command.kind == farm_db.CommandKind.STOP.value:
                if self.stop_reason is None:
                    self.stop_reason = f"stop command {command.id}"
                    self.keep_orders = bool((command.payload or {}).get("keep_orders"))
                    if self.keep_orders and self.live and self.args.heartbeat:
                        self.emit(EventKind.ALERT,
                                  "ALERT: keeping orders, but the heartbeat stops with the "
                                  "farmer and Polymarket cancels them within about 10s")
                result = "stopping, keeping orders" if self.keep_orders else "stopping"
            elif command.kind == farm_db.CommandKind.END_COOLDOWN.value:
                result = self.end_cooldown((command.payload or {}).get("condition_id"))
            else:
                result = f"unknown command {command.kind!r}"
            farm_db.consume_command(self.db, command.id, result, now)
            log(f"Command {command.id} {command.kind}: {result}")
        self.apply_settings(*farm_db.load_settings(self.db))
        self.prior = load_prior(self.db)
        self.reload(now)

    def end_cooldown(self, condition_id):
        """Send a market in COOLDOWN back to quoting, as the operator asked;
        the result for the command. The cycle's other checks still apply."""
        managed = self.markets.get(condition_id)
        if managed is None:
            return "market not managed"
        if managed.state.phase is not Phase.COOLDOWN:
            return "not in cooldown"
        previous, managed.state = managed.state, State(Phase.QUOTING)
        # The asks from before the drop would start the same cooldown again.
        managed.recent_asks.clear()
        self.emit(EventKind.PHASE,
                  f"{managed.fm.label}: {previous} -> {managed.state}, ended by operator",
                  condition_id,
                  data={"from": previous.phase.value, "to": managed.state.phase.value,
                        "reason": "ended by operator", "until": None})
        return "cooldown ended"

    def apply_settings(self, values, errors):
        for key, error in sorted(errors.items() - self.setting_errors.items()):
            self.emit(EventKind.ALERT, f"Ignoring setting {error}", data={"key": key})
        self.setting_errors = errors
        cfg = self.base_cfg._replace(**values)
        if cfg == self.cfg:
            return
        diff = {f: [old, new] for f, old, new in zip(cfg._fields, self.cfg, cfg) if old != new}
        self.emit(EventKind.SETTINGS, "Settings: " + ", ".join(
            f"{f} {old:g} -> {new:g}" for f, (old, new) in diff.items()
        ), data=diff)
        self.cfg = cfg

    def reload(self, now):
        rows = farm_db.load_approved(self.db)
        added = []
        for cid, managed in list(self.markets.items()):
            was_approved, managed.approved = managed.approved, cid in rows
            if managed.state.phase is Phase.RETIRED and managed.approved and not was_approved:
                # Re-approved after retiring: start over as if newly approved.
                del self.markets[cid]
        self.infos.wanted = frozenset(
            cid for cid in rows
            if cid not in self.markets or self.markets[cid].state.phase is not Phase.RETIRED
        )
        for cid, row in rows.items():
            managed = self.markets.get(cid)
            if managed is not None and managed.state.phase is Phase.RETIRED:
                continue
            label = row["slug"] or cid
            info = self.infos.read.get(cid)
            if info is None:
                continue
            fm = farm_market(row, info, self.cfg, now)
            if isinstance(fm, Skip):
                if self.skips.get(cid) != fm.reason:
                    self.skips[cid] = fm.reason
                    self.emit(EventKind.ALERT, f"Skipping {label}: {fm.reason}", cid)
                continue
            self.skips.pop(cid, None)
            if managed is None:
                ledger = row_ledger(row) if cid in self.cursors else None
                self.markets[cid] = Managed(fm, info, row_baseline(row), ledger, now)
                self.emit(EventKind.PHASE,
                          f"Managing {fm.label}: {fm.fav_outcome} "
                          f"p_true {p_true_text(fm.p_true)}, "
                          f"budget ${fm.naked_budget_usd:.2f}, capital ${fm.capital:.2f}, "
                          f"v {fm.v * 100:.1f}c, min {fm.min_size:g}, tick {fm.tick:g}, "
                          f"expires {fm.expires_at:%Y-%m-%d}",
                          cid, data={"from": None, "to": Phase.QUOTING.value})
                added.append(fm)
            else:
                managed.fm, managed.info = fm, info
        if self.live and added:
            self.prewarm(added)
        # Quoting or not, so a market that starts quoting has its history
        # already, but the quoting ones first: the reader takes them in order.
        quoting_first = sorted(self.active(),
                               key=lambda m: m.state.phase is not Phase.QUOTING)
        self.histories.wanted = {m.fm.condition_id: Want(m.fm.fav_token_id, self.cfg.min_fav,
                                                         m.fm.label)
                                 for m in quoting_first}

    def prewarm(self, fms):
        """Read each market's CLOB info, which the client caches per token.

        Best effort: without it the first sign of each token after a
        restart waits on the client's own tick size lookup.
        """
        def fetch(fm):
            try:
                self.client.get_clob_market_info(fm.condition_id)
            except Exception as e:
                log(f"Warning: market info for {fm.label} unavailable ({e})")

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(fetch, fms))

    def refresh_positions(self, now):
        try:
            holdings = fetch_holdings(self.http, self.user)
        except Exception as e:
            log(f"Warning: positions fetch failed ({e}); keeping the last ones")
            return
        helds = {m.fm.condition_id: position_for(m.fm, holdings) for m in self.active()}
        reads, failed, waiting = self.read_trades(helds, now) if self.live else ({}, {}, ())
        unseeded = self.live and any(m.ledger is None for m in self.active())
        ordered = self.ordered_markets() if unseeded else set()
        cursors, moves = dict(self.cursors), []
        for managed in self.active():
            fm, last_buy, held = managed.fm, managed.last_buy, helds[managed.fm.condition_id]
            cid = fm.condition_id
            since = still_since(managed.held, managed.held_since, held, now)
            if self.live:
                read = reads.get(cid)
                if read is not None:
                    fills = (read.mine, read.yours)
                    last_buy = latest_buy(last_buy, [*read.mine, *read.yours], fm)
                    cursors[cid] = read.cursor
                elif cid in failed or cid in waiting:
                    fills = None
                    cursors[cid] = cursors[cid]._replace(behind=True)
                else:
                    fills = ((), ())
                seeds_from = None
                if managed.ledger is None:
                    seeds_from = seed_from(since, cid in ordered, now)
                    fills = fills if seeds_from is not None else None
                ledger, baseline, counted = next_inventory(
                    managed.ledger, managed.baseline, held, managed.position, fills, fm,
                    last_buy, now, managed.held)
                if managed.ledger is None and ledger is not None:
                    cursors[cid] = FillCursor(int(seeds_from.timestamp()) - 1, frozenset())
            else:
                ledger, baseline = None, ratchet_baseline(managed.baseline, held)
                counted = ledger
            moves.append((managed, held, since, ledger, baseline, counted, last_buy))
        for managed, held, since, ledger, baseline, _, last_buy in moves:
            managed.held, managed.held_since, managed.last_buy = held, since, last_buy
            if (ledger, baseline) != (managed.ledger, managed.baseline):
                managed.ledger, managed.baseline = ledger, baseline
                self.unsaved.add(managed.fm.condition_id)
        if self.live:
            self.cursors = cursors
            self.save_inventory(now)
            self.note_trades_reads(reads, failed, now)
        for managed, _, _, ledger, _, counted, _ in moves:
            if ledger != counted:
                log(f"{managed.fm.label}: the farm ledger was over the holdings with no buy "
                    f"for {QUIET_S // 60} minutes; lowered fav {counted.fav:g} -> "
                    f"{ledger.fav:g}, long {counted.long:g} -> {ledger.long:g}")
        for managed in self.active():
            fm, previous = managed.fm, managed.position
            held, baseline = managed.held, managed.baseline
            read = reads.get(fm.condition_id)
            for fill in read.yours if read else ():
                self.note_manual(managed, fill)
            current = managed.position = farm_position(held, baseline)
            if previous is None:
                if current.fav_shares >= ORDER_MIN_SHARES:
                    managed.fill_mid = self.last_fill_mid(fm)
                if held != Position() or baseline != Baseline(0.0, 0.0):
                    log(f"{fm.label}: holding fav {held.fav_shares:g} @ "
                        f"{cents(held.fav_avg, fm.tick)}, long {held.long_shares:g} @ "
                        f"{cents(held.long_avg, fm.tick)}; baseline fav {baseline.fav:g}, "
                        f"long {baseline.long:g} (never sold); farming fav "
                        f"{current.fav_shares:g}, long {current.long_shares:g}")
                continue
            for slot, shares in fill_events(previous, current):
                if slot is Slot.FAV_BID:
                    mids = [m for m in (managed.fill_mid, self.fill_mid_seen(fm, now)) if m]
                    managed.fill_mid = max(mids, default=None)
                self.record_fill(managed, slot, shares)
                if slot is Slot.LONG_BID:
                    managed.naked_paused_until = now + timedelta(
                        seconds=self.cfg.naked_cooldown_s
                    )
                    self.emit(EventKind.ALERT,
                              f"ALERT {fm.label}: naked longshot fill; LONG_BID paused "
                              f"until {managed.naked_paused_until.astimezone():%H:%M:%S}",
                              fm.condition_id, slot)

    def read_trades(self, helds, now):
        """The trades of the markets this positions read asks, as
        trades_to_ask picks them from helds, {condition id: Position}:
        ({condition id: FillRead} of the ones that read, {condition id: why}
        of the ones that did not, the condition ids left to wait for the
        next read). Never raises, and moves no cursor."""
        asked, waiting = trades_to_ask(
            [MarketTrades(cid, held, self.markets[cid].baseline, self.markets[cid].ledger,
                          self.cursors.get(cid), self.markets[cid].asked_at)
             for cid, held in helds.items()])
        if waiting:
            log(f"Trades of {len(waiting)} markets wait for the next positions read "
                f"(at most {MAX_TRADE_ASKS} are asked at each)")
        if not asked:
            return {}, {}, waiting
        for cid in asked:
            self.markets[cid].asked_at = now
        try:
            farmer_ids = farm_db.farmer_orders(self.db)
        except sqlite3.Error as e:
            return {}, dict.fromkeys(asked, f"the farmer's order ids are unavailable ({e})"), \
                waiting
        reads, failed = {}, {}
        for cid in asked:
            cursor = self.cursors[cid]
            try:
                fills = fetch_fills(self.client, self.user, cid, cursor.after)
            except UnreadableTrade as e:
                failed[cid] = f"a trade cannot be read ({e})"
            except Exception as e:
                failed[cid] = f"trades unavailable ({e})"
            else:
                reads[cid] = fill_read(fills, cursor, self.markets[cid].fm, farmer_ids, now)
        return reads, failed, waiting

    def ordered_markets(self):
        """The condition ids with a farmer order on record or resting; every
        managed market's when the ids on record cannot be read."""
        try:
            recorded = set(farm_db.farmer_orders(self.db).values())
        except sqlite3.Error as e:
            log(f"Warning: the farmer's order ids are unavailable ({e}); no ledger seeds "
                f"before its holdings hold still")
            return set(self.markets)
        return recorded | {cid for cid, m in self.markets.items() if m.orders}

    def note_trades_reads(self, reads, failed, now):
        """Warn of each market whose trades were asked and not read, and
        alert when that has lasted (another_unread); log each that reads
        again."""
        for cid, why in failed.items():
            managed = self.markets[cid]
            label = managed.fm.label
            log(f"Warning: {label}: {why}; a rise in its holdings is yours until its trades read")
            managed.unread, due = another_unread(managed.unread, now)
            if due:
                self.emit(EventKind.ALERT,
                          f"ALERT {label}: no trades read in {managed.unread.reads} asks "
                          f"({why}); until they read, no fill moves its farm inventory and a "
                          f"rise in its holdings is yours", cid)
        for cid in reads:
            managed = self.markets[cid]
            if managed.unread.reads:
                log(f"{managed.fm.label}: trades read again after {managed.unread.reads} "
                    f"asks without them")
                managed.unread = Unread()

    def save_inventory(self, now):
        """Write the changed ledgers and baselines with the cursors in one
        transaction, so farm.db never holds a ledger apart from the cursor it
        was counted up to. A failed write warns and is made again with the
        next. Only once farm.db holds what the cursors counted are the order
        ids they leave no use for forgotten."""
        if self.unsaved or self.cursors != self.saved_cursors:
            rows = [(cid, self.markets[cid].ledger, self.markets[cid].baseline)
                    for cid in self.unsaved if cid in self.markets]
            try:
                farm_db.save_inventory(self.db, rows, self.cursors, now)
            except sqlite3.Error as e:
                log(f"Warning: saving the farm inventory failed ({e}); trying again at the "
                    f"next positions read")
                return
            self.unsaved.clear()
            self.saved_cursors = dict(self.cursors)
        gone = forgettable(self.unlisted, self.cursors, now)
        if gone:
            self.record_orders(gone=gone)
            for order_id in gone:
                del self.unlisted[order_id]

    def note_manual(self, managed, fill):
        """Log a fill of one of the user's own orders on a managed market. It
        is never a FILL: those are the farm's."""
        if fill.state is FillState.FAILED:
            return
        fm = managed.fm
        role = fm.role_of(fill.token_id)
        did = "bought" if fill.side is Side.BUY else "sold"
        self.emit(EventKind.MANUAL_FILL,
                  f"MANUAL_FILL {fm.label}: you {did} {fill.shares:g} {role.value} shares "
                  f"@ {cents(fill.price, fm.tick)}; not farm inventory",
                  fm.condition_id, SLOT_BY_ROLE_SIDE[(role, fill.side.value)], fill.price,
                  fill.shares,
                  data={"order_id": fill.order_id, "trade_id": fill.trade_id,
                        "taker": fill.taker, "matched_at": stamp(fill.matched_at)})

    def note_unlisted(self, markets_of, now):
        """Remember when a listing first stopped showing each id on record
        in markets_of, {order id: condition id}; an id listed again leaves
        the map, not farmer_orders."""
        self.unlisted = {order_id: self.unlisted.get(order_id) or Unlisted(cid, now)
                         for order_id, cid in markets_of.items()}

    def fill_mid_seen(self, fm, seen_at):
        """The pre_fill_mid of a fill seen at seen_at, from farm_mids."""
        since = seen_at - timedelta(seconds=FILL_MID_LOOKBACK_S)
        samples = farm_db.read_mids(self.db, fm.condition_id, since)
        return pre_fill_mid([(s.at, s.book_mid) for s in samples], seen_at)

    def last_fill_mid(self, fm):
        """The fill mid of inventory held when the farmer starts: the higher of
        the mid before the last favorite fill on record and the fill mid that
        fill recorded, which weighs the earlier fills of the same inventory."""
        fills = farm_db.read_events(self.db, condition_id=fm.condition_id,
                                    kinds=(EventKind.FILL,), limit=100)
        last = next((e for e in fills if e.slot == Slot.FAV_BID.name), None)
        if last is None:
            return None
        mids = [m for m in ((last.data or {}).get("fill_mid"), self.fill_mid_seen(fm, last.at))
                if m]
        return max(mids, default=None)

    def record_fill(self, managed, slot, shares):
        """A fill inferred from a position change, priced at the slot's resting order.

        The data API gives no fill price, so the price is that of the order
        resting in the slot at the last cycle, if there was one.
        """
        fm = managed.fm
        resting = next((o for o in managed.orders if o.slot is slot), None)
        price = resting.price if resting else None
        at = f" @ {cents(price, fm.tick)}" if resting else ""
        data = {"price_source": "resting order at the last cycle" if resting
                else "unknown: no order rested in the slot",
                "order_id": resting.id if resting else None}
        if slot is Slot.FAV_BID:
            data["fill_mid"] = managed.fill_mid
        self.emit(EventKind.FILL, f"FILL {fm.label} {slot.name} {shares:g} shares{at}",
                  fm.condition_id, slot, price, shares, data=data)

    def refresh_rewards(self, now):
        """Live only, best effort: our scoring share per market and today's earnings."""
        try:
            self.scoring = parse_reward_percentages(self.client.get_reward_percentages())
        except Exception as e:
            log(f"Warning: reward percentages unavailable ({e})")
        date = now.strftime("%Y-%m-%d")
        try:
            earnings, skipped = parse_earnings(self.client.get_earnings_for_user_for_day(date))
            if skipped:
                log(f"Warning: {skipped} earnings entries had an unexpected shape")
            farm_db.store_rewards(self.db, date, earnings, now)
        except Exception as e:
            log(f"Warning: earnings for {date} unavailable ({e})")

    def refresh_resolutions(self):
        """Gamma's view of whether each managed market is already decided.

        One batched read a minute. A failed read keeps the last answer, so a
        Gamma outage neither retires markets nor forgets a known signal.
        """
        ids = [m.fm.condition_id for m in self.active()]
        if not ids:
            return
        info = fetch_gamma(self.http, ids)
        if not info:
            log("Warning: Gamma resolution check returned nothing; keeping the last answer")
            return
        for cid in ids:
            if cid in info:
                self.resolutions[cid] = resolution_signal(info[cid])

    def market_of_token(self):
        return {token_id: cid for cid, m in self.markets.items()
                for token_id in (m.fm.fav_token_id, m.fm.long_token_id)}

    def open_orders(self, now):
        """{condition_id: Listed} for every managed market. Live: one listing,
        which also saves the ids it tells as the farmer's by expiration and
        notes the ids on record it no longer shows."""
        if not self.live:
            return {cid: Listed(list(m.sim_orders), []) for cid, m in self.markets.items()}
        try:
            saved = farm_db.farmer_orders(self.db)
        except sqlite3.Error as e:
            log(f"Warning: the farmer's order ids are unavailable ({e}); "
                f"telling its orders by expiration alone")
            saved = None
        entries = self.client.get_open_orders()
        listed = {cid: Listed([], []) for cid in self.markets}
        market_of = self.market_of_token()
        adopted = []
        for entry in entries:
            cid = market_of.get(str(entry.get("asset_id") or ""))
            if cid is None:
                continue
            fm = self.markets[cid].fm
            order = parse_open_order(entry, fm)
            if order is None:
                continue
            if placed_by_farmer(entry, fm, saved or {}):
                listed[cid].farmer.append(order)
                if saved is not None and order.id not in saved:
                    adopted.append((order.id, cid))
            else:
                listed[cid].manual.append(order)
        if saved is not None:
            if adopted:
                log(f"Recognised {len(adopted)} orders by expiration; ids saved")
            self.record_orders(placed=adopted)
            listed_ids = {e.get("id") for e in entries}
            self.note_unlisted({i: cid for i, cid in saved.items() if i not in listed_ids}, now)
        return listed

    def record_orders(self, placed=(), gone=()):
        """Write to farmer_orders; a failed write warns and never fails the cycle."""
        try:
            farm_db.record_farmer_orders(self.db, placed, gone)
        except sqlite3.Error as e:
            log(f"Warning: recording the farmer's order ids failed ({e})")

    def cycle(self):
        now = self.last_cycle_at = datetime.now(timezone.utc)
        self.read_controls(now)
        if self.stop_reason is not None:
            return
        unpositioned = any(m.position is None for m in self.active())
        if unpositioned or time.monotonic() >= self.positions_at:
            self.refresh_positions(now)
            self.positions_at = time.monotonic() + POSITIONS_S
        if time.monotonic() >= self.resolutions_at:
            self.refresh_resolutions()
            self.resolutions_at = time.monotonic() + RESOLUTION_S
        if self.live and time.monotonic() >= self.rewards_at:
            self.refresh_rewards(now)
            self.rewards_at = time.monotonic() + REWARDS_S
        if (self.live and time.monotonic() >= self.cash_at
                and any(m.backoffs for m in self.active())):
            self.refresh_cash()
            self.cash_at = time.monotonic() + CASH_S
        if time.monotonic() >= self.prune_at:
            try:
                if farm_db.prune(self.db, now):
                    self.prune_at = time.monotonic() + PRUNE_S
            except sqlite3.OperationalError as e:
                log(f"Warning: pruning farm.db failed ({e}); retrying next cycle")

        try:
            listed = self.open_orders(now)
        except Exception as e:
            # Planning on no orders would duplicate the ones actually resting.
            log(f"Warning: open orders unavailable ({e}); planning no market")
            self.flush()
            return
        active = self.active()
        books = fetch_levels(self.http, [m.fm.fav_token_id for m in active])
        plans = []
        for managed in active:
            try:
                plan = self.step_market(managed, books.get(managed.fm.fav_token_id),
                                        listed[managed.fm.condition_id], now)
            except Exception as e:
                log(f"Error on {managed.fm.label}: {e}")
                continue
            if plan is not None:
                plans.append(plan)
        try:
            placed = self.execute(plans)
        except Exception as e:
            log(f"Error executing the cycle's orders: {e}")
            placed = {}
        for plan in plans:
            try:
                self.settle(plan, placed, now)
            except Exception as e:
                log(f"Error on {plan.managed.fm.label}: {e}")
        self.flush()

    def step_market(self, managed, levels, listed, now):
        """Advance the lifecycle and plan the orders; None when there is no plan."""
        fm = managed.fm
        if levels is None:
            log(f"{fm.label}: no book this cycle")
            return None
        if managed.position is None:
            log(f"{fm.label}: no position yet; not quoting")
            return None
        if levels.tick:
            fm = managed.fm = fm._replace(tick=levels.tick)

        orders = managed.orders = listed.farmer
        book = strip_own(levels, listed.account, fm) if self.live else levels
        fm = with_book_mid(fm, book)
        book_mid = fm.book_mid
        book_ask = drop_ask(book.asks, fm.min_size)
        managed.mid_watch = watch_mid(managed.mid_watch, book_mid, now)
        fm = managed.fm = fm._replace(
            zones=fm.zones._replace(steady_mid=steady_mid(managed.mid_watch, now)))
        obs = Observation(
            mid=book_mid,
            ask=book_ask,
            recent_asks=tuple(managed.recent_asks),
            rewards_active=rewards_active(managed.info, fm.condition_id,
                                          self.total_rates.rates),
            accepting_orders=managed.info.accepting_orders,
            closed=managed.info.closed,
            approved=managed.approved,
            expires_at=fm.expires_at,
            paused=fm.paused,
            naked_paused=fm.naked_paused,
            naked_cooldown_until=managed.naked_paused_until,
            resolution=self.resolutions.get(fm.condition_id),
        )
        managed.fill_mid = held_fill_mid(managed.fill_mid, book_mid, managed.position, fm)
        sole = None
        if fm.sole_bid and naked_allowed(obs, now):
            if not supported(book, fm, managed.position, self.cfg, managed.fill_mid):
                managed.supported_since = None
            elif managed.supported_since is None:
                managed.supported_since = now
            if not support_held(managed.supported_since, managed.state.phase, now):
                sole = sole_bid_target(fm, book, managed.position, self.cfg, orders,
                                       managed.fill_mid)
        obs = obs._replace(sole_bid=sole is not None)
        previous, managed.state = managed.state, step_state(managed.state, obs, now, self.cfg)
        if book_ask is not None:
            managed.recent_asks.append((now, book_ask))
        while managed.recent_asks and (
            now - managed.recent_asks[0][0]
        ).total_seconds() > self.cfg.drop_window_s:
            managed.recent_asks.popleft()
        if managed.state != previous:
            state = managed.state
            self.emit(EventKind.PHASE, f"{fm.label}: {previous} -> {state}", fm.condition_id,
                      data={"from": previous.phase.value, "to": state.phase.value,
                            "reason": state.reason, "until": stamp(state.until)})

        target, preview = Target(book_mid, []), None
        previewing = (managed.state.phase is Phase.PAUSED
                      and step_state(managed.state, obs._replace(paused=False), now,
                                     self.cfg).phase is Phase.QUOTING)
        if managed.state.phase is Phase.SOLE_BID:
            target = sole
        elif managed.state.phase in EXITS_REST:
            target = quotes_at(fm, book, managed.position, self.cfg, False, None,
                               fill_mid=managed.fill_mid)
        elif managed.state.phase is Phase.QUOTING or previewing:
            planned = target_orders(
                fm, book, managed.position, self.cfg, naked_allowed(obs, now),
                market_outlook(fm, self.total_rates.rates, self.history(fm), self.prior,
                               self.cfg, now, any_floor=True),
                fill_mid=managed.fill_mid, resting=orders,
            )
            if previewing:
                preview = planned
            else:
                target = around_kept_bid(planned, orders, fm, book, managed.position,
                                         self.cfg, naked_allowed(obs, now), managed.fill_mid)
        actions = without_backed_off(
            reconcile(target, orders, fm, managed.position, self.cfg),
            managed.backoffs,
            now,
        )
        self.report(managed, target, orders, actions)
        return Plan(managed, levels, book_mid, target, preview, orders, actions, listed.account)

    def settle(self, plan, placed, now):
        """Back off rejected slots, publish the market's view, and retire it if due."""
        managed = plan.managed
        fm = managed.fm
        for (condition_id, slot), accepted in placed.items():
            if condition_id != fm.condition_id:
                continue
            if accepted:
                managed.backoffs.pop(slot, None)
                continue
            backoff = managed.backoffs[slot] = next_backoff(managed.backoffs.get(slot), now)
            self.emit(EventKind.BACKOFF,
                      f"  {slot.name} on {fm.label}: backing off {backoff.delay_s:g}s",
                      fm.condition_id, slot,
                      data={"until": stamp(backoff.until), "attempts": backoff.attempts})
        managed.snapshot = self.market_state(plan, now)
        if (managed.mid_sampled_at is None
                or (now - managed.mid_sampled_at).total_seconds() >= MID_SAMPLE_S):
            managed.mid_sampled_at = now
            self.mids.append(mid_sample(managed.snapshot))
        if managed.state.phase is Phase.QUOTING and plan.book_mid is not None and (
                managed.book_sampled_at is None
                or (now - managed.book_sampled_at).total_seconds() >= farm_books.BOOK_SAMPLE_S):
            managed.book_sampled_at = now
            self.book_samples.append(farm_books.sample(
                fm.condition_id, now, plan.book_mid, plan.levels.bids, plan.levels.asks,
                [(o.slot.name, o.price, o.size_remaining) for o in plan.account]))
        if managed.state.phase is Phase.RETIRED:
            self.retire(managed, now)

    def market_state(self, plan, now):
        managed, levels, book_mid, target, preview, orders, actions, account = plan
        fm, state = managed.fm, managed.state
        q1, q2 = q_totals(target.intents)
        return farm_db.FarmState(
            condition_id=fm.condition_id,
            updated_at=now,
            phase=state.phase.value,
            phase_reason=state.reason,
            phase_until=state.until,
            book_mid=book_mid,
            mid=target.mid,
            q1=q1,
            q2=q2,
            capital_usd=fm.capital,
            naked_used_usd=naked_used(managed.position, orders),
            position=position_view(managed.held, managed.baseline, managed.position),
            slots=slot_views(state, orders, target, preview, actions, managed.backoffs, fm,
                             managed.position, self.cfg, self.history(fm)),
            book=book_view(levels, account, target.mid or book_mid, fm),
            naked_paused_until=managed.naked_paused_until,
            backoff={slot.name: {"until": stamp(b.until), "attempts": b.attempts}
                     for slot, b in managed.backoffs.items()},
            scoring_pct=self.scoring.get(fm.condition_id) if self.live else None,
        )

    def report(self, managed, target, orders, actions):
        fm = managed.fm
        q1, q2 = q_totals(target.intents)
        cancelled = {i for a in actions if isinstance(a, Cancel) for i in a.order_ids}
        placed = sum(isinstance(a, Place) for a in actions)
        held = len(orders) - len(cancelled)
        mid = cents(target.mid, fm.tick) if target.mid is not None else "--"
        best = target.fav.best
        fav = (f"bid {cents(best.price, fm.tick)} net {signed_usd(best.net_per_day)}/day"
               if best else target.fav.reason or "no bid")
        summary = (f"{fm.label}: {managed.state.phase.value} mid {mid} "
                   f"Q1 {q1:.1f} Q2 {q2:.1f} | {fav} | hold {held} cancel {len(cancelled)} "
                   f"place {placed}")
        if summary != managed.last_summary:
            managed.last_summary = summary
            log(summary)
        slot_order = list(Slot)
        for o in sorted(orders, key=lambda o: slot_order.index(o.slot)):
            if o.id not in cancelled:
                continue
            s = order_score(o.slot, o.price, target.mid, fm.v) if target.mid else 0.0
            self.emit(EventKind.CANCEL,
                      f"  CANCEL {o.slot.name:8} {cents(o.price, fm.tick):>7} x "
                      f"{o.size_remaining:>9.2f}  score {s:.3f}  {fm.label}",
                      fm.condition_id, o.slot, o.price, o.size_remaining, s,
                      data={"order_id": o.id})
        for a in actions:
            if isinstance(a, Place):
                i = a.intent
                self.emit(EventKind.PLACE,
                          f"  PLACE  {i.slot.name:8} {cents(i.price, fm.tick):>7} x "
                          f"{i.size:>9.2f}  score {i.score:.3f}  {fm.label}",
                          fm.condition_id, i.slot, i.price, i.size, i.score)

    def execute(self, plans):
        """Carry out every plan's actions, all cancels before any place.

        Returns {(condition_id, slot): whether its place was accepted}.
        """
        placed = {(p.managed.fm.condition_id, a.intent.slot): False
                  for p in plans for a in p.actions if isinstance(a, Place)}
        if not self.live:
            for p in plans:
                self.simulate(p.managed, p.actions)
            return dict.fromkeys(placed, True)
        self.cancel_planned(plans)
        for fm, i in self.post_planned(plans):
            placed[(fm.condition_id, i.slot)] = True
        return placed

    def simulate(self, managed, actions):
        """Dry run: carry the actions out on the market's simulated orders."""
        cancelled = {i for a in actions if isinstance(a, Cancel) for i in a.order_ids}
        kept = [o for o in managed.sim_orders if o.id not in cancelled]
        for a in actions:
            if isinstance(a, Place):
                self.sim_ids += 1
                i = a.intent
                kept.append(LiveOrder(f"sim-{self.sim_ids}", i.slot, i.token_id,
                                      i.side, i.price, i.size))
        managed.sim_orders = kept

    def cancel_planned(self, plans):
        """Every plan's cancels in one call."""
        fm_of = {order_id: p.managed.fm for p in plans for a in p.actions
                 if isinstance(a, Cancel) for order_id in a.order_ids}
        if not fm_of:
            return
        try:
            resp = self.client.cancel_orders(list(fm_of))
        except Exception as e:
            for fm in {fm.condition_id: fm for fm in fm_of.values()}.values():
                self.emit(EventKind.ALERT, f"  cancel failed on {fm.label}: {e}",
                          fm.condition_id)
            return
        failed = (resp or {}).get("not_canceled") or {}
        for order_id, why in dict(failed).items():
            fm = fm_of.get(order_id)
            self.emit(EventKind.ALERT, f"  cancel {order_id} failed: {why}",
                      fm.condition_id if fm else None, data={"order_id": order_id})

    def post_planned(self, plans):
        """Sign every plan's places and post them in shared batches.

        Returns the (fm, intent) of each place the CLOB accepted.
        """
        signed = []
        for p in plans:
            fm = p.managed.fm
            self.refresh_tick(fm, {a.intent.token_id for a in p.actions if isinstance(a, Place)})
            options = PartialCreateOrderOptions(tick_size=f"{fm.tick:g}", neg_risk=fm.neg_risk)
            expiration = gtd_expiration(fm)
            for a in p.actions:
                if isinstance(a, Place):
                    i = a.intent if a.intent.side == BUY else self.sellable(fm, a.intent)
                    try:
                        order = self.client.create_order(
                            exchange.order_args(i.token_id, fm.by_position, price=i.price,
                                                size=i.size, side=i.side, expiration=expiration),
                            options,
                        )
                        signed.append((fm, i, order))
                    except Exception as e:
                        self.emit(EventKind.ALERT,
                                  f"  sign {i.slot.name} failed on {fm.label}: {e}",
                                  fm.condition_id, i.slot)
        accepted = []
        for chunk in chunks(signed, POST_BATCH_LIMIT):
            try:
                responses = self.client.post_orders(
                    [PostOrdersV2Args(order=o, orderType=OrderType.GTD) for _, _, o in chunk],
                    post_only=True,
                )
            except Exception as e:
                by_market = {}
                for fm, _, _ in chunk:
                    by_market.setdefault(fm.condition_id, []).append(fm)
                for fms in by_market.values():
                    self.emit(EventKind.ALERT,
                              f"  post of {len(fms)} orders failed on {fms[0].label}: {e}",
                              fms[0].condition_id)
                continue
            placed = []
            for (fm, i, _), resp in zip(chunk, responses if isinstance(responses, list) else []):
                if not isinstance(resp, dict) or not resp.get("success") or resp.get("errorMsg"):
                    self.emit(EventKind.REJECT,
                              f"  {i.slot.name} {cents(i.price, fm.tick)} rejected on "
                              f"{fm.label}: {resp}",
                              fm.condition_id, i.slot, i.price, i.size, i.score,
                              data={"response": resp if isinstance(resp, dict) else str(resp)})
                else:
                    accepted.append((fm, i))
                    if resp.get("orderID"):
                        placed.append((resp["orderID"], fm.condition_id))
            self.record_orders(placed=placed)
        return accepted

    def sellable(self, fm, intent):
        """The ask sized to the shares the CLOB holds of its token: the data
        API books each fill to the cent, so its position can overstate them.
        As planned when the balance cannot be read."""
        # The CLOB keeps a v2 market's shares under an asset type of their own,
        # which the SDK has no name for.
        asset_type = "CONDITIONAL-V2" if fm.by_position else AssetType.CONDITIONAL
        try:
            resp = self.client.get_balance_allowance(BalanceAllowanceParams(
                asset_type=asset_type, token_id=intent.token_id))
            held = round_size_down(int(resp["balance"]) / 1e6)
        except Exception as e:
            log(f"Warning: {intent.slot.name} balance on {fm.label} unavailable ({e}); "
                f"placing as planned")
            return intent
        return intent._replace(size=min(intent.size, held))

    def refresh_tick(self, fm, token_ids):
        """Re-read the market's CLOB info when the client's cached tick for a
        token about to be signed is coarser than the book's.

        The client caches a token's tick for the life of the process and
        refuses to sign finer, and Polymarket narrows a market's tick past
        0.96. Best effort: on failure the signing fails and alerts.
        """
        try:
            if any(float(self.client.get_tick_size(t)) > fm.tick for t in token_ids):
                self.client.get_clob_market_info(fm.condition_id)
        except Exception as e:
            log(f"Warning: tick size of {fm.label} unavailable ({e})")

    def retire(self, managed, now):
        fm, reason = managed.fm, managed.state.reason
        managed.sim_orders = []
        if self.live:
            farm_db.mark_retired(self.db, fm.condition_id, reason)
            managed.ledger = None
            self.cursors.pop(fm.condition_id, None)
            self.unsaved.add(fm.condition_id)
            self.save_inventory(now)
            line = f"{fm.label}: retired ({reason}); orders cancelled"
        else:
            line = f"{fm.label}: retired ({reason}); dry run leaves markets unchanged"
        self.emit(EventKind.RETIRE, line, fm.condition_id, data={"reason": reason})

    def check_collateral(self):
        planned = sum(capital_room(m.fm, m.position)
                      for m in self.active() if m.position is not None)
        try:
            balance = self.cash_usd = collateral_usd(self.client)
        except Exception as e:
            log(f"Warning: collateral balance check failed ({e})")
            return
        log(f"Collateral ${balance:,.2f}; favorite bids plan up to ${planned:,.2f}")
        if balance < planned:
            self.emit(EventKind.ALERT,
                      "Warning: collateral is short of the planned favorite bids; "
                      "the CLOB will reject the bids it cannot fund",
                      data={"balance_usd": balance, "planned_usd": planned})

    def refresh_cash(self):
        """Retry every backed-off slot at once when the wallet's cash has risen.

        A rise is usually the user freeing cash for bids the CLOB rejected as
        unfunded, which would otherwise wait out up to BACKOFF_MAX_S.
        """
        try:
            cash = collateral_usd(self.client)
        except Exception as e:
            log(f"Warning: collateral balance check failed ({e})")
            return
        if self.cash_usd is not None and cash > self.cash_usd:
            backed_off = [m for m in self.active() if m.backoffs]
            for managed in backed_off:
                managed.backoffs.clear()
            if backed_off:
                self.emit(EventKind.BACKOFF,
                          f"Cash rose ${self.cash_usd:,.2f} -> ${cash:,.2f}; "
                          f"retrying {len(backed_off)} backed-off markets now",
                          data={"from_usd": self.cash_usd, "to_usd": cash,
                                "markets": len(backed_off)})
        self.cash_usd = cash

    def cancel_managed(self):
        """Cancel the farmer's open orders on the managed markets: one listing,
        one cancel.

        Orders left resting while the farmer is down are what stopping
        guards against, so a failed listing cancels the ids on record
        instead, and a failed cancel is tried again market by market.
        """
        try:
            ids = {cid: [o.id for o in listed.farmer]
                   for cid, listed in self.open_orders(datetime.now(timezone.utc)).items()
                   if listed.farmer}
        except Exception as e:
            log(f"Warning: open orders unavailable ({e}); cancelling the order ids on record")
            ids = self.recorded_ids()
        if not ids:
            return
        failed = {}
        try:
            resp = self.client.cancel_orders([i for order_ids in ids.values() for i in order_ids])
            failed.update((resp or {}).get("not_canceled") or {})
        except Exception as e:
            log(f"Warning: bulk cancel failed ({e}); cancelling market by market")
            for cid, order_ids in list(ids.items()):
                try:
                    resp = self.client.cancel_orders(order_ids)
                    failed.update((resp or {}).get("not_canceled") or {})
                except Exception as e:
                    del ids[cid]
                    self.emit(EventKind.ALERT,
                              f"Warning: cancelling {len(order_ids)} orders on "
                              f"{self.markets[cid].fm.label} failed ({e}); "
                              f"they rest until they expire", cid)
        for cid, order_ids in ids.items():
            label = self.markets[cid].fm.label
            n = sum(order_id not in failed for order_id in order_ids)
            self.emit(EventKind.CANCEL, f"Cancelled {n} orders on {label}", cid)
            for order_id in order_ids:
                if order_id in failed:
                    self.emit(EventKind.ALERT,
                              f"Warning: cancelling {order_id} on {label} failed "
                              f"({failed[order_id]})", cid, data={"order_id": order_id})

    def recorded_ids(self):
        try:
            recorded = farm_db.farmer_orders(self.db)
        except sqlite3.Error as e:
            log(f"Warning: the farmer's order ids are unavailable ({e}); cancelling none")
            return {}
        return {cid: ids for cid in self.markets
                if (ids := [i for i, on in recorded.items()
                            if on == cid and i not in self.unlisted])}


def heartbeat(client, stop):
    """Keep the CLOB's dead-man switch fed; the server chains heartbeat ids."""
    heartbeat_id = ""
    while not stop.is_set():
        try:
            resp = client.post_heartbeat(heartbeat_id)
            heartbeat_id = (resp or {}).get("heartbeat_id") or heartbeat_id
        except Exception as e:
            log(f"Warning: heartbeat failed ({e})")
        stop.wait(HEARTBEAT_S)


def run(args, client=None):
    """Farm until stopped. client is the authenticated CLOB client of a live run."""
    farmer = Farmer(args, config_from(args), client)
    if not farmer.user:
        log("Error: POLYMARKET_FUNDER_ADDRESS is not set; positions cannot be read")
        raise SystemExit(1)

    def on_sigterm(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, on_sigterm)

    threading.Thread(target=farmer.total_rates.run, daemon=True).start()
    if args.live and args.heartbeat:
        threading.Thread(target=heartbeat, args=(client, farmer.stop), daemon=True).start()
        log("Heartbeat on: if it stops for 10s Polymarket cancels this key's open orders")

    reason, cancel = "--once finished", False
    try:
        farmer.start()
        # Only now: start() reads the first records and seeds the histories
        # itself, and only one thread may write each.
        threading.Thread(target=farmer.infos.run, daemon=True).start()
        threading.Thread(target=farmer.histories.run, daemon=True).start()
        farmer.books.start()
        while True:
            started = time.monotonic()
            try:
                farmer.cycle()
            except Exception as e:
                log(f"Cycle failed: {e}")
            if farmer.stop_reason is not None:
                reason, cancel = farmer.stop_reason, not farmer.keep_orders
                log("Stopping")
                break
            if args.once:
                break
            time.sleep(max(0.0, args.interval - (time.monotonic() - started)))
    except KeyboardInterrupt:
        reason, cancel = "interrupted", not args.keep_orders
        log("Stopping")
    except BaseException as e:
        reason, cancel = f"crashed: {e!r}", True
        raise
    finally:
        farmer.shutdown(reason, cancel)


def config_from(args):
    return FarmConfig(
        capital=args.capital,
        max_lead=args.max_lead,
        ask_offset=args.ask_offset,
        min_capture=args.min_capture,
        ev_margin=args.ev_margin,
        min_fav=args.min_fav,
        min_low_score=args.min_low_score,
        keep_ratio=args.keep_ratio,
        drop_threshold=args.drop_threshold,
        drop_window_s=args.drop_window,
        cooldown_s=args.cooldown,
        naked_cooldown_s=args.naked_cooldown,
        free_cap_usd=args.free_cap,
        expiry_buffer_days=args.expiry_buffer_days,
        hurdle_rate=args.hurdle_rate,
    )


def build_parser():
    parser = argparse.ArgumentParser(
        prog="python -m farm.reward_farmer",
        description=(
            "Farm Polymarket liquidity rewards on the markets approved in the "
            "screener's SQLite file. Dry run unless --live."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python -m farm.reward_farmer                          # dry run, forever
  python -m farm.reward_farmer --db scratch.db --once   # one dry-run cycle
  python -m farm.reward_farmer --live --capital 300     # real orders
        """,
    )
    parser.add_argument("--db", help=f"SQLite file (default: farm.db {data_dir.LOCATION_HELP})")
    parser.add_argument("--live", action="store_true",
                        help="Sign and post real orders (default: dry run)")
    parser.add_argument("--key-stdin", action="store_true",
                        help="Live only: read the wallet key from one line of standard input, "
                             "not from the environment or Bitwarden")
    parser.add_argument("--once", action="store_true", help="Run one cycle and exit")
    stopping = parser.add_mutually_exclusive_group()
    stopping.add_argument(
        "--keep-orders", action="store_true",
        help=(
            "Live only: Ctrl+C and SIGTERM leave the managed orders resting instead "
            "of cancelling them. They rest unmanaged until the farmer starts again: "
            "no cooldowns, retirement, or fill handling, and they expire only at "
            "their GTD date. A crash still cancels them. Not with --heartbeat, which "
            "cancels them 10s after the farmer stops."
        ),
    )
    stopping.add_argument(
        "--heartbeat", action="store_true",
        help=(
            "Live only: post a heartbeat every 5s. WARNING: if heartbeats then "
            "stop for 10s (crash, network loss, sleep), Polymarket cancels ALL "
            "open orders owned by these API credentials, which may include "
            "orders placed by your other tools; whether the scope is the API "
            "key or the whole account is undocumented. Off by default."
        ),
    )
    for flag, kind, default, help_text in (
        ("--interval", float, 5.0, "Seconds between cycles"),
        ("--capital", float, 500.0, "Most USD a market's favorite bid may be, favorite "
                                    "inventory at cost included. The farmer rests the "
                                    "size at or under it that nets the most"),
        ("--max-lead", float, 0.005, "Most the favorite bid may sit above the best bid "
                                     "already in the book. 0 joins it"),
        ("--ask-offset", float, 0.01, "Favorite ask distance above the midpoint"),
        ("--min-capture", float, 0.005, "Favorite and longshot ask minimum above average cost"),
        ("--ev-margin", float, 0.02, "Favorite bid maximum is p_true minus this"),
        ("--min-fav", float, 0.90, "Stop quoting below this favorite midpoint"),
        ("--min-low-score", float, 0.10, "The longshot bid never sits above the cheapest "
                                         "price scoring this per share"),
        ("--keep-ratio", float, 0.8, "Keep an order scoring at least this share of its "
                                     "target, a favorite bid earning this share of the "
                                     "best net"),
        ("--drop-threshold", float, 0.03, "Fall in the favorite's best ask that triggers "
                                          "a cooldown"),
        ("--drop-window", float, 60.0, "Seconds over which the ask's fall is measured"),
        ("--cooldown", float, 600.0, "Seconds without quotes after an ask drop"),
        ("--naked-cooldown", float, 3600.0, "Seconds without a longshot bid after "
                                            "a longshot fill"),
        ("--free-cap", float, DEFAULT_FREE_CAP, "Most USD a longshot bid in the free zone "
                                                "may cost where the market's naked budget "
                                                "is less"),
        ("--expiry-buffer-days", float, 7.0, "Retire this many days before the end date"),
        ("--hurdle-rate", float, 0.40, "Yearly return capital must beat; a filled share "
                                       "costs its price minus what it sells for, "
                                       "discounted at this rate over the weeks the sale "
                                       "takes"),
    ):
        parser.add_argument(flag, type=kind, default=default,
                            help=f"{help_text} (default: {default:g})")
    return parser


def connect(args):
    """An authenticated client for a live run, or None after saying why there is none."""
    from polymarket import client as polymarket_client
    from polymarket import keys

    with httpx.Client() as http:
        verdict = region.check(http)
    log(f"Region: {verdict.message}.")
    if not verdict.allowed:
        log("Not started: a live farmer would place orders from here. "
            "Start it without --live for a dry run.")
        return None
    try:
        return polymarket_client.connect(read_key(args.key_stdin))
    except (keys.KeyUnavailable, polymarket_client.ConfigError) as e:
        log(f"Error: {e}")
        return None


def read_key(from_stdin):
    from polymarket import keys

    if not from_stdin:
        return keys.load_private_key(lambda: getpass.getpass("Bitwarden master password: "))
    return keys.read_stdin_key(sys.stdin)


def main(argv=None):
    load_dotenv(data_dir.REPO / ".env")
    _make_output_safe()
    args = build_parser().parse_args(argv)
    try:
        args.db = data_dir.farm_db_path(args.db)
    except data_dir.NoDataDir as e:
        log(f"Not started: {e}.")
        return 1
    client = None
    if args.live:
        client = connect(args)
        if client is None:
            return 1
    run(args, client)
    return 0


if __name__ == "__main__":
    sys.exit(main())
