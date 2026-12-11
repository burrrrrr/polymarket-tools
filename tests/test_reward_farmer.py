import functools
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import httpx

from farm import farm_books, farm_db, fill_cost, reward_farmer, reward_screener
from farm.farm_db import CommandKind, FillCursor
from farm.reward_farmer import (
    QUIET_S,
    SEED_STILL_S,
    SETTLE_MAX_S,
    UNLISTED_GRACE_S,
    Baseline,
    Cancel,
    FarmConfig,
    FarmLedger,
    FarmMarket,
    LastBuy,
    LiveOrder,
    MarketInfo,
    Observation,
    Phase,
    Place,
    Position,
    Slot,
    State,
    Farmer,
    around_kept_bid,
    ask_dropped,
    build_parser,
    capital_room,
    config_from,
    drop_ask,
    ev_cap,
    farm_position,
    fill_events,
    healed_ledger,
    keep_failure,
    latest_buy,
    market_outlook,
    moved_ledger,
    naked_allowed,
    new_fills,
    next_backoff,
    next_inventory,
    order_score,
    placed_by_farmer,
    quotes_at,
    ratchet_baseline,
    reconcile,
    rewards_active,
    seed_ledger,
    settled_baseline,
    sole_bid_target,
    sole_long_allowed,
    step_state,
    strip_own,
    support_held,
    supported,
    target_orders,
    value_of,
    without_backed_off,
)
from farm.exit_value import TAPE_ROWS_FARMER, BuyTape, Piece, Sweep, tape_to_json
from farm.fill_cost import DISTANCES, FillCurve, History
from farm.reward_screener import (
    Read,
    Zones,
    fav_bid_candidates,
    over_max_return,
    round_size_down,
    round_size_up,
    under_free_return,
)
from polymarket.books import Levels
from polymarket.orders import Side
from polymarket.trades import Fill, FillState
from test_reward_screener import MISTRAL_BOOK, MISTRAL_BOOK_BID_GONE

NOW = datetime(2026, 10, 4, 12, 0, tzinfo=timezone.utc)
FAV, LONG = "fav-token", "long-token"

CFG = FarmConfig(
    capital=500.0,
    max_lead=0.005,
    ask_offset=0.01,
    min_capture=0.005,
    ev_margin=0.01,
    min_fav=0.90,
    min_low_score=0.10,
    keep_ratio=0.8,
    drop_threshold=0.03,
    drop_window_s=60.0,
    cooldown_s=600.0,
    naked_cooldown_s=3600.0,
    free_cap_usd=300.0,
    expiry_buffer_days=7.0,
    hurdle_rate=0.40,
)


def market(**changes):
    fields = dict(
        condition_id="0xc0nd",
        slug="test-market",
        question="Test?",
        end_date=NOW + timedelta(days=100),
        neg_risk=False,
        tick=0.001,
        fav_token_id=FAV,
        fav_outcome="No",
        rate_per_day=100.0,
        v=0.035,
        min_size=50.0,
        long_token_id=LONG,
        p_true=0.995,
        naked_budget_usd=25.0,
        expires_at=NOW + timedelta(days=93),
        capital=500.0,
        # 100 days to the end date, where a longshot bid may rest up to 4.8c
        # and offers under 5% a year up to 1.3c. No midpoint has been watched,
        # so the free zone is closed and the naked budget limits every price.
        zones=Zones(100 / 365.25),
    )
    fields.update(changes)
    return FarmMarket(**fields)


def steady(mid, days=100):
    """The zones of a market `days` from its end date whose midpoint has held
    at mid for the dwell: the free zone is open."""
    return Zones(days / 365.25, mid)


# Favorite mid 0.99: the cheapest scoring longshot bid is 0.1c, which 100
# days out offers a favorite buyer 0.4% a year.
FLOOR_BOOK = Levels(bids=[(0.985, 1000.0)], asks=[(0.995, 1000.0)], tick=0.001)
# Favorite mid 0.96: no longshot bid under 0.6c scores and the cheapest scoring
# 0.10 is 1.7c (BUDGET). Balancing the full favorite bid there costs $35.83.
BUDGET_BOOK = Levels(bids=[(0.95, 1000.0)], asks=[(0.97, 1000.0)], tick=0.001)

# The favorite bid sits 1.1c under the midpoint in both books, the deepest
# price scoring at least 0.45 with a 3.5c max spread: (2.4 / 3.5)^2.
SCORE_FAV = (0.024 / 0.035) ** 2
# Longshot bid at 0.1c against a 1c longshot mid: (2.6 / 3.5)^2.
SCORE_LOW_FLOOR = (0.026 / 0.035) ** 2
# Longshot bid at 1.7c against a 4c longshot mid: (1.2 / 3.5)^2.
SCORE_LOW_BUDGET = (0.012 / 0.035) ** 2


# The Mistral market on its approved terms.
MISTRAL = market(v=0.085, min_size=20.0, p_true=0.96, naked_budget_usd=10.0)
MISTRAL_CFG = CFG._replace(ev_margin=0.02)


def by_slot(target):
    return {i.slot: i for i in target.intents}


def q_sums(target):
    q_one = sum(i.score * i.size for i in target.intents if i.slot in (Slot.FAV_BID, Slot.LONG_ASK))
    q_two = sum(i.score * i.size for i in target.intents if i.slot in (Slot.FAV_ASK, Slot.LONG_BID))
    return q_one, q_two


def curve(*rates):
    """Fills drawn from the market's history: these rates from the first of
    DISTANCES, the last one held to the end."""
    return FillCurve(rates + rates[-1:] * (len(DISTANCES) - len(rates)), True, 0.0)


# A quiet market: a sweep reaches a bid at the midpoint about once a month,
# and one 3c under about once a quarter.
QUIET = curve(0.033, 0.03, 0.027, 0.024, 0.021, 0.018, 0.015, 0.011)
# A sweep reaches 1c under the midpoint every day, and never 1.5c.
SWEPT = curve(1.0, 1.0, 1.0, 1.0, 1.0, 0.0)
# A scan's fill prior, and a market history with no sweeps in 60 days.
PRIOR = fill_cost.DEFAULT_PRIOR._replace(markets=40, at=NOW)
NO_SWEEPS = History((0,) * len(DISTANCES), 60.0, NOW, 0.90, 0, 0.0)
NO_BUYS = BuyTape((), NOW, NOW.timestamp() - 60 * 86400)


def outlook_with(fm, fills, cfg=CFG):
    """The market's Outlook at the scan's rate, with these fills."""
    return market_outlook(fm, None, None, PRIOR, cfg, NOW)._replace(fills=fills)


def plan(fm, book, position=Position(), cfg=CFG, naked=True, fills=QUIET, resting=()):
    """target_orders against a book with these orders resting, valued at the
    scan's rate with these fills."""
    return target_orders(fm, book, position, cfg, naked, outlook_with(fm, fills, cfg),
                         resting=resting)


def bid_value(fm, book, price, size=None, position=Position(), fills=QUIET, fill_mid=None):
    """The QuoteValue of the orders planned around a favorite bid at price,
    of all the capital left unless a size is given."""
    target = quotes_at(fm, book, position, CFG, True, price, size, fill_mid)
    return value_of(target, fm, book, position, CFG, outlook_with(fm, fills), fill_mid)


class BalancingTest(unittest.TestCase):
    """The orders around a favorite bid at a given price."""

    def test_flat_floor_market_balances_fav_bid_with_floor_long_bid(self):
        target = quotes_at(market(), FLOOR_BOOK, Position(), CFG, True, 0.979)
        intents = by_slot(target)
        self.assertEqual(set(intents), {Slot.FAV_BID, Slot.LONG_BID})
        fav, low = intents[Slot.FAV_BID], intents[Slot.LONG_BID]
        self.assertEqual(fav.price, 0.979)
        self.assertEqual(fav.size, 510.72)
        self.assertEqual((fav.token_id, fav.side), (FAV, "BUY"))
        self.assertAlmostEqual(fav.score, SCORE_FAV)
        self.assertEqual(low.price, 0.001)
        self.assertEqual((low.token_id, low.side), (LONG, "BUY"))
        self.assertAlmostEqual(low.score, SCORE_LOW_FLOOR)
        q_one, q_two = q_sums(target)
        self.assertGreaterEqual(q_two, q_one)
        self.assertLess(q_two - q_one, low.score * 0.01 + 1e-9)

    def test_fav_inventory_covers_q_two_and_shrinks_long_bid(self):
        flat = by_slot(quotes_at(market(), FLOOR_BOOK, Position(), CFG, True, 0.979))
        held = Position(fav_shares=100.0, fav_avg=0.97)
        target = quotes_at(market(), FLOOR_BOOK, held, CFG, True, 0.979)
        intents = by_slot(target)
        ask = intents[Slot.FAV_ASK]
        self.assertEqual((ask.token_id, ask.side, ask.price, ask.size), (FAV, "SELL", 0.999, 100.0))
        self.assertAlmostEqual(ask.score, SCORE_LOW_FLOOR)
        # Inventory at cost uses part of the capital: (500 - 97) / 0.979.
        self.assertEqual(intents[Slot.FAV_BID].size, 411.64)
        self.assertLess(intents[Slot.LONG_BID].size, flat[Slot.LONG_BID].size)
        q_one, q_two = q_sums(target)
        self.assertGreaterEqual(q_two, q_one)
        expected_long = (q_one - ask.score * ask.size) / SCORE_LOW_FLOOR
        self.assertAlmostEqual(intents[Slot.LONG_BID].size, expected_long, delta=0.01)

    def test_fav_inventory_covering_all_of_q_one_needs_no_long_bid(self):
        held = Position(fav_shares=300.0, fav_avg=0.97)
        intents = by_slot(quotes_at(market(), FLOOR_BOOK, held, CFG, True, 0.979))
        self.assertIn(Slot.FAV_ASK, intents)
        self.assertIn(Slot.FAV_BID, intents)
        self.assertNotIn(Slot.LONG_BID, intents)

    def test_binding_budget_caps_long_bid_and_trims_fav_bid(self):
        fm = market(p_true=0.98, naked_budget_usd=25.0)
        target = quotes_at(fm, BUDGET_BOOK, Position(), CFG, True, 0.949)
        intents = by_slot(target)
        low, fav = intents[Slot.LONG_BID], intents[Slot.FAV_BID]
        self.assertEqual(low.price, 0.017)
        self.assertAlmostEqual(low.score, SCORE_LOW_BUDGET)
        self.assertLessEqual(low.price * low.size, 25.0)
        self.assertEqual(low.size, 1470.58)
        # Untrimmed the bid would be 500 / 0.949 = 526.87 shares.
        self.assertEqual(fav.price, 0.949)
        expected_fav = low.size * SCORE_LOW_BUDGET / SCORE_FAV
        self.assertAlmostEqual(fav.size, expected_fav, delta=0.01)
        q_one, q_two = q_sums(target)
        self.assertLessEqual(q_one, q_two + 1e-9)

    def test_a_free_long_bid_over_the_naked_budget_leaves_the_fav_bid_whole(self):
        # The 0.1c bid costs $0.44. Neither a $0.30 budget nor a $5 one
        # that 10 longshot shares held at $1 have used up limits it. 10
        # shares are under the 50-share minimum, so no exit rests for them.
        held = steady(0.99)
        used_up = (market(naked_budget_usd=5.0, zones=held),
                   Position(long_shares=10.0, long_avg=1.0))
        for fm, position in ((market(naked_budget_usd=0.3, zones=held), Position()), used_up):
            with self.subTest(budget=fm.naked_budget_usd):
                target = quotes_at(fm, FLOOR_BOOK, position, CFG, True, 0.979)
                intents = by_slot(target)
                fav, low = intents[Slot.FAV_BID], intents[Slot.LONG_BID]
                self.assertEqual((fav.price, fav.size), (0.979, 510.72))
                self.assertEqual((low.price, low.size), (0.001, 435.17))
                q_one, q_two = q_sums(target)
                self.assertGreaterEqual(q_two, q_one)

    def test_the_long_bid_stays_at_its_free_price_as_the_fav_bid_outgrows_the_budget(self):
        # $1 buys 1,000 shares at 0.1c, which balance 1,173 favorite shares
        # at 97.9c. The longshot bid stays at 0.1c and covers the whole
        # favorite bid on both sides of that size.
        for capital in (100.0, 1000.0, 1200.0, 20000.0):
            with self.subTest(capital=capital):
                fm = market(capital=capital, naked_budget_usd=1.0, zones=steady(0.99))
                target = quotes_at(fm, FLOOR_BOOK, Position(), CFG, True, 0.979)
                intents = by_slot(target)
                self.assertEqual(intents[Slot.LONG_BID].price, 0.001)
                self.assertEqual(intents[Slot.FAV_BID].size, round_size_down(capital / 0.979))
                q_one, q_two = q_sums(target)
                self.assertGreaterEqual(q_two, q_one)

    def test_the_lowest_tick_costing_too_much_gives_way_to_the_next_free_price(self):
        # At a 0.9655 midpoint with v 3.5c a 0.1c share scores 0.0018, $0.54
        # for each unit of score, just over the $0.50 a bid sized without
        # the budget may cost. A 0.2c share scores 0.0051, $0.39 a unit, and
        # 100 days out offers 0.7% a year: 50,282.71 of them, $100.57, cover
        # the 523.56 favorite shares $500 buys, on a $25 budget.
        book = Levels(bids=[(0.961, 1000.0)], asks=[(0.97, 1000.0)], tick=0.001)
        fm = market(p_true=0.98, naked_budget_usd=25.0, zones=steady(0.9655))
        intents = by_slot(quotes_at(fm, book, Position(), CFG, True, 0.955))
        fav, low = intents[Slot.FAV_BID], intents[Slot.LONG_BID]
        self.assertEqual((low.price, low.size), (0.002, 50282.71))
        self.assertEqual(fav.size, 523.56)
        self.assertGreaterEqual(low.score * low.size, fav.score * fav.size)
        # With the free zone closed the longshot bid rests at 1.1c within
        # its $25, and the favorite bid is trimmed to match.
        intents = by_slot(quotes_at(fm._replace(zones=Zones(100 / 365.25)), book, Position(),
                                    CFG, True, 0.955))
        fav, low = intents[Slot.FAV_BID], intents[Slot.LONG_BID]
        self.assertEqual((low.price, low.size), (0.011, 2272.72))
        self.assertLessEqual(low.price * low.size, 25.0)
        self.assertEqual(fav.size, 500.73)
        self.assertAlmostEqual(fav.score * fav.size, low.score * low.size,
                               delta=fav.score * 0.01)

    def test_a_free_long_bid_costs_at_most_the_free_cap(self):
        # On the book above the 0.2c bid covering 523.56 favorite shares
        # costs $100.57. Under a $50 cap a dearer free price covers them
        # for less. Under a $20 cap, less than the $25 budget, no price up
        # to the 1.1c ceiling covers within $25, and the bid rests as the
        # budget alone would have it, the favorite bid trimmed.
        book = Levels(bids=[(0.961, 1000.0)], asks=[(0.97, 1000.0)], tick=0.001)
        fm = market(p_true=0.98, naked_budget_usd=25.0, zones=steady(0.9655))
        intents = by_slot(quotes_at(fm, book, Position(), CFG._replace(free_cap_usd=50.0),
                                    True, 0.955))
        fav, low = intents[Slot.FAV_BID], intents[Slot.LONG_BID]
        self.assertGreater(low.price, 0.002)
        self.assertLessEqual(low.price * low.size, 50.0)
        self.assertEqual(fav.size, 523.56)
        self.assertGreaterEqual(low.score * low.size, fav.score * fav.size)
        intents = by_slot(quotes_at(fm, book, Position(), CFG._replace(free_cap_usd=20.0),
                                    True, 0.955))
        fav, low = intents[Slot.FAV_BID], intents[Slot.LONG_BID]
        self.assertEqual((low.price, low.size), (0.011, 2272.72))
        self.assertEqual(fav.size, 500.73)

    def test_a_filled_free_bid_does_not_grow_the_next_one(self):
        # At a 0.9495 midpoint with v 5.5c a 0.1c share scores 0.01, and
        # 36,402.87 shares, $36.40, cover a 531.91-share favorite bid at 94c.
        # Once they fill, their exit at 6c scores 24,900 of Q_one, which a
        # bid sized without the budget would cover with 2.5 million shares.
        # The budget, less the $36.40 held, limits every price again:
        # nothing on $10, the $63.60 left on $100.
        book = Levels(bids=[(0.945, 1000.0)], asks=[(0.954, 1000.0)], tick=0.001)
        fm = market(naked_budget_usd=10.0, v=0.055, p_true=0.98, zones=steady(0.9495))
        first = by_slot(quotes_at(fm, book, Position(), CFG, True, 0.94))
        self.assertEqual(first[Slot.FAV_BID].size, 531.91)
        self.assertEqual((first[Slot.LONG_BID].price, first[Slot.LONG_BID].size),
                         (0.001, 36402.87))
        filled = Position(long_shares=36402.87, long_avg=0.001)
        after = by_slot(quotes_at(fm, book, filled, CFG, True, 0.94))
        self.assertEqual(set(after), {Slot.LONG_ASK})
        self.assertGreater(after[Slot.LONG_ASK].score * after[Slot.LONG_ASK].size, 24000.0)
        roomy = by_slot(quotes_at(fm._replace(naked_budget_usd=100.0), book, filled, CFG, True,
                                  0.94))
        self.assertEqual((roomy[Slot.LONG_BID].price, roomy[Slot.LONG_BID].size),
                         (0.001, 63597.13))

    def test_short_budget_never_lifts_long_bid_above_the_min_score_price(self):
        # From $10.24 up, a price between 2.1c and 3.9c would balance the full
        # favorite bid within the budget. The bid stays at 1.7c, the cheapest
        # price scoring 0.10, and the favorite bid shrinks instead.
        for budget in (5.0, 10.0, 15.0, 25.0, 35.0):
            with self.subTest(budget=budget):
                fm = market(p_true=0.98, naked_budget_usd=budget)
                intents = by_slot(quotes_at(fm, BUDGET_BOOK, Position(), CFG, True, 0.949))
                self.assertEqual(intents[Slot.LONG_BID].price, 0.017)
                self.assertLess(intents[Slot.FAV_BID].size, 526.87)

    def test_budget_counts_longshot_shares_already_held(self):
        fm = market(p_true=0.98, naked_budget_usd=25.0)
        held = Position(long_shares=10.0, long_avg=1.0)
        low = by_slot(quotes_at(fm, BUDGET_BOOK, held, CFG, True, 0.949))[Slot.LONG_BID]
        self.assertLessEqual(low.price * low.size + 10.0, 25.0)
        self.assertEqual(low.size, 882.35)

    def test_floor_bid_covers_the_fav_bid_after_the_big_bid_leaves(self):
        # Mistral's favorite bid 0.855 x 584.79 scores 0.0271, 15.86 of Q_one. At 0.1c
        # the longshot bid scores 0.0199 and covers it with 795.97 shares for $0.80.
        # The cheapest price scoring 0.10 is 1.6c, first in line for a No buyer.
        target = quotes_at(MISTRAL, MISTRAL_BOOK_BID_GONE, Position(), MISTRAL_CFG, True, 0.855)
        intents = by_slot(target)
        fav, low = intents[Slot.FAV_BID], intents[Slot.LONG_BID]
        self.assertEqual((fav.price, fav.size), (0.855, 584.79))
        self.assertEqual((low.price, low.size), (0.001, 795.97))
        self.assertLessEqual(low.price * low.size, MISTRAL.naked_budget_usd)
        q_one, q_two = q_sums(target)
        self.assertGreaterEqual(q_two, q_one)

    def test_floor_bid_scoring_over_min_low_score_stays_at_the_floor(self):
        target = quotes_at(MISTRAL, MISTRAL_BOOK, Position(), MISTRAL_CFG, True, 0.935)
        low = by_slot(target)[Slot.LONG_BID]
        self.assertEqual(low.price, 0.001)
        self.assertGreaterEqual(low.score, MISTRAL_CFG.min_low_score)

    def test_longshot_inventory_produces_long_ask_at_fav_bid_mirror(self):
        held = Position(long_shares=200.0, long_avg=0.005)
        intents = by_slot(quotes_at(market(), FLOOR_BOOK, held, CFG, True, 0.979))
        ask = intents[Slot.LONG_ASK]
        self.assertEqual((ask.token_id, ask.side, ask.price, ask.size), (LONG, "SELL", 0.021, 200.0))
        self.assertAlmostEqual(ask.score, intents[Slot.FAV_BID].score)

    def test_inventory_below_min_size_rests_exits_that_balance_nothing(self):
        held = Position(fav_shares=20.0, fav_avg=0.97, long_shares=20.0, long_avg=0.01)
        intents = by_slot(quotes_at(market(), FLOOR_BOOK, held, CFG, True, 0.979, 400.0))
        bare = by_slot(quotes_at(market(), FLOOR_BOOK, Position(), CFG, True, 0.979, 400.0))
        self.assertEqual([(intents[s].size, intents[s].score) for s in (Slot.FAV_ASK, Slot.LONG_ASK)],
                         [(20.0, 0.0), (20.0, 0.0)])
        self.assertEqual(intents[Slot.LONG_BID], bare[Slot.LONG_BID])

    def test_inventory_under_the_order_minimum_gets_no_exit(self):
        held = Position(fav_shares=4.99, fav_avg=0.97, long_shares=4.99, long_avg=0.01)
        intents = by_slot(quotes_at(market(), FLOOR_BOOK, held, CFG, True, 0.979))
        self.assertNotIn(Slot.FAV_ASK, intents)
        self.assertNotIn(Slot.LONG_ASK, intents)


class TargetOrdersTest(unittest.TestCase):
    def test_p_true_caps_fav_bid_price(self):
        fm = market(p_true=0.985)
        fav = by_slot(plan(fm, FLOOR_BOOK))[Slot.FAV_BID]
        self.assertEqual(fav.price, 0.975)
        self.assertAlmostEqual(fav.score, (0.020 / 0.035) ** 2)

    def test_p_true_cap_outside_band_drops_fav_bid(self):
        target = plan(market(p_true=0.96), FLOOR_BOOK)
        self.assertEqual((target.intents, target.fav.reason), ([], "no scoring favorite bid"))

    def test_naked_cooldown_gives_no_long_bid_and_no_unmatched_fav_bid(self):
        self.assertEqual(plan(market(), FLOOR_BOOK, naked=False).intents, [])

    def test_naked_cooldown_keeps_covered_q_two(self):
        held = Position(fav_shares=100.0, fav_avg=0.97)
        intents = by_slot(plan(market(), FLOOR_BOOK, held, naked=False))
        self.assertNotIn(Slot.LONG_BID, intents)
        self.assertIn(Slot.FAV_ASK, intents)
        fav, ask = intents[Slot.FAV_BID], intents[Slot.FAV_ASK]
        self.assertLessEqual(fav.score * fav.size, ask.score * ask.size + 1e-9)

    def test_one_sided_book_plans_nothing(self):
        book = Levels(bids=[(0.985, 1000.0)], asks=[], tick=0.001)
        target = plan(market(), book)
        self.assertEqual((target.mid, target.intents), (None, []))


def following(book, **changes):
    """A market with no p_true, following the book, with this book read."""
    return reward_farmer.with_book_mid(market(p_true=None, **changes), book)


NO_FILLS = curve(0.0)


class FollowMarketTest(unittest.TestCase):
    """A market with no p_true is worth the 99.0c midpoint of FLOOR_BOOK."""

    def test_the_bid_is_capped_at_the_book_midpoint_with_no_margin(self):
        # A 1c max_lead allows bids to 99.4c, a tick under the ask. With no
        # fills the highest price earns the most: the 99.0c midpoint itself,
        # where a 99.5c view keeps the 1c margin and stops at 98.5c.
        cfg = CFG._replace(max_lead=0.01)

        def bid(fm):
            return by_slot(plan(fm, FLOOR_BOOK, cfg=cfg, fills=NO_FILLS))[Slot.FAV_BID].price

        self.assertEqual(bid(following(FLOOR_BOOK)), 0.990)
        self.assertEqual(bid(market(p_true=0.995)), 0.985)

    def test_a_fill_is_valued_at_the_book_midpoint(self):
        # A sweep fills the 98.5c bid daily. Its share sells at the 99.9c ask,
        # credited at most the market's worth, or is worth that at the end:
        # 99.0c here, as under a view of 99.0c, and 0.9c a share less than
        # under a 99.9c view inflated to clear the margin, discounted alike.
        follow = bid_value(following(FLOOR_BOOK), FLOOR_BOOK, 0.985, fills=SWEPT)
        self.assertEqual(follow, bid_value(market(p_true=0.990), FLOOR_BOOK, 0.985, fills=SWEPT))
        inflated = bid_value(market(p_true=0.999), FLOOR_BOOK, 0.985, fills=SWEPT)
        years = fill_cost.years_until(NOW + timedelta(days=100), NOW)
        per_unit = fill_cost.share_value(1.0, 1.0, fill_cost.sales_per_day(follow.size), years,
                                         CFG.hurdle_rate)
        self.assertAlmostEqual(follow.loss_per_share - inflated.loss_per_share, 0.009 * per_unit)
        self.assertGreater(follow.fills_per_day, 0)
        self.assertLess(follow.net_per_day, inflated.net_per_day)

    def test_the_worth_moves_with_the_book_midpoint(self):
        higher = FLOOR_BOOK._replace(bids=[(0.987, 1000.0)], asks=[(0.997, 1000.0)])
        fm = following(FLOOR_BOOK)
        self.assertEqual((fm.worth, ev_cap(fm, CFG)), (0.990, 0.990))
        fm = reward_farmer.with_book_mid(fm, higher)
        self.assertEqual((fm.worth, ev_cap(fm, CFG)), (0.992, 0.992))
        # A view stays the view, its margin under it.
        view = reward_farmer.with_book_mid(market(), higher)
        self.assertEqual((view.worth, ev_cap(view, CFG)), (0.995, 0.985))

    def test_with_no_book_midpoint_no_favorite_bid_rests_but_the_exit_does(self):
        held = Position(fav_shares=100.0, fav_avg=0.97)
        unread = market(p_true=None)
        self.assertIsNone(ev_cap(unread, CFG))
        target = plan(unread, FLOOR_BOOK, held)
        self.assertEqual((list(by_slot(target)), target.fav.reason),
                         ([Slot.FAV_ASK], "no p_true or book midpoint"))
        # The bid a cycle with a midpoint planned does not stay once there is none.
        bid = by_slot(plan(following(FLOOR_BOOK), FLOOR_BOOK))[Slot.FAV_BID]
        resting = live("a", Slot.FAV_BID, bid.price, bid.size)
        planned = plan(following(FLOOR_BOOK), FLOOR_BOOK, resting=[resting])
        self.assertIsNone(keep_failure(resting, bid, planned, following(FLOOR_BOOK), Position(),
                                       CFG))
        self.assertEqual(keep_failure(resting, bid, planned, unread, Position(), CFG),
                         "above the EV cap")
        one_sided = Levels(bids=[(0.985, 1000.0)], asks=[], tick=0.001)
        self.assertEqual(plan(following(one_sided), one_sided, held).intents, [])

    def test_a_market_following_the_book_never_holds_a_sole_bid(self):
        self.assertIsNone(sole(fm=THIN._replace(p_true=None)))


class NetPricingTest(unittest.TestCase):
    def outlook(self, fm, history):
        return market_outlook(fm, None, history, PRIOR, CFG, NOW)

    def test_no_history_places_no_favorite_bid_but_keeps_the_exits(self):
        fm, held = market(), Position(long_shares=200.0, long_avg=0.005)
        target = target_orders(fm, FLOOR_BOOK, held, CFG, True, self.outlook(fm, None))
        intents = by_slot(target)
        self.assertNotIn(Slot.FAV_BID, intents)
        self.assertEqual(target.fav.reason, "no fill history yet")
        # With no favorite bid the exit mirrors the highest bid allowed, 99.0c.
        self.assertEqual(intents[Slot.LONG_ASK].price, 0.010)

    def test_a_history_of_no_days_places_no_favorite_bid(self):
        # A read whose mids came back empty saw nothing of the market.
        fm = market()
        read = target_orders(fm, FLOOR_BOOK, Position(), CFG, True,
                             self.outlook(fm, NO_SWEEPS))
        self.assertIn(Slot.FAV_BID, by_slot(read))
        empty = target_orders(fm, FLOOR_BOOK, Position(), CFG, True,
                              self.outlook(fm, NO_SWEEPS._replace(days=0.0)))
        self.assertNotIn(Slot.FAV_BID, by_slot(empty))
        self.assertEqual(empty.fav.reason, "no fill history yet")

    def test_a_preview_without_a_history_prices_on_the_prior(self):
        fm = market()
        target = target_orders(fm, FLOOR_BOOK, Position(), CFG, True, self.outlook(fm, None),
                               bid_without_history=True)
        self.assertIn(Slot.FAV_BID, by_slot(target))

    def test_a_quiet_market_bids_the_highest_price_allowed(self):
        # p_true 0.995 less the 1c margin caps the 99.0c ceiling at 98.5c.
        target = plan(market(), FLOOR_BOOK)
        self.assertEqual(by_slot(target)[Slot.FAV_BID].price, 0.985)
        self.assertEqual(target.fav.best.price, 0.985)

    def test_sweeps_through_the_top_of_the_book_push_the_bid_below_where_they_reach(self):
        # The 98.5c cap sits 0.5c under the 99.0c midpoint, where a sweep fills
        # the bid daily. A fill there loses 2.5c a share, more than a $10 pool
        # pays for 507 shares a day, so the bid steps down to 1.5c under or
        # more, which none reach.
        fm = market(rate_per_day=10.0)
        target = plan(fm, FLOOR_BOOK, fills=SWEPT)
        fav = by_slot(target)[Slot.FAV_BID]
        self.assertLessEqual(fav.price, 0.975)
        self.assertEqual(target.fav.best.fills_per_day, 0.0)
        balanced = by_slot(quotes_at(fm, FLOOR_BOOK, Position(), CFG, True, fav.price))
        self.assertEqual(fav.size, balanced[Slot.FAV_BID].size)

    def test_fills_costing_more_than_the_bid_earns_place_none_but_keep_the_exit(self):
        # A sweep through every bid each day at a 1,000% hurdle: each fill
        # loses most of its price.
        costly = CFG._replace(hurdle_rate=10.0)
        held = Position(fav_shares=100.0, fav_avg=0.97)
        target = plan(market(), FLOOR_BOOK, held, cfg=costly, fills=curve(1.0))
        intents = by_slot(target)
        self.assertNotIn(Slot.FAV_BID, intents)
        self.assertIn(Slot.FAV_ASK, intents)
        self.assertRegex(target.fav.reason,
                         r"^no favorite bid pays: best net -\$\d+\.\d\d/day at \d+\.\dc$")

    def test_a_short_dated_market_welcomes_fills_up_to_the_ev_cap(self):
        # Two days out a 98.5c fill of a 99.5c share gains 0.8c: the sweeps
        # that push a long-dated bid down only add here.
        fm = market(end_date=NOW + timedelta(days=2))
        target = plan(fm, FLOOR_BOOK, fills=SWEPT)
        self.assertLess(target.fav.best.loss_per_share, 0)
        self.assertEqual(by_slot(target)[Slot.FAV_BID].price, 0.985)

    def test_the_outlook_takes_the_live_rate_the_end_date_and_the_fill_curve(self):
        fm = market(rate_per_day=100.0, end_date=NOW + timedelta(days=365.25))
        outlook = market_outlook(fm, {"0xc0nd": 40.0}, NO_SWEEPS, PRIOR, CFG, NOW)
        self.assertEqual((outlook.rate_per_day, outlook.years_left, outlook.hurdle_rate),
                         (40.0, 1.0, CFG.hurdle_rate))
        self.assertEqual(outlook.fills, fill_cost.fill_curve(NO_SWEEPS, PRIOR, CFG.min_fav))
        self.assertTrue(outlook.fills.from_history)
        unread = market_outlook(fm, {"0xother": 40.0}, None, PRIOR, CFG, NOW)
        self.assertEqual(unread.rate_per_day, 100.0)
        self.assertEqual(unread.fills, fill_cost.fill_curve(None, PRIOR, CFG.min_fav))

    def test_the_outlook_drops_a_history_read_at_another_floor_unless_any_floor(self):
        fm, lower = market(), CFG._replace(min_fav=0.85)
        self.assertFalse(market_outlook(fm, None, NO_SWEEPS, PRIOR, lower, NOW).fills.from_history)
        kept = market_outlook(fm, None, NO_SWEEPS, PRIOR, lower, NOW, any_floor=True)
        self.assertEqual(kept.fills, fill_cost.fill_curve(NO_SWEEPS, PRIOR, 0.90))
        unread = market_outlook(fm, None, None, PRIOR, lower, NOW, any_floor=True)
        self.assertEqual(unread.fills, fill_cost.fill_curve(None, PRIOR, 0.85))


def live(order_id, slot, price, size):
    token = FAV if slot in (Slot.FAV_BID, Slot.FAV_ASK) else LONG
    return LiveOrder(order_id, slot, token, slot.side, price, size)


