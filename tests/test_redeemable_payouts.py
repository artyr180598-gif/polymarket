from decimal import Decimal

from bot.engine import (
    TradingEngine,
    payouts_from_clob_market,
    payouts_from_gamma_market,
    winner_from_gamma_market,
)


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


def test_official_winner_falls_back_to_gamma_market_slug_lookup():
    import asyncio
    from types import SimpleNamespace

    market = {
        "closed": True,
        "umaResolutionStatus": "resolved",
        "outcomes": '["Up", "Down"]',
        "outcomePrices": '["1", "0"]',
    }
    calls = []

    async def fake_get_json(url, params=None):
        calls.append((url, params))
        if url.endswith("/markets"):
            return [market]
        return None

    engine = SimpleNamespace(
        _session=object(),
        _resolution_conflict=set(),
        _get_json=fake_get_json,
        _note=lambda *args, **kwargs: None,
    )
    window = SimpleNamespace(
        tokens={"Up": "up-token", "Down": "down-token"},
        condition_id="condition-id",
        slug="btc-updown-5m-1795957200",
    )

    winner = asyncio.run(TradingEngine._official_winner(engine, window))

    assert winner == "Up"
    assert any(
        url.endswith("/markets")
        and params == {"slug": window.slug, "closed": "true"}
        for url, params in calls
    )

    calls.clear()
    payouts = asyncio.run(TradingEngine._official_payouts(engine, window))

    assert payouts == {"Up": Decimal("1"), "Down": Decimal("0")}
    assert any(
        url.endswith("/markets")
        and params == {"slug": window.slug, "closed": "true"}
        for url, params in calls
    )


def test_gamma_accepts_verified_v2_resolution_status():
    market = {
        # V2's explicit resolved state is authoritative even if the legacy
        # closed flag has not been populated by the API yet.
        "closed": False,
        "resolutionStatus": "resolved",
        "outcomes": '["Up", "Down"]',
        "outcomePrices": '["1", "0"]',
    }
    known = {"Up", "Down"}
    assert winner_from_gamma_market(market, known) == "Up"
    assert payouts_from_gamma_market(market, known) == {
        "Up": Decimal("1"),
        "Down": Decimal("0"),
    }


def test_gamma_accepts_settled_uma_and_still_requires_closed_market():
    settled = {
        "closed": True,
        "umaResolutionStatus": "settled",
        "outcomes": '["Up", "Down"]',
        "outcomePrices": '["0", "1"]',
    }
    live_uma = {
        **settled,
        "closed": False,
        "resolutionStatus": "active",
    }
    known = {"Up", "Down"}
    assert winner_from_gamma_market(settled, known) == "Down"
    assert payouts_from_gamma_market(settled, known) == {
        "Up": Decimal("0"),
        "Down": Decimal("1"),
    }
    assert winner_from_gamma_market(live_uma, known) is None
    assert payouts_from_gamma_market(live_uma, known) is None
