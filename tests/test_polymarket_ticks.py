import unittest
from datetime import datetime, timezone

from eth_account import Account
from eth_account.messages import encode_typed_data
from py_clob_client_v2.client import ClobClient
from py_clob_client_v2.clob_types import OrderArgsV2
from py_clob_client_v2.exceptions import PolyException
from py_clob_client_v2.order_utils import ExchangeOrderBuilderV2

from polymarket import exchange, ticks
from polymarket.orders import LimitOrder, Side
from polymarket.ticks import Terms

KEY = "0x" + "11" * 32
MARKET, V2_MARKET, NEG_RISK_MARKET = ("0x" + pair * 32 for pair in ("08", "0b", "0c"))
TOKEN, OTHER_TOKEN = "71" * 38, "72" * 38
V2_TOKEN, V2_OTHER_TOKEN = "81" * 38, "82" * 38
NEG_RISK_TOKEN, UNLISTED_TOKEN = "91" * 38, "99" * 38
# Each market's version, neg-risk flag and two tokens, as the CLOB lists them.
MARKETS = {MARKET: ("v1", False, (TOKEN, OTHER_TOKEN)),
           V2_MARKET: ("v2", False, (V2_TOKEN, V2_OTHER_TOKEN)),
           NEG_RISK_MARKET: ("v1", True, (NEG_RISK_TOKEN, "92" * 38))}
# The (verifyingContract, version) of each exchange's EIP-712 domain on Polygon.
EXCHANGE_V2 = ("0xE111180000d2663C0091e4f400237545B87B996B", "2")
NEG_RISK_EXCHANGE_V2 = ("0xe2222d279d744050d28e00520010520000310F59", "2")
EXCHANGE_V3 = ("0xe3333700cA9d93003F00f0F71f8515005F6c00Aa", "3")
EXPIRES = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)


class OfflineClob(ClobClient):
    def __init__(self, tick):
        super().__init__("https://clob.invalid", chain_id=137, key=KEY)
        self.tick = tick
        self.gets = []

    def _get(self, endpoint, headers=None, params=None):
        path = endpoint.removeprefix(self.host)
        self.gets.append(path)
        if path == "/tick-size":
            return {"minimum_tick_size": self.tick}
        if path == "/neg-risk":
            return {"neg_risk": False}
        if path == "/version":
            return {"version": 2}
        if path.startswith("/markets-by-token/"):
            token = path.removeprefix("/markets-by-token/")
            return next(({"condition_id": market} for market, (*_, tokens) in MARKETS.items()
                         if token in tokens), {})
        if path.startswith("/clob-markets/"):
            market = MARKETS.get(path.removeprefix("/clob-markets/"))
            if market is None:
                return {}
            version, neg_risk, (yes, no) = market
            return {"t": [{"t": yes, "o": "Yes"}, {"t": no, "o": "No"}],
                    "mts": self.tick, "nr": neg_risk, "fd": {}, "v": version}
        raise AssertionError(f"unexpected GET {path}")

    def _post(self, endpoint, headers=None, data=None):
        raise AssertionError(f"unexpected POST {endpoint}")


def bid(signed):
    return int(signed.makerAmount), int(signed.takerAmount)


def signed_for(signed, exchange):
    """Whether KEY's signature on this order holds under this exchange's domain."""
    contract, version = exchange
    typed = ExchangeOrderBuilderV2(contract, 137, None, domain_version=version
                                   ).build_order_typed_data(signed)
    signer = Account.recover_message(encode_typed_data(full_message=typed),
                                     signature=signed.signature)
    return signer == Account.from_key(KEY).address


def exchange_of(signed):
    return [name for name, exchange in (("v2", EXCHANGE_V2), ("neg-risk v2", NEG_RISK_EXCHANGE_V2),
                                        ("v3", EXCHANGE_V3)) if signed_for(signed, exchange)]