class ReconcileTest(unittest.TestCase):
    """On FLOOR_BOOK in a quiet market: FAV_BID 98.5c x 507.61, LONG_BID 0.1c x 675.82."""

    def setUp(self):
        self.fm = market()
        self.target = plan(self.fm, FLOOR_BOOK)
        self.intents = by_slot(self.target)

    def run_reconcile(self, orders):
        target = plan(self.fm, FLOOR_BOOK, resting=orders)
        return reconcile(target, orders, self.fm, Position(), CFG)

    def rest(self, price, size=507.61):
        """A favorite bid resting at price, and the target planned with it resting."""
        order = live("a", Slot.FAV_BID, price, size)
        return order, plan(self.fm, FLOOR_BOOK, resting=[order])

    def keep(self, price, size=507.61):
        order, target = self.rest(price, size)
        return keep_failure(order, self.intents[Slot.FAV_BID], target, self.fm, Position(), CFG)

    def long_keep(self, price, size, cfg=CFG):
        order = live("b", Slot.LONG_BID, price, size)
        return keep_failure(order, self.intents[Slot.LONG_BID], self.target, self.fm, Position(), cfg)

    def test_keeps_orders_within_hysteresis(self):
        orders = [
            live("a", Slot.FAV_BID, 0.984, 450.0),
            live("b", Slot.LONG_BID, 0.001, 700.0),
        ]
        self.assertEqual(self.run_reconcile(orders), [])

    def test_a_long_bid_covering_more_than_the_need_but_under_twice_stays(self):
        orders = [
            live("a", Slot.FAV_BID, 0.985, 507.61),
            live("b", Slot.LONG_BID, 0.001, 900.0),
        ]
        self.assertEqual(self.run_reconcile(orders), [])

    def test_a_long_bid_covering_most_of_the_need_stays(self):
        # 600 of 675.82 shares cover 0.89 of the need, over the 0.8 keep ratio.
        self.assertIsNone(self.long_keep(0.001, 600.0))

    def test_a_long_bid_short_of_the_need_is_replaced(self):
        # 500 shares cover 0.74 of the need.
        self.assertEqual(self.long_keep(0.001, 500.0), "short of the cover needed")

    def test_a_long_bid_the_clob_lists_a_cent_short_stays(self):
        # The CLOB lists some orders 0.01 share under the size placed. Held to
        # the whole need, that share step is the only slack.
        exact = CFG._replace(keep_ratio=1.0)
        size = self.intents[Slot.LONG_BID].size
        self.assertIsNone(self.long_keep(0.001, round(size - 0.01, 2), exact))
        self.assertEqual(self.long_keep(0.001, round(size - 0.02, 2), exact),
                         "short of the cover needed")

    def test_a_long_bid_at_the_lowest_tick_covering_over_twice_the_need_stays(self):
        # At 0.1c the extra cover costs a few cents of naked budget.
        self.assertIsNone(self.long_keep(0.001, 1400.0))

    def far_keep(self, capital, cover):
        """keep_failure for a free 0.1c bid covering `cover` times the need of
        the plan for this much capital."""
        fm = market(capital=capital, zones=steady(0.99))
        low = by_slot(plan(fm, FLOOR_BOOK))[Slot.LONG_BID]
        self.assertEqual(low.price, 0.001)
        order = live("b", Slot.LONG_BID, low.price, round(low.size * cover, 2))
        return keep_failure(order, low, plan(fm, FLOOR_BOOK), fm, Position(), CFG)

    def test_a_long_bid_at_the_lowest_tick_far_over_the_need_is_replaced(self):
        # $1000 of favorite bid needs 1351.63 shares at 0.1c. Sized when the
        # midpoint sat near the band edge, the bid now covers 29 times that:
        # $37.85 more than the plan rests, all of it filled in a sweep.
        self.assertEqual(self.far_keep(1000.0, 29), "far over the cover needed")

    def test_a_long_bid_far_over_the_need_by_under_25_dollars_stays(self):
        # 29 times the 675.82 shares $500 needs is $18.92 over the plan, less
        # than the 30 seconds a replacement scores nothing are worth.
        self.assertIsNone(self.far_keep(500.0, 29))

    def test_a_budgeted_long_bid_covering_over_twice_the_need_is_replaced(self):
        fm = market(naked_budget_usd=100.0)
        target = plan(fm, BUDGET_BOOK)
        low = by_slot(target)[Slot.LONG_BID]
        self.assertGreater(low.price, 0.001)
        order = live("b", Slot.LONG_BID, low.price, round(low.size * 2.1, 2))
        self.assertEqual(keep_failure(order, low, target, fm, Position(), CFG),
                         "over twice the cover needed")

    def test_a_free_long_bid_above_the_lowest_tick_covering_over_twice_the_need_stays(self):
        # With BUDGET_BOOK's midpoint steady at 0.96 the plan rests its
        # longshot bid at 1c, the cheapest price costing at most $0.50 a
        # unit of score there, free of the budget. A tick of mid moves what
        # a share that near the band edge scores by half, so a bid sized a
        # tick lower covers over twice the need now. It stays, at three times
        # too: it is already bounded by what it cost when it was sized. With
        # the free zone closed the same bid is one the budget limits, and it
        # goes.
        fm = market(p_true=0.98, naked_budget_usd=25.0, zones=steady(0.96))
        target = plan(fm, BUDGET_BOOK)
        low = by_slot(target)[Slot.LONG_BID]
        self.assertEqual(low.price, 0.01)
        order = live("b", Slot.LONG_BID, low.price, round(low.size * 2.1, 2))
        self.assertIsNone(keep_failure(order, low, target, fm, Position(), CFG))
        thrice = live("b", Slot.LONG_BID, low.price, round(low.size * 3, 2))
        self.assertIsNone(keep_failure(thrice, low, target, fm, Position(), CFG))
        closed = fm._replace(zones=Zones(100 / 365.25))
        self.assertEqual(keep_failure(order, low, target, closed, Position(), CFG),
                         "over twice the cover needed")
        # Over the free cap it goes, free or not.
        cost = order.price * order.size_remaining
        self.assertLess(cost, CFG.free_cap_usd)
        self.assertEqual(keep_failure(order, low, target, fm, Position(),
                                      CFG._replace(free_cap_usd=cost - 1.0)),
                         "over the free cap")

    def test_a_free_long_bid_above_the_lowest_tick_far_over_the_need_is_replaced(self):
        # Six times the 7038.98 shares the plan rests at 1c is $351.95 over
        # it. A $500 cap keeps the free cap out of it.
        fm = market(p_true=0.98, naked_budget_usd=25.0, zones=steady(0.96))
        target = plan(fm, BUDGET_BOOK)
        low = by_slot(target)[Slot.LONG_BID]
        self.assertEqual((low.price, low.size), (0.01, 7038.98))
        order = live("b", Slot.LONG_BID, low.price, round(low.size * 6, 2))
        self.assertEqual(keep_failure(order, low, target, fm, Position(),
                                      CFG._replace(free_cap_usd=500.0)),
                         "far over the cover needed")

    def test_a_free_long_bid_over_the_free_cap_and_the_budget_is_replaced(self):
        # 675.82 shares at 0.1c cost $0.68, free of a $0.50 budget. A $0.60
        # cap is under that, and the bid goes. A cap or a budget at its cost
        # keeps it.
        order = live("b", Slot.LONG_BID, 0.001, 675.82)
        low = self.intents[Slot.LONG_BID]
        tight = market(naked_budget_usd=0.5, zones=steady(0.99))
        capped = CFG._replace(free_cap_usd=0.6)
        self.assertEqual(keep_failure(order, low, self.target, tight, Position(), capped),
                         "over the free cap")
        self.assertIsNone(keep_failure(order, low, self.target, tight, Position(),
                                       CFG._replace(free_cap_usd=0.68)))
        self.assertIsNone(keep_failure(order, low, self.target,
                                       tight._replace(naked_budget_usd=0.68), Position(), capped))

    def test_a_free_long_bid_over_the_naked_budget_stays(self):
        # 675.82 shares at 0.1c cost $0.68: over a $0.50 budget, and over a
        # $25 one that 30 longshot shares held at $1 have used up. 30 shares
        # are under the 50-share minimum, so no exit rests for them.
        order = live("b", Slot.LONG_BID, 0.001, 675.82)
        low = self.intents[Slot.LONG_BID]
        tight = market(naked_budget_usd=0.5, zones=steady(0.99))
        self.assertIsNone(keep_failure(order, low, self.target, tight, Position(), CFG))
        dust = Position(long_shares=30.0, long_avg=1.0)
        held = self.fm._replace(zones=steady(0.99))
        self.assertIsNone(keep_failure(order, low, self.target, held, dust, CFG))

    def test_a_free_long_bid_drifting_out_of_the_free_zone_goes_back_under_the_budget(self):
        # 100 days out 0.1c offers 0.4% a year. 7 days out it offers 5.4%,
        # and the $0.68 bid is over its $0.50 budget.
        order = live("b", Slot.LONG_BID, 0.001, 675.82)
        low = self.intents[Slot.LONG_BID]
        tight = market(naked_budget_usd=0.5, zones=steady(0.99, days=7))
        self.assertEqual(keep_failure(order, low, self.target, tight, Position(), CFG),
                         "over the naked budget")
        self.assertIsNone(keep_failure(order, low, self.target, tight._replace(
            zones=steady(0.99, days=8)), Position(), CFG))

    def test_a_long_bid_is_held_to_the_budget_while_longshot_shares_await_an_exit(self):
        # 100 longshot shares held rest an exit. At 30c they have used up the
        # $25, and the budget limits the 0.1c bid as it limits any other. At
        # 10c they leave $15, which the $0.68 bid fits.
        order = live("b", Slot.LONG_BID, 0.001, 675.82)
        low = self.intents[Slot.LONG_BID]
        fm = self.fm._replace(zones=steady(0.99))
        used_up = Position(long_shares=100.0, long_avg=0.3)
        self.assertEqual(keep_failure(order, low, self.target, fm, used_up, CFG),
                         "over the naked budget")
        room_left = Position(long_shares=100.0, long_avg=0.1)
        self.assertIsNone(keep_failure(order, low, self.target, fm, room_left, CFG))

    def test_a_long_bid_outside_the_free_zone_over_the_naked_budget_is_replaced(self):
        # On BUDGET_BOOK the bid rests at 1.4c x 1785.71, all of its $25. A
        # $20 budget is $5 short of it, and so is $25 with 10 longshot shares
        # held at $1.
        fm = market(p_true=0.98, naked_budget_usd=25.0)
        target = plan(fm, BUDGET_BOOK)
        low = by_slot(target)[Slot.LONG_BID]
        self.assertEqual((low.price, low.size), (0.014, 1785.71))
        order = live("b", Slot.LONG_BID, low.price, low.size)
        self.assertIsNone(keep_failure(order, low, target, fm, Position(), CFG))
        self.assertEqual(
            keep_failure(order, low, target, fm._replace(naked_budget_usd=20.0), Position(),
                         CFG),
            "over the naked budget")
        held = Position(long_shares=10.0, long_avg=1.0)
        self.assertEqual(keep_failure(order, low, target, fm, held, CFG),
                         "over the naked budget")

    def test_a_long_bid_on_a_one_cent_tick_is_free_only_far_from_the_end_date(self):
        # On a 1c tick the lowest price is 1c, where 675.82 shares cost
        # $6.76, over a $5 budget. 100 days out 1c offers 3.7% a year and the
        # budget leaves the bid alone. 60 days out it offers 6.3%.
        order = live("b", Slot.LONG_BID, 0.01, 675.82)
        low = self.intents[Slot.LONG_BID]
        coarse = market(tick=0.01, naked_budget_usd=5.0, zones=steady(0.99))
        self.assertIsNone(keep_failure(order, low, self.target, coarse, Position(), CFG))
        self.assertEqual(
            keep_failure(order, low, self.target, coarse._replace(zones=steady(0.99, days=60)),
                         Position(), CFG),
            "over the naked budget")

    def test_a_long_bid_up_to_two_ticks_over_the_min_score_price_stays(self):
        # At a 0.9355 midpoint with v 6.5c the cheapest longshot price scoring
        # 0.1 is 2.1c, and the plan covers at 1.4c. A bid placed when the mid
        # sat two ticks lower rests at 2.3c; it still covers, so it stays.
        book = Levels(bids=[(0.93, 1000.0)], asks=[(0.936, 1000.0)], tick=0.001)
        fm = market(v=0.065, min_size=50.0, naked_budget_usd=30.0, p_true=0.96, capital=100.0)
        cfg = CFG._replace(ev_margin=0.02)
        target = plan(fm, book, cfg=cfg)
        low = by_slot(target)[Slot.LONG_BID]
        self.assertEqual(low.price, 0.014)

        def keep_at(price):
            size = round_size_up(low.score * low.size / order_score(Slot.LONG_BID, price, target.mid, fm.v))
            return keep_failure(live("b", Slot.LONG_BID, price, size), low, target, fm, Position(), cfg)

        self.assertIsNone(keep_at(0.023))
        self.assertEqual(keep_at(0.024), "above the target price")

    def test_a_long_bid_priced_above_the_target_is_replaced(self):
        # The min-score price on FLOOR_BOOK is 0.1c, so 0.4c is three ticks over.
        self.assertEqual(self.long_keep(0.004, 675.82), "above the target price")

    def test_balancing_orders_are_planned_around_the_kept_favorite_bid(self):
        kept, target = self.rest(0.981)
        around = around_kept_bid(target, [kept], self.fm, FLOOR_BOOK, Position(), CFG, True)
        intents = by_slot(around)
        self.assertEqual((intents[Slot.FAV_BID].price, intents[Slot.FAV_BID].size), (0.981, 507.61))
        q_one, q_two = q_sums(around)
        self.assertGreaterEqual(q_two, q_one - 1e-9)
        self.assertLess(intents[Slot.LONG_BID].size, self.intents[Slot.LONG_BID].size)
        self.assertEqual(around.fav, target.fav)
        orders = [kept, live("b", Slot.LONG_BID, 0.001, intents[Slot.LONG_BID].size)]
        self.assertEqual(reconcile(around, orders, self.fm, Position(), CFG), [])

    def test_a_target_whose_favorite_bid_is_not_kept_is_left_as_planned(self):
        order, target = self.rest(0.95)
        around = around_kept_bid(target, [order], self.fm, FLOOR_BOOK, Position(), CFG, True)
        self.assertIs(around, target)

    def test_a_deeper_bid_earning_most_of_the_best_net_stays(self):
        # 98.1c scores (2.6 / 3.5)^2 = 0.55, under 0.8 of the target's 0.73,
        # but nets within a fifth of the best price's.
        self.assertLess(0.552, CFG.keep_ratio * self.intents[Slot.FAV_BID].score)
        self.assertIsNone(self.keep(0.981))

    def test_a_bid_trailing_the_best_net_by_more_than_the_keep_ratio_is_replaced(self):
        order, target = self.rest(0.979)
        self.assertLess(target.fav.resting["a"].net_per_day, 0.8 * target.fav.best.net_per_day)
        self.assertEqual(self.keep(0.979), "net below keep ratio")

    def test_a_bid_netting_no_more_than_the_plan_without_it_is_replaced(self):
        order, target = self.rest(0.981)
        no_better = target.fav._replace(baseline_per_day=target.fav.resting["a"].net_per_day)
        self.assertEqual(
            keep_failure(order, self.intents[Slot.FAV_BID], target._replace(fav=no_better),
                         self.fm, Position(), CFG),
            "net below keep ratio")

    def test_a_bid_above_the_candidates_is_replaced(self):
        self.assertEqual(self.keep(0.99), "outside the bid candidates")

    def test_a_resting_bid_is_valued_at_its_own_price_and_size(self):
        order, target = self.rest(0.981, 300.0)
        value = target.fav.resting["a"]
        self.assertEqual((value.price, value.size), (0.981, 300.0))
        self.assertEqual(value, bid_value(self.fm, FLOOR_BOOK, 0.981, 300.0))

    def test_a_bid_the_plan_was_not_told_rests_is_replaced(self):
        order = live("a", Slot.FAV_BID, 0.985, 507.61)
        self.assertEqual(
            keep_failure(order, self.intents[Slot.FAV_BID], self.target, self.fm, Position(),
                         CFG),
            "outside the bid candidates")

    def test_a_bid_the_budget_cannot_balance_is_held_to_what_it_balances(self):
        # On BUDGET_BOOK a $10 naked budget trims the favorite bid to what
        # the longshot bid above the floor covers, so the plan rests 124.91
        # shares at the target's 95.5c and 131.68 at 95.4c, and 95.4c nets
        # within 3% of the best.
        fm = market(p_true=0.98, naked_budget_usd=10.0)

        def keep(size):
            order = live("a", Slot.FAV_BID, 0.954, size)
            target = plan(fm, BUDGET_BOOK, resting=[order])
            fav = by_slot(target)[Slot.FAV_BID]
            self.assertEqual((fav.price, fav.size), (0.955, 124.91))
            return keep_failure(order, fav, target, fm, Position(), CFG)

        self.assertIsNone(keep(131.68))
        self.assertEqual(keep(170.0), "size out of range")

    def test_a_bid_over_the_capital_is_replaced(self):
        # $500 buys 507.61 shares at 98.5c. A bid a quarter over the capital
        # stays, as one a quarter over its planned size did.
        self.assertIsNone(self.keep(0.985, 634.0))
        self.assertEqual(self.keep(0.985, 635.0), "over the capital")
        self.assertEqual(capital_room(self.fm, Position(fav_shares=100.0, fav_avg=0.97)), 403.0)

    def test_places_every_target_when_nothing_rests(self):
        actions = self.run_reconcile([])
        self.assertEqual(actions, [Place(i) for i in self.target.intents])

    def test_replaces_order_out_of_band(self):
        orders = [
            live("a", Slot.FAV_BID, 0.95, 507.61),
            live("b", Slot.LONG_BID, 0.001, 675.82),
        ]
        actions = self.run_reconcile(orders)
        self.assertEqual(actions, [Cancel(("a",)), Place(self.intents[Slot.FAV_BID])])

    def test_replaces_order_whose_size_left_the_band(self):
        orders = [
            live("a", Slot.FAV_BID, 0.985, 300.0),
            live("b", Slot.LONG_BID, 0.001, 675.82),
        ]
        actions = self.run_reconcile(orders)
        self.assertEqual(actions, [Cancel(("a",)), Place(self.intents[Slot.FAV_BID])])

    def test_replaces_fav_bid_above_ev_cap(self):
        fm = market(p_true=0.985)
        target = plan(fm, FLOOR_BOOK)
        orders = [live("a", Slot.FAV_BID, 0.98, 510.2)]
        actions = reconcile(target, orders, fm, Position(), CFG)
        self.assertEqual(actions[0], Cancel(("a",)))

    def test_cancels_extras_and_slots_without_intent(self):
        orders = [
            live("a", Slot.FAV_BID, 0.985, 507.61),
            live("b", Slot.FAV_BID, 0.985, 507.61),
            live("c", Slot.LONG_BID, 0.001, 675.82),
            live("d", Slot.FAV_ASK, 0.999, 100.0),
        ]
        self.assertEqual(self.run_reconcile(orders), [Cancel(("b", "d"))])

    def test_cancels_come_before_places(self):
        orders = [
            live("a", Slot.FAV_BID, 0.95, 507.61),
            live("b", Slot.LONG_BID, 0.050, 675.82),
        ]
        actions = self.run_reconcile(orders)
        self.assertEqual(actions[0], Cancel(("a", "b")))
        self.assertEqual(
            actions[1:],
            [Place(self.intents[Slot.FAV_BID]), Place(self.intents[Slot.LONG_BID])],
        )

    def test_no_intents_cancels_everything(self):
        orders = [live("a", Slot.FAV_BID, 0.985, 507.61), live("b", Slot.LONG_BID, 0.001, 675.82)]
        actions = reconcile(self.target._replace(intents=[]), orders, self.fm, Position(), CFG)
        self.assertEqual(actions, [Cancel(("a", "b"))])


def observe(**changes):
    fields = dict(
        mid=0.96,
        ask=0.97,
        recent_asks=(),
        rewards_active=True,
        accepting_orders=True,
        closed=False,
        approved=True,
        expires_at=NOW + timedelta(days=30),
    )
    fields.update(changes)
    return Observation(**fields)


QUOTING = State(Phase.QUOTING)


def asked(price, seconds_ago=30):
    """recent_asks holding one ask seen seconds_ago."""
    return ((NOW - timedelta(seconds=seconds_ago), price),)


class DropAskTest(unittest.TestCase):
    def test_a_reward_minimum_lot_flickering_on_a_thin_book_does_not_move_it(self):
        # A live book with min_size 40: the 40@0.962 lot came and went each cycle.
        rest = [(0.980, 5.81), (0.992, 10.45), (0.993, 380.0), (0.994, 250.0)]
        self.assertEqual(drop_ask([(0.962, 40.0)] + rest, 40.0), 0.993)
        self.assertEqual(drop_ask(rest, 40.0), 0.993)

    def test_it_is_the_level_where_depth_reaches_three_minimums(self):
        asks = [(0.95, 30.0), (0.96, 50.0), (0.97, 50.0), (0.98, 500.0)]
        self.assertEqual(drop_ask(asks, 40.0), 0.97)

    def test_depth_exactly_three_minimums_counts(self):
        self.assertEqual(drop_ask([(0.95, 60.0), (0.96, 60.0), (0.97, 100.0)], 40.0), 0.96)

    def test_a_book_shallower_than_three_minimums_has_none(self):
        self.assertIsNone(drop_ask([(0.95, 50.0), (0.96, 60.0)], 40.0))


class StepStateTest(unittest.TestCase):
    def test_ask_drop_within_window_starts_cooldown(self):
        obs = observe(ask=0.97, recent_asks=asked(1.0))
        state = step_state(QUOTING, obs, NOW, CFG)
        self.assertEqual(state, State(Phase.COOLDOWN, NOW + timedelta(seconds=600), "ask drop"))

    def test_ask_falling_a_tick_less_than_the_threshold_keeps_quoting(self):
        obs = observe(ask=0.971, recent_asks=asked(1.0))
        self.assertEqual(step_state(QUOTING, obs, NOW, CFG), QUOTING)

    def test_ask_drop_outside_window_is_ignored(self):
        obs = observe(ask=0.97, recent_asks=asked(1.0, seconds_ago=61))
        self.assertEqual(step_state(QUOTING, obs, NOW, CFG), QUOTING)

    def test_mid_falling_with_the_ask_steady_keeps_quoting(self):
        # The Mistral book losing its 0.93 bid: the mid falls 0.9635 -> 0.9235.
        obs = observe(mid=0.9235, ask=0.997, recent_asks=asked(0.997))
        self.assertEqual(step_state(QUOTING, obs, NOW, CFG), QUOTING)

    def test_cooldown_rearms_while_the_ask_keeps_falling(self):
        cooling = State(Phase.COOLDOWN, NOW + timedelta(seconds=10), "ask drop")
        state = step_state(cooling, observe(ask=0.94, recent_asks=asked(0.97)), NOW, CFG)
        self.assertEqual(state, State(Phase.COOLDOWN, NOW + timedelta(seconds=600), "ask drop"))

    def test_cooldown_holds_until_expiry_then_quotes(self):
        cooling = State(Phase.COOLDOWN, NOW + timedelta(seconds=10), "ask drop")
        self.assertEqual(step_state(cooling, observe(), NOW, CFG), cooling)
        later = NOW + timedelta(seconds=11)
        self.assertEqual(step_state(cooling, observe(), later, CFG), QUOTING)

    def test_expiry_retires(self):
        obs = observe(expires_at=NOW)
        self.assertEqual(step_state(QUOTING, obs, NOW, CFG).phase, Phase.RETIRED)

    def test_rewards_ending_pulls_the_quotes_without_retiring(self):
        state = step_state(QUOTING, observe(rewards_active=False), NOW, CFG)
        self.assertEqual(state, State(Phase.UNREWARDED, reason="pool under $1/day"))

    def test_rewards_returning_go_through_the_normal_checks(self):
        unrewarded = State(Phase.UNREWARDED, reason="pool under $1/day")
        self.assertEqual(step_state(unrewarded, observe(rewards_active=False), NOW, CFG),
                         unrewarded)
        self.assertEqual(step_state(unrewarded, observe(), NOW, CFG), QUOTING)
        self.assertEqual(step_state(unrewarded, observe(mid=None), NOW, CFG), QUOTING)
        self.assertEqual(step_state(unrewarded, observe(mid=0.89), NOW, CFG),
                         State(Phase.BELOW_RANGE))

    def test_decided_market_retires_with_the_reason(self):
        for signal in ("event closed", "resolution proposed"):
            state = step_state(QUOTING, observe(resolution=signal), NOW, CFG)
            self.assertEqual(state, State(Phase.RETIRED, reason=signal))

    def test_decided_market_retires_even_while_paused(self):
        paused = State(Phase.PAUSED)
        state = step_state(paused, observe(resolution="event closed", paused=True), NOW, CFG)
        self.assertEqual(state.phase, Phase.RETIRED)

    def test_not_approved_or_closed_retires(self):
        for obs in (observe(approved=False), observe(closed=True), observe(accepting_orders=False)):
            self.assertEqual(step_state(QUOTING, obs, NOW, CFG).phase, Phase.RETIRED)

    def test_retired_is_terminal(self):
        retired = State(Phase.RETIRED, reason="market closed")
        self.assertEqual(step_state(retired, observe(), NOW, CFG), retired)

    def test_below_range_then_resume_above_margin(self):
        below = step_state(QUOTING, observe(mid=0.89), NOW, CFG)
        self.assertEqual(below, State(Phase.BELOW_RANGE))
        self.assertEqual(step_state(below, observe(mid=0.903), NOW, CFG), below)
        self.assertEqual(step_state(below, observe(mid=0.906), NOW, CFG), QUOTING)

    def test_pause_then_resume_goes_through_the_normal_checks(self):
        paused = step_state(QUOTING, observe(paused=True), NOW, CFG)
        self.assertEqual(paused.phase, Phase.PAUSED)
        self.assertEqual(step_state(paused, observe(paused=True), NOW, CFG), paused)
        self.assertEqual(step_state(paused, observe(), NOW, CFG), QUOTING)
        self.assertEqual(step_state(paused, observe(mid=0.89), NOW, CFG), State(Phase.BELOW_RANGE))
        self.assertEqual(step_state(paused, observe(mid=None), NOW, CFG), QUOTING)

    def test_pause_overrides_cooldown_and_below_range(self):
        cooling = State(Phase.COOLDOWN, NOW + timedelta(seconds=10), "ask drop")
        for state in (cooling, State(Phase.BELOW_RANGE)):
            self.assertEqual(step_state(state, observe(paused=True), NOW, CFG).phase, Phase.PAUSED)

    def test_asks_too_thin_to_read_are_no_ask_drop(self):
        self.assertFalse(ask_dropped(asked(1.0), None, NOW, CFG))
        self.assertEqual(step_state(QUOTING, observe(ask=None, recent_asks=asked(1.0)), NOW, CFG),
                         QUOTING)

    def test_a_sole_bid_takes_the_place_of_below_range_and_of_a_one_sided_book(self):
        sole_bid = State(Phase.SOLE_BID)
        for state in (QUOTING, State(Phase.BELOW_RANGE), sole_bid):
            for mid in (0.885, 0.96, None):
                with self.subTest(state=state, mid=mid):
                    obs = observe(mid=mid, sole_bid=True)
                    self.assertEqual(step_state(state, obs, NOW, CFG), sole_bid)

    def test_a_sole_bid_ends_when_its_orders_cannot_rest(self):
        sole_bid = State(Phase.SOLE_BID)
        self.assertEqual(step_state(sole_bid, observe(), NOW, CFG), QUOTING)
        self.assertEqual(step_state(sole_bid, observe(mid=None), NOW, CFG), QUOTING)
        self.assertEqual(step_state(sole_bid, observe(mid=0.885), NOW, CFG),
                         State(Phase.BELOW_RANGE))

    def test_an_ask_drop_a_pause_and_lost_rewards_all_beat_a_sole_bid(self):
        sole_bid = State(Phase.SOLE_BID)
        dropped = observe(mid=None, sole_bid=True, ask=0.97, recent_asks=asked(1.0))
        cooling = step_state(sole_bid, dropped, NOW, CFG)
        self.assertEqual(cooling.phase, Phase.COOLDOWN)
        self.assertEqual(step_state(cooling, observe(sole_bid=True), NOW, CFG), cooling)
        self.assertEqual(
            step_state(sole_bid, observe(sole_bid=True, paused=True), NOW, CFG).phase,
            Phase.PAUSED)
        self.assertEqual(
            step_state(sole_bid, observe(sole_bid=True, rewards_active=False), NOW, CFG).phase,
            Phase.UNREWARDED)

    def test_retire_beats_rewards_ending_and_pause(self):
        paused = State(Phase.PAUSED, reason="paused by operator")
        unrewarded = State(Phase.UNREWARDED, reason="pool under $1/day")
        obs = observe(closed=True, paused=True, rewards_active=False)
        for state in (QUOTING, paused, unrewarded):
            self.assertEqual(step_state(state, obs, NOW, CFG),
                             State(Phase.RETIRED, reason="market closed"))

    def test_rewards_ending_beats_pause(self):
        paused = State(Phase.PAUSED, reason="paused by operator")
        obs = observe(paused=True, rewards_active=False)
        for state in (QUOTING, paused):
            self.assertEqual(step_state(state, obs, NOW, CFG),
                             State(Phase.UNREWARDED, reason="pool under $1/day"))

    def test_rewards_returning_to_a_paused_market_leave_it_paused(self):
        unrewarded = State(Phase.UNREWARDED, reason="pool under $1/day")
        self.assertEqual(step_state(unrewarded, observe(paused=True), NOW, CFG),
                         State(Phase.PAUSED, reason="paused by operator"))

    def test_naked_paused_forces_no_long_bid(self):
        held = Position(fav_shares=100.0, fav_avg=0.97)
        obs = observe(naked_paused=True)
        self.assertFalse(naked_allowed(obs, NOW))
        intents = by_slot(plan(market(), FLOOR_BOOK, held, naked=naked_allowed(obs, NOW)))
        self.assertNotIn(Slot.LONG_BID, intents)
        self.assertIn(Slot.FAV_BID, intents)

    def test_naked_cooldown_ends_on_time_unless_paused(self):
        obs = observe(naked_cooldown_until=NOW + timedelta(seconds=10))
        self.assertFalse(naked_allowed(obs, NOW))
        self.assertTrue(naked_allowed(obs, NOW + timedelta(seconds=10)))
        self.assertFalse(naked_allowed(obs._replace(naked_paused=True), NOW + timedelta(seconds=10)))


# The lone other bid of a thin book has left: 80c is all that is bid under a
# 97c ask, so the midpoint without us is 88.5c. With a 5.5c max spread a 0.1c
# longshot bid scores while the favorite midpoint is over 94.4c, which a bid
# of ours over 91.8c makes: 91.9c is the lowest that pays and 92.1c the target.
THIN_BOOK = Levels(bids=[(0.80, 500.0)], asks=[(0.97, 1000.0)], tick=0.001)
THIN = market(v=0.055, min_size=100.0, sole_bid=True)


def sole(orders=(), fm=THIN, book=THIN_BOOK, position=Position(), cfg=CFG):
    return sole_bid_target(fm, book, position, cfg, orders)


