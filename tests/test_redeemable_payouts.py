from decimal import Decimal

from bot.engine import payouts_from_clob_market, payouts_from_gamma_market


def test_gamma_accepts_verified_fifty_fifty_resolution():
    market = {
        "closed": True,
        "umaResolutionStatus": "resolved",
        "outcomes": '["Up", "Down"]',
        "outcomePrices": '["0.5", "0.5"]',
    }
    assert payouts_from_gamma_market(market, None) == {
        "Up": Decimal("0.5"),
        "Down": Decimal("0.5"),
    }


def test_gamma_rejects_live_or_incomplete_payouts():
    live = {
        "closed": False,
        "umaResolutionStatus": "resolved",
        "outcomes": '["Up", "Down"]',
        "outcomePrices": '["1", "0"]',
    }
    incomplete = {
        "closed": True,
        "umaResolutionStatus": "resolved",
        "outcomes": '["Up", "Down"]',
        "outcomePrices": '["0.7", "0.2"]',
    }
    assert payouts_from_gamma_market(live, None) is None
    assert payouts_from_gamma_market(incomplete, None) is None


def test_clob_accepts_fractional_payout_numerators():
    market = {
        "closed": True,
        "tokens": [
            {"outcome": "Up"},
            {"outcome": "Down"},
        ],
        "payout_numerators": [500000, 500000],
    }
    assert payouts_from_clob_market(market, None) == {
        "Up": Decimal("0.5"),
        "Down": Decimal("0.5"),
    }


def test_clob_rejects_unclosed_market_and_mismatched_outcomes():
    market = {
        "closed": False,
        "tokens": [{"outcome": "Up"}, {"outcome": "Down"}],
        "payout_numerators": [1000000, 0],
    }
    assert payouts_from_clob_market(market, None) is None
    assert payouts_from_clob_market(
        {**market, "closed": True}, {"Yes", "No"}
    ) is None
