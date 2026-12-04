"""PolyBot TWAP Hybrid — Engine + Dashboard + Telegram."""

from __future__ import annotations

import logging
import sys
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI

from bot.config import BotConfig
from bot.engine import TradingEngine
from bot.mode_switch import ModeSwitch
from bot.telegram_ctl import TelegramController
from bot.web import create_app

log = logging.getLogger("polybot")


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-5s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def main() -> None:
    setup_logging()
    cfg = BotConfig.from_env()
    engine = TradingEngine(cfg)
    # Second PAPER account: the market-making way the copied wallets trade.
    maker = (TradingEngine(cfg.maker_config())
             if cfg.maker_enabled and cfg.strategy == "copy_wallet" else None)
    if maker is None and cfg.strategy == "maker_ladder" and cfg.maker_twin:
        # Cautious twin: same strategy and markets, strictest paper fills.
        maker = TradingEngine(cfg.cautious_config())
    # Real-money account: only with LIVE_ENABLED + Deposit Wallet + Session
    # Key. It always starts STOPPED; only the owner switches it on (Telegram).
    live = TradingEngine(cfg.live_config()) if cfg.live_ready else None
    switch = ModeSwitch([engine, maker], live) if cfg.strategy == "maker_ladder" else ModeSwitch([], None)
    tg = TelegramController(engine, maker=maker, live=live, switch=switch)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        log.info(
            "Boot mode=%s bankroll=%s tg_token=%s tg_chat=%s",
            cfg.trading_mode,
            cfg.bankroll_usd,
            "yes" if cfg.telegram_bot_token else "NO",
            cfg.telegram_chat_id or "NO",
        )
        try:
            await engine.start()
        except Exception:
            log.exception("engine.start failed")
            raise
        if cfg.strategy == "maker_ladder" and not engine.manual_pause:
            # PAPER maker strategy: keep quoting after a redeploy unless an
            # operator paused it by hand (saved in its database).
            engine.resume()
        if maker is not None:
            try:
                await maker.start()
                # PAPER only: the maker account resumes unless someone paused
                # it by hand (that choice is saved in its own database).
                if not maker.manual_pause:
                    maker.resume()
            except Exception:
                log.exception("maker.start failed; copy account keeps running")
        if maker is not None and cfg.strategy == "maker_ladder":
            try:
                # Once: the cautious account gets the paper money the owner
                # added to the main account before the button did both.
                engine.align_twin_capital(maker)
            except Exception:
                log.exception("twin capital alignment failed")
        if live is not None:
            try:
                # Connects and checks the wallet; trading stays OFF.
                await live.start()
            except Exception:
                log.exception("live.start failed; paper accounts keep running")
        try:
            # After the accounts: holds paper trading while a real account
            # that was on before a restart settles what it bought.
            await switch.start()
        except Exception:
            log.exception("mode switch start failed")
        try:
            await tg.start()
        except Exception:
            log.exception("telegram.start failed")
        try:
            yield
        finally:
            # Real money first: if the platform cuts the shutdown short, the
            # real orders are already cancelled (the exchange would also
            # cancel them ~10 s after the heartbeat stops).
            await switch.stop()
            if live is not None:
                try:
                    await live.stop()
                except Exception:
                    log.exception("live.stop failed")
            try:
                await tg.stop()
            except Exception:
                pass
            try:
                await engine.stop()
            except Exception:
                pass
            if maker is not None:
                try:
                    await maker.stop()
                except Exception:
                    pass

    app = create_app(engine, lifespan=lifespan, maker=maker, live=live)

    port = int(cfg.dashboard_port)
    host = cfg.dashboard_host
    log.info("Listening on %s:%s", host, port)
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