class SoleBidTest(unittest.TestCase):
    def test_a_thin_book_is_unsupported_below_range_or_with_no_scoring_price(self):
        self.assertTrue(supported(FLOOR_BOOK, market(), Position(), CFG))
        self.assertFalse(supported(THIN_BOOK, THIN, Position(), CFG))
        # A 91c midpoint, but 85.5c is the highest bid allowed and scores nothing.
        lead_capped = THIN_BOOK._replace(bids=[(0.85, 500.0)])
        self.assertEqual(fav_bid_candidates(lead_capped, 0.055, 0.001, 100.0, CFG.max_lead), [])
        self.assertFalse(supported(lead_capped, THIN, Position(), CFG))
        self.assertFalse(supported(THIN_BOOK._replace(bids=[]), THIN, Position(), CFG))

    def test_a_midpoint_too_low_for_a_longshot_bid_to_balance_is_unsupported(self):
        # The Meta #2 AI lab book of 2026-10-12, 80 days out: bids to 85.7c
        # under a 93.2c ask. Favorite prices score against its 89.45c midpoint,
        # but a longshot bid scores only above 4.05c, which offers a favorite
        # buyer over 20% a year, so no plan rests a favorite bid.
        book = Levels(bids=[(0.857, 135.0), (0.854, 80.0), (0.85, 20.0)],
                      asks=[(0.932, 166.91), (0.95, 532.07)], tick=0.001)
        fm = market(v=0.065, min_size=20.0, p_true=0.95, naked_budget_usd=10.0, capital=100.0,
                    zones=steady(0.8945, days=80), sole_bid=True)
        cfg = CFG._replace(min_fav=0.87, ev_margin=0.02)
        self.assertTrue(fav_bid_candidates(book, 0.065, 0.001, 20.0, cfg.max_lead, ev_cap(fm, cfg)))
        self.assertTrue(over_max_return(0.041, fm.zones.years_left))
        self.assertFalse(supported(book, fm, Position(), cfg))
        # The sole bid leads the book. Around a 0.1c longshot bid it would
        # cross the ask, so the longshot bid rises to 1.4c, the top of its
        # zone, and 91.3c makes the 92.25c midpoint that keeps it in the band.
        intents = by_slot(sole(fm=fm, book=book, cfg=cfg))
        self.assertEqual((intents[Slot.FAV_BID].price, intents[Slot.FAV_BID].size),
                         (0.913, round_size_down(100.0 / 0.913)))
        self.assertEqual((intents[Slot.LONG_BID].price, intents[Slot.LONG_BID].size),
                         (0.014, round_size_down(10.0 / 0.014)))

    def test_support_ends_a_sole_bid_only_after_five_minutes_without_a_break(self):
        since = NOW - timedelta(seconds=299)
        self.assertFalse(support_held(since, Phase.SOLE_BID, NOW))
        self.assertTrue(support_held(since, Phase.SOLE_BID, NOW + timedelta(seconds=1)))
        self.assertFalse(support_held(None, Phase.SOLE_BID, NOW))
        # A market that is not a sole bid does not become one while it is supported.
        for phase in (Phase.QUOTING, Phase.BELOW_RANGE, Phase.COOLDOWN):
            self.assertTrue(support_held(NOW, phase, NOW))
            self.assertFalse(support_held(None, phase, NOW))

    def test_the_bid_rests_two_ticks_over_the_lowest_price_that_keeps_the_longshot_scoring(self):
        target = sole()
        intents = by_slot(target)
        self.assertEqual(set(intents), {Slot.FAV_BID, Slot.LONG_BID})
        fav, low = intents[Slot.FAV_BID], intents[Slot.LONG_BID]
        self.assertEqual((fav.price, fav.size), (0.921, round_size_down(500.0 / 0.921)))
        self.assertEqual((low.price, low.size), (0.001, 25000.0))
        self.assertAlmostEqual(target.mid, 0.9455)
        self.assertGreater(min(fav.score, low.score), 0)
        self.assertEqual(target.sole_kept, frozenset())
        # A bid at 91.8c leaves the longshot bid on the band's edge, scoring nothing.
        self.assertEqual(order_score(Slot.LONG_BID, 0.001, (0.918 + 0.97) / 2, 0.055), 0.0)
        self.assertGreater(order_score(Slot.LONG_BID, 0.001, (0.919 + 0.97) / 2, 0.055), 0)

    def test_it_rises_a_tick_for_each_tick_the_ask_falls(self):
        lower_ask = THIN_BOOK._replace(asks=[(0.969, 1000.0)])
        self.assertEqual(by_slot(sole(book=lower_ask))[Slot.FAV_BID].price, 0.922)

    def test_a_book_with_no_other_bid_at_all_rests_the_same_orders(self):
        empty = THIN_BOOK._replace(bids=[])
        self.assertEqual(sole(book=empty).intents, sole().intents)

    def test_the_resting_longshot_bid_stays_whatever_it_costs(self):
        resting = [live("low", Slot.LONG_BID, 0.001, 40000.0)]
        target = sole(resting)
        low = by_slot(target)[Slot.LONG_BID]
        self.assertEqual((low.price, low.size), (0.001, 40000.0))
        self.assertEqual(target.sole_kept, frozenset({"low"}))
        actions = reconcile(target, resting, THIN, Position(), CFG)
        self.assertEqual([a.intent.slot for a in actions], [Slot.FAV_BID])

    def test_a_dearer_resting_longshot_bid_lets_the_favorite_bid_rest_lower(self):
        # At 1.8c the longshot bid scores down to a 92.7c midpoint.
        target = sole([live("low", Slot.LONG_BID, 0.018, 600.0)])
        self.assertEqual(by_slot(target)[Slot.FAV_BID].price, 0.887)

    def test_a_longshot_bid_under_the_minimum_or_over_the_return_limit_is_replaced(self):
        self.assertTrue(over_max_return(0.049, THIN.zones.years_left))
        for order in (live("low", Slot.LONG_BID, 0.001, 99.0),
                      live("low", Slot.LONG_BID, 0.049, 500.0)):
            with self.subTest(order=order):
                target = sole([order])
                self.assertEqual(target.sole_kept, frozenset())
                self.assertEqual(by_slot(target)[Slot.LONG_BID].price, 0.001)
                actions = reconcile(target, [order], THIN, Position(), CFG)
                self.assertEqual(actions[0].order_ids, ("low",))

    def test_a_longshot_bid_left_off_the_grid_by_a_tick_change_is_replaced_on_it(self):
        coarse = THIN._replace(tick=0.01)
        resting = [live("low", Slot.LONG_BID, 0.001, 25000.0)]
        target = sole(resting, fm=coarse, book=THIN_BOOK._replace(tick=0.01))
        self.assertEqual(target.sole_kept, frozenset())
        self.assertEqual(by_slot(target)[Slot.LONG_BID].price, 0.01)

    def test_a_resting_favorite_bid_stays_from_the_lowest_paying_price_to_a_cent_over_target(self):
        for price, kept in ((0.918, False), (0.919, True), (0.921, True), (0.931, True),
                            (0.932, False)):
            with self.subTest(price=price):
                resting = [live("fav", Slot.FAV_BID, price, 300.0)]
                target = sole(resting)
                fav = by_slot(target)[Slot.FAV_BID]
                self.assertEqual((fav.price, fav.size), (price, 300.0) if kept
                                 else (0.921, round_size_down(500.0 / 0.921)))
                self.assertEqual(target.sole_kept, frozenset({"fav"} if kept else ()))
                cancelled = [i for a in reconcile(target, resting, THIN, Position(), CFG)
                             if isinstance(a, Cancel) for i in a.order_ids]
                self.assertEqual(cancelled, [] if kept else ["fav"])

    def test_a_resting_favorite_bid_over_the_capital_is_replaced(self):
        target = sole([live("fav", Slot.FAV_BID, 0.921, 700.0)])
        self.assertEqual(target.sole_kept, frozenset())
        self.assertEqual(by_slot(target)[Slot.FAV_BID].size, round_size_down(500.0 / 0.921))

    def test_the_bid_never_tops_the_ev_cap_or_crosses_an_ask_of_any_size(self):
        # Under an 88.6c cap no longshot bid leaves the favorite bid its full
        # lead, so it rests at the cap around the dearest one allowed.
        capped = by_slot(sole(fm=THIN._replace(p_true=0.896)))
        self.assertEqual((capped[Slot.FAV_BID].price, capped[Slot.LONG_BID].price),
                         (0.886, 0.018))
        self.assertIsNone(sole(fm=THIN._replace(p_true=0.89)))
        dust = by_slot(sole(book=THIN_BOOK._replace(asks=[(0.887, 5.0), (0.97, 1000.0)])))
        self.assertEqual((dust[Slot.FAV_BID].price, dust[Slot.LONG_BID].price), (0.886, 0.018))
        self.assertIsNone(sole(book=THIN_BOOK._replace(asks=[(0.88, 5.0), (0.97, 1000.0)])))

    def test_nothing_rests_without_an_ask_a_longshot_bid_or_the_capital_for_a_minimum(self):
        self.assertIsNone(sole(book=THIN_BOOK._replace(asks=[(0.97, 99.0)])))
        self.assertIsNone(sole(fm=THIN._replace(naked_budget_usd=0.05)))
        self.assertIsNone(sole(fm=THIN._replace(capital=80.0)))
        # An ask this low leaves no bid under it that keeps the midpoint up.
        self.assertIsNone(sole(book=THIN_BOOK._replace(asks=[(0.92, 1000.0)])))

    # Under a 94c ask no bid keeps a 0.1c longshot bid in the band: it would
    # have to rest over 94.8c. THIN is 100 days out, where a longshot bid
    # offers the favorite buyer under 7% a year up to 1.8c.
    LOW_ASK = THIN_BOOK._replace(asks=[(0.94, 1000.0)])

    def test_a_sole_longshot_bid_may_rest_under_7_percent_a_year_or_at_the_lowest_tick(self):
        self.assertTrue(sole_long_allowed(0.018, THIN))
        self.assertFalse(sole_long_allowed(0.019, THIN))
        self.assertTrue(under_free_return(0.013, THIN.zones.years_left))
        self.assertFalse(under_free_return(0.014, THIN.zones.years_left))
        # A 1c tick is over 7% a year 30 days out, and over 20% a year 15 days out.
        coarse = THIN._replace(tick=0.01)
        self.assertTrue(sole_long_allowed(0.01, coarse._replace(zones=Zones(30 / 365.25))))
        self.assertFalse(sole_long_allowed(0.02, coarse._replace(zones=Zones(30 / 365.25))))
        self.assertFalse(sole_long_allowed(0.01, coarse._replace(zones=Zones(15 / 365.25))))

    def test_the_longshot_bid_rises_to_the_top_of_its_zone_only_when_it_must(self):
        self.assertEqual(by_slot(sole())[Slot.LONG_BID].price, 0.001)
        resting = [live("low", Slot.LONG_BID, 0.001, 40000.0)]
        target = sole(resting, book=self.LOW_ASK)
        fav, low = by_slot(target)[Slot.FAV_BID], by_slot(target)[Slot.LONG_BID]
        self.assertEqual((low.price, low.size), (0.018, round_size_down(25.0 / 0.018)))
        # It scores down to a 92.7c midpoint, so 91.5c is the lowest favorite bid.
        self.assertEqual(fav.price, 0.917)
        self.assertGreater(min(fav.score, low.score), 0)
        self.assertEqual(target.sole_kept, frozenset())
        actions = reconcile(target, resting, THIN, Position(), CFG)
        self.assertEqual(actions[0].order_ids, ("low",))
        self.assertEqual({a.intent.slot for a in actions[1:]}, {Slot.FAV_BID, Slot.LONG_BID})

    def test_a_longshot_bid_that_rose_stays_as_it_rests(self):
        resting = [live("low", Slot.LONG_BID, 0.018, 1388.88),
                   live("fav", Slot.FAV_BID, 0.917, 545.25)]
        target = sole(resting, book=self.LOW_ASK)
        self.assertEqual(target.sole_kept, frozenset({"low", "fav"}))
        self.assertEqual(reconcile(target, resting, THIN, Position(), CFG), [])

    def test_a_resting_longshot_bid_outside_its_zone_is_replaced(self):
        # The plan before left it at 3.9c, near the 20% a year limit. Around
        # that the favorite bid would rest at 84.5c, not 92.1c.
        resting = [live("low", Slot.LONG_BID, 0.039, 256.41)]
        self.assertFalse(over_max_return(0.039, THIN.zones.years_left))
        target = sole(resting)
        intents = by_slot(target)
        self.assertEqual((intents[Slot.FAV_BID].price, intents[Slot.LONG_BID].price),
                         (0.921, 0.001))
        self.assertEqual(target.sole_kept, frozenset())
        self.assertEqual(reconcile(target, resting, THIN, Position(), CFG)[0].order_ids,
                         ("low",))

    def test_the_longshot_bid_rises_when_the_ev_cap_or_the_ask_would_hold_the_bid(self):
        # Around a 0.1c longshot bid the favorite bid wants 92.1c. A 92c cap or
        # a 92c ask of any size would hold it under that, so the longshot bid
        # rises and the favorite bid rests its full lead around it, at 88.7c.
        capped = THIN._replace(p_true=0.93)
        dust = THIN_BOOK._replace(asks=[(0.92, 5.0), (0.97, 1000.0)])
        resting = [live("low", Slot.LONG_BID, 0.001, 25000.0),
                   live("fav", Slot.FAV_BID, 0.92, 543.47)]
        for target in (sole(fm=capped), sole(book=dust), sole(resting, fm=capped)):
            intents = by_slot(target)
            self.assertEqual((intents[Slot.FAV_BID].price, intents[Slot.LONG_BID].price),
                             (0.887, 0.018))
            self.assertEqual(target.sole_kept, frozenset())

    def test_a_raised_longshot_bid_also_lets_the_bid_under_a_small_capital(self):
        intents = by_slot(sole(fm=THIN._replace(capital=90.0)))
        self.assertEqual((intents[Slot.FAV_BID].price, intents[Slot.LONG_BID].price),
                         (0.887, 0.018))

    def test_the_longshot_bid_rises_no_higher_than_the_naked_budget_buys_a_minimum(self):
        low = by_slot(sole(fm=THIN._replace(naked_budget_usd=1.0), book=self.LOW_ASK))[
            Slot.LONG_BID]
        self.assertEqual((low.price, low.size), (0.01, 100.0))

    def test_the_longshot_bid_rises_no_higher_than_keeps_the_midpoint_over_90c(self):
        # A year out its zone reaches 6.5c, and at 4.7c the midpoint would be 89.95c.
        year_out = THIN._replace(zones=Zones(1.0))
        self.assertTrue(sole_long_allowed(0.065, year_out))
        target = sole(fm=year_out, book=self.LOW_ASK)
        self.assertEqual(by_slot(target)[Slot.LONG_BID].price, 0.046)
        self.assertAlmostEqual(target.mid, 0.9005)

    def test_a_longshot_bid_inside_the_spread_is_the_ask_the_midpoint_is_made_from(self):
        # 1.8c mirrors to a 98.2c favorite ask, under the book's 99.5c.
        wide = THIN_BOOK._replace(asks=[(0.995, 1000.0)])
        target = sole(fm=THIN._replace(p_true=0.90), book=wide)
        fav, low = by_slot(target)[Slot.FAV_BID], by_slot(target)[Slot.LONG_BID]
        self.assertEqual((fav.price, low.price), (0.875, 0.018))
        self.assertAlmostEqual(target.mid, (0.875 + 0.982) / 2)
        self.assertGreater(min(fav.score, low.score), 0)

    def test_a_midpoint_under_min_fav_rests_nothing(self):
        wide = THIN._replace(v=0.12)
        self.assertIsNotNone(sole(fm=wide, cfg=CFG._replace(min_fav=0.85)))
        self.assertIsNone(sole(fm=wide))

    def test_favorite_shares_held_rest_their_exit_and_the_bid_prices_off_it(self):
        held = Position(fav_shares=200.0, fav_avg=0.921)
        target = sole(position=held)
        intents = by_slot(target)
        ask, fav = intents[Slot.FAV_ASK], intents[Slot.FAV_BID]
        # A cent over the 94.4c midpoint the longshot bid needs, under the book's 97c.
        self.assertEqual((ask.price, ask.size), (0.954, 200.0))
        self.assertEqual(fav.price, 0.937)
        self.assertEqual(fav.size, round_size_down((500.0 - 200.0 * 0.921) / 0.937))
        self.assertAlmostEqual(target.mid, (0.937 + 0.954) / 2)
        self.assertGreater(intents[Slot.LONG_BID].score, 0)


class BaselineTest(unittest.TestCase):
    def test_preexisting_fav_shares_without_farm_fills_get_no_fav_ask(self):
        held = Position(fav_shares=300.0, fav_avg=0.97)
        farm = farm_position(held, ratchet_baseline(None, held))
        intents = by_slot(plan(market(), FLOOR_BOOK, farm))
        self.assertNotIn(Slot.FAV_ASK, intents)
        self.assertEqual(intents[Slot.FAV_BID].size, 507.61)

    def test_only_shares_above_the_baseline_are_sold(self):
        baseline = ratchet_baseline(None, Position(fav_shares=300.0, fav_avg=0.97))
        held = Position(fav_shares=400.0, fav_avg=0.972)
        farm = farm_position(held, ratchet_baseline(baseline, held))
        ask = by_slot(plan(market(), FLOOR_BOOK, farm))[Slot.FAV_ASK]
        self.assertEqual(ask.size, 100.0)

    def test_manual_sale_lowers_the_baseline(self):
        baseline = Baseline(fav=300.0, long=50.0)
        sold = Position(fav_shares=250.0, long_shares=50.0)
        lowered = ratchet_baseline(baseline, sold)
        self.assertEqual(lowered, Baseline(fav=250.0, long=50.0))
        refilled = Position(fav_shares=300.0, long_shares=50.0)
        self.assertEqual(ratchet_baseline(lowered, refilled), lowered)
        self.assertEqual(farm_position(refilled, lowered).fav_shares, 50.0)

    def test_the_exit_never_sells_more_than_the_wallet_holds(self):
        held = Position(fav_shares=199.457693, fav_avg=0.97)
        farm = farm_position(held, Baseline(fav=0.0, long=0.0))
        self.assertEqual(farm.fav_shares, 199.45)
        ask = by_slot(plan(market(), FLOOR_BOOK, farm))[Slot.FAV_ASK]
        self.assertLessEqual(ask.size, held.fav_shares)

    def test_the_first_trades_read_seeds_the_ledger_with_the_farm_as_it_stood(self):
        held = Position(fav_shares=150.0, long_shares=40.0)
        ledger, baseline = inventory_after(None, Baseline(100.0, 60.0), held, None, ((), ()))
        self.assertEqual((ledger, baseline), (FarmLedger(50.0, 0.0), Baseline(100.0, 40.0)))
        self.assertEqual(inventory_after(None, None, held, None, ((), ())),
                         (FarmLedger(0.0, 0.0), Baseline(150.0, 40.0)))

    def test_a_ledger_takes_no_fills_from_the_read_that_seeds_it(self):
        held = Position(fav_shares=150.0)
        bought = [filled("ours", "BUY", 30.0)]
        ledger, _ = inventory_after(None, Baseline(100.0, 0.0), held, None, (bought, ()))
        self.assertEqual(ledger, seed_ledger(held, Baseline(100.0, 0.0)))
        self.assertEqual(ledger.fav, 50.0)

    def test_only_farmer_fills_move_the_ledger(self):
        ledger, kept = FarmLedger(50.0, 10.0), Baseline(100.0, 100.0)
        mine = [filled("a", "BUY", 30.0), filled("b", "SELL", 5.0, trade_id="t2"),
                filled("c", "SELL", 4.0, LONG, trade_id="t3")]
        yours = [filled("x", "BUY", 70.0, trade_id="t4"),
                 filled("y", "SELL", 20.0, LONG, trade_id="t5")]
        self.assertEqual(moved_ledger(ledger, mine, (), kept, market()), FarmLedger(75.0, 6.0))
        self.assertEqual(moved_ledger(ledger, (), yours, kept, market()), ledger)
        self.assertEqual(moved_ledger(ledger, mine, yours, kept, market()), FarmLedger(75.0, 6.0))

    def test_a_manual_buy_never_becomes_farm_inventory(self):
        ledger, baseline = FarmLedger(50.0, 0.0), Baseline(100.0, 0.0)
        bought = ((), [filled("yours", "BUY", 200.0)])
        for held in (150.0, 350.0):
            with self.subTest(held=held):
                held = Position(fav_shares=held, fav_avg=0.97)
                ledger, baseline = inventory_after(ledger, baseline, held, None, bought)
                self.assertEqual(farm_position(held, baseline).fav_shares, 50.0)
                bought = ((), ())
        self.assertEqual(baseline, Baseline(300.0, 0.0))

    def test_a_manual_sale_of_your_own_shares_leaves_the_farm_whole(self):
        held = Position(fav_shares=90.0)
        sold = ((), [filled("yours", "SELL", 60.0)])
        ledger, baseline = inventory_after(FarmLedger(50.0, 0.0), Baseline(100.0, 0.0), held,
                                          None, sold)
        self.assertEqual((farm_position(held, baseline).fav_shares, baseline.fav), (50.0, 40.0))

    def test_a_manual_sale_past_your_shares_takes_the_rest_from_the_farm(self):
        ledger, kept = FarmLedger(50.0, 0.0), Baseline(100.0, 0.0)
        sold = [filled("x", "SELL", 120.0)]
        self.assertEqual(moved_ledger(ledger, (), sold, kept, market()), FarmLedger(30.0, 0.0))
        after_a_buy = [filled("y", "BUY", 20.0, trade_id="t2", at=-5), *sold]
        self.assertEqual(moved_ledger(ledger, (), after_a_buy, kept, market()), ledger)
        bought_back = [*sold, filled("y", "BUY", 120.0, trade_id="t2", at=5)]
        self.assertEqual(moved_ledger(ledger, (), bought_back, kept, market()),
                         FarmLedger(30.0, 0.0))
        self.assertEqual(moved_ledger(ledger, (), [filled("z", "SELL", 500.0)], kept, market()),
                         FarmLedger(0.0, 0.0))

    def test_an_unread_rise_in_holdings_is_yours(self):
        ledger, baseline = FarmLedger(50.0, 0.0), Baseline(100.0, 0.0)
        held = Position(fav_shares=180.0)
        unread = inventory_after(ledger, baseline, held, None, None)
        self.assertEqual(unread, (ledger, Baseline(130.0, 0.0)))
        self.assertEqual(farm_position(held, unread[1]).fav_shares, 50.0)

    def test_an_unread_fall_comes_off_the_farm(self):
        ledger, baseline = FarmLedger(50.0, 0.0), Baseline(100.0, 0.0)
        held = Position(fav_shares=120.0)
        unread = inventory_after(ledger, baseline, held, None, None)
        self.assertEqual(unread, (ledger, baseline))
        self.assertEqual(farm_position(held, unread[1]).fav_shares, 20.0)

    def test_before_its_first_trades_read_a_rise_in_holdings_is_yours_too(self):
        first = Position(fav_shares=150.0)
        ledger, baseline = inventory_after(None, Baseline(100.0, 0.0), first, None, None)
        farm = farm_position(first, baseline)
        self.assertEqual((ledger, farm.fav_shares), (None, 50.0))
        risen = Position(fav_shares=230.0)
        ledger, baseline = inventory_after(None, baseline, risen, farm, None)
        self.assertEqual((ledger, farm_position(risen, baseline).fav_shares), (None, 50.0))
        ledger, baseline = inventory_after(None, baseline, risen, farm, ((), ()))
        self.assertEqual((ledger, baseline), (FarmLedger(50.0, 0.0), Baseline(180.0, 0.0)))

    def test_the_baseline_carries_no_float_dust(self):
        held = Position(fav_shares=150.3)
        ledger = seed_ledger(held, Baseline(100.0, 0.0))
        self.assertEqual(settled_baseline(None, held, ledger, synced=True), Baseline(100.0, 0.0))


def inventory_after(ledger, baseline, held, farm, fills):
    """(ledger, baseline) after a positions read at NOW, a buy having matched
    on both tokens just then."""
    return next_inventory(ledger, baseline, held, farm, fills, market(), LastBuy(NOW, NOW),
                          NOW, held)[:2]


def filled(order_id, side, shares, token_id=FAV, trade_id="t1", at=0, state=FillState.PENDING):
    """A Fill matched `at` seconds after NOW."""
    return Fill(trade_id, order_id, "0xc0nd", token_id, Side(side), shares, 0.97,
                NOW + timedelta(seconds=at), False, state)


T0 = int(NOW.timestamp())


class FillCursorTest(unittest.TestCase):
    def test_a_fill_read_twice_counts_once(self):
        fill = filled("a", "BUY", 30.0, at=10)
        count, cursor = new_fills([fill], FillCursor(T0, frozenset()), NOW)
        self.assertEqual(count, [fill])
        again, same = new_fills([fill._replace(state=FillState.CONFIRMED)], cursor, NOW)
        self.assertEqual((again, same.counted), ([], cursor.counted))

    def test_one_trade_filling_two_of_our_orders_counts_both(self):
        fills = [filled("a", "BUY", 30.0), filled("b", "BUY", 20.0)]
        count, cursor = new_fills(fills, FillCursor(T0, frozenset()), NOW)
        self.assertEqual((count, cursor.counted), (fills, {("t1", "a"), ("t1", "b")}))

    def test_a_fill_that_failed_before_it_was_counted_never_counts(self):
        failed = filled("a", "BUY", 30.0, state=FillState.FAILED)
        self.assertEqual(new_fills([failed], FillCursor(T0, frozenset()), NOW),
                         ([], FillCursor(T0, frozenset())))

    def test_a_counted_fill_that_fails_is_taken_back(self):
        fill = filled("a", "BUY", 30.0, at=10)
        count, cursor = new_fills([fill], FillCursor(T0, frozenset()), NOW)
        ledger = moved_ledger(FarmLedger(50.0, 0.0), count, (), Baseline(0.0, 0.0), market())
        self.assertEqual(ledger.fav, 80.0)
        failed = fill._replace(state=FillState.FAILED)
        count, cursor = new_fills([failed], cursor, NOW)
        self.assertEqual(count, [failed])
        ledger = moved_ledger(ledger, count, (), Baseline(0.0, 0.0), market())
        self.assertEqual(ledger.fav, 50.0)
        self.assertEqual(new_fills([failed], cursor, NOW)[0], [])

    def test_the_cursor_waits_at_the_oldest_unsettled_fill(self):
        settled = filled("a", "BUY", 30.0, at=10, state=FillState.CONFIRMED)
        waiting = filled("b", "BUY", 20.0, trade_id="t2", at=20)
        newest = filled("c", "SELL", 5.0, trade_id="t3", at=30, state=FillState.CONFIRMED)
        _, cursor = new_fills([settled, waiting, newest], FillCursor(T0, frozenset()), NOW)
        self.assertEqual(cursor, FillCursor(T0 + 19, frozenset({waiting.key, newest.key}),
                                            frozenset({"b"})))
        done = waiting._replace(state=FillState.CONFIRMED)
        count, cursor = new_fills([done, newest], cursor, NOW)
        self.assertEqual((count, cursor), ([], FillCursor(T0 + 29, frozenset({newest.key}))))

    def test_a_read_with_no_fills_leaves_the_cursor_put_and_not_behind(self):
        cursor = FillCursor(T0, frozenset({("t1", "a")}))
        self.assertEqual(new_fills([], cursor._replace(behind=True), NOW), ([], cursor))

    def test_a_fill_unsettled_for_too_long_no_longer_holds_the_cursor(self):
        stuck = filled("a", "BUY", 30.0, at=10)
        later = filled("b", "BUY", 20.0, trade_id="t2", at=500, state=FillState.CONFIRMED)
        cursor = FillCursor(T0, frozenset())
        _, held_back = new_fills([stuck, later], cursor, NOW + timedelta(seconds=SETTLE_MAX_S))
        self.assertEqual((held_back.after, held_back.unsettled), (T0 + 9, {"a"}))
        _, moved_on = new_fills([stuck, later], cursor,
                                NOW + timedelta(seconds=SETTLE_MAX_S + 11))
        self.assertEqual(moved_on, FillCursor(T0 + 499, frozenset({later.key})))


class QuietHealTest(unittest.TestCase):
    LONG_AGO = NOW - timedelta(seconds=QUIET_S)
    LATELY = NOW - timedelta(seconds=QUIET_S - 1)

    def test_a_ledger_over_the_holdings_of_a_quiet_token_is_lowered_to_them(self):
        held = Position(fav_shares=30.0, long_shares=40.0)
        quiet = LastBuy(self.LONG_AGO, self.LONG_AGO)
        self.assertEqual(healed_ledger(FarmLedger(50.0, 10.0), held, held, quiet, NOW),
                         FarmLedger(30.0, 10.0))

    def test_a_token_bought_lately_keeps_a_ledger_over_its_holdings(self):
        held = Position(fav_shares=30.0, long_shares=5.0)
        ledger = FarmLedger(50.0, 10.0)
        lately = LastBuy(self.LATELY, self.LATELY)
        self.assertEqual(healed_ledger(ledger, held, held, lately, NOW), ledger)
        self.assertEqual(healed_ledger(ledger, held, held, LastBuy(self.LATELY, self.LONG_AGO),
                                       NOW), FarmLedger(50.0, 5.0))

    def test_a_ledger_is_lowered_to_the_larger_of_the_last_two_holdings_read(self):
        quiet = LastBuy(self.LONG_AGO, self.LONG_AGO)
        ledger = FarmLedger(50.0, 10.0)
        gone, shown = Position(), Position(fav_shares=40.0, long_shares=10.0)
        self.assertEqual(healed_ledger(ledger, gone, shown, quiet, NOW), FarmLedger(40.0, 10.0))
        self.assertEqual(healed_ledger(ledger, shown, gone, quiet, NOW), FarmLedger(40.0, 10.0))
        self.assertEqual(healed_ledger(ledger, gone, gone, quiet, NOW), FarmLedger(0.0, 0.0))
        self.assertEqual(healed_ledger(ledger, gone, None, quiet, NOW), ledger)

    def test_any_buy_restarts_the_quiet_period_and_a_sale_does_not(self):
        before = LastBuy(self.LONG_AGO, self.LONG_AGO)
        sale = filled("yours", "SELL", 30.0, at=-10)
        self.assertEqual(latest_buy(before, [sale], market()), before)
        for buy in (filled("ours", "BUY", 30.0, at=-10),
                    filled("yours", "BUY", 30.0, at=-10, state=FillState.FAILED)):
            with self.subTest(buy=buy):
                self.assertEqual(latest_buy(before, [sale, buy], market()),
                                 LastBuy(NOW - timedelta(seconds=10), self.LONG_AGO))
        self.assertEqual(latest_buy(LastBuy(NOW, NOW), [filled("ours", "BUY", 1.0, at=-10)],
                                    market()), LastBuy(NOW, NOW))

    def read(self, ledger, held, fills, last_buy):
        held = Position(fav_shares=held)
        return next_inventory(ledger, Baseline(0.0, 0.0), held, None, fills, market(), last_buy,
                              NOW, held)

    def test_a_good_read_of_a_quiet_token_heals_and_says_what_the_ledger_was(self):
        quiet = LastBuy(self.LONG_AGO, self.LONG_AGO)
        self.assertEqual(self.read(FarmLedger(50.0, 0.0), 20.0, ((), ()), quiet),
                         (FarmLedger(20.0, 0.0), Baseline(0.0, 0.0), FarmLedger(50.0, 0.0)))

    def test_a_read_without_the_trades_heals_nothing(self):
        quiet = LastBuy(self.LONG_AGO, self.LONG_AGO)
        ledger = FarmLedger(50.0, 0.0)
        self.assertEqual(self.read(ledger, 20.0, None, quiet),
                         (ledger, Baseline(0.0, 0.0), ledger))

    def test_a_farmer_buy_the_positions_do_not_show_yet_is_not_healed_away(self):
        bought = filled("ours", "BUY", 30.0, at=-5)
        last_buy = latest_buy(LastBuy(self.LONG_AGO, self.LONG_AGO), [bought], market())
        ledger, _, _ = self.read(FarmLedger(50.0, 0.0), 50.0, ([bought], ()), last_buy)
        self.assertEqual(ledger, FarmLedger(80.0, 0.0))


class FillTimingTest(unittest.TestCase):
    """The farm holds 50 favorite shares beside 100 of the user's, and 30
    shares trade. The trade listing and the positions show it in either
    order: a good trades read counts the trade, a failed one leaves it
    unread."""

    def setUp(self):
        self.ledger, self.baseline, self.farm = FarmLedger(50.0, 0.0), Baseline(100.0, 0.0), None

    def farm_after(self, held, mine=(), yours=(), read=True):
        held = Position(fav_shares=held, fav_avg=0.97)
        self.ledger, self.baseline = inventory_after(
            self.ledger, self.baseline, held, self.farm, (mine, yours) if read else None)
        self.farm = farm_position(held, self.baseline)
        return self.farm.fav_shares

    def test_a_farmer_buy_the_trades_show_first_is_the_farms_from_the_match(self):
        self.assertEqual(self.farm_after(150.0, mine=[filled("ours", "BUY", 30.0)]), 80.0)
        self.assertEqual(self.farm_after(180.0), 80.0)
        self.assertEqual(self.baseline.fav, 100.0)

    def test_a_farmer_buy_shows_with_the_positions_when_you_hold_none(self):
        self.ledger, self.baseline = FarmLedger(50.0, 0.0), Baseline(0.0, 0.0)
        self.assertEqual(self.farm_after(50.0, mine=[filled("ours", "BUY", 30.0)]), 50.0)
        self.assertEqual(self.farm_after(80.0), 80.0)

    def test_a_farmer_buy_the_positions_show_first_waits_for_its_trade(self):
        self.assertEqual(self.farm_after(180.0, read=False), 50.0)
        self.assertEqual(self.farm_after(180.0, mine=[filled("ours", "BUY", 30.0)]), 80.0)
        self.assertEqual(self.baseline.fav, 100.0)

    def test_a_farmer_sale_the_trades_show_first_leaves_the_farm_at_once(self):
        self.assertEqual(self.farm_after(150.0, mine=[filled("ours", "SELL", 30.0)]), 20.0)
        self.assertEqual(self.farm_after(120.0), 20.0)
        self.assertEqual(self.baseline.fav, 100.0)

    def test_a_farmer_sale_the_positions_show_first_comes_off_the_farm(self):
        self.assertEqual(self.farm_after(120.0, read=False), 20.0)
        self.assertEqual(self.farm_after(120.0, mine=[filled("ours", "SELL", 30.0)]), 20.0)
        self.assertEqual(self.baseline.fav, 100.0)

    def test_a_manual_buy_the_trades_show_first_moves_nothing(self):
        self.assertEqual(self.farm_after(150.0, yours=[filled("yours", "BUY", 30.0)]), 50.0)
        self.assertEqual(self.farm_after(180.0), 50.0)
        self.assertEqual(self.baseline.fav, 130.0)

    def test_a_manual_buy_the_positions_show_first_is_yours(self):
        self.assertEqual(self.farm_after(180.0, read=False), 50.0)
        self.assertEqual(self.farm_after(180.0, yours=[filled("yours", "BUY", 30.0)]), 50.0)
        self.assertEqual(self.baseline.fav, 130.0)

    def test_a_manual_sale_the_trades_show_first_moves_nothing(self):
        self.assertEqual(self.farm_after(150.0, yours=[filled("yours", "SELL", 30.0)]), 50.0)
        self.assertEqual(self.farm_after(120.0), 50.0)
        self.assertEqual(self.baseline.fav, 70.0)

    def test_a_manual_sale_the_positions_show_first_shorts_the_farm_until_read(self):
        self.assertEqual(self.farm_after(120.0, read=False), 20.0)
        self.assertEqual(self.farm_after(120.0, yours=[filled("yours", "SELL", 30.0)]), 50.0)
        self.assertEqual(self.baseline.fav, 70.0)

    def test_an_unread_farmer_sale_a_manual_buy_hides_is_farm_until_the_trades_read(self):
        self.assertEqual(self.farm_after(150.0, read=False), 50.0)
        both = dict(mine=[filled("ours", "SELL", 30.0)],
                    yours=[filled("yours", "BUY", 30.0, trade_id="t2")])
        self.assertEqual(self.farm_after(150.0, **both), 20.0)
        self.assertEqual(self.baseline.fav, 130.0)

    def test_a_farmer_buy_that_fails_is_farm_until_its_failure_is_read(self):
        bought = filled("ours", "BUY", 30.0)
        self.assertEqual(self.farm_after(150.0, mine=[bought]), 80.0)
        self.assertEqual(self.farm_after(150.0, mine=[bought._replace(state=FillState.FAILED)]),
                         50.0)
        self.assertEqual(self.baseline.fav, 100.0)


# OpenSI on 2026-10-09 at 19:08 UTC without our orders, the day after a
# 2,715-share fill of our 93.9c bid. The mid was 94.8c before the fill.
OPENSI = market(v=0.065, min_size=20.0, p_true=0.97, naked_budget_usd=40.0, capital=4000.0)
OPENSI_BOOK = Levels(
    bids=[(0.912, 21.0), (0.901, 290.0), (0.9, 226.5), (0.896, 1664.79), (0.895, 888.0),
          (0.891, 40.0), (0.89, 509.54), (0.881, 1000.0), (0.88, 1000.0), (0.871, 10.0)],
    asks=[(0.938, 100.0), (0.941, 39.0), (0.946, 266.0), (0.947, 280.0), (0.948, 307.0),
          (0.95, 100.0), (0.951, 100.0), (0.952, 100.0), (0.953, 41.0), (0.959, 257.0),
          (0.966, 11.14), (0.967, 499.99), (0.968, 883.55), (0.969, 1631.28), (0.978, 5.0),
          (0.979, 5.85), (0.98, 530.0), (0.982, 766.46), (0.987, 8.59), (0.988, 416.6),
          (0.989, 1465.62), (0.99, 2280.1)],
    tick=0.001,
)
OPENSI_HELD = Position(fav_shares=2920.63, fav_avg=0.9413)


def opensi_ask(book=OPENSI_BOOK, held=OPENSI_HELD, fill_mid=0.948):
    target = quotes_at(OPENSI, book, held, CFG, True, None, fill_mid=fill_mid)
    return by_slot(target)[Slot.FAV_ASK].price