class RefreshTests(unittest.TestCase):
    def test_the_sdk_rounds_a_price_to_a_tick_it_remembers(self):
        clob = OfflineClob(tick=0.01)
        clob.get_tick_size(TOKEN)
        clob.tick = 0.001
        self.assertEqual(clob.get_tick_size(TOKEN), "0.01")
        signed = clob.create_order(OrderArgsV2(token_id=TOKEN, price=0.985, size=100, side="BUY"))
        self.assertEqual(bid(signed), (98_000_000, 100_000_000))

    def test_refresh_replaces_a_coarser_tick_the_client_remembered(self):
        clob = OfflineClob(tick=0.01)
        clob.get_tick_size(TOKEN)
        clob.tick = 0.001
        terms = ticks.refresh(clob, MARKET, TOKEN)
        self.assertEqual(terms, Terms(0.001, by_position=False))
        signed = ticks.sign(clob, TOKEN, Side.BUY, 0.985, 100, None, terms)
        self.assertEqual(bid(signed), (98_500_000, 100_000_000))

    def test_refresh_replaces_a_finer_tick_too(self):
        clob = OfflineClob(tick=0.001)
        clob.get_tick_size(TOKEN)
        clob.tick = 0.01
        self.assertEqual(ticks.refresh(clob, MARKET, TOKEN).tick, 0.01)

    def test_one_refresh_covers_both_tokens_and_signing_then_asks_for_no_tick(self):
        clob = OfflineClob(tick=0.001)
        terms = ticks.refresh(clob, MARKET, TOKEN)
        ticks.sign(clob, TOKEN, Side.BUY, 0.985, 100, None, terms)
        ticks.sign(clob, OTHER_TOKEN, Side.SELL, 0.015, 100, None, terms)
        self.assertEqual(clob.gets, [f"/clob-markets/{MARKET}", "/version"])

    def test_a_v2_market_is_signed_for_exchange_v3_and_a_v1_market_for_exchange_v2(self):
        clob = OfflineClob(tick=0.001)
        for market, token, exchange in ((V2_MARKET, V2_TOKEN, "v3"), (MARKET, TOKEN, "v2")):
            with self.subTest(market=market):
                terms = ticks.refresh(clob, market, token)
                signed = ticks.sign(clob, token, Side.BUY, 0.985, 100, None, terms)
                self.assertEqual(exchange_of(signed), [exchange])
                self.assertEqual(signed.tokenId, token)
                self.assertEqual(bid(signed), (98_500_000, 100_000_000))

    def test_signing_on_a_v2_market_sends_nothing_after_its_refresh(self):
        clob = OfflineClob(tick=0.001)
        terms = ticks.refresh(clob, V2_MARKET, V2_TOKEN)
        self.assertEqual(terms, Terms(0.001, by_position=True))
        ticks.sign(clob, V2_TOKEN, Side.BUY, 0.985, 100, None, terms)
        ticks.sign(clob, V2_OTHER_TOKEN, Side.SELL, 0.015, 100, None, terms)
        self.assertEqual(clob.gets, [f"/clob-markets/{V2_MARKET}"])

    def test_only_version_v2_names_its_outcomes_by_position_id(self):
        self.assertTrue(exchange.by_position("v2"))
        for version in ("v1", "v3", "", None, 2):
            with self.subTest(version=version):
                self.assertFalse(exchange.by_position(version))

    def test_an_outcome_goes_out_under_exactly_one_name(self):
        order = dict(price=0.5, size=10, side="BUY", expiration=0)
        by_position = exchange.order_args(TOKEN, True, **order)
        by_token = exchange.order_args(TOKEN, False, **order)
        self.assertEqual((by_position.token_id, by_position.position_id), (None, TOKEN))
        self.assertEqual((by_token.token_id, by_token.position_id), (TOKEN, None))

    def test_a_market_that_cannot_be_read_raises(self):
        with self.assertRaises(PolyException):
            ticks.refresh(OfflineClob(tick=0.01), "0x" + "09" * 32, TOKEN)


class SignTests(unittest.TestCase):
    def setUp(self):
        self.clob = OfflineClob(tick=0.01)
        self.terms = ticks.refresh(self.clob, MARKET, TOKEN)

    def sign(self, side, price, size, expiration=None, terms=None):
        return ticks.sign(self.clob, TOKEN, side, price, size, expiration, terms or self.terms)

    def test_an_order_is_signed_for_its_exact_price_and_size(self):
        signed = self.sign(Side.BUY, 0.07, 1849.49)
        self.assertEqual(bid(signed), (129_464_300, 1_849_490_000))
        self.assertEqual(signed.tokenId, TOKEN)

    def test_a_sell_gives_shares_for_dollars(self):
        signed = self.sign(Side.SELL, 0.93, 60)
        self.assertEqual((int(signed.makerAmount), int(signed.takerAmount)),
                         (60_000_000, 55_800_000))
        self.assertNotEqual(signed.side, self.sign(Side.BUY, 0.93, 60).side)

    def test_an_expiration_is_signed_in_unix_seconds_and_none_as_zero(self):
        self.assertEqual(self.sign(Side.BUY, 0.5, 10, EXPIRES).expiration,
                         str(int(EXPIRES.timestamp())))
        self.assertEqual(self.sign(Side.BUY, 0.5, 10, None).expiration, "0")

    def test_a_price_between_ticks_is_refused_and_never_rounded(self):
        with self.assertRaisesRegex(ticks.OffGrid, "0.985.*0.01"):
            self.sign(Side.BUY, 0.985, 100)

    def test_a_tick_finer_than_the_client_remembers_is_refused_and_never_rounded(self):
        with self.assertRaisesRegex(PolyException, "invalid tick size"):
            self.sign(Side.BUY, 0.985, 100, terms=self.terms._replace(tick=0.001))


