"""Main entry point for the WENPOLYMARKET copytrading bot — V2 Real-Time.

V2 Architecture:
    BlockchainListener (WebSocket Polygon)
        |→ detects OrderFilled events
        |→ checks if maker/taker is a watched wallet
        |→ calls monitor.check_single_wallet(wallet)
            |→ fetches positions for THAT wallet only
            |→ diffs against known state
            |→ emits TradeSignal to CopyTradeEngine

    MultiMasterMonitor (polling every 30s — safety net)
        |→ catches anything the blockchain listener missed
"""

import asyncio
import logging

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from telegram.ext import Application

from bot.config import settings
from bot.db.session import init_db
from bot.handlers.start import get_start_handler
from bot.handlers.settings import get_settings_handler
from bot.handlers.balance import get_balance_handlers
from bot.handlers.controls import get_control_handlers
from bot.handlers.admin import get_admin_handlers
from bot.handlers.bridge import get_bridge_handler, get_bridge_callbacks
from bot.handlers.deposit import get_deposit_handlers
from bot.handlers.menu import get_menu_handlers
from bot.handlers.withdraw import get_withdraw_handler
from bot.services.monitor import MultiMasterMonitor
from bot.services.polymarket import polymarket_client
from bot.services.copytrade import CopyTradeEngine
from bot.services.rate_limiter import init_rate_limiter
from bot.services.scheduler import (
    reset_daily_limits,
    cleanup_expired_otps,
    health_check,
    settle_trades,
    redeem_pending_positions,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


def build_application() -> Application:
    """Build and configure the Telegram bot application."""
    app = Application.builder().token(settings.telegram_token).build()

    app.add_handler(get_start_handler())
    app.add_handler(get_settings_handler())
    app.add_handler(get_bridge_handler())
    for handler in get_bridge_callbacks():
        app.add_handler(handler)
    app.add_handler(get_withdraw_handler())
    for handler in get_deposit_handlers():
        app.add_handler(handler)

    for handler in get_menu_handlers():
        app.add_handler(handler)
    for handler in get_balance_handlers():
        app.add_handler(handler)
    for handler in get_control_handlers():
        app.add_handler(handler)
    for handler in get_admin_handlers():
        app.add_handler(handler)

    return app


def setup_scheduler(monitor: MultiMasterMonitor, bot=None) -> AsyncIOScheduler:
    """Configure periodic background tasks."""
    scheduler = AsyncIOScheduler()

    scheduler.add_job(
        reset_daily_limits,
        "cron", hour=0, minute=0,
        id="reset_daily_limits",
    )

    scheduler.add_job(
        cleanup_expired_otps,
        "interval", minutes=10,
        id="cleanup_otps",
    )

    scheduler.add_job(
        health_check,
        "interval", minutes=5,
        id="health_check",
    )

    # Settle resolved trades (paper + live) every 2 minutes
    scheduler.add_job(
        lambda: settle_trades(bot=bot),
        "interval", minutes=2,
        id="settle_trades",
    )

    # Retry failed redemptions every 5 minutes
    scheduler.add_job(
        redeem_pending_positions,
        "interval", minutes=5,
        id="redeem_pending",
    )

    # Refresh watched wallets every 60s so new follows are picked up quickly
    scheduler.add_job(
        monitor.refresh_watched_wallets,
        "interval", seconds=60,
        id="refresh_watched_wallets",
    )

    return scheduler


async def main() -> None:
    """Initialize database and start the bot — V2 with real-time blockchain."""
    logger.info("Starting WENPOLYMARKET CopyTrading Bot V2 (Real-Time)...")

    await init_db()
    logger.info("Database initialized.")

    await init_rate_limiter(settings.redis_url)

    app = build_application()
    logger.info("Bot handlers registered.")

    engine = CopyTradeEngine(telegram_bot=app.bot)

    # ══════════════════════════════════════════════════════════
    # V2: Monitor with 3-layer detection
    # L1: CLOB WS (0 bloc), L2: Blockchain (1 bloc), L3: Polling (2s)
    # ══════════════════════════════════════════════════════════
    monitor = MultiMasterMonitor(
        poll_interval=settings.monitor_poll_interval,  # L3: 2s default
        on_signal=engine.handle_signal,
    )

    # ── L1: CLOB WebSocket — 0 BLOC (fastest) ──────────────
    from bot.services.clob_ws_monitor import ClobWsMonitor, RawWsEvent

    # Live subscription: when L4 detects a new token, subscribe immediately
    def on_new_token_detected(token_id: str):
        """Called by monitor when L4 finds a trade on an unknown token."""
        asyncio.create_task(_live_subscribe_token(token_id))

    async def _live_subscribe_token(token_id: str):
        """Immediately add a token to CLOB WS subscriptions."""
        try:
            current = clob_ws_monitor._subscribed_assets.copy()
            if token_id not in current:
                current.add(token_id)
                await clob_ws_monitor.update_subscriptions(current)
                logger.info(f"L1: live-subscribed to new token {token_id[:20]}...")
        except Exception as e:
            logger.debug(f"Live subscribe failed: {e}")

    monitor._on_new_token = on_new_token_detected

    async def handle_clob_ws_event(evt: RawWsEvent) -> None:
        """L1: CLOB trade detected → instantly check activity for all wallets.

        The CLOB WS tells us "a trade happened on token X" but not WHO.
        We immediately check the /activity endpoint for all watched wallets
        to see if one of our traders made this trade. ~200ms total.
        """
        if evt.type in ("last_trade_price", "trade"):
            token_id = evt.payload.get("asset_id") or evt.payload.get("asset") or ""
            if token_id:
                # Fire-and-forget: check activity for all wallets instantly
                asyncio.create_task(monitor.on_clob_trade(token_id))
                # Also trigger L4 activity check immediately (don't wait for 1s poll)
                for wallet in monitor.watched_wallets:
                    asyncio.create_task(monitor._check_wallet_activity(wallet))

    clob_ws_monitor = ClobWsMonitor(on_event=handle_clob_ws_event)

    # Sync CLOB WS subscriptions — smart pattern-based subscription
    async def sync_clob_ws_subscriptions():
        """Subscribe to tokens the trader is LIKELY to trade next.

        Strategy:
        1. Analyze recent activity → extract market slug patterns
           (e.g., "btc-updown-5m-1234" → pattern "btc-updown-5m")
        2. Generate upcoming market slugs from patterns
           (e.g., next 10 x 5-min slots)
        3. Fetch token_ids for those upcoming markets
        4. Subscribe to ALL of them on the CLOB WS

        Result: when the trader trades a BTC 5-min market we ALREADY
        have the token subscribed → ~200ms detection.
        """
        import re
        import time as _time

        try:
            token_ids: set[str] = set()
            slug_patterns: set[str] = set()

            # 0. Include tokens queued by _analyze_trader_markets (add-trader flow)
            import bot.services.monitor as monitor_mod
            if hasattr(monitor_mod, "_pending_subscriptions"):
                pending = monitor_mod._pending_subscriptions
                token_ids.update(pending)
                pending.clear()

            for wallet in monitor.watched_wallets:
                # 1. Tokens from current positions
                positions = await polymarket_client.get_positions_by_address(wallet)
                for p in positions:
                    if p.token_id:
                        token_ids.add(p.token_id)

                # 2. Analyze recent activity to find slug patterns
                activities = await polymarket_client.get_activity_by_address(
                    wallet, limit=50
                )
                for act in activities:
                    if act.token_id:
                        token_ids.add(act.token_id)
                    if act.slug:
                        # Extract pattern: "btc-updown-5m-1774174200" → "btc-updown-5m"
                        pattern = re.sub(r"-\d{8,}$", "", act.slug)
                        if pattern and pattern != act.slug:
                            slug_patterns.add(pattern)

            # 3. For each pattern, generate upcoming market slugs and fetch tokens
            if slug_patterns:
                logger.info(f"L1: detected trader patterns: {slug_patterns}")

                now = int(_time.time())
                http = await polymarket_client._get_http()

                for pattern in slug_patterns:
                    # Detect interval from pattern name
                    if "5m" in pattern:
                        interval = 300
                    elif "15m" in pattern:
                        interval = 900
                    elif "1h" in pattern:
                        interval = 3600
                    else:
                        interval = 300  # default 5min

                    current_slot = (now // interval) * interval

                    # Check upcoming slots (current + next 10)
                    for offset in range(-1, 12):
                        ts = current_slot + (offset * interval)
                        slug = f"{pattern}-{ts}"

                        try:
                            resp = await http.get(
                                f"https://gamma-api.polymarket.com/events",
                                params={"slug": slug},
                            )
                            if resp.status_code == 200:
                                events = resp.json()
                                for ev in events:
                                    for mkt in ev.get("markets", []):
                                        if mkt.get("active") and not mkt.get("closed"):
                                            tids_raw = mkt.get("clobTokenIds", "")
                                            # Parse JSON array string
                                            for tid in re.findall(r"\d{10,}", tids_raw):
                                                token_ids.add(tid)
                        except Exception:
                            continue

            if token_ids:
                await clob_ws_monitor.update_subscriptions(token_ids)
                logger.info(
                    f"L1 CLOB WS: subscribed to {len(token_ids)} tokens "
                    f"({len(slug_patterns)} pattern(s): {slug_patterns})"
                )
            else:
                logger.debug("L1: no tokens to subscribe to")
        except Exception as e:
            logger.warning(f"L1 CLOB WS subscription sync failed: {e}")

    # ── L2: Blockchain Listener — 1 BLOC ───────────────────
    # Watches OrderFilled events on-chain. Catches ALL trades from any wallet.
    # Uses free WSS (PublicNode) by default if no custom WSS configured.
    blockchain_listener = None
    wss_url = settings.polygon_wss_url or "wss://polygon-bor-rpc.publicnode.com"
    if settings.enable_l2_blockchain:
        from bot.services.blockchain_listener import (
            BlockchainListener,
            OrderFilledEvent,
        )

        async def on_blockchain_trade(wallet: str, event: OrderFilledEvent) -> None:
            """L2: Watched wallet traded on-chain → check positions."""
            logger.info(
                f"L2 Blockchain: wallet {wallet[:10]}... traded "
                f"in block {event.block_number}"
            )
            await monitor.check_single_wallet(wallet)

        blockchain_listener = BlockchainListener(
            wss_url=wss_url,
            on_trade_detected=on_blockchain_trade,
        )
        logger.info(f"L2 BlockchainListener configured (WSS: {wss_url[:50]}...)")
    else:
        logger.info(
            "L2 Blockchain disabled (ENABLE_L2_BLOCKCHAIN=false). "
            "Using L1 CLOB WS (fastest, free) + L3 Polling (safety net)."
        )

    scheduler = setup_scheduler(monitor, bot=app.bot)

    # SPEED: Pre-warm CLOB clients at startup + every 5 min
    scheduler.add_job(
        engine.pre_warm_clob_clients,
        "interval", minutes=5,
        id="pre_warm_clob_clients",
    )

    # Sync L1 subscriptions every 30s (new 5-min markets appear frequently)
    scheduler.add_job(
        sync_clob_ws_subscriptions,
        "interval", seconds=30,
        id="sync_clob_ws_subs",
    )

    # Sync L2 wallets every 60s
    if blockchain_listener:
        async def sync_blockchain_wallets():
            blockchain_listener.update_watched_wallets(
                set(monitor.watched_wallets)
            )

        scheduler.add_job(
            sync_blockchain_wallets,
            "interval", seconds=60,
            id="sync_blockchain_wallets",
        )

    scheduler.start()
    logger.info("Scheduler started.")

    await app.initialize()
    await app.start()
    await app.updater.start_polling()
    logger.info("Telegram bot polling started.")

    await monitor.start()
    n_wallets = len(monitor.watched_wallets)
    logger.info(f"L3 Polling monitor started ({n_wallets} wallet(s))")

    # SPEED: Pre-warm CLOB clients at startup (avoids 200-400ms per first trade)
    asyncio.create_task(engine.pre_warm_clob_clients())

    # Start L1: CLOB WebSocket (0 bloc)
    await clob_ws_monitor.start()
    asyncio.create_task(sync_clob_ws_subscriptions())  # initial sync
    logger.info("L1 CLOB WebSocket started (0 bloc detection)")

    # Start L2: Blockchain listener (1 bloc)
    if blockchain_listener:
        blockchain_listener.update_watched_wallets(set(monitor.watched_wallets))
        await blockchain_listener.start()
        logger.info("L2 BlockchainListener started (1 bloc detection)")

    # Start web dashboard (FastAPI) if enabled
    dashboard_server = None
    if settings.dashboard_enabled:
        import uvicorn
        from bot.web.app import app as dashboard_app

        config = uvicorn.Config(
            dashboard_app,
            host="0.0.0.0",
            port=settings.dashboard_port,
            log_level="warning",
        )
        dashboard_server = uvicorn.Server(config)
        asyncio.create_task(dashboard_server.serve())
        logger.info(f"Dashboard started on http://0.0.0.0:{settings.dashboard_port}")

    layers = ["L1 CLOB WS (0 bloc)"]
    if blockchain_listener:
        layers.append("L2 Blockchain (1 bloc)")
    layers.append("L3 Polling (2s)")
    logger.info(
        f"Bot V2 fully running — {' + '.join(layers)}. "
        "Press Ctrl+C to stop."
    )

    stop_event = asyncio.Event()
    try:
        await stop_event.wait()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        logger.info("Shutting down V2...")
        if dashboard_server:
            dashboard_server.should_exit = True
        scheduler.shutdown(wait=False)
        await clob_ws_monitor.stop()
        await monitor.stop()
        if blockchain_listener:
            await blockchain_listener.stop()
        from bot.services.polymarket import polymarket_client
        await polymarket_client.close()
        await app.updater.stop()
        await app.stop()
        await app.shutdown()
        logger.info("V2 Shutdown complete.")


if __name__ == "__main__":
    asyncio.run(main())