class ExitPricingTest(unittest.TestCase):
    """The favorite ask prices off the mid before the fill, when that is
    higher than the book's, plus the offset."""

    def test_the_ask_prices_off_the_mid_before_the_fill(self):
        self.assertEqual(opensi_ask(), 0.958)

    def test_without_a_fill_mid_the_ask_keeps_the_mid_rule(self):
        # 92.5c + 1c is under the exit floor, 94.13c average cost + 0.5c.
        self.assertEqual(opensi_ask(fill_mid=None), 0.947)

    def test_a_fill_mid_under_the_book_mid_leaves_the_ask_at_the_book_mid(self):
        book = OPENSI_BOOK._replace(asks=[(0.95, 500.0)])
        ask = opensi_ask(book=book, held=OPENSI_HELD._replace(fav_avg=0.90), fill_mid=0.90)
        # (0.912 + 0.95) / 2 = 0.931, plus 1c.
        self.assertEqual(ask, 0.941)

    def test_the_exit_floor_still_binds(self):
        self.assertEqual(opensi_ask(held=OPENSI_HELD._replace(fav_avg=0.97)), 0.975)


class AskKeepTest(unittest.TestCase):
    """OpenSI's exit targets 95.8c, off the 94.8c mid before its fill; a
    cheaper ask scores more against the 92.5c mid, so score alone keeps it."""

    def setUp(self):
        self.target = quotes_at(OPENSI, OPENSI_BOOK, OPENSI_HELD, CFG, True, None,
                                fill_mid=0.948)
        self.intent = by_slot(self.target)[Slot.FAV_ASK]

    def order(self, price):
        return live("a", Slot.FAV_ASK, price, self.intent.size)

    def keep(self, price):
        return keep_failure(self.order(price), self.intent, self.target, OPENSI, OPENSI_HELD,
                            CFG)

    def test_an_ask_resting_well_under_the_target_is_replaced(self):
        self.assertEqual(self.intent.price, 0.958)
        self.assertEqual(self.keep(0.947), "below the target price")
        actions = reconcile(self.target, [self.order(0.947)], OPENSI, OPENSI_HELD, CFG)
        placed = [a.intent for a in actions if isinstance(a, Place)]
        self.assertEqual(actions[0], Cancel(("a",)))
        self.assertEqual([(i.slot, i.price) for i in placed], [(Slot.FAV_ASK, 0.958)])

    def test_an_ask_within_two_ticks_under_the_target_stays(self):
        self.assertIsNone(self.keep(0.956))
        self.assertEqual(self.keep(0.955), "below the target price")

    def test_an_ask_over_the_target_is_judged_by_its_score(self):
        self.assertIsNone(self.keep(0.961))
        self.assertEqual(self.keep(0.962), "score below keep ratio")


# Cuba once its 95c exit had sold 832.69 of 909.16 shares, off a fill at 91c
# with the mid at 93.5c. The 76.47 left are under the 100-share reward
# minimum, and at a 92.5c mid no longshot bid both scores and offers under
# MAX_RETURN, so no favorite bid rests.
CUBA = market(v=0.045, min_size=100.0, tick=0.01, p_true=0.95, naked_budget_usd=10.0,
              capital=1000.0, end_date=NOW + timedelta(days=76),
              expires_at=NOW + timedelta(days=69), zones=Zones(76 / 365.25))
CUBA_BOOK = Levels(bids=[(0.92, 2054.27), (0.91, 6013.54), (0.9, 1914.84), (0.89, 1100.0)],
                   asks=[(0.93, 545.1), (0.94, 3427.37), (0.95, 13377.42), (0.96, 3035.37),
                         (0.97, 26594.53)], tick=0.01)
CUBA_HELD = Position(fav_shares=76.47, fav_avg=0.9277)


class LeftoverExitTest(unittest.TestCase):
    def setUp(self):
        self.target = target_orders(CUBA, CUBA_BOOK, CUBA_HELD, CFG, True,
                                    outlook_with(CUBA, QUIET), fill_mid=0.935)

    def test_a_partly_filled_exit_keeps_resting_what_is_left(self):
        self.assertEqual(self.target.fav.reason, "no scoring favorite bid")
        self.assertEqual([(i.slot, i.price, i.size, i.score) for i in self.target.intents],
                         [(Slot.FAV_ASK, 0.95, 76.47, 0.0)])
        left = live("a", Slot.FAV_ASK, 0.95, 76.47)
        self.assertEqual(reconcile(self.target, [left], CUBA, CUBA_HELD, CFG), [])

    def test_a_leftover_exit_far_over_its_target_is_replaced(self):
        far = live("a", Slot.FAV_ASK, 0.97, 76.47)
        self.assertEqual(keep_failure(far, by_slot(self.target)[Slot.FAV_ASK], self.target,
                                      CUBA, CUBA_HELD, CFG), "score below keep ratio")


# Qatar's shape once both its bids had filled and no favorite bid paid: the
# longshot exit shows in the favorite book as a bid, and 5.8c is the 94.2c
# best bid, a tick under the lowest ask.
QATAR = market(v=0.045, p_true=0.98, naked_budget_usd=10.0)
QATAR_BOOK = Levels(bids=[(0.942, 631.0), (0.94, 32.0), (0.939, 1031.5), (0.938, 50.0)],
                    asks=[(0.943, 5.0), (0.944, 5.0), (0.945, 5.0), (0.95, 16.0),
                          (0.951, 550.0)], tick=0.001)
QATAR_HELD = Position(fav_shares=266.08, fav_avg=0.9412, long_shares=303.02, long_avg=0.033)


class LongAskKeepTest(unittest.TestCase):
    """Qatar's exit rested at 6.2c, a 93.8c bid behind 1,694 shares, for 11
    minutes while its target was 5.8c: it scored 0.81 of the target."""

    def keep(self, price, book=QATAR_BOOK):
        target = quotes_at(QATAR, book, QATAR_HELD, CFG, False, None)
        order = live("a", Slot.LONG_ASK, price, QATAR_HELD.long_shares)
        return (keep_failure(order, by_slot(target)[Slot.LONG_ASK], target, QATAR, QATAR_HELD,
                             CFG),
                reconcile(target, [order], QATAR, QATAR_HELD, CFG))

    def test_an_exit_resting_behind_the_target_is_replaced(self):
        failure, actions = self.keep(0.062)
        self.assertEqual(failure, "above the target price")
        placed = [a.intent for a in actions if isinstance(a, Place)]
        self.assertEqual(actions[0], Cancel(("a",)))
        self.assertIn((Slot.LONG_ASK, 0.058), [(i.slot, i.price) for i in placed])

    def test_an_exit_one_tick_behind_the_target_is_replaced(self):
        self.assertEqual(self.keep(0.059)[0], "above the target price")

    def test_an_exit_at_the_target_stays(self):
        self.assertIsNone(self.keep(0.058)[0])

    def test_an_exit_ahead_of_a_target_that_fell_back_stays(self):
        fell = QATAR_BOOK._replace(bids=[(0.936, 631.0)] + QATAR_BOOK.bids[1:])
        target = quotes_at(QATAR, fell, QATAR_HELD, CFG, False, None)
        self.assertEqual(by_slot(target)[Slot.LONG_ASK].price, 0.059)
        self.assertIsNone(self.keep(0.058, fell)[0])

    def test_an_exit_stays_when_the_bid_it_leads_falls_two_ticks(self):
        """It rests at 6.0c, half a cent over a 93.5c best bid that wobbles
        to 93.3c and back. The plan's midpoint at 93.3c is under the order,
        which scored nothing there, and following the target both ways
        replaced it on every wobble."""
        wobbled = Levels(bids=[(0.933, 600.0), (0.93, 1000.0)], asks=[(0.941, 500.0)],
                         tick=0.001)
        target = quotes_at(QATAR, wobbled, QATAR_HELD, CFG, False, None)
        self.assertEqual(by_slot(target)[Slot.LONG_ASK].price, 0.062)
        failure, actions = self.keep(0.060, wobbled)
        self.assertIsNone(failure)
        self.assertFalse([a for a in actions if isinstance(a, Cancel)])


# Qatar's favorite risen to 97.4c: the front of the queue is a 97.4c bid, a
# 2.6c longshot ask, under the 3.3c the shares cost.
RALLIED_BOOK = Levels(bids=[(0.972, 600.0), (0.97, 1000.0)], asks=[(0.975, 500.0)], tick=0.001)


class LongExitFloorTest(unittest.TestCase):
    """The longshot exit sells for a profit or waits: never under the
    shares' average cost plus min_capture, 3.8c on Qatar's 3.3c."""

    def exit_price(self, held=QATAR_HELD, fav_price=None):
        target = quotes_at(QATAR, RALLIED_BOOK, held, CFG, fav_price is not None, fav_price)
        return by_slot(target)[Slot.LONG_ASK].price

    def test_the_exit_rests_at_the_floor_when_the_front_is_under_it(self):
        self.assertEqual(self.exit_price(), 0.038)

    def test_a_cost_between_ticks_rounds_the_floor_up(self):
        self.assertEqual(self.exit_price(QATAR_HELD._replace(long_avg=0.0334)), 0.039)

    def test_the_floor_holds_at_the_mirror_of_a_favorite_bid(self):
        self.assertEqual(self.exit_price(fav_price=0.972), 0.038)

    def test_an_exit_resting_under_the_floor_is_replaced(self):
        target = quotes_at(QATAR, RALLIED_BOOK, QATAR_HELD, CFG, False, None)
        order = live("a", Slot.LONG_ASK, 0.026, QATAR_HELD.long_shares)
        self.assertEqual(
            keep_failure(order, by_slot(target)[Slot.LONG_ASK], target, QATAR, QATAR_HELD, CFG),
            "below the exit floor")
        actions = reconcile(target, [order], QATAR, QATAR_HELD, CFG)
        placed = [a.intent for a in actions if isinstance(a, Place)]
        self.assertEqual(actions[0], Cancel(("a",)))
        self.assertIn((Slot.LONG_ASK, 0.038), [(i.slot, i.price) for i in placed])


# Newsom's shape: a 98c favorite 0.228 years out with a 97.4c mid and $2,000
# behind its bid. SURE is the same market held to be worth 99c, over the ask
# a fill would leave resting.
NEWSOM = market(p_true=0.98, end_date=NOW + timedelta(days=0.228 * 365.25), capital=2000.0)
SURE = NEWSOM._replace(p_true=0.99)
NEWSOM_BOOK = Levels(bids=[(0.969, 1000.0), (0.950, 5000.0)],
                     asks=[(0.979, 1000.0), (0.990, 5000.0)], tick=0.001)


def newsom_bid_value(position=Position(), fm=NEWSOM, fill_mid=None, price=0.960):
    return bid_value(fm, NEWSOM_BOOK, price, position=position, fill_mid=fill_mid)


def sold_at(sale_price, shares=2083.33, p_true=0.99):
    """What a share bought by a Newsom fill is worth today, sold at
    sale_price out of an inventory of `shares`."""
    return fill_cost.share_value(p_true, sale_price, fill_cost.sales_per_day(shares), 0.228,
                                 CFG.hurdle_rate)


class FillValueTest(unittest.TestCase):
    """A favorite bid's fill is valued sold at the favorite ask the farmer
    would rest for the inventory the fill leaves it holding, never over
    p_true, at the measured rate that ask sells that inventory."""

    def test_a_fill_sells_at_the_ask_off_the_mid_it_found(self):
        # 97.4c + 1c: 33.8% of 2,083 shares sell at 98.4c in 30 days, and a
        # 96.0c fill is worth 94.22c today.
        value = newsom_bid_value(fm=SURE)
        self.assertEqual(value.size, 2083.33)
        self.assertAlmostEqual(value.loss_per_share, 0.960 - sold_at(0.984))
        self.assertAlmostEqual(value.loss_per_share, 0.01783, places=5)

    def test_an_ask_over_p_true_is_credited_at_p_true(self):
        # The 98.4c ask is over Newsom's 98c: a share sells for 98c, and the
        # fill costs 2.3c a share.
        value = newsom_bid_value()
        self.assertAlmostEqual(value.loss_per_share, 0.960 - sold_at(0.98, p_true=0.98))
        self.assertAlmostEqual(value.loss_per_share, 0.02342, places=5)

    def test_a_fill_mid_above_the_book_mid_anchors_the_ask(self):
        value = newsom_bid_value(fm=SURE, fill_mid=0.977)
        self.assertAlmostEqual(value.loss_per_share, 0.960 - sold_at(0.987))

    def test_the_exit_floor_takes_the_cost_blended_over_the_fill(self):
        # 4,000 shares at 98.5c rest their ask at 99.0c. 1,104.16 more at
        # 96.0c blend the cost to 97.96c, flooring the ask at 98.5c, over the
        # 98.4c the mid sets.
        held = Position(fav_shares=4000.0, fav_avg=0.985)
        value = newsom_bid_value(held, SURE._replace(capital=5000.0))
        self.assertEqual(value.size, 1104.16)
        self.assertAlmostEqual(value.loss_per_share, 0.960 - sold_at(0.985, 5104.16))

    def test_the_sale_rate_is_that_of_the_shares_held_and_the_bid_together(self):
        # 1,000 shares at 96c leave capital for 1,083.33 more, so the fill
        # leaves the same 2,083.33 to sell and costs the same.
        held = Position(fav_shares=1000.0, fav_avg=0.96)
        value = newsom_bid_value(held)
        self.assertEqual(value.size, 1083.33)
        self.assertAlmostEqual(value.loss_per_share, newsom_bid_value().loss_per_share)

    def test_shares_already_held_make_the_same_fill_cost_more(self):
        # With the capital for the full bid on top of them, the fill leaves
        # 3,083.33 shares, 29.4% of which sell in 30 days.
        held = Position(fav_shares=1000.0, fav_avg=0.96)
        value = newsom_bid_value(held, NEWSOM._replace(capital=2960.0))
        self.assertEqual(value.size, 2083.33)
        self.assertAlmostEqual(value.loss_per_share, 0.02666, places=5)


# Trump goes to space: a 99c favorite 0.228 years out with a 97.7c mid, a
# 4.5c band and a $3 pool, $2,000 behind its bid, on a book deep enough that
# the bid earns cents a day.
TRUMP = market(p_true=0.99, v=0.045, rate_per_day=3.0, min_size=200.0, capital=2000.0,
               naked_budget_usd=10.0, end_date=NOW + timedelta(days=0.228 * 365.25))
TRUMP_BOOK = Levels(bids=[(0.976, 4000.0), (0.970, 3000.0), (0.968, 5000.0)],
                    asks=[(0.978, 3000.0), (0.983, 2000.0), (0.988, 5000.0)], tick=0.001)
# A sweep takes the top of the book every other day, reaches 1c under the
# mid every 11 weeks and 4c under every 6 months.
TRUMP_FILLS = curve(0.46, 0.089, 0.076, 0.015, 0.013, 0.0096, 0.0076, 0.0054, 0.0054)


class FillNeverGainsTest(unittest.TestCase):
    """A bid rests for its reward. A fill worth more than its price costs
    nothing, and is never counted as income."""

    def test_a_fill_worth_more_than_its_price_adds_nothing_to_the_net(self):
        # At the 93.3c band edge a share sells at the 98.7c ask and is worth
        # 1.09c more than it costs, 11.6 shares a day. The bid nets its
        # $0.0004 reward.
        edge = bid_value(TRUMP, TRUMP_BOOK, 0.933, fills=TRUMP_FILLS)
        self.assertAlmostEqual(edge.loss_per_share, -0.01093, places=5)
        self.assertAlmostEqual(edge.fills_per_day, 11.6, places=1)
        self.assertEqual(edge.fill_cost_per_day, 0.0)
        self.assertAlmostEqual(edge.reward_per_day, 0.0004, places=4)
        self.assertEqual(edge.net_per_day, edge.reward_per_day)

    def test_the_bid_does_not_go_to_the_band_edge_for_its_fills(self):
        # Counted as income, the edge's fills made it the best bid at $0.13 a
        # day. All the capital nets the most at 94.4c, the highest price
        # where its fills cost nothing, for a $0.061 reward. Half of it at
        # 95.7c nets $0.067: a $0.128 reward less fills that cost $0.061.
        full = max((bid_value(TRUMP, TRUMP_BOOK, price, fills=TRUMP_FILLS)
                    for price in fav_bid_candidates(TRUMP_BOOK, TRUMP.v, TRUMP.tick,
                                                    TRUMP.min_size, CFG.max_lead,
                                                    ev_cap(TRUMP, CFG))),
                   key=lambda value: value.net_per_day)
        self.assertEqual((full.price, full.fill_cost_per_day), (0.944, 0.0))
        self.assertAlmostEqual(full.net_per_day, 0.0613, places=4)
        target = plan(TRUMP, TRUMP_BOOK, fills=TRUMP_FILLS)
        bid = by_slot(target)[Slot.FAV_BID]
        self.assertEqual((bid.price, bid.size), (0.957, 1044.93))
        self.assertAlmostEqual(target.fav.best.net_per_day, 0.0671, places=4)

    def test_a_fill_that_costs_is_still_charged(self):
        # At 95.3c a fill loses 0.89c a share, 14.1 shares a day.
        value = bid_value(TRUMP, TRUMP_BOOK, 0.953, fills=TRUMP_FILLS)
        self.assertAlmostEqual(value.loss_per_share, 0.00890, places=5)
        self.assertAlmostEqual(value.net_per_day,
                               value.reward_per_day - value.fills_per_day * value.loss_per_share)
        self.assertLess(value.net_per_day, value.reward_per_day)


# Newsom on its $3 pool, in a book 3,000 shares deep at the top, where a
# sweep reaches a bid 1c under the mid about four times a year.
POOL = NEWSOM._replace(rate_per_day=3.0)
POOL_BOOK = Levels(bids=[(0.969, 3000.0), (0.950, 5000.0)],
                   asks=[(0.979, 3000.0), (0.990, 5000.0)], tick=0.001)
FEW = curve(0.05, 0.04, 0.03, 0.02, 0.012, 0.010, 0.006, 0.003, 0.002)


def exhaustive(fm, book, position=Position(), cfg=CFG, naked=True, fills=QUIET):
    """The QuoteValue of the favorite bid that nets the most, with every
    candidate price planned and valued at every size of the ladder: the bid
    target_orders must choose without planning them all. A tie goes to the
    lower price, then to the smaller size."""
    outlook, room = outlook_with(fm, fills, cfg), capital_room(fm, position)
    best = None
    for price in fav_bid_candidates(book, fm.v, fm.tick, fm.min_size, cfg.max_lead,
                                    ev_cap(fm, cfg)):
        for fraction in reward_farmer.SIZE_LADDER:
            target = quotes_at(fm, book, position, cfg, naked, price,
                               round_size_down(fraction * room / price))
            if Slot.FAV_BID in by_slot(target):
                value = value_of(target, fm, book, position, cfg, outlook)
                if best is None or value.net_per_day >= best.net_per_day - 1e-12:
                    best = value
    return best


# A bid that leads this book by half a cent is the only one in a 2c band, so
# it earns the whole pool at any size.
ALONE = market(v=0.02, capital=2000.0)
ALONE_BOOK = Levels(bids=[(0.95, 1000.0)], asks=[(0.985, 1000.0)], tick=0.001)
FREE = curve(0.0)


class SizeChoiceTest(unittest.TestCase):
    """The capital is the most a favorite bid may be, and the farmer rests
    the size at or under it that nets the most. At 96.4c on POOL all $2,000
    nets $0.16 a day, three quarters of it $0.21, half $0.22, a quarter $0.16
    and an eighth $0.10."""

    def chosen(self, fm=POOL, book=POOL_BOOK, position=Position(), fills=FEW):
        target = plan(fm, book, position, fills=fills)
        bid, best = by_slot(target)[Slot.FAV_BID], target.fav.best
        self.assertEqual((bid.price, bid.size), (best.price, best.size))
        return best

    def test_a_bid_whose_fills_cost_rests_under_its_capital(self):
        # All of it earns $0.85 and loses 24.9 shares a day at 2.74c. Half
        # earns $0.49 and loses 12.4 shares a day at 2.20c.
        best = self.chosen()
        self.assertEqual((best.price, best.size), (0.964, 1037.34))
        self.assertAlmostEqual(best.net_per_day, 0.2181, places=4)
        self.assertLess(best.price * best.size, POOL.capital / 1.9)

    def test_a_bid_whose_fills_cost_nothing_rests_all_its_capital(self):
        # Two days out a 98.5c fill of a 99.5c share is worth more than it
        # costs, and $500 buys 507.61 shares.
        best = self.chosen(market(end_date=NOW + timedelta(days=2)), FLOOR_BOOK, fills=SWEPT)
        self.assertEqual(best.fill_cost_per_day, 0.0)
        self.assertEqual((best.price, best.size), (0.985, 507.61))

    def test_a_bid_behind_over_20_000_shares_rests_all_its_capital(self):
        # Behind 20,000 shares at 96.9c half the capital nets the most, at
        # 96.4c as on POOL_BOOK. One share more there and no bid from 96.8c
        # down is charged a fill, so all $2,000 rests at 96.8c for its reward.
        at_limit, over = (POOL_BOOK._replace(bids=[(0.969, shares)])
                          for shares in (20_000.0, 20_001.0))
        best = self.chosen(book=at_limit)
        self.assertEqual((best.price, best.size), (0.964, 1037.34))
        best = self.chosen(book=over)
        self.assertEqual((best.price, best.size), (0.968, 2066.11))
        self.assertEqual(best.fill_cost_per_day, 0.0)
        self.assertEqual(best.net_per_day, best.reward_per_day)

    def test_doubling_the_capital_does_not_lower_the_net_chosen(self):
        # $1,000 buys the 1,037 shares that net the most, and more capital
        # leaves the bid there: all of $1,000 is half of $2,000, a quarter of
        # $4,000 and an eighth of $8,000.
        nets = [self.chosen(POOL._replace(capital=capital)).net_per_day
                for capital in (250.0, 500.0, 1000.0, 2000.0, 4000.0, 8000.0)]
        for less, more in zip(nets, nets[1:]):
            self.assertGreaterEqual(more, less)
        self.assertEqual(nets[2:], nets[2:3] * 4)
        self.assertLess(nets[1], nets[2])

    def test_shares_already_held_shrink_the_bid(self):
        # 5,000 shares held at 96c leave the same $2,000 of a $6,800 capital,
        # and a fill on top of them takes longer to sell.
        held = Position(fav_shares=5000.0, fav_avg=0.96)
        fm = POOL._replace(capital=6800.0)
        self.assertEqual(capital_room(fm, held), 2000.0)
        best = self.chosen(fm, position=held)
        self.assertEqual((best.price, best.size), (0.964, 518.67))

    def test_a_size_under_the_reward_minimum_is_not_planned(self):
        # At a 1,100-share minimum half the capital buys too few shares to
        # score, so three quarters of it rests.
        best = self.chosen(POOL._replace(min_size=1100.0))
        self.assertEqual((best.price, best.size), (0.964, 1556.01))

    def test_the_naked_budget_still_trims_a_bid_balanced_above_the_floor(self):
        # On BUDGET_BOOK $10 buys 714.28 longshot shares at 1.4c, which
        # balance 124.91 favorite shares at 95.5c whatever size the bid
        # starts at. $500 buys 523.56.
        intents = by_slot(plan(market(p_true=0.98, naked_budget_usd=10.0), BUDGET_BOOK))
        fav, low = intents[Slot.FAV_BID], intents[Slot.LONG_BID]
        self.assertEqual((fav.price, fav.size), (0.955, 124.91))
        self.assertEqual((low.price, low.size), (0.014, 714.28))

    def test_the_naked_budget_does_not_trim_a_bid_balanced_at_a_free_price(self):
        # $0.30 buys 300 longshot shares at 0.1c and the bid needs 675.82.
        intents = by_slot(plan(market(naked_budget_usd=0.3, zones=steady(0.99)), FLOOR_BOOK))
        fav, low = intents[Slot.FAV_BID], intents[Slot.LONG_BID]
        self.assertEqual((fav.price, fav.size), (0.985, 507.61))
        self.assertEqual((low.price, low.size), (0.001, 675.82))

    def test_a_tie_goes_to_the_smaller_size(self):
        # Every size earns the whole $100 pool and no fill costs anything.
        best = self.chosen(ALONE, ALONE_BOOK, fills=FREE)
        self.assertEqual((best.reward_per_day, best.fill_cost_per_day), (100.0, 0.0))
        self.assertEqual((best.price, best.size),
                         (0.955, round_size_down(0.125 * 2000.0 / 0.955)))

    def test_the_bid_chosen_is_the_best_of_every_price_and_size(self):
        held = Position(fav_shares=5000.0, fav_avg=0.96)
        cases = {
            "a quiet market": (market(), FLOOR_BOOK, Position(), CFG, QUIET),
            "swept at the top": (market(rate_per_day=10.0), FLOOR_BOOK, Position(), CFG, SWEPT),
            "two days out": (market(end_date=NOW + timedelta(days=2)), FLOOR_BOOK, Position(),
                             CFG, SWEPT),
            "a budget longshot bid": (market(p_true=0.98), BUDGET_BOOK, Position(), CFG, QUIET),
            "a free bid over its budget": (market(naked_budget_usd=0.3, zones=steady(0.99)),
                                           FLOOR_BOOK,
                                            Position(), CFG, QUIET),
            "trimmed by the budget": (market(p_true=0.98, naked_budget_usd=10.0), BUDGET_BOOK,
                                      Position(), CFG, QUIET),
            "Mistral": (MISTRAL, MISTRAL_BOOK, Position(), MISTRAL_CFG, QUIET),
            "Newsom on a $100 pool": (NEWSOM, NEWSOM_BOOK, Position(), CFG, QUIET),
            "Newsom in a thin book": (POOL, NEWSOM_BOOK, Position(), CFG, QUIET),
            "Newsom": (POOL, POOL_BOOK, Position(), CFG, FEW),
            "Newsom with $250": (POOL._replace(capital=250.0), POOL_BOOK, Position(), CFG, FEW),
            "Newsom with $8,000": (POOL._replace(capital=8000.0), POOL_BOOK, Position(), CFG,
                                   FEW),
            "Newsom holding 5,000": (POOL._replace(capital=6800.0), POOL_BOOK, held, CFG, FEW),
            "Newsom at a 1,100-share minimum": (POOL._replace(min_size=1100.0), POOL_BOOK,
                                                Position(), CFG, FEW),
            "Newsom behind 20,001 shares": (
                POOL, POOL_BOOK._replace(bids=[(0.969, 20_001.0), (0.950, 5000.0)]), Position(),
                CFG, FEW),
            "Trump": (TRUMP, TRUMP_BOOK, Position(), CFG, TRUMP_FILLS),
            "OpenSI": (OPENSI, OPENSI_BOOK, OPENSI_HELD, CFG, QUIET),
            "alone in the band": (ALONE, ALONE_BOOK, Position(), CFG, FREE),
            "alone, fills costing": (ALONE, ALONE_BOOK, Position(), CFG, QUIET),
        }
        sizes = set()
        for name, (fm, book, position, cfg, fills) in cases.items():
            with self.subTest(name):
                best = plan(fm, book, position, cfg, fills=fills).fav.best
                self.assertIsNotNone(best)
                self.assertEqual(best, exhaustive(fm, book, position, cfg, fills=fills))
                full = round_size_down(capital_room(fm, position) / best.price)
                sizes.add(round(best.size / full, 3))
        self.assertTrue({1.0, 0.75, 0.5, 0.25, 0.125} <= sizes, sizes)


class RestingBidTest(unittest.TestCase):
    """A resting favorite bid is judged by what the orders planned around it
    net as it rests. At 96.4c on POOL half the capital is the target at $0.22
    a day. Three quarters of it nets $0.21, all of it $0.16 and an eighth
    $0.10."""

    def keep(self, price, size):
        order = live("a", Slot.FAV_BID, price, size)
        target = plan(POOL, POOL_BOOK, fills=FEW, resting=[order])
        return keep_failure(order, by_slot(target)[Slot.FAV_BID], target, POOL, Position(), CFG)

    def test_the_nets_at_each_size(self):
        nets = [bid_value(POOL, POOL_BOOK, 0.964, size, fills=FEW).net_per_day
                for size in (2074.68, 1556.01, 1037.34, 259.33)]
        for net, expected in zip(nets, (0.1635, 0.2134, 0.2181, 0.1017)):
            self.assertAlmostEqual(net, expected, places=4)

    def test_a_bid_one_size_off_the_target_netting_within_the_keep_margin_stays(self):
        self.assertIsNone(self.keep(0.964, 1556.01))

    def test_a_bid_netting_far_less_is_replaced(self):
        self.assertEqual(self.keep(0.964, 259.33), "net below keep ratio")
        self.assertEqual(self.keep(0.964, 2074.68), "net below keep ratio")


def days_out(days, **changes):
    """A market this many days from its end date, as the farmer sees it then."""
    return market(end_date=NOW + timedelta(days=days), zones=Zones(days / 365.25), **changes)


class ReturnLimitTest(unittest.TestCase):
    """No longshot bid rests where a fill gives the favorite buyer over
    MAX_RETURN a year. On BUDGET_BOOK the cheapest price scoring 0.10 is
    1.7c, which offers 23.2% a year 30 days out, and nothing under 0.6c
    scores."""

    def test_the_long_bid_rests_under_the_limit_and_the_fav_bid_shrinks_to_match(self):
        far = quotes_at(market(p_true=0.98), BUDGET_BOOK, Position(), CFG, True, 0.949)
        near = quotes_at(days_out(30, p_true=0.98), BUDGET_BOOK, Position(), CFG, True, 0.949)
        self.assertEqual(by_slot(far)[Slot.LONG_BID].price, 0.017)
        low, fav = by_slot(near)[Slot.LONG_BID], by_slot(near)[Slot.FAV_BID]
        # $25 buys the most score under the limit at 1.4c.
        self.assertEqual((low.price, low.size), (0.014, 1785.71))
        self.assertEqual(fav.size, 251.11)
        self.assertLess(fav.size, by_slot(far)[Slot.FAV_BID].size)
        q_one, q_two = q_sums(near)
        self.assertLessEqual(q_one, q_two + 1e-9)

    def test_with_no_price_under_the_limit_neither_bid_rests(self):
        # 10 days out nothing over 0.4c is allowed.
        target = quotes_at(days_out(10, p_true=0.98), BUDGET_BOOK, Position(), CFG, True, 0.949)
        self.assertEqual(target.intents, [])

    def test_the_exits_rest_whatever_the_limit(self):
        fm = days_out(10, p_true=0.98)
        long_held = Position(long_shares=200.0, long_avg=0.02)
        self.assertEqual(set(by_slot(quotes_at(fm, BUDGET_BOOK, long_held, CFG, True, 0.949))),
                         {Slot.LONG_ASK})
        fav_held = Position(fav_shares=100.0, fav_avg=0.94)
        intents = by_slot(quotes_at(fm, BUDGET_BOOK, fav_held, CFG, True, 0.949))
        self.assertIn(Slot.FAV_ASK, intents)
        self.assertNotIn(Slot.LONG_BID, intents)

    def test_a_resting_bid_over_the_limit_is_replaced(self):
        # The net-best favorite bid lifts the midpoint to 0.9625, where the
        # cheapest price scoring 0.10 is 1.4c. 20 days out that offers 29%.
        order = live("low", Slot.LONG_BID, 0.014, 1785.71)
        far = market(p_true=0.98)
        target = plan(far, BUDGET_BOOK)
        self.assertIsNone(keep_failure(order, by_slot(target)[Slot.LONG_BID], target, far,
                                       Position(), CFG))
        near = days_out(20, p_true=0.98)
        target = plan(near, BUDGET_BOOK)
        low = by_slot(target)[Slot.LONG_BID]
        self.assertEqual(low.price, 0.009)
        self.assertEqual(keep_failure(order, low, target, near, Position(), CFG),
                         "over the return limit")
        actions = reconcile(target, [order], near, Position(), CFG)
        self.assertEqual(actions[0], Cancel(("low",)))
        self.assertIn(Place(low), actions)

    def test_a_bid_drifting_toward_the_end_date_steps_down_and_never_back(self):
        # One cycle every six hours from 45 days out to 8, on the same book.
        # The limit falls from 2.2c to 0.4c. Each price the bid rests at is
        # left once, when it comes to offer over the limit, and never
        # rested again.
        orders, serial, rested, over_limit = [], 0, [], 0
        for step in range(149):
            days = 45 - step / 4
            fm = days_out(days, p_true=0.98)
            target = plan(fm, BUDGET_BOOK, resting=orders)
            target = around_kept_bid(target, orders, fm, BUDGET_BOOK, Position(), CFG, True)
            intents = by_slot(target)
            actions = reconcile(target, orders, fm, Position(), CFG)
            cancelled = {i for a in actions if isinstance(a, Cancel) for i in a.order_ids}
            for o in orders:
                if o.slot is Slot.LONG_BID and o.id in cancelled and Slot.LONG_BID in intents:
                    why = keep_failure(o, intents[Slot.LONG_BID], target, fm, Position(), CFG)
                    over_limit += why == "over the return limit"
            orders = [o for o in orders if o.id not in cancelled]
            for a in actions:
                if isinstance(a, Place):
                    serial += 1
                    orders.append(live(f"r{serial}", a.intent.slot, a.intent.price,
                                       a.intent.size))
            low = next((o.price for o in orders if o.slot is Slot.LONG_BID), None)
            if low is not None:
                self.assertFalse(over_max_return(low, days / 365.25), days)
            if not rested or rested[-1] != low:
                rested.append(low)
        prices = [p for p in rested if p is not None]
        self.assertEqual(prices[0], 0.014)
        self.assertEqual(prices, sorted(set(prices), reverse=True))
        self.assertIsNone(rested[-1])
        self.assertEqual(rested.count(None), 1)
        self.assertGreaterEqual(over_limit, 3)

    def test_a_market_is_read_with_the_time_its_end_date_leaves(self):
        row = {"condition_id": CID, "slug": "", "question": "", "p_true": 0.98,
               "naked_budget_usd": 25.0, "capital_usd": None, "paused": 0, "naked_paused": 0,
               "sole_bid": 0, "end_date": (NOW + timedelta(days=30)).isoformat(),
               "end_date_override": None, "metrics": json.dumps(METRICS)}
        fm = reward_farmer.farm_market(row, INFO, CFG, NOW)
        self.assertAlmostEqual(fm.zones.years_left, 30 / 365.25)
        self.assertEqual(reward_farmer.farm_market(row, INFO, CFG, NOW + timedelta(days=31))
                         .zones.years_left, 0.0)