class SignerTests(unittest.TestCase):
    def setUp(self):
        self.clob = OfflineClob(tick=0.01)
        self.signer = ticks.Signer(self.clob, lambda: EXPIRES)

    def order(self, expires_after_s=0, price=0.999, token=TOKEN):
        return LimitOrder(token, Side.BUY, price, 100, expires_after_s)

    def test_prewarm_reads_the_token_and_the_venue_once_and_sign_then_sends_nothing(self):
        self.signer.prewarm(TOKEN)
        self.signer.prewarm(TOKEN)
        read = [f"/markets-by-token/{TOKEN}", f"/clob-markets/{MARKET}", "/version"]
        self.assertEqual(self.clob.gets, read)
        signed = self.signer.sign(self.order(), "0.001")
        self.assertEqual(self.clob.gets, read, "sign reached the network")
        self.assertEqual(bid(signed), (99_900_000, 100_000_000))
        self.assertEqual(signed.tokenId, TOKEN)
        self.assertEqual(exchange_of(signed), ["v2"])

    def test_a_v2_markets_token_is_signed_for_exchange_v3_with_no_request(self):
        self.signer.prewarm(V2_TOKEN)
        read = list(self.clob.gets)
        self.assertEqual(read[:2], [f"/markets-by-token/{V2_TOKEN}", f"/clob-markets/{V2_MARKET}"])
        signed = self.signer.sign(self.order(token=V2_TOKEN), "0.001")
        self.assertEqual(self.clob.gets, read, "sign reached the network")
        self.assertEqual(exchange_of(signed), ["v3"])
        self.assertEqual(signed.tokenId, V2_TOKEN)
        self.assertEqual(bid(signed), (99_900_000, 100_000_000))

    def test_a_neg_risk_markets_token_is_signed_for_the_neg_risk_exchange(self):
        self.signer.prewarm(NEG_RISK_TOKEN)
        signed = self.signer.sign(self.order(token=NEG_RISK_TOKEN), "0.001")
        self.assertEqual(exchange_of(signed), ["neg-risk v2"])

    def test_a_token_the_clob_lists_no_market_for_fails_the_prewarm(self):
        with self.assertRaisesRegex(LookupError, UNLISTED_TOKEN):
            self.signer.prewarm(UNLISTED_TOKEN)
        with self.assertRaises(KeyError):
            self.signer.sign(self.order(token=UNLISTED_TOKEN), "0.001")

    def test_it_signs_at_the_target_tick_whatever_tick_the_client_remembers(self):
        self.clob.get_tick_size(TOKEN)
        self.signer.prewarm(TOKEN)
        self.assertEqual(bid(self.signer.sign(self.order(), "0.001")), (99_900_000, 100_000_000))
        self.assertEqual(bid(self.signer.sign(self.order(price=0.9999), "0.0001")),
                         (99_990_000, 100_000_000))
        self.assertEqual(bid(self.signer.sign(self.order(price=0.99), "0.01")),
                         (99_000_000, 100_000_000))

    def test_a_price_illegal_at_the_tick_is_refused_and_never_rounded(self):
        self.signer.prewarm(TOKEN)
        with self.assertRaises(PolyException):
            self.signer.sign(self.order(price=0.9995), "0.001")

    def test_a_token_that_was_not_prewarmed_cannot_be_signed(self):
        with self.assertRaises(KeyError):
            self.signer.sign(self.order(), "0.001")
        self.assertEqual(self.clob.gets, [])

    def test_an_expiration_is_the_clock_plus_the_orders_seconds_and_none_is_zero(self):
        self.signer.prewarm(TOKEN)
        self.assertEqual(self.signer.sign(self.order(3600), "0.001").expiration,
                         str(int(EXPIRES.timestamp()) + 3600))
        self.assertEqual(self.signer.sign(self.order(0), "0.001").expiration, "0")

    def test_a_venue_that_cannot_be_read_fails_the_prewarm(self):
        class Unreachable(OfflineClob):
            def _get(self, endpoint, headers=None, params=None):
                raise ConnectionError("timed out")

        with self.assertRaises(ConnectionError):
            ticks.Signer(Unreachable(tick=0.01), lambda: EXPIRES).prewarm(TOKEN)


class GridTests(unittest.TestCase):
    def test_a_multiple_of_the_tick_is_on_the_grid_whatever_the_float(self):
        for price, tick in ((0.985, 0.001), (0.07, 0.01), (0.57, 0.01), (0.999, 0.001),
                            (0.3, 0.1), (0.0015, 0.0001), (0.01, 0.01)):
            with self.subTest(price=price, tick=tick):
                self.assertTrue(ticks.on_grid(price, tick))

    def test_a_price_between_ticks_is_off_it(self):
        for price, tick in ((0.985, 0.01), (0.9995, 0.001), (0.25, 0.1)):
            with self.subTest(price=price, tick=tick):
                self.assertFalse(ticks.on_grid(price, tick))

    def test_a_tick_is_spelled_as_the_sdk_spells_it(self):
        self.assertEqual([ticks.text(tick) for tick in (0.1, 0.01, 0.001, 0.0001)],
                         ["0.1", "0.01", "0.001", "0.0001"])


if __name__ == "__main__":
    unittest.main()
