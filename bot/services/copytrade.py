"""Copytrade engine — orchestrates the full trade copy flow.

Flow per signal:
1. Receive TradeSignal from MultiMasterMonitor (includes master_wallet)
2. Find all active followers who follow that specific master_wallet
3. For each matching follower:
   a. Check filters (categories, blacklist, expiry)
   b. Calculate trade size (sizing engine)
   c. Calculate and deduct platform fee (1%)
   d. Transfer fee on-chain to FEES_WALLET
   e. Execute trade on Polymarket via CLOB API
   f. Record trade + fee in database
   g. Send Telegram notification
"""

import asyncio
import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import settings
from bot.db.session import async_session
from bot.models.user import User
from bot.models.trade import Trade, TradeStatus, TradeSide
from bot.models.fee import FeeRecord
from bot.services.fees import calculate_fee, FeeResult, FeeCalculationError
from bot.services.sizing import calculate_trade_size, SizingError
from bot.services.crypto import decrypt_private_key
from bot.services.polymarket import polymarket_client
from bot.services.web3_client import polygon_client
from bot.services.monitor import TradeSignal
from bot.services.user_service import get_followers_of_wallet, get_or_create_settings

logger = logging.getLogger(__name__)


class CopyTradeEngine:
    """Main copytrade orchestrator — optimized for sub-second execution.

    Speed optimizations:
    - Pre-cached CLOB clients (avoid 200-400ms derive_api_creds per trade)
    - Parallel follower processing (all followers trade concurrently)
    - Fire-and-forget spread logging (don't block execution)
    - Parallel USDC + MATIC balance fetch
    - Portfolio value caching (30s TTL)
    - Pre-warmed follower list (kept in memory)
    """

    _PORTFOLIO_CACHE_TTL = 30  # seconds

    def __init__(self, telegram_bot=None):
        self._bot = telegram_bot
        self._master_portfolio_usdc: float = 10000.0
        # Cache master portfolio values (refreshed each signal)
        self._portfolio_cache: dict[str, tuple[float, float]] = {}  # wallet -> (value, timestamp)
        # Pre-warmed follower cache: master_wallet -> (followers, timestamp)
        self._follower_cache: dict[str, tuple[list, float]] = {}
        _FOLLOWER_CACHE_TTL = 10  # seconds — short TTL, just to avoid re-querying on burst signals

    async def handle_signal(self, signal: TradeSignal) -> None:
        """Process a trade signal — only for followers of signal.master_wallet.

        SPEED: Uses follower cache (10s TTL) to avoid DB query on burst signals.
        Fetches master portfolio in parallel with follower lookup.
        """
        t0 = time.monotonic()
        logger.info(
            f"Processing signal [{signal.detection_source}] "
            f"from {signal.master_wallet[:10]}...: "
            f"{signal.side} {signal.token_id[:12]}..."
        )

        # SPEED: Fetch followers + master portfolio IN PARALLEL
        followers_task = self._get_followers_cached(signal.master_wallet)
        portfolio_task = self._compute_master_portfolio(signal.master_wallet)
        followers, master_portfolio_usdc = await asyncio.gather(
            followers_task, portfolio_task
        )

        if not followers:
            logger.debug(
                f"No followers for wallet {signal.master_wallet[:10]}... — skipping"
            )
            return

        logger.info(
            f"{len(followers)} follower(s) for {signal.master_wallet[:10]}... "
            f"(lookup: {(time.monotonic()-t0)*1000:.0f}ms)"
        )

        # Allow a relatively high degree of parallelism for fast copying
        semaphore = asyncio.Semaphore(settings.max_concurrent_trades)

        async def process_with_limit(user: User):
            async with semaphore:
                await self._process_follower(user, signal, master_portfolio_usdc)

        tasks = [process_with_limit(f) for f in followers]
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _process_follower(
        self, user: User, signal: TradeSignal, master_portfolio_usdc: float
    ) -> None:
        """Process a trade signal for a single follower."""
        trade_id = f"ct-{uuid.uuid4().hex[:12]}"
        start_time = time.monotonic()
        tg_id = user.telegram_id

        try:
            async with async_session() as session:
                from bot.services.user_service import get_user_by_telegram_id
                user = await get_user_by_telegram_id(session, user.telegram_id)
                if not user:
                    logger.warning(f"User {tg_id} not found in DB — skipping")
                    return
                if not user.is_active:
                    logger.info(f"User {tg_id} is_active=False — skipping")
                    return
                if user.is_paused:
                    logger.info(f"User {tg_id} is_paused=True — skipping")
                    return
                if not user.encrypted_private_key:
                    logger.warning(f"User {tg_id} has no encrypted_private_key — skipping")
                    await self._notify_error(user, signal, "Clé privée non configurée. Réimportez votre wallet.")
                    return

                user_settings = await get_or_create_settings(session, user)

                # ══════════════════════════════════════════════
                # SAFETY GATE: triple-check before allowing live trades
                # ══════════════════════════════════════════════
                is_paper = user.paper_trading  # snapshot for entire flow

                if not is_paper:
                    # Check 1: live_mode_confirmed must be True
                    live_confirmed = getattr(user, "live_mode_confirmed", False)
                    if not live_confirmed:
                        logger.warning(
                            f"[{tg_id}] ⚠️ SAFETY: paper=False but "
                            f"live_mode_confirmed=False — forcing paper"
                        )
                        user.paper_trading = True
                        is_paper = True
                        await session.commit()

                    # Check 2: must have encrypted PK for live
                    if not is_paper and not user.encrypted_private_key:
                        logger.warning(
                            f"[{tg_id}] ⚠️ SAFETY: live mode but no PK — forcing paper"
                        )
                        user.paper_trading = True
                        is_paper = True
                        await session.commit()

                if not await self._passes_filters(user_settings, signal):
                    logger.info(f"User {tg_id}: signal filtered out by settings")
                    return

                if user_settings.copy_delay_seconds > 0:
                    logger.debug(f"User {tg_id}: delaying {user_settings.copy_delay_seconds}s")
                    await asyncio.sleep(user_settings.copy_delay_seconds)

                # ── Decrypt PK only for LIVE mode ──
                pk = None
                pk_addr = user.wallet_address or ""

                if not is_paper:
                    pk = decrypt_private_key(
                        user.encrypted_private_key,
                        settings.encryption_key,
                        user.uuid,
                    )
                    from eth_account import Account as _Acct
                    pk_addr = _Acct.from_key(pk).address
                    if pk_addr.lower() != (user.wallet_address or "").lower():
                        logger.warning(
                            f"[{tg_id}] PK/wallet mismatch (no auto-fix): "
                            f"db={user.wallet_address[:10]}... pk={pk_addr[:10]}... "
                            f"— using PK address for tx"
                        )

                # ── Fetch balances ──
                if is_paper:
                    onchain_balance = user.paper_balance
                    matic_balance = 1.0  # not needed for paper
                else:
                    usdc_task = polygon_client.get_usdc_balance(pk_addr)
                    matic_task = polygon_client.get_matic_balance(pk_addr)
                    onchain_balance, matic_balance = await asyncio.gather(
                        usdc_task, matic_task
                    )

                balance = onchain_balance

                # C1 FIX: Reject paper trade if insufficient balance (don't clamp to 0)
                if is_paper and balance <= 0:
                    await self._notify_error(
                        user, signal,
                        "Solde paper insuffisant (0 USDC). "
                        "Votre portefeuille paper est vide.",
                    )
                    return

                logger.info(
                    f"[{tg_id}] ✅ Checks passed — paper={is_paper}, "
                    f"balance={balance:.2f} USDC, matic={matic_balance:.4f}, "
                    f"sizing_mode={user_settings.sizing_mode}, "
                    f"fixed_amount={user_settings.fixed_amount}"
                )

                try:
                    gross_amount = calculate_trade_size(
                        user_settings,
                        master_amount_usdc=signal.size * signal.price,
                        master_portfolio_usdc=master_portfolio_usdc,
                        current_balance_usdc=balance,
                        market_price=signal.price,
                    )
                except SizingError as e:
                    logger.warning(f"[{tg_id}] ❌ Sizing error: {e}")
                    await self._notify_error(user, signal, f"Erreur de sizing : {e}")
                    return

                logger.info(f"[{tg_id}] 💰 Sized at {gross_amount:.2f} USDC")

                # C2 FIX: Atomic daily limit check with row-level lock
                if not is_paper:
                    from sqlalchemy import select, text as sa_text
                    locked_row = await session.execute(
                        select(User).where(User.id == user.id).with_for_update()
                    )
                    user = locked_row.scalar_one()
                    if user.daily_spent_usdc + gross_amount > user.daily_limit_usdc:
                        remaining = max(0, user.daily_limit_usdc - user.daily_spent_usdc)
                        await self._notify_error(
                            user,
                            signal,
                            f"Limite journalière atteinte ({user.daily_spent_usdc:.2f}/"
                            f"{user.daily_limit_usdc:.2f} USDC). "
                            f"Reste disponible : {remaining:.2f} USDC.",
                        )
                        return

                # ── SPEED: skip spread check for speed (market orders fill at best) ──
                # Spread check only logs a warning now instead of blocking
                if not is_paper and signal.side == "BUY":
                    # Fire-and-forget spread log (don't block execution)
                    asyncio.create_task(self._log_spread(signal.token_id, user.telegram_id))

                # For real trading: balance checks + one-time Polymarket approval
                if not is_paper:
                    if gross_amount > onchain_balance + 1e-6:
                        await self._notify_error(
                            user,
                            signal,
                            "Solde USDC insuffisant pour copier ce trade. "
                        "Déposez des fonds via le bouton « 💳 Déposer » du menu principal.",
                        )
                        return

                    if matic_balance < 0.01:
                        await self._notify_error(
                            user,
                            signal,
                            "Solde POL/MATIC trop faible pour payer les frais de gas "
                            "(min ~0.01). Déposez un peu de POL sur votre wallet.",
                        )
                        return

                    # One-time: approve USDC for Polymarket contracts
                    if not user.polymarket_approved:
                        approved = await polymarket_client.ensure_allowances(pk)
                        if not approved:
                            await self._notify_error(
                                user,
                                signal,
                                "Échec de l'approbation USDC pour Polymarket. "
                                "Vérifiez que vous avez assez de POL pour le gas.",
                            )
                            return
                        user.polymarket_approved = True
                        await session.commit()

                try:
                    fee_result = calculate_fee(gross_amount)
                except FeeCalculationError as e:
                    logger.error(f"Fee calculation error: {e}")
                    return

                if self._needs_confirmation(user_settings, gross_amount):
                    reason = (
                        "Confirmation manuelle activée"
                        if user_settings.manual_confirmation
                        else f"Trade de {gross_amount:.2f} USDC > seuil de {user_settings.confirmation_threshold_usdc:.2f} USDC"
                    )
                    logger.warning(
                        f"User {tg_id}: trade BLOQUÉ — {reason}"
                    )
                    await self._notify_error(
                        user,
                        signal,
                        f"⚠️ Trade bloqué : {reason}.\n"
                        "Désactivez la confirmation manuelle ou augmentez le seuil "
                        "dans « ⚙️ Paramètres ».",
                    )
                    return

                # ── Slippage check ──
                max_slip = getattr(user_settings, 'max_slippage_cents', 5.0)
                if max_slip and max_slip > 0 and signal.price > 0:
                    try:
                        current_price = await polymarket_client.get_price(
                            signal.token_id, signal.side
                        )
                        slip = abs(current_price - signal.price)
                        slip_limit = max_slip / 100.0
                        if slip > slip_limit:
                            logger.warning(
                                f"[{tg_id}] ⛔ Slippage too high: "
                                f"master={signal.price:.2f} current={current_price:.2f} "
                                f"diff={slip:.3f} > limit={slip_limit:.3f}"
                            )
                            await self._notify_error(
                                user, signal,
                                f"⛔ Trade bloqué — prix trop éloigné.\n"
                                f"Prix master : {signal.price:.2f}\n"
                                f"Prix actuel : {current_price:.2f}\n"
                                f"Écart : {slip*100:.1f}¢ > limite {max_slip:.0f}¢",
                            )
                            return
                        logger.debug(
                            f"[{tg_id}] Slippage OK: {slip*100:.1f}¢ <= {max_slip:.0f}¢"
                        )
                    except Exception as e:
                        logger.warning(f"[{tg_id}] Slippage check failed, proceeding: {e}")

                # ══════════════════════════════════════════════
                # SPEED PATH: Execute order FIRST, record DB AFTER
                # Order of ops: 1) CLOB order  2) fire-and-forget fee+DB+notif
                # ══════════════════════════════════════════════
                side = TradeSide.BUY if signal.side == "BUY" else TradeSide.SELL
                logger.info(f"[{tg_id}] 🚀 Executing {'PAPER' if is_paper else 'LIVE'} trade: {signal.side} {fee_result.net_amount:.2f} USDC on {signal.token_id[:12]}...")

                # ── Step 1: Execute the trade (BLOCKING — this is the critical path) ──
                order_id = None
                shares = 0.0
                trade_status = TradeStatus.FILLED

                if is_paper:
                    shares = fee_result.net_amount / signal.price if signal.price > 0 else 0
                    order_id = "paper_trade_simulated"
                    if signal.side == "BUY":
                        if fee_result.gross_amount > user.paper_balance + 1e-6:
                            await self._notify_error(
                                user, signal,
                                f"Solde paper insuffisant : {user.paper_balance:.2f} USDC "
                                f"disponible, {fee_result.gross_amount:.2f} USDC requis.",
                            )
                            return
                        user.paper_balance -= fee_result.gross_amount
                    else:
                        user.paper_balance += fee_result.net_amount
                else:
                    try:
                        order_result = await polymarket_client.place_market_order(
                            private_key=pk,
                            token_id=signal.token_id,
                            side=signal.side,
                            amount_usdc=fee_result.net_amount,
                        )

                        if order_result.success:
                            shares = order_result.filled_size
                            order_id = order_result.order_id
                        else:
                            # Record failure in DB synchronously (need the error)
                            trade = Trade(
                                trade_id=trade_id, user_id=user.id,
                                market_id=signal.market_id, token_id=signal.token_id,
                                market_question=signal.market_question or signal.outcome,
                                master_wallet=signal.master_wallet, side=side,
                                price=signal.price,
                                gross_amount_usdc=fee_result.gross_amount,
                                fee_amount_usdc=fee_result.fee_amount,
                                net_amount_usdc=fee_result.net_amount,
                                status=TradeStatus.FAILED,
                                error_message=order_result.error,
                                is_paper=is_paper,
                                detection_source=signal.detection_source,
                            )
                            session.add(trade)
                            await session.commit()
                            await self._notify_error(user, signal, order_result.error)
                            return

                    except Exception as e:
                        trade = Trade(
                            trade_id=trade_id, user_id=user.id,
                            market_id=signal.market_id, token_id=signal.token_id,
                            market_question=signal.market_question or signal.outcome,
                            master_wallet=signal.master_wallet, side=side,
                            price=signal.price,
                            gross_amount_usdc=fee_result.gross_amount,
                            fee_amount_usdc=fee_result.fee_amount,
                            net_amount_usdc=fee_result.net_amount,
                            status=TradeStatus.FAILED,
                            error_message=str(e),
                            is_paper=is_paper,
                            detection_source=signal.detection_source,
                        )
                        session.add(trade)
                        await session.commit()
                        await self._notify_error(user, signal, str(e))
                        return

                # ── Trade succeeded! Measure elapsed BEFORE any DB/notification work ──
                elapsed = time.monotonic() - start_time
                logger.info(
                    f"[{tg_id}] ✅ Order placed in {elapsed*1000:.0f}ms — "
                    f"now firing background DB+fee+notification"
                )

                # ── Step 2: FIRE-AND-FORGET everything else (DB record, fee, notification) ──
                # Capture all values needed by background task
                _user_id = user.id
                _tg_id = tg_id
                _paper_balance = user.paper_balance if is_paper else None
                _daily_spent = (user.daily_spent_usdc + fee_result.gross_amount) if not is_paper else None
                _pk_copy = pk
                _pk_addr_copy = pk_addr

                # Gas mode for fee transfer
                from bot.models.settings import GasMode, GAS_PRIORITY_FEES
                user_gas_mode = getattr(user_settings, "gas_mode", GasMode.FAST)
                pf_gwei = GAS_PRIORITY_FEES.get(user_gas_mode, 30)

                MIN_FEE_USDC = 0.05  # Below this, gas > fee on Polygon

                async def _background_finalize():
                    """Background: save trade to DB, collect fee, send notification."""
                    try:
                        async with async_session() as bg_session:
                            # Re-fetch user to update balances
                            from bot.services.user_service import get_user_by_telegram_id
                            bg_user = await get_user_by_telegram_id(bg_session, _tg_id)

                            # Create trade record
                            trade = Trade(
                                trade_id=trade_id,
                                user_id=_user_id,
                                market_id=signal.market_id,
                                token_id=signal.token_id,
                                market_question=signal.market_question or signal.outcome,
                                master_wallet=signal.master_wallet,
                                side=side,
                                price=signal.price,
                                gross_amount_usdc=fee_result.gross_amount,
                                fee_amount_usdc=fee_result.fee_amount,
                                net_amount_usdc=fee_result.net_amount,
                                status=trade_status,
                                shares=shares,
                                tx_hash=order_id,
                                is_paper=is_paper,
                                detection_source=signal.detection_source,
                                execution_time_ms=int(elapsed * 1000),
                                executed_at=datetime.utcnow(),
                            )
                            bg_session.add(trade)

                            # Update user balances
                            if bg_user:
                                if is_paper and _paper_balance is not None:
                                    bg_user.paper_balance = _paper_balance
                                if not is_paper and _daily_spent is not None:
                                    bg_user.daily_spent_usdc = _daily_spent

                            await bg_session.flush()  # get trade.id for fee record

                            # Fee handling
                            fee_tx_hash = None
                            if is_paper:
                                fee_tx_hash = "paper_fee_simulated"
                            elif (
                                settings.collect_fees_onchain
                                and settings.fees_wallet
                                and fee_result.fee_amount >= MIN_FEE_USDC
                            ):
                                try:
                                    transfer_result = await polygon_client.transfer_usdc(
                                        from_address=_pk_addr_copy,
                                        to_address=settings.fees_wallet,
                                        amount_usdc=fee_result.fee_amount,
                                        private_key=_pk_copy,
                                        priority_fee_gwei=pf_gwei,
                                    )
                                    if transfer_result.success:
                                        fee_tx_hash = transfer_result.tx_hash
                                        trade.fee_tx_hash = fee_tx_hash
                                        logger.info(
                                            f"[{_tg_id}] ✅ Fee collected: "
                                            f"{fee_result.fee_amount:.4f} USDC"
                                        )
                                    else:
                                        logger.error(
                                            f"[{_tg_id}] Fee transfer failed: "
                                            f"{transfer_result.error}"
                                        )
                                except Exception as e:
                                    logger.error(f"[{_tg_id}] Fee error: {e}")
                            elif fee_result.fee_amount < MIN_FEE_USDC:
                                logger.debug(
                                    f"[{_tg_id}] Skipping tiny fee: "
                                    f"{fee_result.fee_amount:.4f} USDC"
                                )

                            # Fee record
                            fee_record = FeeRecord(
                                user_id=_user_id,
                                trade_id=trade.id,
                                gross_amount=fee_result.gross_amount,
                                fee_rate=fee_result.fee_rate,
                                fee_amount=fee_result.fee_amount,
                                net_amount=fee_result.net_amount,
                                fees_wallet=fee_result.fees_wallet,
                                tx_hash=fee_tx_hash,
                                confirmed_on_chain=bool(
                                    fee_tx_hash and fee_tx_hash != "paper_fee_simulated"
                                ),
                                is_paper=is_paper,
                            )
                            bg_session.add(fee_record)
                            await bg_session.commit()

                        # Send notification (outside DB session)
                        await self._notify_success(
                            user, trade, fee_result, elapsed, signal
                        )

                    except Exception as e:
                        logger.error(
                            f"[{_tg_id}] Background finalize error: {e}",
                            exc_info=True,
                        )

                asyncio.create_task(_background_finalize())

                # M3 FIX: Clear PK from memory (background has its own copy)
                pk = None

        except Exception as e:
            logger.error(
                f"❌ CRASH processing follower {tg_id}: {e}",
                exc_info=True,
            )
            # Try to notify user even on crash (user may be detached from session)
            try:
                if self._bot:
                    from bot.handlers.notifications import format_trade_error
                    text = format_trade_error(
                        market_question=signal.market_question or signal.outcome,
                        error_message=f"Erreur inattendue : {str(e)[:200]}",
                    )
                    await self._bot.send_message(
                        chat_id=tg_id, text=text, parse_mode="Markdown",
                    )
            except Exception:
                pass

    async def _passes_filters(self, user_settings, signal: TradeSignal) -> bool:
        """Check if a signal passes the user's filters (blacklist, categories, expiry,
        and per-trader category exclusions)."""
        # Market blacklist
        if user_settings.blacklisted_markets:
            if signal.market_id in user_settings.blacklisted_markets:
                return False

        # Check if we need market metadata for any filter
        has_global_cat_filter = bool(
            user_settings.categories and len(user_settings.categories) > 0
        )
        has_per_trader_filter = False
        trader_excluded = []
        if user_settings.trader_filters and signal.master_wallet:
            wallet_lower = signal.master_wallet.lower()
            tf = user_settings.trader_filters.get(wallet_lower, {})
            trader_excluded = tf.get("excluded_categories", [])
            if trader_excluded:
                has_per_trader_filter = True

        # Always fetch market metadata to check if market is still active
        needs_market_meta = True

        market = await polymarket_client.get_market_by_condition_id(signal.market_id)
        if not market:
            logger.warning(
                f"Could not fetch market metadata for {signal.market_id[:10]}..., "
                "skipping category/expiry filters."
            )
            return True

        # CRITICAL: Reject markets that have already ended
        if market.end_date:
            try:
                end_str = market.end_date
                if end_str.endswith("Z"):
                    end_str = end_str[:-1] + "+00:00"
                end_dt = datetime.fromisoformat(end_str)
                if end_dt.tzinfo is None:
                    end_dt = end_dt.replace(tzinfo=timezone.utc)
                now = datetime.now(timezone.utc)
                if end_dt <= now:
                    logger.warning(
                        f"⛔ Trade blocked: market already ended "
                        f"({market.end_date}) — {signal.market_question[:50]}"
                    )
                    return False
            except Exception as e:
                logger.debug(f"Could not parse end_date for expiry check: {e}")

        # Reject inactive markets
        if not market.active:
            logger.warning(
                f"⛔ Trade blocked: market inactive — {signal.market_question[:50]}"
            )
            return False

        # Global category filter (whitelist)
        if has_global_cat_filter:
            if not market.category or market.category not in user_settings.categories:
                return False

        # Per-trader category exclusion filter
        if has_per_trader_filter and trader_excluded:
            from bot.services.market_categories import categorize_market

            market_cat = categorize_market(
                title=signal.market_question or market.question or "",
                slug=market.slug or "",
                api_category=market.category or "",
            )
            # Check both exact tag ("Crypto/BTC") and top-level ("Crypto")
            if market_cat.tag in trader_excluded or market_cat.category in trader_excluded:
                logger.info(
                    f"Trade blocked by per-trader filter: "
                    f"{signal.master_wallet[:10]}... → {market_cat.tag} "
                    f"(excluded: {trader_excluded})"
                )
                return False

        # Max expiry filter
        if user_settings.max_expiry_days and market.end_date:
            try:
                end_str = market.end_date
                if end_str.endswith("Z"):
                    end_str = end_str[:-1] + "+00:00"
                end_dt = datetime.fromisoformat(end_str)
                if end_dt.tzinfo is None:
                    end_dt = end_dt.replace(tzinfo=timezone.utc)
                now = datetime.now(timezone.utc)
                delta_days = (end_dt - now).days
                if delta_days > user_settings.max_expiry_days:
                    return False
            except Exception as e:
                logger.warning(
                    f"Failed to parse market end_date '{market.end_date}' "
                    f"for {signal.market_id[:10]}...: {e}"
                )

        return True

    async def _get_followers_cached(self, master_wallet: str) -> list:
        """Get followers with short-lived cache (10s) to avoid DB hits on burst signals."""
        cached = self._follower_cache.get(master_wallet)
        if cached:
            followers, ts = cached
            if time.monotonic() - ts < 10:
                return followers

        async with async_session() as session:
            followers = await get_followers_of_wallet(session, master_wallet)

        self._follower_cache[master_wallet] = (followers, time.monotonic())
        return followers

    async def pre_warm_clob_clients(self) -> None:
        """Pre-warm CLOB clients for all active users to avoid 200-400ms derive_api_creds.

        Called at startup and periodically (every 5 min).
        """
        async with async_session() as session:
            from sqlalchemy import select
            from bot.models.user import User
            active_users = (await session.execute(
                select(User).where(
                    User.is_active.is_(True),
                    User.paper_trading.is_(False),
                    User.encrypted_private_key.isnot(None),
                )
            )).scalars().all()

        warmed = 0
        for user in active_users:
            try:
                pk = decrypt_private_key(
                    user.encrypted_private_key,
                    settings.encryption_key,
                    user.uuid,
                )
                polymarket_client.create_user_client(pk)  # caches internally
                warmed += 1
                del pk
            except Exception:
                pass  # skip users with invalid keys

        if warmed:
            logger.info(f"Pre-warmed {warmed} CLOB client(s) for live users")

    async def _compute_master_portfolio(self, master_wallet: str) -> float:
        """Estimate the master's portfolio value in USDC — cached for 30s."""
        cached = self._portfolio_cache.get(master_wallet)
        if cached:
            value, ts = cached
            if time.monotonic() - ts < 30:
                return value

        try:
            positions = await polymarket_client.get_positions_by_address(master_wallet)
            total = sum(p.size * p.current_price for p in positions)
            if total <= 0:
                total = self._master_portfolio_usdc
            self._portfolio_cache[master_wallet] = (total, time.monotonic())
            return total
        except Exception as e:
            logger.error(
                f"Failed to compute master portfolio for {master_wallet[:10]}...: {e}"
            )
            return self._master_portfolio_usdc

    async def _log_spread(self, token_id: str, tg_id: int) -> None:
        """Fire-and-forget spread logging — does NOT block trade execution."""
        try:
            spread = await self._check_spread(token_id)
            if spread is not None and spread > 0.05:
                logger.warning(
                    f"User {tg_id}: spread {spread:.1%} wide for "
                    f"{token_id[:12]}... (trade still executed)"
                )
        except Exception:
            pass  # Never block for spread logging

    async def _check_spread(self, token_id: str) -> Optional[float]:
        """Check the bid-ask spread for a token. Returns spread as a fraction (0.05 = 5%)."""
        try:
            book = await polymarket_client.get_order_book(token_id)
            bids = book.get("bids", [])
            asks = book.get("asks", [])
            if not bids or not asks:
                return None
            best_bid = float(bids[0].get("price", 0))
            best_ask = float(asks[0].get("price", 0))
            if best_bid <= 0 or best_ask <= 0:
                return None
            mid = (best_bid + best_ask) / 2
            return (best_ask - best_bid) / mid
        except Exception as e:
            logger.warning(f"Failed to check spread for {token_id[:12]}...: {e}")
            return None

    def _needs_confirmation(
        self, user_settings, amount: float
    ) -> bool:
        if user_settings.manual_confirmation:
            return True
        if amount > user_settings.confirmation_threshold_usdc:
            return True
        return False

    async def _notify_success(
        self,
        user: User,
        trade: Trade,
        fee_result: FeeResult,
        elapsed: float,
        signal: TradeSignal,
    ) -> None:
        """Send success notification via Telegram."""
        if not self._bot:
            return

        from bot.handlers.notifications import format_trade_notification
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup

        text = format_trade_notification(
            trade=trade,
            fee_result=fee_result,
            execution_time_s=elapsed,
            bridge_used=trade.bridge_used,
            master_pnl=signal.master_pnl_pct,
        )

        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("📊 Positions", callback_data="menu_positions"),
                InlineKeyboardButton("⚙️ Paramètres", callback_data="menu_settings"),
            ],
        ])

        try:
            import asyncio as _asyncio

            msg = await self._bot.send_message(
                chat_id=user.telegram_id,
                text=text,
                parse_mode="Markdown",
                reply_markup=keyboard,
            )

            # Auto-delete trade notification after 60 seconds
            async def _auto_del():
                await _asyncio.sleep(60)
                try:
                    await msg.delete()
                except Exception:
                    pass

            _asyncio.create_task(_auto_del())
        except Exception as e:
            logger.error(f"Failed to send notification to {user.telegram_id}: {e}")

    # Rate-limit: track last error notification per user to avoid spam
    _last_error_notify: dict[int, float] = {}
    _ERROR_COOLDOWN = 300  # 5 minutes between identical error types

    async def _notify_error(
        self,
        user: User,
        signal: TradeSignal,
        error: str,
    ) -> None:
        """Send error notification via Telegram (auto-deletes after 30s, rate-limited)."""
        if not self._bot:
            return

        import time as _time
        import asyncio as _asyncio

        # Rate-limit: max 1 error notification per 5 min per user
        now = _time.time()
        last = self._last_error_notify.get(user.telegram_id, 0)
        if now - last < self._ERROR_COOLDOWN:
            logger.debug(
                f"Skipping error notification for {user.telegram_id} "
                f"(cooldown {self._ERROR_COOLDOWN}s)"
            )
            return
        self._last_error_notify[user.telegram_id] = now

        from bot.handlers.notifications import format_trade_error

        text = format_trade_error(
            market_question=signal.market_question or signal.outcome,
            error_message=error,
        )

        try:
            msg = await self._bot.send_message(
                chat_id=user.telegram_id,
                text=text,
                parse_mode="Markdown",
            )

            # Auto-delete error notification after 30 seconds
            async def _auto_del():
                await _asyncio.sleep(30)
                try:
                    await msg.delete()
                except Exception:
                    pass

            _asyncio.create_task(_auto_del())
        except Exception as e:
            logger.error(f"Failed to send error notification: {e}")