class BackoffTest(unittest.TestCase):
    def test_delay_doubles_to_the_cap(self):
        delays, backoff = [], None
        for _ in range(7):
            backoff = next_backoff(backoff, NOW)
            delays.append(backoff.delay_s)
        self.assertEqual(delays, [30, 60, 120, 240, 480, 900, 900])
        self.assertEqual(backoff.until, NOW + timedelta(seconds=900))

    def test_waiting_slot_drops_only_its_places(self):
        target = plan(market(), FLOOR_BOOK)
        intents = by_slot(target)
        actions = [Cancel(("a",)), Place(intents[Slot.FAV_BID]), Place(intents[Slot.LONG_BID])]
        backoffs = {Slot.LONG_BID: next_backoff(None, NOW)}
        self.assertEqual(without_backed_off(actions, backoffs, NOW), actions[:2])
        later = NOW + timedelta(seconds=30)
        self.assertEqual(without_backed_off(actions, backoffs, later), actions)


# A 3.5c gap between the best bid and the best ask.
WIDE_BOOK = Levels(bids=[(0.95, 100.0)], asks=[(0.985, 100.0)], tick=0.001)
# The favorite book of the console's EV check example, with an 8.5c max spread.
WORKED_BOOK = Levels(
    bids=[(0.934, 88.8), (0.922, 21.0), (0.574, 85.0), (0.573, 40.0)],
    asks=[(0.990, 240.99), (0.994, 111.0), (0.997, 50.0), (0.998, 200.0), (0.999, 729.1)],
    tick=0.001,
)


class WideBookTest(unittest.TestCase):
    def test_fav_bid_stops_max_lead_over_the_best_bid_and_scores_against_its_mid(self):
        target = plan(market(min_size=20.0), WIDE_BOOK)
        fav = by_slot(target)[Slot.FAV_BID]
        self.assertEqual(fav.price, 0.955)
        self.assertAlmostEqual(target.mid, 0.97)
        self.assertAlmostEqual(fav.score, (0.020 / 0.035) ** 2)

    def test_ev_cap_above_the_best_bid_scores_against_the_mid_it_creates(self):
        fm = market(min_size=20.0, p_true=0.963)
        target = plan(fm, WIDE_BOOK)
        fav = by_slot(target)[Slot.FAV_BID]
        # The 0.953 cap moves the midpoint to (0.953 + 0.985) / 2 = 0.969.
        self.assertEqual(fav.price, 0.953)
        self.assertAlmostEqual(target.mid, 0.969)
        self.assertAlmostEqual(fav.score, (0.019 / 0.035) ** 2)

    def test_worked_example_at_the_default_config(self):
        defaults = config_from(build_parser().parse_args([]))
        fm = market(v=0.085, min_size=20.0, p_true=0.96)
        target = plan(fm, WORKED_BOOK, cfg=defaults)
        fav = by_slot(target)[Slot.FAV_BID]
        # A quiet market bids the 93.9c ceiling, 0.5c over the best bid; the 0.940
        # EV cap does not bind.
        self.assertEqual(fav.price, 0.939)
        self.assertAlmostEqual(target.mid, 0.9645)
        self.assertAlmostEqual(fav.score, ((0.085 - 0.0255) / 0.085) ** 2)


class BoundaryTest(unittest.TestCase):
    def test_strip_own_removes_our_orders_from_both_sides(self):
        book = Levels(bids=[(0.985, 1200.0), (0.98, 500.0)], asks=[(0.995, 1000.0), (0.999, 400.0)])
        orders = [
            live("a", Slot.FAV_BID, 0.985, 200.0),
            live("b", Slot.LONG_ASK, 0.02, 500.0),
            live("c", Slot.LONG_BID, 0.001, 400.0),
        ]
        stripped = strip_own(book, orders, market())
        self.assertEqual(stripped.bids, [(0.985, 1000.0)])
        self.assertEqual(stripped.asks, [(0.995, 1000.0)])

    def test_a_farmers_order_has_an_id_on_record_or_the_markets_expiration(self):
        fm = market()
        second = int(fm.expires_at.timestamp())
        saved = {"kept": "0xc0nd"}
        self.assertTrue(placed_by_farmer({"id": "kept", "expiration": str(second + 86400)},
                                         fm, saved))
        self.assertTrue(placed_by_farmer({"id": "new", "expiration": str(second)}, fm, saved))
        self.assertFalse(placed_by_farmer({"id": "gtc", "expiration": "0"}, fm, saved))
        self.assertFalse(placed_by_farmer({"id": "bare"}, fm, saved))
        self.assertFalse(placed_by_farmer({"id": "near", "expiration": str(second - 1)},
                                          fm, saved))

    def test_rewards_need_a_listed_rate_and_a_max_spread(self):
        info = MarketInfo((FAV, LONG), 0.085, 50.0, 0.001, False, True, False, False)
        self.assertTrue(rewards_active(info, "0xc0nd", {"0xc0nd": 2.1}))
        self.assertTrue(rewards_active(info, "0xc0nd", None))
        self.assertFalse(rewards_active(info, "0xc0nd", {"0xother": 2.1}))
        self.assertFalse(rewards_active(info._replace(v=0.0), "0xc0nd", None))

    def test_a_pool_under_a_dollar_a_day_is_not_worth_farming(self):
        info = MarketInfo((FAV, LONG), 0.085, 50.0, 0.001, False, True, False, False)
        self.assertFalse(rewards_active(info, "0xc0nd", {"0xc0nd": 0.001}))
        self.assertTrue(rewards_active(info, "0xc0nd", {"0xc0nd": 1.0}))

    def test_rewards_end_when_the_listing_drops_the_market(self):
        info = MarketInfo((FAV, LONG), 0.085, 20.0, 0.001, False, True, False, False)
        self.assertFalse(rewards_active(info, "0xc0nd", {"0xother": 2.1}))
        self.assertTrue(rewards_active(info, "0xc0nd", None))

    def test_fill_events_name_the_slot_that_filled(self):
        before = Position(fav_shares=100.0, fav_avg=0.97, long_shares=0.0)
        after = Position(fav_shares=60.0, fav_avg=0.97, long_shares=300.0, long_avg=0.001)
        self.assertEqual(fill_events(before, after), [(Slot.FAV_ASK, 40.0), (Slot.LONG_BID, 300.0)])


def positions_api(*statuses, pages=([{"token_id": FAV, "current_size": 120, "avg_price": 0.97}],)):
    """An httpx client whose /v2/positions answers with statuses in turn, then
    serves pages by cursor."""
    calls = []

    def handle(request):
        calls.append(request)
        status = statuses[len(calls) - 1] if len(calls) <= len(statuses) else 200
        if status == 429:
            return httpx.Response(429, headers={"retry-after": "1"},
                                  json={"error": "Too Many Requests"})
        index = int(request.url.params.get("cursor", 0))
        more = index + 1 < len(pages)
        return httpx.Response(status, json={"data": pages[index], "pagination": {
            "has_more": more, "next_cursor": str(index + 1) if more else None}})

    return httpx.Client(transport=httpx.MockTransport(handle)), calls


class FetchHoldingsTest(unittest.TestCase):
    def test_a_rate_limited_read_waits_and_retries(self):
        http, calls = positions_api(429, 429)
        with mock.patch("time.sleep") as sleep:
            holdings = reward_farmer.fetch_holdings(http, "0xme")
        self.assertEqual(holdings, {FAV: (120.0, 0.97)})
        self.assertEqual(len(calls), 3)
        self.assertEqual([c.args for c in sleep.call_args_list], [(1.0,), (1.0,)])

    def test_every_page_of_a_paged_listing_is_read(self):
        long = {"token_id": LONG, "current_size": 300, "avg_price": 0.001}
        http, calls = positions_api(pages=([{"token_id": FAV, "current_size": 120,
                                             "avg_price": 0.97}], [long]))
        holdings = reward_farmer.fetch_holdings(http, "0xme")
        self.assertEqual(holdings, {FAV: (120.0, 0.97), LONG: (300.0, 0.001)})
        self.assertEqual([c.url.params.get("cursor") for c in calls], [None, "1"])
        self.assertEqual({c.url.path for c in calls}, {"/v2/positions"})

    def test_a_read_that_is_not_a_listing_raises(self):
        http = httpx.Client(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=[{"asset": FAV, "size": 120}])))
        with self.assertRaises(ValueError):
            reward_farmer.fetch_holdings(http, "0xme")

    def test_a_read_still_rate_limited_after_the_retries_raises(self):
        http, calls = positions_api(*[429] * 10)
        with mock.patch("time.sleep"), self.assertRaises(httpx.HTTPStatusError):
            reward_farmer.fetch_holdings(http, "0xme")
        self.assertEqual(len(calls), reward_farmer.RATE_LIMIT_RETRIES + 1)


class HistoriesTest(unittest.TestCase):
    WANT = reward_farmer.Want(FAV, 0.90, "test-market")
    READ = Read(NO_SWEEPS, NO_BUYS)

    def setUp(self):
        self.fetch = mock.Mock(return_value=self.READ)
        self.at = NOW
        self.stop = threading.Event()
        self.histories = reward_farmer.Histories(self.stop, self.fetch, lambda: self.at)
        self.histories.wanted = {"0xc0nd": self.WANT}
        patcher = mock.patch.object(reward_farmer, "log")
        patcher.start()
        self.addCleanup(patcher.stop)

    def refresh_at(self, *seconds):
        """Refresh with the clock at each NOW + seconds; the read after each."""
        seen = []
        for s in seconds:
            self.at = NOW + timedelta(seconds=s)
            self.histories.refresh(None)
            seen.append(self.histories.read.get("0xc0nd"))
        return seen

    def reads(self):
        """(market, time) of each read so far, in order."""
        return [(c.args[1], c.args[3]) for c in self.fetch.call_args_list]

    def want(self, *cids):
        self.histories.wanted = {cid: reward_farmer.Want(f"fav-{cid}", 0.90, cid)
                                 for cid in cids}

    def test_a_wanted_market_is_read_at_once_then_hourly(self):
        self.refresh_at(0, 5, 3599, 3600)
        self.assertEqual([c.args[3] for c in self.fetch.call_args_list],
                         [NOW, NOW + timedelta(seconds=3600)])
        self.assertEqual(self.fetch.call_args.args[1:], ("0xc0nd", FAV,
                                                         NOW + timedelta(seconds=3600), 0.90))

    def test_a_failed_first_read_leaves_no_history_and_retries_after_two_minutes(self):
        self.fetch.side_effect = [httpx.ConnectError("data API down"), self.READ]
        self.assertEqual(self.refresh_at(0, 119, 120), [None, None, self.READ])
        self.assertEqual(self.fetch.call_count, 2)

    def test_a_failed_reread_keeps_the_last_history(self):
        later = Read(NO_SWEEPS._replace(events=(1,) * len(DISTANCES)), NO_BUYS)
        self.fetch.side_effect = [self.READ, httpx.ConnectError("data API down"), later]
        self.assertEqual(self.refresh_at(0, 3600, 3700, 3720), [self.READ] * 3 + [later])

    def test_a_market_no_longer_wanted_is_forgotten(self):
        other = reward_farmer.Want("other-fav", 0.90, "other")
        self.histories.wanted = {"0xc0nd": self.WANT, "0xother": other}
        self.refresh_at(0)
        self.histories.wanted = {"0xother": other}
        self.refresh_at(5)
        self.assertEqual(self.histories.read, {"0xother": self.READ})
        self.histories.wanted = {"0xc0nd": self.WANT}
        self.refresh_at(10)
        self.assertEqual(self.fetch.call_count, 3)

    def test_a_changed_floor_rereads_at_once(self):
        self.refresh_at(0)
        self.histories.wanted = {"0xc0nd": self.WANT._replace(floor=0.92)}
        self.refresh_at(5)
        self.assertEqual([c.args[4] for c in self.fetch.call_args_list], [0.90, 0.92])

    def test_each_read_has_its_own_time_and_is_next_due_an_hour_after_it(self):
        def ten_minutes(*args):
            self.at += timedelta(minutes=10)
            return self.READ

        self.want("a", "b")
        self.fetch.side_effect = ten_minutes
        self.refresh_at(0)
        self.assertEqual(self.reads(), [("a", NOW), ("b", NOW + timedelta(minutes=10))])
        self.fetch.side_effect = None
        self.refresh_at(3599, 3600, 4199)
        self.assertEqual(self.reads()[2:], [("a", NOW + timedelta(seconds=3600))])
        self.refresh_at(4200)
        self.assertEqual(self.reads()[3:], [("b", NOW + timedelta(seconds=4200))])

    def test_unread_markets_are_read_before_read_ones_each_in_the_order_wanted(self):
        self.want("a", "b")
        self.refresh_at(0)
        self.want("b", "d", "a", "c")
        self.refresh_at(3600)
        self.assertEqual([cid for cid, _ in self.reads()[2:]], ["d", "c", "b", "a"])

    def test_a_market_wanted_during_a_pass_is_read_in_that_pass(self):
        def want_d(http, cid, *rest):
            if cid == "a":
                self.want("a", "b", "c", "d")
            return self.READ

        self.want("a", "b", "c")
        self.refresh_at(0)
        self.fetch.side_effect = want_d
        self.refresh_at(3600)
        self.assertEqual([cid for cid, _ in self.reads()[3:]], ["a", "d", "b", "c"])

    def test_a_stop_ends_the_pass(self):
        def stop(*args):
            self.stop.set()
            return self.READ

        self.want("a", "b")
        self.fetch.side_effect = stop
        self.refresh_at(0)
        self.assertEqual([cid for cid, _ in self.reads()], ["a"])
        self.assertEqual(list(self.histories.read), ["a"])


CID = "0xc0nd"
INFO = MarketInfo((FAV, LONG), 0.035, 50.0, 0.001, False, True, False, False)
METRICS = {"market": {"fav_token_id": FAV, "slug": "test-market", "question": "Test?",
                      "end_date": (NOW + timedelta(days=100)).isoformat(),
                      "fav_outcome": "No", "rate_per_day": 100.0}}


class MarketInfosTest(unittest.TestCase):
    OTHER = "0xother"

    def setUp(self):
        self.fetch = mock.Mock(return_value={CID: INFO})
        self.infos = reward_farmer.MarketInfos(threading.Event(), self.fetch)
        self.infos.wanted = frozenset({CID})
        patcher = mock.patch.object(reward_farmer, "log")
        patcher.start()
        self.addCleanup(patcher.stop)

    def refresh_at(self, *seconds):
        """Refresh at each NOW + seconds; CID's info after each."""
        seen = []
        for s in seconds:
            self.infos.refresh(None, NOW + timedelta(seconds=s))
            seen.append(self.infos.read.get(CID))
        return seen

    def fetch_counts_at(self, *seconds):
        """Refresh at each NOW + seconds; the fetch count after each."""
        counts = []
        for s in seconds:
            self.infos.refresh(None, NOW + timedelta(seconds=s))
            counts.append(self.fetch.call_count)
        return counts

    def test_wanted_markets_are_read_at_once_then_every_five_minutes(self):
        self.assertEqual(self.fetch_counts_at(0, 5, 299, 300, 305), [1, 1, 1, 2, 2])
        self.assertEqual(self.fetch.call_args.args[1], {CID})
        self.assertEqual(self.infos.read, {CID: INFO})

    def test_a_newly_wanted_market_is_read_at_once(self):
        self.refresh_at(0)
        self.fetch.return_value = {CID: INFO, self.OTHER: INFO}
        self.infos.wanted = frozenset({CID, self.OTHER})
        self.assertEqual(self.fetch_counts_at(5), [2])
        self.assertEqual(self.fetch.call_args.args[1], {CID, self.OTHER})
        self.assertEqual(self.infos.read, {CID: INFO, self.OTHER: INFO})

    def test_no_wanted_markets_make_no_request(self):
        self.infos.wanted = frozenset()
        self.assertEqual(self.fetch_counts_at(0, 300), [0, 0])

    def test_a_failed_first_read_leaves_nothing_and_retries_after_a_minute(self):
        self.fetch.side_effect = [httpx.ConnectError("Gamma down"), {CID: INFO}]
        self.assertEqual(self.refresh_at(0, 59, 60), [None, None, INFO])
        self.assertEqual(self.fetch.call_count, 2)

    def test_a_failed_reread_keeps_the_last_infos(self):
        later = INFO._replace(v=0.045)
        self.fetch.side_effect = [{CID: INFO}, httpx.ConnectError("Gamma down"), {CID: later}]
        self.assertEqual(self.refresh_at(0, 300, 359, 360), [INFO] * 3 + [later])

    def test_a_market_no_longer_wanted_drops_out_and_rejoining_rereads_at_once(self):
        self.fetch.return_value = {CID: INFO, self.OTHER: INFO}
        self.infos.wanted = frozenset({CID, self.OTHER})
        self.refresh_at(0)
        self.infos.wanted = frozenset({self.OTHER})
        self.assertEqual(self.fetch_counts_at(5), [1])
        self.assertEqual(self.infos.read, {self.OTHER: INFO})
        self.infos.wanted = frozenset({CID, self.OTHER})
        self.assertEqual(self.fetch_counts_at(10), [2])
        self.assertEqual(self.infos.read, {CID: INFO, self.OTHER: INFO})

    def test_a_market_the_fetch_leaves_out_keeps_its_last_info(self):
        later = INFO._replace(v=0.045)
        self.infos.wanted = frozenset({CID, self.OTHER})
        self.fetch.side_effect = [{CID: INFO, self.OTHER: INFO}, {self.OTHER: later}]
        self.assertEqual(self.refresh_at(0, 300, 305), [INFO] * 3)
        self.assertEqual(self.infos.read, {CID: INFO, self.OTHER: later})
        self.assertEqual(self.fetch.call_count, 2)

    def test_a_market_the_fetch_never_returns_is_not_refetched_every_tick(self):
        self.infos.wanted = frozenset({CID, self.OTHER})
        self.assertEqual(self.fetch_counts_at(0, 5, 10), [1, 1, 1])
        self.assertEqual(self.infos.read, {CID: INFO})


def gamma_api(rows):
    """An httpx client whose Gamma /markets answers with the rows asked for,
    open or closed as the request asks, as Gamma does; and its requests."""
    calls = []

    def handle(request):
        calls.append(request)
        ids = request.url.params.get_list("condition_ids")
        closed = request.url.params["closed"] == "true"
        return httpx.Response(200, json=[r for r in rows
                                         if r["conditionId"] in ids and r["closed"] == closed])

    return httpx.Client(transport=httpx.MockTransport(handle)), calls


GAMMA_ROW = {"conditionId": CID, "clobTokenIds": json.dumps([FAV, LONG]),
             "rewardsMaxSpread": 3.5, "rewardsMinSize": 50, "orderPriceMinTickSize": 0.001,
             "negRisk": False, "acceptingOrders": True, "closed": False}


class FetchMarketInfosTest(unittest.TestCase):
    def test_ids_are_read_in_chunks_of_a_hundred_open_and_closed(self):
        ids = [f"0x{i:03d}" for i in range(150)]
        http, calls = gamma_api([])
        self.assertEqual(reward_farmer.fetch_market_infos(http, ids), {})
        asked = [(c.url.params["closed"], c.url.params.get_list("condition_ids"),
                  c.url.params["limit"]) for c in calls]
        self.assertEqual(len(asked), 4)
        for closed, chunk, limit in asked:
            self.assertLessEqual(len(chunk), 100)
            self.assertEqual(limit, str(len(chunk)))
        for closed in ("false", "true"):
            self.assertEqual(sorted(i for c, chunk, _ in asked if c == closed for i in chunk), ids)

    def test_open_and_closed_gamma_rows_parse_to_market_infos(self):
        shut = {**GAMMA_ROW, "conditionId": "0xshut", "acceptingOrders": False, "closed": True}
        http, _ = gamma_api([GAMMA_ROW, shut])
        self.assertEqual(reward_farmer.fetch_market_infos(http, [CID, "0xshut", "0xnone"]),
                         {CID: INFO, "0xshut": INFO._replace(accepting_orders=False, closed=True)})

    def test_only_a_v2_market_names_its_outcomes_by_position_id(self):
        rows = [{**GAMMA_ROW, "conditionId": cid, **version}
                for cid, version in (("0xv2", {"version": "v2"}), ("0xv1", {"version": "v1"}),
                                     ("0xnone", {}), ("0xnew", {"version": "v3"}))]
        http, _ = gamma_api(rows)
        infos = reward_farmer.fetch_market_infos(http, [r["conditionId"] for r in rows])
        self.assertEqual({cid: info.by_position for cid, info in infos.items()},
                         {"0xv2": True, "0xv1": False, "0xnone": False, "0xnew": False})


class RanAway(BaseException):
    """Raised by a fake when the farmer keeps cycling after it should have stopped."""


class FarmerHarness(unittest.TestCase):
    """The daemon against a scratch farm.db, with the network faked."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "farm.db")
        self.ui = farm_db.open_db(self.path)
        self.addCleanup(self.ui.close)
        farm_db.store_scan(self.ui, [farm_db.ScanRow(
            CID, "test-market", "Test?", self.end_date().isoformat(), 1.0,
            json.dumps(METRICS),
        )], [CID], NOW, prior=fill_cost.prior_to_json(PRIOR))
        farm_db.approve_market(self.ui, CID, 0.995, 25.0, now=NOW)
        self.book_fetches = 0
        self.on_book_fetch = lambda count: None
        self.infos = mock.Mock(return_value={CID: INFO})
        self.history = mock.Mock(return_value=NO_SWEEPS)
        self.sweeps = ()
        self.book = FLOOR_BOOK
        self.read_at = NOW
        for name, fake in (
            ("fetch_market_infos", self.infos),
            ("fetch_read", self.fake_read),
            ("Histories", functools.partial(reward_farmer.Histories,
                                            clock=lambda: self.read_at)),
            ("fetch_holdings", mock.Mock(return_value={})),
            ("fetch_levels", self.fake_levels),
            ("fetch_total_rates", mock.Mock(return_value={})),
            ("fetch_gamma", mock.Mock(return_value={})),
            ("log", mock.Mock()),
        ):
            patcher = mock.patch.object(reward_farmer, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.args = build_parser().parse_args(["--db", self.path, "--interval", "0.01"])

    @staticmethod
    def end_date(days=100):
        """An end date this many days from today. The farmer reads the clock,
        and what a longshot bid may rest at turns on the time left."""
        return datetime.now(timezone.utc) + timedelta(days=days)

    def fake_read(self, http, condition_id, fav_token_id, now, floor):
        """A read of self.history's History and a new tape of self.sweeps."""
        history = self.history(http, condition_id, fav_token_id, now, floor)
        return Read(history, BuyTape(self.sweeps, now, now.timestamp() - 60 * 86400))

    def fake_levels(self, http, token_ids):
        self.book_fetches += 1
        self.on_book_fetch(self.book_fetches)
        return dict.fromkeys(token_ids, self.book)

    def started_farmer(self, read_histories=True, client=None):
        """A started farmer, its histories read as the reader thread would."""
        farmer = Farmer(self.args, config_from(self.args), client)
        self.addCleanup(farmer.http.close)
        self.addCleanup(farmer.db.close)
        farmer.start()
        if read_histories:
            farmer.histories.refresh(farmer.http)
        return farmer

    def query(self, sql, *params):
        return self.ui.execute(sql, params).fetchall()

    def events(self, after_id=0):
        return self.query("SELECT * FROM farm_events WHERE id > ? ORDER BY id", after_id)

    def last_event_id(self):
        return self.query("SELECT COALESCE(MAX(id), 0) FROM farm_events")[0][0]

    def farm_state(self):
        row = self.query("SELECT * FROM farm_state WHERE condition_id = ?", CID)[0]
        return row, json.loads(row["slots"])


class FarmerCycleTest(FarmerHarness):
    def test_dry_cycle_publishes_state_status_and_places(self):
        farmer = self.started_farmer()
        farmer.cycle()

        row, slots = self.farm_state()
        self.assertEqual(row["phase"], "QUOTING")
        self.assertEqual(slots["FAV_BID"]["decision"], "place")
        self.assertEqual(slots["FAV_BID"]["target"]["price"], 0.975)
        self.assertEqual(json.loads(row["position"])["baseline"], {"fav": 0.0, "long": 0.0})
        status = self.query("SELECT * FROM farmer_status")[0]
        self.assertEqual((status["mode"], status["managed"], status["stopped_at"]), ("dry", 1, None))
        self.assertIsNotNone(status["last_cycle_at"])
        places = [(e["slot"], e["price"]) for e in self.events() if e["kind"] == "PLACE"]
        self.assertEqual(places, [("FAV_BID", 0.975), ("LONG_BID", 0.001)])
        market_row = farm_db.find_market(self.ui, CID)
        self.assertEqual((market_row["status"], market_row["baseline_fav"]), ("approved", None))

    def test_a_dry_run_records_no_order_ids(self):
        farmer = self.started_farmer()
        farmer.cycle()
        farmer.cycle()
        self.assertTrue(any(m.sim_orders for m in farmer.markets.values()))
        self.assertEqual(farm_db.farmer_orders(self.ui), {})

    def test_a_cycle_with_no_changes_adds_no_events(self):
        farmer = self.started_farmer()
        farmer.cycle()
        before = self.last_event_id()
        farmer.cycle()
        self.assertEqual(self.events(before), [])
        _, slots = self.farm_state()
        self.assertEqual(slots["FAV_BID"]["decision"], "hold")

    def test_summary_line_prints_only_when_it_changes(self):
        farmer = self.started_farmer()

        def summaries():
            lines = [c.args[0] for c in reward_farmer.log.call_args_list]
            reward_farmer.log.reset_mock()
            return [line for line in lines if " | hold " in line]

        farmer.cycle()
        self.assertRegex(summaries()[0], r"QUOTING .* \| hold 0 cancel 0 place 2$")
        farmer.cycle()
        self.assertRegex(summaries()[0], r"QUOTING .* \| hold 2 cancel 0 place 0$")
        farmer.cycle()
        self.assertEqual(summaries(), [])

        farm_db.set_paused(self.ui, CID, True)
        farmer.cycle()
        self.assertRegex(summaries()[0], r"^test-market: PAUSED .* hold 0 cancel 2 place 0$")

    def test_pause_cancels_everything_next_cycle_and_resume_quotes_again(self):
        farmer = self.started_farmer()
        farmer.cycle()
        before = self.last_event_id()

        farm_db.set_paused(self.ui, CID, True)
        farmer.cycle()
        row, slots = self.farm_state()
        self.assertEqual(row["phase"], "PAUSED")
        self.assertEqual((row["q1"], row["q2"]), (0.0, 0.0))
        self.assertEqual({name: s["decision"] for name, s in slots.items()},
                         {"FAV_BID": "cancel", "LONG_BID": "cancel",
                          "FAV_ASK": "none", "LONG_ASK": "none"})
        kinds = [(e["kind"], e["slot"]) for e in self.events(before)]
        self.assertEqual(kinds, [("PHASE", None), ("CANCEL", "FAV_BID"), ("CANCEL", "LONG_BID")])

        farm_db.set_paused(self.ui, CID, False)
        farmer.cycle()
        row, _ = self.farm_state()
        self.assertEqual(row["phase"], "QUOTING")

    def test_approved_paused_previews_the_orders_and_resume_places_them(self):
        farm_db.set_approval(self.ui, CID, 0.995, 25.0, None, paused=True, now=NOW)
        farmer = self.started_farmer()
        farmer.cycle()
        row, slots = self.farm_state()
        self.assertEqual((row["phase"], row["q1"], row["q2"]), ("PAUSED", 0.0, 0.0))
        self.assertNotIn("PLACE", [e["kind"] for e in self.events()])
        preview = {name: (s["decision"], s["target"] and (s["target"]["price"], s["target"]["size"]))
                   for name, s in slots.items()}
        self.assertEqual(preview, {"FAV_BID": ("preview", (0.975, 512.82)),
                                   "LONG_BID": ("preview", (0.001, 303.45)),
                                   "FAV_ASK": ("none", None), "LONG_ASK": ("none", None)})
        self.assertEqual(slots["FAV_BID"]["reason"], "would place on resume")

        farm_db.set_paused(self.ui, CID, False)
        farmer.cycle()
        places = {e["slot"]: (e["price"], e["size"]) for e in self.events() if e["kind"] == "PLACE"}
        self.assertEqual(places, {slot: preview[slot][1] for slot in ("FAV_BID", "LONG_BID")})

    def test_paused_market_previews_nothing_when_resume_would_not_quote(self):
        farm_db.set_approval(self.ui, CID, 0.995, 25.0, None, paused=True, now=NOW)
        farm_db.put_setting(self.ui, "min_fav", 0.995, NOW)
        farmer = self.started_farmer()
        farmer.cycle()
        _, slots = self.farm_state()
        self.assertEqual({name: (s["decision"], s["target"]) for name, s in slots.items()},
                         dict.fromkeys(slots, ("none", None)))

    def test_settings_row_changes_the_effective_config(self):
        farmer = self.started_farmer()
        farmer.cycle()
        before = self.last_event_id()

        farm_db.put_setting(self.ui, "ev_margin", 0.022, NOW)
        farmer.cycle()
        settings = [e for e in self.events(before) if e["kind"] == "SETTINGS"]
        self.assertEqual(len(settings), 1)
        self.assertEqual(json.loads(settings[0]["data"]), {"ev_margin": [0.02, 0.022]})
        _, slots = self.farm_state()
        self.assertEqual(slots["FAV_BID"]["target"]["price"], 0.973)
        status = self.query("SELECT config FROM farmer_status")[0]
        self.assertEqual(json.loads(status["config"])["ev_margin"], 0.022)

        farmer.cycle()
        self.assertEqual(len([e for e in self.events(before) if e["kind"] == "SETTINGS"]), 1)

    def test_console_scan_rows_in_settings_raise_no_alert(self):
        farm_db.put_scan_params(self.ui, {"min_fav": 0.92}, NOW)
        farmer = self.started_farmer()
        farmer.cycle()
        self.assertEqual([e["message"] for e in self.events() if e["kind"] == "ALERT"], [])

    def test_market_capital_overrides_the_configured_capital(self):
        farm_db.set_capital(self.ui, CID, 97.5)
        farmer = self.started_farmer()
        farmer.cycle()
        row, slots = self.farm_state()
        self.assertEqual(row["capital_usd"], 97.5)
        self.assertEqual(slots["FAV_BID"]["target"]["size"], 100.0)

    def test_stop_command_ends_the_loop_like_ctrl_c(self):
        def send_stop(count):
            if count == 1:
                farm_db.send_command(self.ui, CommandKind.STOP, NOW)

        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) > 3:
                raise RanAway

        self.on_book_fetch = send_stop
        with mock.patch.dict(os.environ, {"POLYMARKET_FUNDER_ADDRESS": "0xme"}), \
                mock.patch.object(reward_farmer.time, "sleep", sleep):
            reward_farmer.run(self.args)

        self.assertEqual((self.book_fetches, len(sleeps)), (1, 1))
        command = self.query("SELECT * FROM commands")[0]
        self.assertEqual(command["result"], "stopping")
        self.assertIsNotNone(command["consumed_at"])
        self.assertIsNotNone(self.query("SELECT stopped_at FROM farmer_status")[0][0])
        stop = self.query("SELECT message FROM farm_events WHERE kind = 'STOP'")
        self.assertEqual([r[0] for r in stop], [f"Stopped: stop command {command['id']}"])

    def test_stop_sent_before_start_is_expired_not_obeyed(self):
        farm_db.send_command(self.ui, CommandKind.STOP, NOW)
        farmer = self.started_farmer()
        farmer.cycle()
        self.assertIsNone(farmer.stop_reason)
        self.assertTrue(self.query("SELECT result FROM commands")[0][0].startswith("expired"))

    def phase_and_kinds(self, farmer, before):
        farmer.cycle()
        row, _ = self.farm_state()
        return row["phase"], [e["kind"] for e in self.events(before)]

    def test_retired_market_approved_again_is_managed_afresh(self):
        farmer = self.started_farmer()
        farmer.cycle()
        before = self.last_event_id()

        farm_db.retire_market(self.ui, CID, "console")
        self.assertEqual(self.phase_and_kinds(farmer, before),
                         ("RETIRED", ["PHASE", "CANCEL", "CANCEL", "RETIRE"]))
        before = self.last_event_id()
        self.assertEqual(self.phase_and_kinds(farmer, before), ("RETIRED", []))

        farm_db.set_approval(self.ui, CID, 0.995, 25.0, None, now=NOW)
        phase, kinds = self.phase_and_kinds(farmer, before)
        self.assertEqual((phase, kinds), ("QUOTING", ["PHASE", "PLACE", "PLACE"]))
        self.assertIn("Managing test-market", self.events(before)[0]["message"])

    def test_rewards_ending_pulls_orders_and_returning_rewards_quote_again(self):
        farmer = self.started_farmer()
        farmer.cycle()
        before = self.last_event_id()

        farmer.total_rates.rates = {"0xother": 1.0}
        self.assertEqual(self.phase_and_kinds(farmer, before),
                         ("UNREWARDED", ["PHASE", "CANCEL", "CANCEL"]))
        before = self.last_event_id()
        self.assertEqual(self.phase_and_kinds(farmer, before), ("UNREWARDED", []))

        farmer.total_rates.rates = {CID: 100.0}
        self.assertEqual(self.phase_and_kinds(farmer, before),
                         ("QUOTING", ["PHASE", "PLACE", "PLACE"]))

    def test_approved_again_still_retires_on_expiry(self):
        farmer = self.started_farmer()
        farmer.cycle()
        farm_db.retire_market(self.ui, CID, "console")
        farmer.cycle()
        farm_db.put_setting(self.ui, "expiry_buffer_days", 1000, NOW)
        farm_db.set_approval(self.ui, CID, 0.995, 25.0, None, now=NOW)
        before = self.last_event_id()
        farmer.cycle()
        row, _ = self.farm_state()
        self.assertEqual((row["phase"], row["phase_reason"]), ("RETIRED", "expiry buffer reached"))
        self.assertNotIn("PLACE", [e["kind"] for e in self.events(before)])

    def test_dry_run_retirement_of_an_approved_row_does_not_restart(self):
        farm_db.put_setting(self.ui, "expiry_buffer_days", 1000, NOW)
        farmer = self.started_farmer()
        farmer.cycle()
        before = self.last_event_id()
        for _ in range(3):
            farmer.cycle()
        self.assertEqual(farm_db.find_market(self.ui, CID)["status"], "approved")
        self.assertEqual(self.events(before), [])

    def test_a_retired_market_still_approved_is_no_longer_read(self):
        farm_db.put_setting(self.ui, "expiry_buffer_days", 1000, NOW)
        farmer = self.started_farmer()
        self.assertEqual(farmer.infos.wanted, {CID})
        farmer.cycle()
        farmer.cycle()
        self.assertEqual(farmer.infos.wanted, frozenset())
        farmer.infos.refresh(farmer.http, NOW + timedelta(seconds=600))
        self.assertEqual(farmer.infos.read, {})
        self.assertEqual(self.infos.call_count, 1)

    def test_rows_of_markets_no_longer_managed_are_deleted(self):
        with self.ui:
            self.ui.execute("INSERT INTO farm_state (condition_id, updated_at, phase) "
                            "VALUES ('0xgone', '2026-01-01T00:00:00+00:00', 'QUOTING')")
        farmer = self.started_farmer()
        farmer.cycle()
        self.assertEqual([r[0] for r in self.query("SELECT condition_id FROM farm_state")], [CID])

    def replay(self, *books):
        """Cycle a market on the Mistral terms once per book. Returns, per cycle,
        (phase, reason, {slot: (price, size)} of the bids it targets), and the
        events of all the cycles."""
        self.infos.return_value = {CID: INFO._replace(v=0.085, min_size=20.0)}
        farmer = self.started_farmer()
        before = self.last_event_id()
        seen = []
        for book in books:
            self.book = book
            farmer.cycle()
            row, slots = self.farm_state()
            bids = {slot: (s["target"]["price"], s["target"]["size"])
                    for slot, s in slots.items() if slot.endswith("_BID") and s["target"]}
            seen.append((row["phase"], row["phase_reason"], bids))
        return seen, [(e["kind"], e["message"]) for e in self.events(before)]

    def test_a_bid_leaving_keeps_quoting_and_follows_the_bids_that_remain(self):
        (before, after), events = self.replay(MISTRAL_BOOK, MISTRAL_BOOK_BID_GONE)
        self.assertEqual((before[0], before[2]["FAV_BID"][0]), ("QUOTING", 0.935))
        self.assertEqual(after[:2], ("QUOTING", ""))
        self.assertEqual(after[2], {"FAV_BID": (0.855, 584.79), "LONG_BID": (0.001, 795.97)})
        self.assertNotIn("PHASE", [kind for kind, _ in events])

    # FLOOR_BOOK once its only bid has left for 80c: an 89.75c midpoint
    # without us. A bid of ours over 93.3c keeps the 0.1c longshot bid in the
    # 3.5c band, so 93.4c is the lowest that pays and 93.6c the sole bid.
    UNSUPPORTED = FLOOR_BOOK._replace(bids=[(0.80, 1000.0)])

    def test_a_market_that_opted_in_holds_a_sole_bid_while_no_other_bid_supports_it(self):
        farm_db.set_sole_bid(self.ui, CID, True)
        farmer = self.started_farmer()
        farmer.cycle()
        farmer.cycle()
        low = self.farm_state()[1]["LONG_BID"]["order"]
        self.assertEqual(self.farm_state()[1]["FAV_BID"]["order"]["price"], 0.975)

        before = self.last_event_id()
        self.book = self.UNSUPPORTED
        farmer.cycle()
        row, slots = self.farm_state()
        self.assertEqual(row["phase"], "SOLE_BID")
        self.assertAlmostEqual(row["mid"], (0.936 + 0.995) / 2)
        self.assertEqual((slots["FAV_BID"]["decision"], slots["FAV_BID"]["target"]["price"]),
                         ("replace", 0.936))
        self.assertEqual((slots["LONG_BID"]["decision"], slots["LONG_BID"]["order"]),
                         ("hold", low))
        self.assertEqual([(e["kind"], e["slot"]) for e in self.events(before)],
                         [("PHASE", None), ("CANCEL", "FAV_BID"), ("PLACE", "FAV_BID")])

        before = self.last_event_id()
        farmer.cycle()
        row, slots = self.farm_state()
        self.assertEqual((row["phase"], slots["FAV_BID"]["decision"], slots["LONG_BID"]["decision"]),
                         ("SOLE_BID", "hold", "hold"))
        self.assertEqual(self.events(before), [])

        self.book = FLOOR_BOOK
        farmer.cycle()
        self.assertEqual(self.farm_state()[0]["phase"], "QUOTING")

    # Support back under the sole bid's band: a 94.5c bid makes a 97c
    # midpoint, which the plan can quote and where the 93.6c sole bid and its
    # longshot bid both still score.
    RETURNED = FLOOR_BOOK._replace(bids=[(0.945, 1000.0)])

    def test_a_sole_bid_outlasts_support_that_returns_for_under_five_minutes(self):
        farm_db.set_sole_bid(self.ui, CID, True)
        clock = [NOW]

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock[0]

        def cycle_at(seconds, book):
            clock[0], self.book = NOW + timedelta(seconds=seconds), book
            before = self.last_event_id()
            farmer.cycle()
            return self.farm_state()[0]["phase"], [e["kind"] for e in self.events(before)]

        with mock.patch.object(reward_farmer, "datetime", Clock):
            farmer = self.started_farmer()
            cycle_at(0, FLOOR_BOOK)
            self.assertEqual(cycle_at(5, self.UNSUPPORTED)[0], "SOLE_BID")
            cycle_at(10, self.UNSUPPORTED)
            self.assertEqual(cycle_at(15, self.RETURNED), ("SOLE_BID", []))
            # A break starts the five minutes again.
            self.assertEqual(cycle_at(200, self.UNSUPPORTED), ("SOLE_BID", []))
            self.assertEqual(cycle_at(205, self.RETURNED), ("SOLE_BID", []))
            self.assertEqual(cycle_at(504, self.RETURNED), ("SOLE_BID", []))
            phase, events = cycle_at(505, self.RETURNED)
            self.assertEqual((phase, events[0]), ("QUOTING", "PHASE"))

    def test_a_sole_bid_ends_at_once_when_returned_support_leaves_it_out_of_the_band(self):
        farm_db.set_sole_bid(self.ui, CID, True)
        farmer = self.started_farmer()
        farmer.cycle()
        self.book = self.UNSUPPORTED
        farmer.cycle()
        self.assertEqual(self.farm_state()[0]["phase"], "SOLE_BID")
        # Under a 99c midpoint the 93.6c sole bid is 5.4c out, past the 3.5c band.
        self.book = FLOOR_BOOK
        farmer.cycle()
        self.assertEqual(self.farm_state()[0]["phase"], "QUOTING")

    def test_a_market_that_did_not_opt_in_takes_its_bids_down_on_the_same_book(self):
        farmer = self.started_farmer()
        farmer.cycle()
        self.book = self.UNSUPPORTED
        farmer.cycle()
        row, slots = self.farm_state()
        self.assertEqual(row["phase"], "BELOW_RANGE")
        self.assertEqual((slots["FAV_BID"]["decision"], slots["LONG_BID"]["decision"]),
                         ("cancel", "cancel"))

    def test_deep_asks_falling_by_the_threshold_cool_down(self):
        fallen = MISTRAL_BOOK._replace(asks=[(0.967, 150.0)] + MISTRAL_BOOK.asks[1:])
        (_, after), events = self.replay(MISTRAL_BOOK, fallen)
        self.assertEqual(after, ("COOLDOWN", "ask drop", {}))
        self.assertIn("PHASE", [kind for kind, _ in events])

    def test_an_end_cooldown_command_quotes_again_and_the_same_drop_does_not_cool_down(self):
        self.infos.return_value = {CID: INFO._replace(v=0.085, min_size=20.0)}
        farmer = self.started_farmer()
        fallen = MISTRAL_BOOK._replace(asks=[(0.967, 150.0)] + MISTRAL_BOOK.asks[1:])
        for self.book in (MISTRAL_BOOK, fallen):
            farmer.cycle()
        self.assertEqual(self.farm_state()[0]["phase"], "COOLDOWN")
        before = self.last_event_id()

        farm_db.send_command(self.ui, CommandKind.END_COOLDOWN, NOW, {"condition_id": CID})
        for _ in range(2):
            farmer.cycle()
            row, slots = self.farm_state()
            self.assertEqual((row["phase"], row["phase_until"]), ("QUOTING", None))
            self.assertIsNotNone(slots["FAV_BID"]["target"])
        phases = [e for e in self.events(before) if e["kind"] == "PHASE"]
        self.assertEqual([(e["condition_id"], json.loads(e["data"])) for e in phases],
                         [(CID, {"from": "COOLDOWN", "to": "QUOTING",
                                 "reason": "ended by operator", "until": None})])
        self.assertIn("ended by operator", phases[0]["message"])
        command = self.query("SELECT * FROM commands")[0]
        self.assertEqual(command["result"], "cooldown ended")
        self.assertIsNotNone(command["consumed_at"])

    def test_an_end_cooldown_command_for_a_market_not_cooling_down_changes_nothing(self):
        farmer = self.started_farmer()
        farmer.cycle()
        before = self.last_event_id()
        for cid in (CID, "0xnope"):
            farm_db.send_command(self.ui, CommandKind.END_COOLDOWN, NOW, {"condition_id": cid})
        farmer.cycle()
        self.assertEqual(self.events(before), [])
        self.assertEqual(self.farm_state()[0]["phase"], "QUOTING")
        commands = self.query("SELECT * FROM commands ORDER BY id")
        self.assertEqual([c["result"] for c in commands],
                         ["not in cooldown", "market not managed"])
        self.assertNotIn(None, [c["consumed_at"] for c in commands])

    def test_a_dust_ask_far_below_does_not_cool_down(self):
        dusted = MISTRAL_BOOK._replace(asks=[(0.95, 5.0)] + MISTRAL_BOOK.asks)
        (_, after), _ = self.replay(MISTRAL_BOOK, dusted)
        self.assertEqual((after[0], after[2]["FAV_BID"][0]), ("QUOTING", 0.935))

    def test_mid_history_is_sampled_at_most_once_a_minute(self):
        clock = [NOW]

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock[0]

        with mock.patch.object(reward_farmer, "datetime", Clock):
            farmer = self.started_farmer()
            for seconds in (0, 30, 59, 60, 90, 125):
                clock[0] = NOW + timedelta(seconds=seconds)
                farmer.cycle()

        rows = self.query("SELECT * FROM farm_mids WHERE condition_id = ? ORDER BY at", CID)
        self.assertEqual([r["at"] for r in rows],
                         [farm_db.stamp(NOW + timedelta(seconds=s)) for s in (0, 60, 125)])
        self.assertEqual([(r["fav_bid"], r["long_bid"]) for r in rows], [(0.975, 0.001)] * 3)
        self.assertEqual((rows[0]["mid"], rows[0]["book_mid"]), (0.99, 0.99))

    def test_until_its_history_lands_a_market_places_no_favorite_bid(self):
        farmer = self.started_farmer(read_histories=False)
        farmer.cycle()
        fav = self.farm_state()[1]["FAV_BID"]
        self.assertEqual((fav["decision"], fav["reason"]), ("none", "no fill history yet"))
        self.assertEqual(self.history.call_count, 0)
        self.assertEqual(farmer.histories.wanted,
                         {CID: reward_farmer.Want(FAV, CFG.min_fav, "test-market")})
        farmer.histories.refresh(farmer.http)
        farmer.cycle()
        self.assertEqual(self.farm_state()[1]["FAV_BID"]["decision"], "place")

    def test_a_min_fav_change_keeps_the_favorite_bid_until_its_history_is_read_again(self):
        farmer = self.started_farmer()
        farmer.cycle()
        before = self.last_event_id()
        farm_db.put_setting(self.ui, "min_fav", 0.85, NOW)
        farmer.cycle()
        fav = self.farm_state()[1]["FAV_BID"]
        self.assertEqual((fav["decision"], fav["history"]["floor"]), ("hold", 0.90))
        self.assertEqual([e["kind"] for e in self.events(before)], ["SETTINGS"])
        self.assertEqual(farmer.histories.wanted,
                         {CID: reward_farmer.Want(FAV, 0.85, "test-market")})

    def first_bid_on_stored_history(self, history):
        """The favorite bid slot of a restarted farmer's first cycle, its
        farm_state row holding `history`, before the reader reads any."""
        self.started_farmer().cycle()
        slots = self.farm_state()[1]
        slots["FAV_BID"]["history"] = history
        with self.ui:
            self.ui.execute("UPDATE farm_state SET slots = ?", (json.dumps(slots),))
        self.started_farmer(read_histories=False).cycle()
        self.assertEqual(self.history.call_count, 1)
        self.history.reset_mock()
        return self.farm_state()[1]["FAV_BID"]

    def stored(self, age_s):
        return fill_cost.history_to_json(NO_SWEEPS._replace(
            read_at=datetime.now(timezone.utc) - timedelta(seconds=age_s)))

    def test_a_restart_quotes_the_favorite_bid_on_a_fresh_stored_history(self):
        fav = self.first_bid_on_stored_history(self.stored(60))
        self.assertEqual((fav["decision"], fav["target"]["price"]), ("place", 0.975))

    def test_a_restart_quotes_on_a_stored_history_a_minute_overdue_for_its_refresh(self):
        fav = self.first_bid_on_stored_history(self.stored(reward_farmer.HISTORY_S + 60))
        self.assertEqual((fav["decision"], fav["target"]["price"]), ("place", 0.975))

    def test_a_restart_quotes_on_a_stored_history_days_old(self):
        fav = self.first_bid_on_stored_history(self.stored(3 * 86400))
        self.assertEqual((fav["decision"], fav["target"]["price"]), ("place", 0.975))

    def test_a_restart_ignores_a_missing_or_malformed_stored_history(self):
        fresh = self.stored(60)
        for history in (None, "junk", {**fresh, "events": "junk"}, {**fresh, "read_at": "soon"},
                        {**fresh, "v": 99}):
            with self.subTest(history=history):
                fav = self.first_bid_on_stored_history(history)
                self.assertEqual((fav["decision"], fav["reason"]),
                                 ("none", "no fill history yet"))

    def test_a_history_of_no_days_places_no_favorite_bid(self):
        self.history.return_value = NO_SWEEPS._replace(days=0.0)
        self.started_farmer().cycle()
        fav = self.farm_state()[1]["FAV_BID"]
        self.assertEqual((fav["decision"], fav["reason"]), ("none", "no fill history yet"))
        self.assertNotIn("PLACE FAV_BID", [f"{e['kind']} {e['slot']}" for e in self.events()])

    def test_the_favorite_bid_slot_shows_its_economics_and_history_on_the_stored_prior(self):
        history = History((4, 3, 3, 2, 2, 1, 1, 0, 0, 0, 0, 0), 60.0, NOW, 0.90, 2, 10.0)
        self.history.return_value = history
        self.started_farmer().cycle()
        row, slots = self.farm_state()
        economics, target = slots["FAV_BID"]["economics"], slots["FAV_BID"]["target"]
        self.assertEqual(economics["price"], target["price"])
        self.assertAlmostEqual(economics["net_per_day"], economics["reward_per_day"]
                               - economics["fills_per_day"] * economics["loss_per_share"])
        fills = fill_cost.fill_curve(history, PRIOR, 0.90)
        self.assertAlmostEqual(economics["fills_per_day"],
                               target["size"] * fills.per_day(row["mid"] - target["price"]))
        self.assertEqual(slots["FAV_BID"]["history"], fill_cost.history_to_json(history))

    def test_paused_market_samples_no_resting_bids(self):
        farm_db.set_paused(self.ui, CID, True)
        farmer = self.started_farmer()
        farmer.cycle()
        row = self.query("SELECT * FROM farm_mids WHERE condition_id = ?", CID)[0]
        self.assertEqual((row["fav_bid"], row["long_bid"]), (None, None))
        self.assertIsNotNone(row["book_mid"])

    @mock.patch.object(farm_db, "PRUNE_BATCH", 2)
    def test_cycles_prune_a_mid_backlog_a_batch_at_a_time_then_wait(self):
        clock, monotonic = [NOW], [1000.0]

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock[0]

        week = timedelta(days=farm_db.MIDS_KEPT_DAYS)
        seeded = [NOW - week - timedelta(days=1, minutes=-i) for i in range(3)]
        seeded.append(NOW - week + timedelta(hours=1))
        status = farm_db.FarmerStatus("dry", 1, NOW, NOW, 5.0, False, 0, {})
        farm_db.publish(self.ui, status, mids=[
            farm_db.MidSample(CID, at, 0.9, 0.9, None, None) for at in seeded])

        def seeded_left():
            return [r["at"] for r in self.query("SELECT at FROM farm_mids WHERE at < ? ORDER BY at",
                                                farm_db.stamp(NOW - timedelta(days=1)))]

        def cycle_at(hours, seconds):
            clock[0], monotonic[0] = NOW + timedelta(hours=hours), 1000.0 + seconds
            farmer.cycle()
            return seeded_left()

        with mock.patch.object(reward_farmer, "datetime", Clock), \
                mock.patch.object(reward_farmer.time, "monotonic", lambda: monotonic[0]):
            farmer = self.started_farmer()
            self.assertEqual(seeded_left(), [farm_db.stamp(at) for at in seeded])
            self.assertEqual(cycle_at(0, 0), [farm_db.stamp(at) for at in seeded[2:]])
            self.assertEqual(cycle_at(0, 5), [farm_db.stamp(seeded[3])])
            # Two hours on the last seeded sample has expired too, but the
            # farmer caught up and waits PRUNE_S before it prunes again.
            self.assertEqual(cycle_at(2, reward_farmer.PRUNE_S + 4), [farm_db.stamp(seeded[3])])
            self.assertEqual(cycle_at(2, reward_farmer.PRUNE_S + 5), [])

    def test_a_locked_prune_warns_and_the_next_cycle_tries_again(self):
        farmer = self.started_farmer()
        prune = mock.Mock(side_effect=[sqlite3.OperationalError("database is locked"), True])
        with mock.patch.object(farm_db, "prune", prune):
            farmer.cycle()
            self.assertEqual(self.farm_state()[0]["phase"], "QUOTING")
            warnings = [c.args[0] for c in reward_farmer.log.call_args_list
                        if c.args[0].startswith("Warning: pruning")]
            self.assertEqual(len(warnings), 1)
            farmer.cycle()
        self.assertEqual(prune.call_count, 2)


class FollowMarketFarmerTest(FarmerHarness):
    def setUp(self):
        super().setUp()
        farm_db.set_approval(self.ui, CID, None, 25.0, None, now=NOW)

    def bid_and_worth(self, farmer):
        _, slots = self.farm_state()
        return slots["FAV_BID"]["target"]["price"], farmer.markets[CID].fm.worth

    def test_a_market_without_p_true_is_managed_at_the_book_midpoint_of_each_cycle(self):
        farmer = self.started_farmer()
        farmer.cycle()
        self.assertIn("Managing test-market: No p_true market,",
                      [e["message"][:39] for e in self.events()])
        bid, worth = self.bid_and_worth(farmer)
        self.assertEqual(worth, 0.990)
        self.assertLessEqual(bid, worth)

        self.book = FLOOR_BOOK._replace(bids=[(0.987, 1000.0)], asks=[(0.997, 1000.0)])
        farmer.cycle()
        bid, worth = self.bid_and_worth(farmer)
        self.assertEqual(worth, 0.992)
        self.assertLessEqual(bid, worth)

    def test_a_market_without_p_true_never_holds_a_sole_bid(self):
        # The opted-in market of FarmerCycleTest's sole bid, its only other bid
        # gone to 80c: an 89.75c midpoint is under min_fav.
        farm_db.set_sole_bid(self.ui, CID, True)
        self.assertFalse(reward_farmer.farm_market(farm_db.find_market(self.ui, CID), INFO,
                                                   CFG, NOW).sole_bid)
        farmer = self.started_farmer()
        farmer.cycle()
        self.book = FarmerCycleTest.UNSUPPORTED
        farmer.cycle()
        row, slots = self.farm_state()
        self.assertEqual(row["phase"], "BELOW_RANGE")
        self.assertIsNone(slots["FAV_BID"]["target"])


class FreeDwellFarmerTest(FarmerHarness):
    """The farmer watches each market's midpoint and seeds the watch at
    start. On FLOOR_BOOK a $0.30 budget buys 300 shares at 0.1c."""

    def setUp(self):
        super().setUp()
        farm_db.set_approval(self.ui, CID, 0.995, 0.3, None, now=NOW)

    def record_mids(self, book_mids, last_ago_s=30):
        """farm_mids samples a minute apart, the last one last_ago_s ago."""
        now = datetime.now(timezone.utc)
        for n, book_mid in enumerate(reversed(book_mids)):
            at = now - timedelta(seconds=last_ago_s + 60 * n)
            self.ui.execute("INSERT INTO farm_mids VALUES (?, ?, ?, ?, ?, ?)",
                            (CID, farm_db.stamp(at), book_mid, book_mid, None, None))
        self.ui.commit()

    def planned(self, farmer):
        """One cycle: the longshot bid target, the favorite bid target's size,
        and whether the farmer published the longshot bid as free of the
        naked budget."""
        farmer.cycle()
        slots = self.farm_state()[1]
        low, fav = slots["LONG_BID"]["target"], slots["FAV_BID"]["target"]
        return (low and (low["price"], low["size"]), fav and fav["size"],
                slots["LONG_BID"]["budget_free"])

    def test_a_market_with_no_midpoint_history_starts_under_its_budget(self):
        # 300 shares at 0.1c balance 507 of the 512.82 favorite shares $500
        # buys at 97.5c.
        low, fav_size, free = self.planned(self.started_farmer())
        self.assertEqual(low, (0.001, 300.0))
        self.assertEqual(fav_size, 507.0)
        self.assertFalse(free)

    def test_a_steady_last_run_frees_the_bid_at_the_first_cycle(self):
        self.record_mids([0.99] * 13)
        low, fav_size, free = self.planned(self.started_farmer())
        self.assertEqual(low[0], 0.001)
        self.assertGreater(low[0] * low[1], 0.3)
        self.assertEqual(fav_size, round_size_down(500.0 / 0.975))
        self.assertTrue(free)

    def test_the_farmer_publishes_the_return_the_longshot_bid_offers(self):
        # The market's row ends 100 days from today, where 0.1c offers a
        # favorite buyer 0.37% a year.
        farmer = self.started_farmer()
        farmer.cycle()
        low = self.farm_state()[1]["LONG_BID"]
        self.assertAlmostEqual(low["fill_return"],
                               reward_screener.fill_return(0.001, 100 / 365.25), places=5)
        self.assertAlmostEqual(low["fill_return"], 0.0037, places=4)

    def test_a_dip_in_the_last_run_keeps_the_bid_under_its_budget(self):
        self.record_mids([0.99] * 8 + [0.96] + [0.99] * 4)
        low, fav_size, free = self.planned(self.started_farmer())
        self.assertEqual(low, (0.001, 300.0))
        self.assertFalse(free)

    def test_one_cycle_under_the_test_puts_the_bid_back_under_its_budget(self):
        self.record_mids([0.99] * 13)
        farmer = self.started_farmer()
        self.assertTrue(self.planned(farmer)[2])
        # BUDGET_BOOK's midpoint is 0.96, where a 0.1c share scores nothing.
        self.book = BUDGET_BOOK
        self.planned(farmer)
        self.book = FLOOR_BOOK
        low, fav_size, free = self.planned(farmer)
        self.assertEqual(low, (0.001, 300.0))
        self.assertFalse(free)
        # Once that cycle is over ten minutes old the bid is free again.
        managed = farmer.markets[CID]
        ago = timedelta(seconds=reward_farmer.FREE_DWELL_S + 1)
        managed.mid_watch = reward_farmer.MidWatch(
            managed.mid_watch.since - ago,
            tuple((at - ago, mid) for at, mid in managed.mid_watch.mids))
        self.assertTrue(self.planned(farmer)[2])

    def test_a_free_cap_setting_brings_a_resting_free_bid_down_on_the_next_cycle(self):
        # With no budget the 0.1c bid covering all 512.82 favorite shares
        # rests free, $0.30 of it. A $0.20 cap set in the console replaces
        # it at the next cycle with the 200 shares $0.20 buys, and the
        # favorite bid shrinks to what they balance.
        farm_db.set_approval(self.ui, CID, 0.995, 0.0, None, now=NOW)
        self.record_mids([0.99] * 13)
        farmer = self.started_farmer()
        low, fav_size, free = self.planned(farmer)
        self.assertEqual(fav_size, round_size_down(500.0 / 0.975))
        self.assertGreater(low[0] * low[1], 0.2)
        self.assertTrue(free)
        farm_db.put_setting(self.ui, "free_cap_usd", 0.2, NOW)
        low, fav_size, free = self.planned(farmer)
        self.assertEqual(low, (0.001, 200.0))
        self.assertLess(fav_size, round_size_down(500.0 / 0.975))
        slots = self.farm_state()[1]
        self.assertEqual((slots["LONG_BID"]["decision"], slots["LONG_BID"]["reason"]),
                         ("replace", "over the free cap"))
        settings = [e for e in self.events() if e["kind"] == "SETTINGS"]
        self.assertEqual(json.loads(settings[-1]["data"]), {"free_cap_usd": [300.0, 0.2]})

    def test_a_free_bid_far_over_the_need_after_the_midpoint_rises_comes_down(self):
        # At a steady 0.966 midpoint a 0.1c share scores under 0.01, and the free
        # bid balancing the favorite bid takes 28,655 of them. With the
        # midpoint up at 0.99 each scores 0.55 and the plan wants 303.45. The
        # resting bid covers 94 times that, $28 more than the plan rests, and
        # the next cycle puts the plan's bid in its place.
        self.book = Levels(bids=[(0.962, 1000.0)], asks=[(0.970, 1000.0)], tick=0.001)
        self.record_mids([0.966] * 13)
        farmer = self.started_farmer()
        self.assertEqual(self.planned(farmer)[0], (0.001, 28655.34))
        self.book = FLOOR_BOOK
        before = self.last_event_id()
        self.assertEqual(self.planned(farmer)[0], (0.001, 303.45))
        slots = self.farm_state()[1]
        self.assertEqual((slots["LONG_BID"]["decision"], slots["LONG_BID"]["reason"]),
                         ("replace", "far over the cover needed"))
        self.assertEqual([(e["kind"], e["size"]) for e in self.events(before)
                          if e["slot"] == "LONG_BID"],
                         [("CANCEL", 28655.34), ("PLACE", 303.45)])


class ReturnLimitFarmerTest(FarmerHarness):
    def test_the_farmer_reads_the_time_left_from_the_end_date_each_cycle(self):
        # The market's row ends 100 days from today. With its end date moved
        # to 20 days from today the 1.4c bid offers over the limit.
        self.book = BUDGET_BOOK
        farmer = self.started_farmer()
        farmer.cycle()
        self.assertEqual(self.farm_state()[1]["LONG_BID"]["target"]["price"], 0.014)
        self.ui.execute("UPDATE markets SET end_date = ? WHERE condition_id = ?",
                        (self.end_date(20).isoformat(), CID))
        self.ui.commit()
        farmer.cycle()
        low = self.farm_state()[1]["LONG_BID"]
        self.assertEqual(low["target"]["price"], 0.009)
        self.assertEqual((low["decision"], low["reason"]), ("replace", "over the return limit"))

    def set_override(self, days):
        self.ui.execute("UPDATE markets SET end_date_override = ? WHERE condition_id = ?",
                        (farm_db.stamp(self.end_date(days)), CID))
        self.ui.commit()

    def test_an_end_date_override_reprices_the_running_farmer(self):
        # The listed date is 100 days out. An override 20 days out is the
        # market's end date from the next cycle, as if Polymarket listed it.
        self.book = BUDGET_BOOK
        farmer = self.started_farmer()
        farmer.cycle()
        self.assertEqual(self.farm_state()[1]["LONG_BID"]["target"]["price"], 0.014)
        self.set_override(20)
        farmer.cycle()
        low = self.farm_state()[1]["LONG_BID"]
        self.assertEqual(low["target"]["price"], 0.009)
        self.assertEqual((low["decision"], low["reason"]), ("replace", "over the return limit"))
        # An override after the listed date changes nothing.
        self.set_override(200)
        farmer.cycle()
        self.assertEqual(self.farm_state()[1]["LONG_BID"]["target"]["price"], 0.014)

    def test_a_running_farmer_retires_at_the_override_less_the_expiry_buffer(self):
        farmer = self.started_farmer()
        farmer.cycle()
        self.assertEqual(self.farm_state()[0]["phase"], "QUOTING")
        self.set_override(3)
        farmer.cycle()
        row, _ = self.farm_state()
        self.assertEqual((row["phase"], row["phase_reason"]), ("RETIRED", "expiry buffer reached"))


class BuyTapeFarmerTest(FarmerHarness):
    def setUp(self):
        super().setUp()
        self.sweeps = (Sweep(NOW.timestamp() - 3600, (Piece(0.995, 40.0), Piece(0.99, 60.0))),)
        saves = mock.patch.object(farm_db, "save_buys", wraps=farm_db.save_buys)
        self.save = saves.start()
        self.addCleanup(saves.stop)

    def test_a_read_tape_is_saved_once_not_every_cycle(self):
        farmer = self.started_farmer()
        for _ in range(3):
            farmer.cycle()
        self.assertEqual(self.save.call_count, 1)
        self.read_at = NOW + timedelta(seconds=reward_farmer.HISTORY_S)
        farmer.histories.refresh(farmer.http)
        farmer.cycle()
        farmer.cycle()
        self.assertEqual(self.save.call_count, 2)
        tape = farmer.histories.read[CID].tape
        self.assertEqual(farm_db.read_buys(self.ui),
                         {CID: tape_to_json(tape, TAPE_ROWS_FARMER)})
        self.assertEqual(tape.read_at, NOW + timedelta(seconds=reward_farmer.HISTORY_S))

    def restarted(self):
        """A farmer that read and saved a fresh tape, then a second one started
        after it, before its reader reads anything."""
        now = datetime.now(timezone.utc)
        self.history.return_value = NO_SWEEPS._replace(read_at=now)
        first = self.started_farmer(read_histories=False)
        self.read_at = now
        first.histories.refresh(first.http)
        first.cycle()
        first.shutdown("test", cancel=False)
        self.history.reset_mock()
        self.save.reset_mock()
        return first.histories.read[CID], self.started_farmer(read_histories=False)

    def test_a_restart_seeds_the_history_and_the_tape_it_saved(self):
        read, farmer = self.restarted()
        seeded = farmer.histories.read[CID]
        self.assertEqual(seeded.history, read.history)
        self.assertEqual((seeded.tape.sweeps, seeded.tape.read_at, seeded.tape.first_at),
                         (self.sweeps, read.tape.read_at, read.tape.first_at))
        farmer.cycle()
        self.history.assert_not_called()
        self.save.assert_not_called()
        self.assertEqual(self.farm_state()[1]["FAV_BID"]["decision"], "place")

    def test_a_history_without_a_fresh_tape_still_seeds_and_bids(self):
        stale = tape_to_json(BuyTape(self.sweeps, datetime.now(timezone.utc) - timedelta(
            seconds=reward_farmer.TAPE_SEED_S + 60), NOW.timestamp() - 86400), TAPE_ROWS_FARMER)
        for tape in (None, stale, {"v": 99}):
            with self.subTest(tape=tape and tape["v"]):
                with mock.patch.object(farm_db, "read_buys",
                                       return_value={} if tape is None else {CID: tape}):
                    read, farmer = self.restarted()
                self.assertEqual(farmer.histories.read[CID], Read(read.history, None))
                farmer.cycle()
                self.assertEqual(self.farm_state()[1]["FAV_BID"]["decision"], "place")


class BookRecordingTest(FarmerHarness):
    """Each quoting market's favorite book goes to farm_books.db beside
    farm.db, off the trading loop."""

    def recorded(self):
        conn = farm_books.open_books(farm_books.books_path(self.path))
        try:
            return farm_books.read_books(conn, CID)
        finally:
            conn.close()

    def test_a_quoting_market_records_its_book_once_an_interval(self):
        farmer = self.started_farmer()
        self.addCleanup(farmer.books.close)
        farmer.cycle()
        farmer.cycle()
        farmer.books.drain()
        [sample] = self.recorded()
        self.assertEqual((sample.mid, sample.bids, sample.asks, sample.ours),
                         (0.99, ((0.985, 1000.0),), ((0.995, 1000.0),), ()))

    def test_a_sample_holds_our_resting_orders(self):
        farmer = self.started_farmer()
        self.addCleanup(farmer.books.close)
        with mock.patch.object(farm_books, "BOOK_SAMPLE_S", 0):
            farmer.cycle()
            farmer.cycle()
        farmer.books.drain()
        later = self.recorded()[-1]
        self.assertEqual([(slot, price) for slot, price, _ in later.ours],
                         [("FAV_BID", 0.975), ("LONG_BID", 0.001)])

    def test_a_failing_book_write_warns_and_the_cycles_carry_on(self):
        farmer = self.started_farmer()
        self.addCleanup(farmer.books.close)
        failing = mock.Mock(side_effect=farm_books.sqlite3.OperationalError("disk I/O error"))
        with mock.patch.object(farm_books, "record", failing):
            farmer.cycle()
            farmer.books.drain()
            farmer.cycle()
        failing.assert_called_once()
        warnings = [c.args[0] for c in reward_farmer.log.call_args_list
                    if c.args[0].startswith("Warning: recording books")]
        self.assertEqual(len(warnings), 1)
        self.assertIn("disk I/O error", warnings[0])
        _, slots = self.farm_state()
        self.assertEqual(slots["FAV_BID"]["decision"], "hold")

    def test_a_stalled_book_write_never_holds_up_a_cycle(self):
        farmer = self.started_farmer()
        writing, release = threading.Event(), threading.Event()

        def stall(conn, samples):
            writing.set()
            release.wait(10)

        with mock.patch.object(farm_books, "record", stall),                 mock.patch.object(farm_books, "BOOK_SAMPLE_S", 0):
            farmer.books.start()
            farmer.cycle()
            self.assertTrue(writing.wait(10))
            started = time.monotonic()
            farmer.cycle()
            farmer.cycle()
            elapsed = time.monotonic() - started
            release.set()
            farmer.stop.set()
            farmer.books.join(10)
        self.assertLess(elapsed, 5)


CID2, FAV2, LONG2 = "0xc0nd2", "fav-token-2", "long-token-2"


def outcome(args):
    """The outcome an order's arguments name, by token id or by position id."""
    return args.token_id or args.position_id
ME = "0xme"
INFO2 = INFO._replace(token_ids=(FAV2, LONG2))


class ExitFarmerTest(FarmerHarness):
    """The farmer prices a favorite exit from the mid before the fill it saw.

    The book falls to a 96.5c mid after the favorite bid fills; 97.5c was the
    mid when the positions were read before the fill."""

    FALLEN = Levels(bids=[(0.96, 1000.0)], asks=[(0.97, 1000.0)], tick=0.001)

    def setUp(self):
        super().setUp()
        self.holdings = mock.Mock(return_value={})
        patcher = mock.patch.object(reward_farmer, "fetch_holdings", self.holdings)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.book = self.FALLEN

    def sample_mid(self, book_mid, seconds_ago):
        at = datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)
        self.ui.execute("INSERT INTO farm_mids (condition_id, at, mid, book_mid) VALUES (?, ?, ?, ?)",
                        (CID, farm_db.stamp(at), book_mid, book_mid))
        self.ui.commit()

    def fill(self, farmer, shares=100.0):
        self.holdings.return_value = {FAV: (shares, 0.95)}
        farmer.refresh_positions(datetime.now(timezone.utc))

    def ask_target(self, farmer):
        farmer.cycle()
        _, slots = self.farm_state()
        return slots["FAV_ASK"]["target"]["price"]

    def test_after_a_favorite_fill_the_exit_prices_off_the_mid_before_it(self):
        self.sample_mid(0.99, seconds_ago=300)
        self.sample_mid(0.975, seconds_ago=120)
        self.sample_mid(0.965, seconds_ago=30)
        farmer = self.started_farmer()
        self.fill(farmer)
        # 97.5c + 1c, where the book mid alone would give 97.5c.
        self.assertEqual(self.ask_target(farmer), 0.985)
        fills = [json.loads(e["data"]) for e in self.events() if e["kind"] == "FILL"]
        self.assertEqual(fills[-1]["fill_mid"], 0.975)

    def test_the_fill_mid_stops_pricing_once_the_mid_is_back_at_it(self):
        self.sample_mid(0.975, seconds_ago=120)
        farmer = self.started_farmer()
        self.fill(farmer)
        self.assertEqual(self.ask_target(farmer), 0.985)
        self.book = Levels(bids=[(0.975, 1000.0)], asks=[(0.985, 1000.0)], tick=0.001)
        self.assertEqual(self.ask_target(farmer), 0.99)
        self.book = self.FALLEN
        self.assertEqual(self.ask_target(farmer), 0.975)

    def resting_after(self, change):
        """(phase, the slots resting an order) two cycles after `change` hits
        a market that rests both bids and the exit of a favorite fill."""
        farmer = self.started_farmer()
        self.fill(farmer)
        farmer.cycle()
        farmer.cycle()
        self.assertEqual({name for name, s in self.farm_state()[1].items() if s["order"]},
                         {"FAV_BID", "LONG_BID", "FAV_ASK"})
        change(farmer)
        farmer.cycle()
        farmer.cycle()
        row, slots = self.farm_state()
        return row["phase"], {name for name, s in slots.items() if s["order"]}

    def test_the_exit_stays_resting_while_a_cooldown_takes_the_bids_down(self):
        def ask_drop(farmer):
            self.book = Levels(bids=[(0.92, 1000.0)], asks=[(0.93, 1000.0)], tick=0.001)
        self.assertEqual(self.resting_after(ask_drop), ("COOLDOWN", {"FAV_ASK"}))
        # 95.5c, the exit floor of shares bought at 95c, over the 92.5c midpoint.
        self.assertEqual(self.farm_state()[1]["FAV_ASK"]["target"]["price"], 0.955)

    def test_the_exit_stays_resting_below_range(self):
        def below_range(farmer):
            self.book = Levels(bids=[(0.80, 1000.0)], asks=[(0.97, 1000.0)], tick=0.001)
        self.assertEqual(self.resting_after(below_range), ("BELOW_RANGE", {"FAV_ASK"}))

    def test_the_exit_stays_resting_after_rewards_end(self):
        def rewards_end(farmer):
            farmer.total_rates.rates = {"0xother": 1.0}
        self.assertEqual(self.resting_after(rewards_end), ("UNREWARDED", {"FAV_ASK"}))

    def test_a_pause_takes_the_exit_down_too(self):
        self.assertEqual(self.resting_after(lambda farmer: farm_db.set_paused(self.ui, CID, True)),
                         ("PAUSED", set()))

    def test_a_restart_recovers_the_fill_mid_from_the_last_favorite_fill(self):
        self.sample_mid(0.975, seconds_ago=300)
        self.sample_mid(0.965, seconds_ago=170)
        fill_at = datetime.now(timezone.utc) - timedelta(seconds=180)
        farm_db.publish(self.ui, farm_db.FarmerStatus(
            "dry", 1, fill_at, fill_at, 1.0, False, 1, {}, fill_at), events=[farm_db.Event(
                fill_at, farm_db.EventKind.FILL, "FILL", CID, "FAV_BID", 0.95, 100.0, None, None)])
        farm_db.save_inventory(self.ui, [(CID, None, (0.0, 0.0))], None, NOW)
        self.holdings.return_value = {FAV: (100.0, 0.95)}
        self.assertEqual(self.ask_target(self.started_farmer()), 0.985)

    def test_a_restart_keeps_the_higher_fill_mid_the_last_fill_recorded(self):
        # An earlier fill of the same inventory found the mid at 97.5c; it had
        # fallen to 96.5c by the last one, which recorded the 97.5c in force.
        self.sample_mid(0.965, seconds_ago=300)
        fill_at = datetime.now(timezone.utc) - timedelta(seconds=180)
        farm_db.publish(self.ui, farm_db.FarmerStatus(
            "dry", 1, fill_at, fill_at, 1.0, False, 1, {}, fill_at), events=[farm_db.Event(
                fill_at, farm_db.EventKind.FILL, "FILL", CID, "FAV_BID", 0.95, 100.0, None,
                {"fill_mid": 0.975})])
        farm_db.save_inventory(self.ui, [(CID, None, (0.0, 0.0))], None, NOW)
        self.holdings.return_value = {FAV: (100.0, 0.95)}
        self.assertEqual(self.ask_target(self.started_farmer()), 0.985)


class LiveFarmerTest(FarmerHarness):
    """A live farmer on two markets against a mock CLOB that rests what it accepts."""

    def setUp(self):
        super().setUp()
        metrics = {"market": {**METRICS["market"], "fav_token_id": FAV2, "slug": "other-market"}}
        farm_db.store_scan(self.ui, [farm_db.ScanRow(
            CID2, "other-market", "Other?", self.end_date().isoformat(), 1.0,
            json.dumps(metrics),
        )], [CID, CID2], NOW)
        farm_db.approve_market(self.ui, CID2, 0.995, 25.0, now=NOW)
        self.infos.return_value = {CID: INFO, CID2: INFO2}
        self.market_of = {FAV: CID, LONG: CID, FAV2: CID2, LONG2: CID2}
        self.resting = {}
        self.posted = 0
        self.rejected_tokens = set()
        self.client = mock.Mock()
        self.client.get_balance_allowance.return_value = {"balance": "10000000000"}
        self.client.get_reward_percentages.return_value = {}
        self.client.get_earnings_for_user_for_day.return_value = []
        self.clob_ticks = {CID: "0.001", CID2: "0.001"}
        self.cached_ticks = {}
        self.client.get_clob_market_info.side_effect = self.get_clob_market_info
        self.client.get_tick_size.side_effect = self.get_tick_size
        self.client.create_order.side_effect = self.create_order
        self.client.post_orders.side_effect = self.post_orders
        self.client.get_open_orders.side_effect = self.get_open_orders
        self.client.cancel_orders.side_effect = self.cancel_orders
        self.trades = []
        self.asks, self.asks_read = [], 0
        self.trades_down = set()
        self.addCleanup(lambda: self.assertEqual(
            [p for p in self.asks if p.maker_address or not p.market], [],
            "trades asked by address or not by market"))
        self.after_includes_its_second = True
        self.client.get_trades.side_effect = self.get_trades
        patcher = mock.patch.dict(os.environ, {"POLYMARKET_FUNDER_ADDRESS": ME})
        patcher.start()
        self.addCleanup(patcher.stop)

    def get_trades(self, params):
        self.asks.append(params)
        if params.maker_address or not params.market or params.market in self.trades_down:
            raise RuntimeError("500 Internal server error")
        first = params.after + (0 if self.after_includes_its_second else 1)
        return [t for t in self.trades
                if t["market"] == params.market and int(t["match_time"]) >= first]

    def asked(self):
        """The markets whose trades were asked since the last call, in order."""
        asked = [params.market for params in self.asks[self.asks_read:]]
        self.asks_read = len(self.asks)
        return asked

    def list_trade(self, later=0, **fields):
        """A trade the CLOB lists, matched `later` seconds from now."""
        trade = {"id": f"t{len(self.trades) + 1}", "status": "MATCHED",
                 "match_time": str(int(time.time()) + later), "owner": "taker-api-key",
                 "maker_address": "0xother", **fields}
        self.trades.append(trade)
        return trade

    def fill(self, order_id, shares=None, settled=True):
        """A taker fills `shares` of a resting order, all of it by default.
        The CLOB lists the trade and takes a filled order off its listing;
        once settled the wallet shows the shares. Returns the listed trade."""
        order = self.resting[order_id]
        left = float(order["original_size"]) - float(order["size_matched"])
        shares = left if shares is None else shares
        order["size_matched"] = str(float(order["size_matched"]) + shares)
        if shares == left:
            del self.resting[order_id]
        if settled:
            self.hold(order["asset_id"], shares if order["side"] == "BUY" else -shares)
        return self.list_trade(
            market=order["market"], trader_side="MAKER", taker_order_id="0xtaker",
            asset_id=order["asset_id"], side="SELL" if order["side"] == "BUY" else "BUY",
            size=str(shares), price=order["price"],
            maker_orders=[{"order_id": order_id, "owner": "my-api-key",
                           "maker_address": ME.upper(), "matched_amount": str(shares),
                           "price": order["price"], "asset_id": order["asset_id"],
                           "side": order["side"]}])

    def manual_trade(self, token_id, side, shares, price=0.97, settled=True, later=0):
        """The user takes `shares` off the book by hand, `later` seconds from now."""
        if settled:
            self.hold(token_id, shares if side == "BUY" else -shares)
        return self.list_trade(
            later, market=self.market_of[token_id], trader_side="TAKER",
            taker_order_id=f"manual-{len(self.trades)}", asset_id=token_id, side=side,
            size=str(shares), price=str(price),
            maker_orders=[{"order_id": "0xtheirs", "owner": "their-api-key",
                           "maker_address": "0xother", "matched_amount": str(shares),
                           "price": str(price), "asset_id": token_id,
                           "side": "SELL" if side == "BUY" else "BUY"}])

    def hold(self, token_id, change):
        """The wallet's shares of a token as the data API reports them."""
        holdings = reward_farmer.fetch_holdings.return_value
        holdings[token_id] = (round(holdings.get(token_id, (0.0, 0.95))[0] + change, 6), 0.95)

    def order_id(self, token_id, side):
        return next(i for i, o in self.resting.items()
                    if (o["asset_id"], o["side"]) == (token_id, side))

    def read(self, farmer, later=0):
        """A positions read `later` seconds from now."""
        farmer.refresh_positions(datetime.now(timezone.utc) + timedelta(seconds=later))

    def inventory(self, farmer, cid=CID):
        """(the farm's favorite shares, the baseline's) on cid after a cycle."""
        farmer.cycle()
        row = self.query("SELECT position FROM farm_state WHERE condition_id = ?", cid)[0]
        position = json.loads(row["position"])
        return position["farm"]["fav"], position["baseline"]["fav"]

    def approve_another(self, n):
        """Approve one more market beside CID and CID2 before the farmer
        starts; returns its condition id and favorite token."""
        cid, fav, long = f"0xc0nd{n}", f"fav-token-{n}", f"long-token-{n}"
        metrics = {"market": {**METRICS["market"], "fav_token_id": fav, "slug": f"market-{n}"}}
        farm_db.store_scan(self.ui, [farm_db.ScanRow(
            cid, f"market-{n}", f"Market {n}?", self.end_date().isoformat(), 1.0,
            json.dumps(metrics),
        )], [*self.infos.return_value, cid], NOW)
        farm_db.approve_market(self.ui, cid, 0.995, 25.0, now=NOW)
        self.infos.return_value = {**self.infos.return_value,
                                   cid: INFO._replace(token_ids=(fav, long))}
        self.market_of.update({fav: cid, long: cid})
        self.clob_ticks[cid] = "0.001"
        return cid, fav

    def farming(self, farm, yours=0.0):
        """A live farmer, one cycle and a positions read in, whose ledger on
        CID has seeded with `farm` favorite shares beside `yours` of the
        user's."""
        farm_db.save_inventory(self.ui, [(CID, None, (yours, 0.0))], None, NOW)
        self.hold(FAV, farm + yours)
        farmer = self.started_farmer(client=self.client)
        farmer.cycle()
        self.read(farmer)
        return farmer

    def fills(self):
        return [(e["slot"], e["size"], e["price"]) for e in self.events() if e["kind"] == "FILL"]

    def get_clob_market_info(self, condition_id):
        for token_id, cid in self.market_of.items():
            if cid == condition_id:
                self.cached_ticks[token_id] = self.clob_ticks[cid]
        return {}

    def get_tick_size(self, token_id):
        return self.cached_ticks.setdefault(token_id, self.clob_ticks[self.market_of[token_id]])

    def create_order(self, args, options):
        """Signs as the client does: never finer than the tick it has cached."""
        cached = self.get_tick_size(outcome(args))
        if float(options.tick_size) < float(cached):
            raise ValueError(f"invalid tick size ({options.tick_size}), "
                             f"minimum for the market is {cached}")
        return args

    def post_orders(self, batch, post_only):
        responses = []
        for item in batch:
            order, token_id = item.order, outcome(item.order)
            if token_id in self.rejected_tokens:
                responses.append({"success": False, "errorMsg": "post-only order crosses"})
                continue
            self.posted += 1
            order_id = f"o{self.posted}"
            self.resting[order_id] = {
                "id": order_id, "market": self.market_of[token_id],
                "asset_id": token_id, "side": order.side, "price": str(order.price),
                "original_size": str(order.size), "size_matched": "0",
                "expiration": str(order.expiration),
            }
            responses.append({"success": True, "orderID": order_id, "errorMsg": ""})
        return responses

    def rest_manual(self, order_id, token_id, side, price, size):
        """The user's own good-till-cancelled order resting on the account."""
        self.resting[order_id] = {
            "id": order_id, "market": self.market_of.get(token_id, "0xunmanaged"),
            "asset_id": token_id, "side": side, "price": str(price),
            "original_size": str(size), "size_matched": "0", "expiration": "0",
        }

    def recorded(self):
        return set(farm_db.farmer_orders(self.ui))

    def get_open_orders(self):
        return list(self.resting.values())

    def cancel_orders(self, order_ids):
        for order_id in order_ids:
            del self.resting[order_id]
        return {"canceled": list(order_ids), "not_canceled": {}}

    def posted_tokens(self):
        return [sorted(outcome(item.order) for item in c.args[0])
                for c in self.client.post_orders.call_args_list]

    def test_orders_expire_at_the_end_date_override_less_the_expiry_buffer(self):
        override = farm_db.stamp(self.end_date(30))
        self.ui.execute("UPDATE markets SET end_date_override = ? WHERE condition_id = ?",
                        (override, CID))
        self.ui.commit()
        self.started_farmer(client=self.client).cycle()
        expirations = {c.args[0].token_id: c.args[0].expiration
                       for c in self.client.create_order.call_args_list}
        cutoff = datetime.fromisoformat(override) - timedelta(days=7)
        listed_cutoff = datetime.fromisoformat(
            farm_db.find_market(self.ui, CID2)["end_date"]) - timedelta(days=7)
        self.assertEqual(expirations, {FAV: int(cutoff.timestamp()),
                                       LONG: int(cutoff.timestamp()),
                                       FAV2: int(listed_cutoff.timestamp()),
                                       LONG2: int(listed_cutoff.timestamp())})

    def test_one_cycle_posts_both_markets_places_in_one_batch(self):
        farmer = self.started_farmer(client=self.client)
        farmer.cycle()
        self.assertEqual(self.posted_tokens(), [sorted([FAV, LONG, FAV2, LONG2])])
        self.client.cancel_orders.assert_not_called()

    def test_a_restart_keeps_the_orders_resting_on_day_old_stored_histories(self):
        first = self.started_farmer(client=self.client)
        first.cycle()
        first.shutdown("test", cancel=False)
        resting = dict(self.resting)
        self.assertEqual(len(resting), 4)
        day_ago = datetime.now(timezone.utc) - timedelta(days=1)
        with self.ui:
            for cid, slots in self.query("SELECT condition_id, slots FROM farm_state"):
                slots = json.loads(slots)
                history = fill_cost.history_from_json(slots["FAV_BID"]["history"])
                slots["FAV_BID"]["history"] = fill_cost.history_to_json(
                    history._replace(read_at=day_ago))
                self.ui.execute("UPDATE farm_state SET slots = ? WHERE condition_id = ?",
                                (json.dumps(slots), cid))
        self.started_farmer(read_histories=False, client=self.client).cycle()
        self.client.cancel_orders.assert_not_called()
        self.assertEqual(self.resting, resting)

    def test_one_cycle_cancels_both_markets_orders_in_one_call(self):
        farmer = self.started_farmer(client=self.client)
        farmer.cycle()
        resting = set(self.resting)
        self.assertEqual(len(resting), 4)
        for cid in (CID, CID2):
            farm_db.set_paused(self.ui, cid, True)
        farmer.cycle()
        self.assertEqual([set(c.args[0]) for c in self.client.cancel_orders.call_args_list],
                         [resting])
        self.assertEqual(self.resting, {})

    def test_a_rejection_in_the_shared_batch_backs_off_only_its_markets_slot(self):
        self.rejected_tokens = {FAV2}
        farmer = self.started_farmer(client=self.client)
        farmer.cycle()
        self.assertEqual(self.client.post_orders.call_count, 1)
        self.assertEqual({cid: set(m.backoffs) for cid, m in farmer.markets.items()},
                         {CID: set(), CID2: {Slot.FAV_BID}})
        flagged = [(e["kind"], e["condition_id"], e["slot"]) for e in self.events()
                   if e["kind"] in ("REJECT", "BACKOFF")]
        self.assertEqual(flagged, [("REJECT", CID2, "FAV_BID"), ("BACKOFF", CID2, "FAV_BID")])

    def retried_after_cash_moves(self, dollars):
        """Whether CID2's favorite bid, rejected and backed off with $127 in
        the wallet, posts again one cycle later, inside its backoff, once the
        wallet holds `dollars`."""
        cash = {"usd": 127.0}
        self.client.get_balance_allowance.side_effect = lambda params: {
            "balance": str(int(cash["usd"] * 1e6) if params.token_id is None else 10**10)}
        self.rejected_tokens = {FAV2}
        farmer = self.started_farmer(client=self.client)
        farmer.cycle()
        self.rejected_tokens = set()
        cash["usd"] = dollars
        self.client.post_orders.reset_mock()
        farmer.cycle()
        return any(FAV2 in tokens for tokens in self.posted_tokens())

    def test_a_cash_rise_retries_a_backed_off_bid_at_once(self):
        self.assertTrue(self.retried_after_cash_moves(1600.0))

    def test_flat_cash_leaves_a_backed_off_bid_waiting(self):
        self.assertFalse(self.retried_after_cash_moves(127.0))

    def test_falling_cash_leaves_a_backed_off_bid_waiting(self):
        self.assertFalse(self.retried_after_cash_moves(100.0))

    def test_a_cycle_with_no_backed_off_slot_reads_no_cash(self):
        farmer = self.started_farmer(client=self.client)
        self.client.get_balance_allowance.reset_mock()
        farmer.cycle()
        farmer.cycle()
        self.assertEqual([c for c in self.client.get_balance_allowance.call_args_list
                          if c.args[0].token_id is None], [])

    def favorite_asks_with_balance(self, balance):
        """The sizes of the favorite asks a cycle rests when the data API says
        51.76 shares are held and the CLOB's balance read does `balance`."""
        farm_db.save_inventory(self.ui, [(CID, None, (0.0, 0.0))], None, NOW)
        reward_farmer.fetch_holdings.return_value = {FAV: (51.76, 0.95)}

        def balance_allowance(params):
            if params.token_id == FAV:
                return balance()
            return {"balance": "10000000000"}

        self.client.get_balance_allowance.side_effect = balance_allowance
        self.started_farmer(client=self.client).cycle()
        return [o["original_size"] for o in self.resting.values()
                if o["asset_id"] == FAV and o["side"] == "SELL"]

    def test_a_favorite_ask_is_sized_to_the_shares_the_clob_holds(self):
        # The data API books fills to the cent: it said 51.76 while the CLOB
        # held 51.757576, and rejected the 51.76 ask for want of balance.
        self.assertEqual(self.favorite_asks_with_balance(lambda: {"balance": "51757576"}),
                         ["51.75"])

    def test_a_failed_balance_read_rests_the_planned_ask(self):
        def down():
            raise httpx.ConnectError("down")

        self.assertEqual(self.favorite_asks_with_balance(down), ["51.76"])

    def test_a_v2_markets_orders_name_their_outcomes_by_position_id(self):
        self.infos.return_value = {CID: INFO, CID2: INFO2._replace(by_position=True)}
        self.started_farmer(client=self.client).cycle()
        named = {(c.args[0].token_id, c.args[0].position_id)
                 for c in self.client.create_order.call_args_list}
        self.assertEqual(named, {(FAV, None), (LONG, None), (None, FAV2), (None, LONG2)})
        self.assertEqual(self.posted_tokens(), [sorted([FAV, LONG, FAV2, LONG2])])

    def test_a_v2_markets_ask_is_sized_to_its_v2_balance(self):
        self.infos.return_value = {CID: INFO, CID2: INFO2._replace(by_position=True)}
        farm_db.save_inventory(self.ui, [(CID, None, (0.0, 0.0)), (CID2, None, (0.0, 0.0))],
                               None, NOW)
        reward_farmer.fetch_holdings.return_value = {FAV: (51.76, 0.95), FAV2: (51.76, 0.95)}
        self.started_farmer(client=self.client).cycle()
        asked = {c.args[0].token_id: str(c.args[0].asset_type)
                 for c in self.client.get_balance_allowance.call_args_list
                 if c.args[0].token_id}
        self.assertEqual(asked, {FAV: "CONDITIONAL", FAV2: "CONDITIONAL-V2"})

    def test_a_failed_batch_alerts_each_market_in_it_with_its_own_count(self):
        self.client.post_orders.side_effect = httpx.ConnectError("down")
        farmer = self.started_farmer(client=self.client)
        farmer.cycle()
        alerts = [(e["condition_id"], e["message"]) for e in self.events() if e["kind"] == "ALERT"]
        self.assertEqual(alerts, [(CID, "post of 2 orders failed on test-market: down"),
                                  (CID2, "post of 2 orders failed on other-market: down")])

    def test_histories_are_wanted_of_the_quoting_markets_first(self):
        farmer = self.started_farmer(client=self.client)
        farmer.cycle()
        self.assertEqual(list(farmer.histories.wanted), [CID, CID2])
        farm_db.set_paused(self.ui, CID, True)
        farmer.cycle()
        farmer.cycle()
        self.assertEqual(list(farmer.histories.wanted), [CID2, CID])

    def test_a_cycle_lists_every_open_order_once_and_holds_each_markets_orders(self):
        farmer = self.started_farmer(client=self.client)
        farmer.cycle()
        resting = dict(self.resting)
        self.client.reset_mock()
        farmer.cycle()
        self.client.get_open_orders.assert_called_once_with()
        self.client.cancel_orders.assert_not_called()
        self.client.post_orders.assert_not_called()
        self.assertEqual(self.resting, resting)

    def test_an_order_on_an_unmanaged_token_is_left_alone(self):
        self.resting["foreign"] = {
            "id": "foreign", "market": CID, "asset_id": "foreign-token", "side": "BUY",
            "price": "0.5", "original_size": "10", "size_matched": "0",
        }
        farmer = self.started_farmer(client=self.client)
        farmer.cycle()
        farmer.cycle()
        self.assertEqual(self.posted_tokens(), [sorted([FAV, LONG, FAV2, LONG2])])
        self.client.cancel_orders.assert_not_called()
        self.assertIn("foreign", self.resting)
        self.assertEqual({cid: sorted(o.token_id for o in m.orders)
                          for cid, m in farmer.markets.items()},
                         {CID: sorted([FAV, LONG]), CID2: sorted([FAV2, LONG2])})

    def test_a_failed_listing_plans_no_market_until_it_reads_again(self):
        farmer = self.started_farmer(client=self.client)
        farmer.cycle()
        gone = next(i for i, e in self.resting.items() if e["asset_id"] == FAV2)
        del self.resting[gone]
        self.client.reset_mock()
        self.client.get_open_orders.side_effect = httpx.ConnectError("down")
        farmer.cycle()
        self.assertIn(mock.call("Warning: open orders unavailable (down); planning no market"),
                      reward_farmer.log.call_args_list)
        self.client.post_orders.assert_not_called()
        self.client.cancel_orders.assert_not_called()
        self.client.get_open_orders.side_effect = self.get_open_orders
        farmer.cycle()
        self.assertEqual(self.posted_tokens(), [[FAV2]])
        self.client.cancel_orders.assert_not_called()
        self.read(farmer, later=UNLISTED_GRACE_S)
        self.assertNotIn(gone, self.recorded())
        self.assertEqual(self.recorded(), set(self.resting))

    def test_a_manual_order_on_a_managed_token_survives_the_cycle_and_a_pause(self):
        self.rest_manual("manual", FAV, "BUY", 0.985, 20.0)
        farmer = self.started_farmer(client=self.client)
        farmer.cycle()
        farmer.cycle()
        self.assertEqual(self.posted_tokens(), [sorted([FAV, LONG, FAV2, LONG2])])
        self.client.cancel_orders.assert_not_called()
        self.assertFalse(any(o.id == "manual" for m in farmer.markets.values() for o in m.orders))
        farmer_ids = set(self.resting) - {"manual"}
        for cid in (CID, CID2):
            farm_db.set_paused(self.ui, cid, True)
        farmer.cycle()
        self.assertEqual([set(c.args[0]) for c in self.client.cancel_orders.call_args_list],
                         [farmer_ids])
        self.assertEqual(list(self.resting), ["manual"])

    def priced_book(self, book):
        """farm_state's book_mid and FAV bid levels after one live cycle on book."""
        self.book = book
        farmer = self.started_farmer(client=self.client)
        farmer.cycle()
        farmer.shutdown("test", cancel=True)
        row, _ = self.farm_state()
        return row["book_mid"], json.loads(row["book"])["bids"]

    def test_a_manual_order_is_still_taken_out_of_the_priced_book(self):
        without_mid, _ = self.priced_book(FLOOR_BOOK)
        self.rest_manual("manual", FAV, "BUY", 0.99, 200.0)
        with_mid, bids = self.priced_book(FLOOR_BOOK._replace(bids=[(0.99, 200.0), (0.985, 1000.0)]))
        self.assertEqual(with_mid, without_mid)
        self.assertEqual(next(b["ours"] for b in bids if b["price"] == 0.99), 200.0)
        self.assertIn("manual", self.resting)

    def test_a_restart_holds_orders_whose_ids_were_never_saved(self):
        first = self.started_farmer(client=self.client)
        first.cycle()
        kept = dict(self.resting)
        first.shutdown("test", cancel=False)
        with self.ui:
            self.ui.execute("DELETE FROM farmer_orders")
        self.client.reset_mock()

        self.started_farmer(client=self.client).cycle()
        self.client.cancel_orders.assert_not_called()
        self.client.post_orders.assert_not_called()
        self.assertEqual(self.resting, kept)
        self.assertEqual(self.recorded(), set(kept))

    def test_an_order_whose_post_raised_is_held_at_the_next_cycle(self):
        def rests_then_raises(batch, post_only):
            self.client.post_orders.side_effect = self.post_orders
            self.post_orders(batch, post_only)
            raise httpx.ReadTimeout("timed out")

        self.client.post_orders.side_effect = rests_then_raises
        farmer = self.started_farmer(client=self.client)
        farmer.cycle()
        self.assertEqual(self.recorded(), set())
        farmer.cycle()
        self.assertEqual(self.client.post_orders.call_count, 1)
        self.client.cancel_orders.assert_not_called()
        self.assertEqual(len(self.resting), 4)
        self.assertEqual(self.recorded(), set(self.resting))

    def test_orders_stay_the_farmers_when_the_markets_expiry_moves(self):
        farmer = self.started_farmer(client=self.client)
        farmer.cycle()
        with self.ui:
            self.ui.execute("UPDATE markets SET end_date_override = ? WHERE condition_id = ?",
                            (farm_db.stamp(self.end_date(30)), CID))
        farmer.cycle()
        on_cid = [(e["asset_id"], e["side"]) for e in self.resting.values()
                  if e["market"] == CID]
        self.assertEqual(sorted(on_cid), sorted(set(on_cid)))
        self.client.cancel_orders.assert_not_called()
        self.assertEqual(self.client.post_orders.call_count, 1)

    def test_order_ids_are_on_record_before_the_flush(self):
        farmer = self.started_farmer(client=self.client)
        with mock.patch.object(farm_db, "publish", side_effect=sqlite3.OperationalError("locked")), \
                self.assertRaises(sqlite3.OperationalError):
            farmer.cycle()
        self.assertEqual(len(self.resting), 4)
        self.assertEqual(self.recorded(), set(self.resting))

    def test_rejected_and_unnamed_posts_are_not_recorded(self):
        def answers(batch, post_only):
            responses = self.post_orders(batch, post_only)
            rejected = responses[0]["orderID"]
            del self.resting[rejected]
            return [{"success": False, "orderID": rejected, "errorMsg": "not enough balance"},
                    {"success": True}, *responses[2:]]

        self.client.post_orders.side_effect = answers
        self.started_farmer(client=self.client).cycle()
        self.assertEqual(self.recorded(), set(list(self.resting)[1:]))

    def stopped_after_a_cycle(self):
        farmer = self.started_farmer(client=self.client)
        farmer.cycle()
        self.client.reset_mock()
        return farmer

    def test_stopping_lists_once_and_cancels_only_the_farmers_orders(self):
        farmer = self.stopped_after_a_cycle()
        farmer_ids = set(self.resting)
        self.resting["foreign"] = {"id": "foreign", "market": "0xunmanaged", "asset_id": "x"}
        self.rest_manual("manual", FAV, "BUY", 0.97, 20.0)
        farmer.shutdown("test", cancel=True)
        self.client.get_open_orders.assert_called_once_with()
        self.assertEqual([set(c.args[0]) for c in self.client.cancel_orders.call_args_list],
                         [farmer_ids])
        self.assertEqual(list(self.resting), ["foreign", "manual"])
        self.assertEqual(self.recorded(), farmer_ids)
        self.client.cancel_market_orders.assert_not_called()
        cancels = [(e["condition_id"], e["message"]) for e in self.events() if e["kind"] == "CANCEL"]
        self.assertEqual(cancels, [(CID, "Cancelled 2 orders on test-market"),
                                   (CID2, "Cancelled 2 orders on other-market")])

    def test_stopping_finds_orders_by_token_whatever_the_listing_calls_the_market(self):
        farmer = self.stopped_after_a_cycle()
        for entry in self.resting.values():
            entry["market"] = entry["market"].upper()
        farmer.shutdown("test", cancel=True)
        self.assertEqual(self.resting, {})
        self.client.cancel_market_orders.assert_not_called()

    def test_an_order_the_stop_could_not_cancel_alerts_on_its_market(self):
        farmer = self.stopped_after_a_cycle()
        stuck = next(i for i, e in self.resting.items() if e["market"] == CID2)
        self.client.cancel_orders.side_effect = None
        self.client.cancel_orders.return_value = {"not_canceled": {stuck: "matched"}}
        farmer.shutdown("test", cancel=True)
        flagged = [(e["kind"], e["condition_id"], e["message"]) for e in self.events()
                   if e["kind"] in ("CANCEL", "ALERT")]
        self.assertEqual(flagged, [
            ("CANCEL", CID, "Cancelled 2 orders on test-market"),
            ("CANCEL", CID2, "Cancelled 1 orders on other-market"),
            ("ALERT", CID2, f"Warning: cancelling {stuck} on other-market failed (matched)"),
        ])

    def test_a_failed_listing_on_stop_cancels_the_order_ids_on_record(self):
        farmer = self.stopped_after_a_cycle()
        farmer_ids = set(self.resting)
        self.rest_manual("manual", FAV, "BUY", 0.97, 20.0)
        self.client.get_open_orders.side_effect = httpx.ConnectError("down")
        farmer.shutdown("test", cancel=True)
        self.assertEqual([set(c.args[0]) for c in self.client.cancel_orders.call_args_list],
                         [farmer_ids])
        self.assertEqual(list(self.resting), ["manual"])
        self.client.cancel_market_orders.assert_not_called()
        cancels = [(e["condition_id"], e["message"]) for e in self.events() if e["kind"] == "CANCEL"]
        self.assertEqual(cancels, [(CID, "Cancelled 2 orders on test-market"),
                                   (CID2, "Cancelled 2 orders on other-market")])

    def test_a_failed_cancel_on_stop_is_retried_market_by_market_then_alerted(self):
        farmer = self.stopped_after_a_cycle()
        farmer_ids = set(self.resting)
        self.rest_manual("manual", FAV, "BUY", 0.97, 20.0)
        on_cid2 = {i for i, e in self.resting.items() if e["market"] == CID2}

        def cancel_orders(order_ids):
            if len(order_ids) > 2 or set(order_ids) == on_cid2:
                raise httpx.ConnectError("down")
            return self.cancel_orders(order_ids)

        self.client.cancel_orders.side_effect = cancel_orders
        farmer.shutdown("test", cancel=True)
        self.assertEqual(len(self.client.cancel_orders.call_args_list), 3)
        self.assertEqual(set(self.resting), on_cid2 | {"manual"})
        self.assertEqual(self.recorded(), farmer_ids)
        self.client.cancel_market_orders.assert_not_called()
        flagged = [(e["kind"], e["condition_id"], e["message"]) for e in self.events()
                   if e["kind"] in ("CANCEL", "ALERT")]
        self.assertEqual(flagged, [
            ("ALERT", CID2, "Warning: cancelling 2 orders on other-market failed (down); "
                            "they rest until they expire"),
            ("CANCEL", CID, "Cancelled 2 orders on test-market"),
        ])

    def market_info_fetches(self):
        return sorted(c.args[0] for c in self.client.get_clob_market_info.call_args_list)

    def test_a_new_markets_clob_info_is_read_once(self):
        farmer = self.started_farmer(client=self.client)
        self.assertEqual(self.market_info_fetches(), [CID, CID2])
        farmer.cycle()
        self.assertEqual(self.market_info_fetches(), [CID, CID2])

    def test_a_failed_clob_info_read_does_not_stop_the_cycle(self):
        self.client.get_clob_market_info.side_effect = httpx.ConnectError("down")
        farmer = self.started_farmer(client=self.client)
        farmer.cycle()
        warnings = [c.args[0] for c in reward_farmer.log.call_args_list
                    if c.args[0].startswith("Warning: market info")]
        self.assertEqual(sorted(warnings), ["Warning: market info for other-market unavailable (down)",
                                            "Warning: market info for test-market unavailable (down)"])
        self.assertEqual(self.posted_tokens(), [sorted([FAV, LONG, FAV2, LONG2])])

    def test_a_market_whose_tick_shrank_refreshes_the_clients_tick_before_signing(self):
        self.clob_ticks[CID] = "0.01"
        farmer = self.started_farmer(client=self.client)
        self.clob_ticks[CID] = "0.001"
        farmer.cycle()
        self.assertEqual(self.market_info_fetches(), [CID, CID, CID2])
        self.assertEqual({c.args[1].tick_size for c in self.client.create_order.call_args_list},
                         {"0.001"})
        self.assertEqual(self.posted_tokens(), [sorted([FAV, LONG, FAV2, LONG2])])

    def test_a_failed_tick_refresh_warns_and_the_other_market_still_posts(self):
        self.clob_ticks[CID] = "0.01"
        farmer = self.started_farmer(client=self.client)
        self.client.get_clob_market_info.side_effect = httpx.ConnectError("down")
        farmer.cycle()
        self.assertIn(mock.call("Warning: tick size of test-market unavailable (down)"),
                      reward_farmer.log.call_args_list)
        self.assertEqual(self.posted_tokens(), [sorted([FAV2, LONG2])])
        alerts = [(e["condition_id"], e["slot"]) for e in self.events() if e["kind"] == "ALERT"]
        self.assertEqual(alerts, [(CID, "FAV_BID"), (CID, "LONG_BID")])

    def run_live(self, *flags, stop):
        """run() live, calling stop() after the first cycle that leaves orders
        resting; self.at_stop is what rested then."""
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) > 500:
                raise RanAway
            self.at_stop = dict(self.resting)
            if self.resting:
                stop()

        args = build_parser().parse_args(["--db", self.path, "--interval", "0.01", "--live",
                                          *flags])
        with mock.patch.dict(os.environ, {"POLYMARKET_FUNDER_ADDRESS": "0xme"}), \
                mock.patch.object(reward_farmer.time, "sleep", sleep):
            reward_farmer.run(args, self.client)

    def stop_command(self, payload=None):
        def stop():
            if not self.query("SELECT 1 FROM commands"):
                farm_db.send_command(self.ui, CommandKind.STOP, NOW, payload)
        return stop

    def stop_event(self):
        event = next(e for e in self.events() if e["kind"] == "STOP")
        return event["message"], json.loads(event["data"])

    def interrupt(self):
        raise KeyboardInterrupt

    def test_a_stop_command_keeping_orders_leaves_them_resting(self):
        self.run_live(stop=self.stop_command({"keep_orders": True}))
        self.assertTrue(self.at_stop)
        self.assertEqual(self.resting, self.at_stop)
        self.client.cancel_market_orders.assert_not_called()
        command = self.query("SELECT * FROM commands")[0]
        self.assertEqual(command["result"], "stopping, keeping orders")
        self.assertEqual(self.stop_event(), (
            f"Stopped: stop command {command['id']}; orders left resting",
            {"reason": f"stop command {command['id']}", "orders_kept": True}))

    def test_a_plain_stop_command_still_cancels(self):
        self.run_live(stop=self.stop_command())
        self.assertTrue(self.at_stop)
        self.assertEqual(self.resting, {})
        self.assertEqual(self.stop_event()[1]["orders_kept"], False)

    def test_an_interrupt_under_keep_orders_leaves_them_resting(self):
        self.run_live("--keep-orders", stop=self.interrupt)
        self.assertTrue(self.at_stop)
        self.assertEqual(self.resting, self.at_stop)
        self.assertEqual(self.stop_event(), ("Stopped: interrupted; orders left resting",
                                             {"reason": "interrupted", "orders_kept": True}))

    def test_an_interrupt_without_keep_orders_cancels(self):
        self.run_live(stop=self.interrupt)
        self.assertTrue(self.at_stop)
        self.assertEqual(self.resting, {})

    def test_a_crash_under_keep_orders_still_cancels(self):
        def crash():
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            self.run_live("--keep-orders", stop=crash)
        self.assertTrue(self.at_stop)
        self.assertEqual(self.resting, {})

    def test_keeping_orders_under_the_heartbeat_alerts_that_it_will_cancel_them(self):
        self.args = build_parser().parse_args(["--db", self.path, "--heartbeat"])
        farmer = self.started_farmer(client=self.client)
        farmer.cycle()
        farm_db.send_command(self.ui, CommandKind.STOP, NOW, {"keep_orders": True})
        farmer.cycle()
        farmer.shutdown(farmer.stop_reason, cancel=not farmer.keep_orders)
        alerts = [e["message"] for e in self.events() if e["kind"] == "ALERT"]
        self.assertEqual(alerts, ["ALERT: keeping orders, but the heartbeat stops with the "
                                  "farmer and Polymarket cancels them within about 10s"])
        self.assertEqual(self.stop_event()[1]["orders_kept"], False)

    def test_a_restarted_farmer_holds_the_orders_the_last_run_kept(self):
        first = self.started_farmer(client=self.client)
        first.cycle()
        kept = dict(self.resting)
        self.assertEqual(len(kept), 4)
        first.shutdown("test", cancel=False)
        self.client.reset_mock()

        second = self.started_farmer(client=self.client)
        second.cycle()
        self.client.cancel_orders.assert_not_called()
        self.client.post_orders.assert_not_called()
        self.assertEqual(self.resting, kept)
        _, slots = self.farm_state()
        self.assertEqual({s["decision"] for s in slots.values() if s["order"]}, {"hold"})

    def test_a_restart_holds_the_kept_orders_before_reading_any_history(self):
        self.history.return_value = NO_SWEEPS._replace(read_at=datetime.now(timezone.utc))
        first = self.started_farmer(client=self.client)
        first.cycle()
        kept = dict(self.resting)
        self.assertEqual(len(kept), 4)
        first.shutdown("test", cancel=False)
        self.client.reset_mock()
        self.history.reset_mock()

        second = self.started_farmer(read_histories=False, client=self.client)
        second.cycle()
        self.history.assert_not_called()
        self.client.cancel_orders.assert_not_called()
        self.client.post_orders.assert_not_called()
        self.assertEqual(self.resting, kept)

    def test_a_farmer_sale_matched_before_the_holdings_held_still_is_out_of_the_ledger(self):
        farm_db.record_farmer_orders(self.ui, placed=[("0xearlier", CID)])
        farm_db.save_inventory(self.ui, [(CID, None, (200.0, 0.0))], None, NOW)
        self.hold(FAV, 300.0)
        farmer = self.started_farmer(client=self.client)
        farmer.cycle()
        sale = self.fill(self.order_id(FAV, "SELL"), 40.0, settled=False)
        sale["match_time"] = str(int(time.time()) - 30)
        self.read(farmer, later=60)
        self.hold(FAV, -40.0)
        for later in (90, 150, 300):
            self.read(farmer, later=later)
        self.assertIsNone(farm_db.find_market(self.ui, CID)["farm_fav"])
        self.read(farmer, later=90 + SEED_STILL_S)
        self.assertEqual(farm_db.find_market(self.ui, CID)["farm_fav"], 60.0)
        self.assertEqual(self.inventory(farmer), (60.0, 200.0))
        self.assertEqual(self.asked(), [])

    def test_a_farmer_fill_matched_while_the_holdings_held_still_counts_after_seeding(self):
        farm_db.record_farmer_orders(self.ui, placed=[("0xearlier", CID)])
        farmer = self.started_farmer(client=self.client)
        farmer.cycle()
        bid = self.order_id(FAV, "BUY")
        size = float(self.resting[bid]["original_size"])
        self.fill(bid, settled=False)["match_time"] = str(int(time.time()) + 250)
        self.read(farmer, later=SEED_STILL_S)
        self.assertEqual(farm_db.find_market(self.ui, CID)["farm_fav"], 0.0)
        self.hold(FAV, size)
        self.read(farmer, later=SEED_STILL_S + 60)
        self.assertEqual(self.inventory(farmer), (size, 0.0))

    def test_holdings_that_move_before_they_have_held_still_long_enough_start_again(self):
        farm_db.record_farmer_orders(self.ui, placed=[("0xearlier", CID)])
        self.hold(FAV, 100.0)
        farmer = self.started_farmer(client=self.client)
        farmer.cycle()
        self.read(farmer, later=200)
        self.hold(FAV, 10.0)
        self.read(farmer, later=250)
        self.read(farmer, later=SEED_STILL_S + 200)
        self.assertIsNone(farm_db.find_market(self.ui, CID)["farm_fav"])
        self.read(farmer, later=SEED_STILL_S + 250)
        row = farm_db.find_market(self.ui, CID)
        self.assertEqual((row["farm_fav"], row["baseline_fav"]), (0.0, 110.0))

    def test_a_ledger_saved_without_its_cursor_seeds_again(self):
        farm_db.save_inventory(self.ui, [(CID, (80.0, 0.0), (100.0, 0.0))], None, NOW)
        self.hold(FAV, 150.0)
        farmer = self.started_farmer(client=self.client)
        farmer.cycle()
        self.read(farmer)
        self.assertEqual(self.inventory(farmer), (50.0, 100.0))
        self.assertEqual(farm_db.find_market(self.ui, CID)["farm_fav"], 50.0)

    def test_a_market_with_no_farmer_order_yet_seeds_at_its_first_read(self):
        farmer = self.started_farmer(client=self.client)
        self.assertEqual(farm_db.find_market(self.ui, CID)["farm_fav"], 0.0)
        farmer.cycle()
        bid = self.order_id(FAV, "BUY")
        size = float(self.resting[bid]["original_size"])
        self.fill(bid)
        self.read(farmer, later=60)
        self.assertEqual(self.inventory(farmer), (size, 0.0))
        self.assertEqual(self.asked(), [CID])

    def test_on_farmer_trades_alone_a_buy_is_a_fill_when_the_positions_show_it(self):
        farmer = self.started_farmer(client=self.client)
        farmer.cycle()
        bid = self.order_id(FAV, "BUY")
        size = float(self.resting[bid]["original_size"])
        self.fill(bid, settled=False)
        farmer.cycle()
        self.read(farmer)
        self.assertEqual(self.inventory(farmer), (0.0, 0.0))
        self.assertEqual(self.fills(), [])
        self.hold(FAV, size)
        self.read(farmer)
        self.assertEqual(self.inventory(farmer), (size, 0.0))
        self.read(farmer)
        farmer.cycle()
        self.assertEqual(self.fills(), [("FAV_BID", size, 0.975)])
        self.assertEqual(self.resting[self.order_id(FAV, "SELL")]["original_size"], str(size))
        self.assertEqual([e for e in self.events() if e["kind"] == "MANUAL_FILL"], [])

    def test_a_farmer_sale_is_a_fill_at_the_positions_read_that_shows_it(self):
        farmer = self.farming(100.0)
        self.fill(self.order_id(FAV, "SELL"), 40.0, settled=False)
        self.read(farmer)
        self.assertEqual(self.inventory(farmer)[0], 100.0)
        self.assertEqual(self.fills(), [])
        self.hold(FAV, -40.0)
        self.read(farmer)
        self.assertEqual(self.inventory(farmer), (60.0, 0.0))
        self.assertEqual([(slot, size) for slot, size, _ in self.fills()], [("FAV_ASK", 40.0)])
        self.read(farmer)
        self.assertEqual(len(self.fills()), 1)

    def test_a_farmer_longshot_fill_still_pauses_the_naked_bid(self):
        farmer = self.started_farmer(client=self.client)
        farmer.cycle()
        farmer.cycle()
        self.read(farmer)
        bid = self.order_id(LONG, "BUY")
        size = float(self.resting[bid]["original_size"])
        self.fill(bid)
        self.read(farmer)
        farmer.cycle()
        self.assertEqual(self.fills(), [("LONG_BID", size, 0.001)])
        self.assertIsNotNone(self.farm_state()[0]["naked_paused_until"])
        alerts = [e["message"] for e in self.events() if e["kind"] == "ALERT"]
        self.assertEqual(len(alerts), 1)
        self.assertRegex(alerts[0], "^ALERT test-market: naked longshot fill; LONG_BID paused")

    def test_a_manual_buy_rests_no_exit_and_books_no_fill(self):
        farmer = self.started_farmer(client=self.client)
        farmer.cycle()
        self.manual_trade(FAV, "BUY", 200.0)
        self.read(farmer)
        self.assertEqual(self.inventory(farmer), (0.0, 200.0))
        farmer.cycle()
        self.assertNotIn((FAV, "SELL"), {(o["asset_id"], o["side"]) for o in self.resting.values()})
        self.assertEqual(self.fills(), [])
        self.assertEqual(farm_db.find_market(self.ui, CID)["baseline_fav"], 200.0)

    def test_a_manual_fill_is_logged_as_a_manual_fill(self):
        farmer = self.farming(0.0)
        self.manual_trade(FAV, "BUY", 200.0)
        self.read(farmer)
        self.read(farmer)
        farmer.cycle()
        logged = [(e["condition_id"], e["slot"], e["size"], e["price"], e["message"])
                  for e in self.events() if e["kind"] == "MANUAL_FILL"]
        self.assertEqual(logged, [(CID, "FAV_BID", 200.0, 0.97,
                                   "MANUAL_FILL test-market: you bought 200 favorite shares "
                                   "@ 97.0c; not farm inventory")])

    def test_a_fill_of_your_own_resting_order_is_yours(self):
        self.rest_manual("manual", FAV, "BUY", 0.97, 80.0)
        farmer = self.farming(0.0)
        self.fill("manual")
        self.read(farmer)
        self.assertEqual(self.inventory(farmer), (0.0, 80.0))
        self.assertEqual(self.fills(), [])
        logged = [json.loads(e["data"]) for e in self.events() if e["kind"] == "MANUAL_FILL"]
        self.assertEqual([(d["order_id"], d["taker"]) for d in logged], [("manual", False)])

    def test_a_manual_longshot_buy_does_not_pause_the_naked_bid(self):
        farmer = self.started_farmer(client=self.client)
        farmer.cycle()
        bid = self.order_id(LONG, "BUY")
        self.manual_trade(LONG, "BUY", 300.0, price=0.02)
        self.read(farmer)
        farmer.cycle()
        self.assertIsNone(self.farm_state()[0]["naked_paused_until"])
        self.assertIn(bid, self.resting)
        self.assertEqual([e["message"] for e in self.events() if e["kind"] in ("ALERT", "FILL")],
                         [])

    def test_a_manual_sale_of_your_own_shares_leaves_the_farm_whole(self):
        farmer = self.farming(50.0, yours=100.0)
        self.manual_trade(FAV, "SELL", 60.0)
        self.read(farmer)
        self.assertEqual(self.inventory(farmer), (50.0, 40.0))
        self.assertEqual(self.fills(), [])

    def test_a_farmer_buy_counts_at_the_positions_read_that_shows_it_and_once(self):
        farmer = self.farming(0.0, yours=1000.0)
        bid = self.order_id(FAV, "BUY")
        size = float(self.resting[bid]["original_size"])
        self.fill(bid, settled=False)
        self.read(farmer)
        self.assertEqual(self.inventory(farmer), (0.0, 1000.0))
        self.assertEqual((self.fills(), self.asked()), ([], []))
        self.hold(FAV, size)
        self.read(farmer)
        self.assertEqual(self.inventory(farmer), (size, 1000.0))
        self.read(farmer)
        self.assertEqual(self.inventory(farmer), (size, 1000.0))
        self.assertEqual([(slot, shares) for slot, shares, _ in self.fills()],
                         [("FAV_BID", size)])

    def test_a_read_whose_holdings_the_ledgers_explain_asks_no_trades(self):
        farmer = self.farming(50.0, yours=100.0)
        self.manual_trade(FAV, "BUY", 30.0, settled=False)
        self.manual_trade(FAV2, "BUY", 30.0, settled=False)
        for minute in range(1, 4):
            self.read(farmer, later=60 * minute)
        self.assertEqual(self.asked(), [])
        self.assertEqual(self.inventory(farmer), (50.0, 100.0))

    def test_a_fill_counts_once_when_after_leaves_out_its_own_second(self):
        self.after_includes_its_second = False
        farmer = self.farming(0.0, yours=1000.0)
        bid = self.order_id(FAV, "BUY")
        size = float(self.resting[bid]["original_size"])
        self.fill(bid)
        self.read(farmer)
        self.read(farmer)
        self.assertEqual(self.inventory(farmer), (size, 1000.0))

    def test_a_restart_counts_each_fill_once(self):
        farmer = self.farming(0.0, yours=1000.0)
        bid = self.order_id(FAV, "BUY")
        size = float(self.resting[bid]["original_size"])
        self.fill(bid)
        self.read(farmer)
        self.assertEqual(self.inventory(farmer), (size, 1000.0))
        farmer.shutdown("test", cancel=False)
        again = self.started_farmer(client=self.client)
        self.assertEqual(self.inventory(again), (size, 1000.0))

    def test_a_fill_that_landed_as_the_farmer_stopped_is_counted_at_the_next_start(self):
        farmer = self.farming(0.0, yours=1000.0)
        bid = self.order_id(FAV, "BUY")
        size = float(self.resting[bid]["original_size"])
        self.fill(bid)
        farmer.shutdown("test", cancel=True)
        again = self.started_farmer(client=self.client)
        self.assertEqual(self.inventory(again), (size, 1000.0))

    def test_a_failed_trades_read_keeps_quoting_and_catches_up_once(self):
        farmer = self.farming(0.0, yours=1000.0)
        bid = self.order_id(FAV, "BUY")
        size = float(self.resting[bid]["original_size"])
        self.client.get_trades.side_effect = httpx.ConnectError("down")
        self.fill(bid)
        self.read(farmer)
        self.assertEqual(self.inventory(farmer), (0.0, round(1000.0 + size, 6)))
        self.assertEqual(self.farm_state()[0]["phase"], "QUOTING")
        self.assertEqual(float(self.resting[self.order_id(FAV, "BUY")]["original_size"]), size)
        self.assertIn(mock.call("Warning: test-market: trades unavailable (down); a rise in its "
                                "holdings is yours until its trades read"),
                      reward_farmer.log.call_args_list)
        self.client.get_trades.side_effect = self.get_trades
        self.read(farmer)
        self.read(farmer)
        self.assertEqual(self.inventory(farmer), (size, 1000.0))
        self.assertEqual([(slot, shares) for slot, shares, _ in self.fills()],
                         [("FAV_BID", size)])

    def test_a_market_whose_trades_answer_500_is_the_only_one_left_unsynced(self):
        farmer = self.farming(0.0, yours=1000.0)
        bids = [self.order_id(FAV, "BUY"), self.order_id(FAV2, "BUY")]
        size, size2 = (float(self.resting[bid]["original_size"]) for bid in bids)
        self.trades_down.add(CID)
        for bid in bids:
            self.fill(bid)["status"] = "CONFIRMED"
        self.read(farmer, later=60)
        self.assertEqual(self.asked(), [CID, CID2])
        self.assertEqual(self.inventory(farmer), (0.0, round(1000.0 + size, 6)))
        self.assertEqual(self.inventory(farmer, CID2), (size2, 0.0))
        self.trades_down.clear()
        self.read(farmer, later=120)
        self.assertEqual(self.asked(), [CID])
        self.assertEqual(self.inventory(farmer), (size, 1000.0))
        self.assertEqual(self.inventory(farmer, CID2), (size2, 0.0))
        self.assertEqual([(e["condition_id"], e["size"]) for e in self.events()
                          if e["kind"] == "FILL"], [(CID2, size2), (CID, size)])

    def test_a_restart_asks_a_market_whose_holdings_moved_while_down_from_its_cursor(self):
        farmer = self.farming(0.0, yours=1000.0)
        bid = self.order_id(FAV, "BUY")
        size = float(self.resting[bid]["original_size"])
        farmer.shutdown("test", cancel=False)
        saved = farm_db.load_fill_cursors(self.ui)[CID]
        self.fill(bid)
        again = self.started_farmer(client=self.client)
        self.assertEqual(self.asked(), [CID])
        self.assertEqual(self.asks[-1].after, saved.after)
        self.assertEqual(self.inventory(again), (size, 1000.0))

    def test_trades_past_the_cap_wait_a_read_unsynced_and_are_asked_at_the_next(self):
        third, (fourth, fav4) = (self.approve_another(n) for n in (3, 4))
        farmer = self.farming(0.0)
        bid = self.order_id(fav4, "BUY")
        size = float(self.resting[bid]["original_size"])
        for fav in (FAV, FAV2, third[1]):
            self.manual_trade(fav, "BUY", 10.0)["status"] = "CONFIRMED"
        self.fill(bid)["status"] = "CONFIRMED"
        self.read(farmer, later=60)
        self.assertEqual(self.asked(), [CID, CID2, third[0]])
        self.assertEqual(self.inventory(farmer, fourth), (0.0, size))
        self.read(farmer, later=120)
        self.assertEqual(self.asked(), [fourth])
        self.assertEqual(self.inventory(farmer, fourth), (size, 0.0))
        self.assertEqual(self.inventory(farmer), (0.0, 10.0))

    def alerts(self, farmer):
        farmer.cycle()
        return [e["message"] for e in self.events() if e["kind"] == "ALERT"]

    def test_an_unreadable_trade_moves_no_inventory_and_alerts_at_the_third_read(self):
        farmer = self.farming(100.0)
        self.list_trade(market=CID, trader_side="MAKER", maker_orders=[])
        self.hold(FAV, 50.0)
        self.read(farmer, later=60)
        self.read(farmer, later=120)
        self.assertEqual(self.inventory(farmer), (100.0, 50.0))
        self.assertEqual(self.alerts(farmer), [])
        self.read(farmer, later=180)
        self.assertEqual(self.alerts(farmer), [
            "ALERT test-market: no trades read in 3 asks (a trade cannot be read (trade t1: a "
            "MAKER trade with none of the account's maker orders)); until they read, no fill "
            "moves its farm inventory and a rise in its holdings is yours"])
        self.assertEqual(self.inventory(farmer), (100.0, 50.0))

    def test_trades_unread_for_long_alert_once_an_hour_and_their_return_is_logged(self):
        farmer = self.farming(100.0)
        self.client.get_trades.side_effect = httpx.ConnectError("down")
        self.hold(FAV, 10.0)
        for minute in range(1, 63):
            self.read(farmer, later=60 * minute)
        self.assertEqual(self.alerts(farmer), [
            "ALERT test-market: no trades read in 3 asks (trades unavailable (down)); until "
            "they read, no fill moves its farm inventory and a rise in its holdings is yours"])
        self.read(farmer, later=60 * 63)
        self.assertEqual(self.alerts(farmer)[1:], [
            "ALERT test-market: no trades read in 63 asks (trades unavailable (down)); until "
            "they read, no fill moves its farm inventory and a rise in its holdings is yours"])
        self.client.get_trades.side_effect = self.get_trades
        self.read(farmer, later=60 * 64)
        self.assertIn(mock.call("test-market: trades read again after 63 asks without them"),
                      reward_farmer.log.call_args_list)
        self.client.get_trades.side_effect = httpx.ConnectError("down")
        self.hold(FAV, 10.0)
        self.read(farmer, later=60 * 65)
        self.read(farmer, later=60 * 66)
        self.assertEqual(len(self.alerts(farmer)), 2)
        self.read(farmer, later=60 * 67)
        self.assertEqual(len(self.alerts(farmer)), 3)

    def test_farm_shares_you_sold_by_hand_leave_the_ledger_and_a_later_buy_stays_yours(self):
        farmer = self.farming(50.0, yours=100.0)
        self.manual_trade(FAV, "SELL", 100.0, settled=False, later=QUIET_S - 30)
        self.manual_trade(LONG, "BUY", 5.0, price=0.02, later=QUIET_S - 20)
        self.read(farmer, later=QUIET_S)
        self.assertEqual(self.inventory(farmer), (50.0, 100.0))
        self.hold(FAV, -100.0)
        self.manual_trade(FAV, "SELL", 30.0, later=QUIET_S + 30)
        self.read(farmer, later=QUIET_S + 60)
        self.read(farmer, later=QUIET_S + 75)
        self.assertEqual(self.inventory(farmer), (20.0, 0.0))
        self.assertEqual(farm_db.find_market(self.ui, CID)["farm_fav"], 20.0)
        self.assertIn(mock.call("test-market: the farm ledger was over the holdings with no buy "
                                "for 15 minutes; lowered fav 50 -> 20, long 0 -> 0"),
                      reward_farmer.log.call_args_list)
        self.manual_trade(FAV, "BUY", 60.0, later=QUIET_S + 90)
        self.read(farmer, later=QUIET_S + 120)
        self.assertEqual(self.inventory(farmer), (20.0, 60.0))
        self.read(farmer, later=2 * QUIET_S + 120)
        self.assertEqual(self.inventory(farmer), (20.0, 60.0))
        farmer.cycle()
        self.assertEqual([o["original_size"] for o in self.resting.values()
                          if (o["asset_id"], o["side"]) == (FAV, "SELL")], ["20.0"])
        self.assertEqual(farm_db.find_market(self.ui, CID)["farm_fav"], 20.0)

    def test_one_positions_read_without_the_token_lowers_no_ledger_and_two_low_reads_do(self):
        farmer = self.farming(50.0)
        holdings = reward_farmer.fetch_holdings.return_value
        self.read(farmer, later=QUIET_S)
        shown = holdings.pop(FAV)
        self.read(farmer, later=QUIET_S + 60)
        self.assertEqual(farm_db.find_market(self.ui, CID)["farm_fav"], 50.0)
        holdings[FAV] = shown
        self.read(farmer, later=QUIET_S + 120)
        self.assertEqual(self.inventory(farmer), (50.0, 0.0))
        self.assertEqual(farm_db.find_market(self.ui, CID)["farm_fav"], 50.0)
        holdings[FAV] = (20.0, 0.95)
        self.read(farmer, later=QUIET_S + 180)
        self.assertEqual(farm_db.find_market(self.ui, CID)["farm_fav"], 50.0)
        self.read(farmer, later=QUIET_S + 240)
        self.assertEqual(farm_db.find_market(self.ui, CID)["farm_fav"], 20.0)
        self.assertEqual(self.inventory(farmer), (20.0, 0.0))

    def test_after_a_start_no_ledger_is_lowered_until_a_quiet_period_has_passed(self):
        farmer = self.farming(50.0)
        farmer.shutdown("test", cancel=False)
        self.hold(FAV, -30.0)
        again = self.started_farmer(client=self.client)
        self.read(again, later=QUIET_S - 60)
        self.assertEqual(farm_db.find_market(self.ui, CID)["farm_fav"], 50.0)
        self.read(again, later=QUIET_S)
        self.assertEqual(farm_db.find_market(self.ui, CID)["farm_fav"], 20.0)

    def test_a_filled_orders_id_stays_on_record_until_its_fill_is_counted_and_settled(self):
        farmer = self.farming(0.0)
        bid = self.order_id(FAV, "BUY")
        trade = self.fill(bid)
        farmer.cycle()
        self.assertIn(bid, self.recorded())
        self.client.get_trades.side_effect = httpx.ConnectError("down")
        self.read(farmer, later=UNLISTED_GRACE_S)
        self.assertIn(bid, self.recorded())
        self.client.get_trades.side_effect = self.get_trades
        self.read(farmer, later=UNLISTED_GRACE_S - 30)
        self.assertIn(bid, self.recorded())
        self.read(farmer, later=UNLISTED_GRACE_S)
        self.assertIn(bid, self.recorded())
        trade["status"] = "CONFIRMED"
        self.read(farmer, later=UNLISTED_GRACE_S)
        self.assertEqual(self.recorded(), set(self.resting))

    def test_a_counted_farmer_buy_that_fails_is_taken_back(self):
        farmer = self.farming(0.0, yours=1000.0)
        bid = self.order_id(FAV, "BUY")
        size = float(self.resting[bid]["original_size"])
        trade = self.fill(bid)
        farmer.cycle()
        self.read(farmer, later=60)
        self.assertEqual(self.inventory(farmer), (size, 1000.0))
        trade["status"] = "FAILED"
        self.hold(FAV, -size)
        self.read(farmer, later=120)
        self.assertEqual(self.inventory(farmer), (0.0, 1000.0))
        self.read(farmer, later=180)
        self.assertEqual(self.inventory(farmer), (0.0, 1000.0))
        self.assertIn(bid, self.recorded())
        self.read(farmer, later=UNLISTED_GRACE_S + 60)
        self.assertNotIn(bid, self.recorded())

    def test_the_next_start_forgets_the_ids_a_stop_left_on_record(self):
        farmer = self.stopped_after_a_cycle()
        stopped = set(self.resting)
        farmer.shutdown("test", cancel=True)
        self.assertEqual(self.recorded(), stopped)
        again = self.started_farmer(client=self.client)
        again.cycle()
        self.read(again, later=UNLISTED_GRACE_S)
        self.assertEqual(self.recorded(), set(self.resting))
        self.assertFalse(stopped & self.recorded())

    def test_a_read_that_fails_on_one_market_moves_no_ledger_and_the_next_counts_once(self):
        farmer = self.farming(0.0, yours=1000.0)
        bid = self.order_id(FAV, "BUY")
        size = float(self.resting[bid]["original_size"])
        self.fill(bid)
        ledgers = {cid: m.ledger for cid, m in farmer.markets.items()}
        cursors = farmer.cursors
        computed = []

        def fails_on_the_second_market(ledger, baseline, held, farm, fills, fm, *rest):
            computed.append(fm.condition_id)
            if fm.condition_id == CID2:
                raise RuntimeError("boom")
            return next_inventory(ledger, baseline, held, farm, fills, fm, *rest)

        with mock.patch.object(reward_farmer, "next_inventory", fails_on_the_second_market), \
                self.assertRaises(RuntimeError):
            self.read(farmer)
        self.assertEqual(computed, [CID, CID2])
        self.assertEqual({cid: m.ledger for cid, m in farmer.markets.items()}, ledgers)
        self.assertEqual(farmer.cursors, cursors)
        self.assertEqual(farm_db.load_fill_cursors(self.ui), cursors)
        self.read(farmer)
        self.read(farmer)
        self.assertEqual(self.inventory(farmer), (size, 1000.0))

    def test_a_failed_inventory_save_is_made_again_with_the_next_read(self):
        farmer = self.farming(0.0, yours=1000.0)
        bid = self.order_id(FAV, "BUY")
        size = float(self.resting[bid]["original_size"])
        self.fill(bid)
        with mock.patch.object(farm_db, "save_inventory",
                               side_effect=sqlite3.OperationalError("locked")):
            self.read(farmer, later=UNLISTED_GRACE_S)
        farmer.cycle()
        self.assertEqual(farm_db.find_market(self.ui, CID)["farm_fav"], 0.0)
        self.assertIn(bid, self.recorded())
        self.read(farmer)
        self.assertEqual(farm_db.find_market(self.ui, CID)["farm_fav"], size)
        farmer.shutdown("test", cancel=False)
        self.assertEqual(self.inventory(self.started_farmer(client=self.client)), (size, 1000.0))

    def test_a_market_approved_again_seeds_its_ledger_afresh(self):
        farmer = self.farming(100.0)
        self.assertEqual(farm_db.find_market(self.ui, CID)["farm_fav"], 100.0)
        farm_db.reject_market(self.ui, CID, "", None, NOW)
        farmer.cycle()
        self.assertEqual([e["condition_id"] for e in self.events() if e["kind"] == "RETIRE"],
                         [CID])
        self.assertIsNone(farm_db.find_market(self.ui, CID)["farm_fav"])
        self.assertEqual(set(farm_db.load_fill_cursors(self.ui)), {CID2})
        self.hold(FAV, 30.0)
        farm_db.approve_market(self.ui, CID, 0.995, 25.0, now=NOW)
        farmer.cycle()
        self.read(farmer, later=SEED_STILL_S)
        self.assertEqual(self.inventory(farmer), (130.0, 0.0))
        self.assertEqual(set(farm_db.load_fill_cursors(self.ui)), {CID, CID2})
        self.assertEqual(farm_db.find_market(self.ui, CID)["farm_fav"], 130.0)


class ParserTest(unittest.TestCase):
    def test_keep_orders_and_heartbeat_are_rejected_together(self):
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            build_parser().parse_args(["--keep-orders", "--heartbeat"])
        for flag in ("--keep-orders", "--heartbeat"):
            build_parser().parse_args([flag])

    def test_a_free_longshot_bid_costs_at_most_300_dollars_unless_told_otherwise(self):
        self.assertEqual(config_from(build_parser().parse_args([])).free_cap_usd, 300.0)
        self.assertEqual(config_from(build_parser().parse_args(["--free-cap", "50"]))
                         .free_cap_usd, 50.0)


if __name__ == "__main__":
    unittest.main()
