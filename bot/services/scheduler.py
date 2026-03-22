"""APScheduler tasks — periodic maintenance jobs."""

import logging
from datetime import datetime

from sqlalchemy import update, select

from bot.db.session import async_session
from bot.models.user import User
from bot.models.trade import Trade, TradeStatus, TradeSide
from bot.services.otp import otp_service

logger = logging.getLogger(__name__)


async def reset_daily_limits() -> None:
    """Reset all users' daily spend counters. Runs at midnight UTC."""
    async with async_session() as session:
        await session.execute(
            update(User).values(daily_spent_usdc=0.0)
        )
        await session.commit()

    logger.info("Daily spending limits reset for all users")


async def cleanup_expired_otps() -> None:
    """Remove expired OTP challenges. Runs every 10 minutes."""
    count = otp_service.cleanup_expired()
    if count > 0:
        logger.info(f"Cleaned up {count} expired OTP challenges")


async def settle_trades(bot=None) -> None:
    """Settle ALL trades (paper + live) whose markets have resolved.

    Runs every 2 minutes. For each unsettled FILLED BUY trade:
    - Check market resolution via Polymarket API
    - Calculate PNL: winner gets shares × $1, loser gets $0
    - Store market_outcome and settlement_pnl
    - Paper mode: update paper_balance
    - Live mode: auto-redeem winning positions on-chain
    - Notify user of result (auto-delete after 120s)
    """
    from bot.services.polymarket import polymarket_client

    try:
        async with async_session() as session:
            # Find unsettled trades + wrongly settled (recent, last 48h)
            from sqlalchemy import or_
            from datetime import timedelta
            cutoff = datetime.utcnow() - timedelta(hours=48)
            result = await session.execute(
                select(Trade).where(
                    Trade.status == TradeStatus.FILLED,
                    Trade.side == TradeSide.BUY,
                    or_(
                        Trade.is_settled == False,  # noqa: E712
                        # Re-check recent trades settled as total loss
                        # Old buggy fallback marked everything as LOSS
                        (Trade.is_settled == True) &  # noqa: E712
                        (Trade.settlement_pnl != None) &  # noqa: E711
                        (Trade.settlement_pnl < -0.01) &
                        (Trade.created_at >= cutoff),
                    ),
                )
            )
            unsettled = list(result.scalars().all())

            if not unsettled:
                return

            # Group by market_id to avoid duplicate API calls
            by_market: dict[str, list[Trade]] = {}
            for trade in unsettled:
                by_market.setdefault(trade.market_id, []).append(trade)

            re_check = [t for t in unsettled if t.is_settled]
            new_check = [t for t in unsettled if not t.is_settled]
            logger.info(
                f"Settlement: {len(new_check)} new + {len(re_check)} re-check "
                f"across {len(by_market)} market(s)"
            )

            settled_count = 0
            redeemed_count = 0
            checked_count = 0
            for market_id, trades in by_market.items():
                try:
                    resolution = await polymarket_client.check_market_resolution(market_id)
                except Exception as e:
                    logger.warning(f"Failed to check resolution for {market_id[:16]}...: {e}")
                    continue
                checked_count += 1

                # Fallback: if Gamma API doesn't find resolution, check token prices
                # For short-lived markets (5min), Gamma may not return data
                if resolution is None:
                    resolution = await _check_resolution_by_price(
                        polymarket_client, trades
                    )
                if resolution is None:
                    continue  # Market still open

                winning_token = resolution.get("winning_token_id", "")
                winning_outcome = resolution.get("winning_outcome", "")

                for trade in trades:
                    shares = trade.shares or (
                        trade.net_amount_usdc / trade.price
                        if trade.price > 0 else 0
                    )
                    invested = trade.net_amount_usdc

                    won = trade.token_id == winning_token
                    if won:
                        payout = shares * 1.0
                        pnl = payout - invested
                    else:
                        payout = 0.0
                        pnl = -invested

                    # If re-settling a wrongly settled trade, correct paper balance
                    old_pnl = trade.settlement_pnl if trade.is_settled else None
                    was_already_settled = trade.is_settled

                    trade.is_settled = True
                    trade.settlement_pnl = pnl
                    trade.market_outcome = winning_outcome

                    # Credit/correct paper balance
                    if trade.is_paper:
                        user = await session.get(User, trade.user_id)
                        if user:
                            if was_already_settled and old_pnl is not None:
                                # Undo old wrong settlement, apply correct one
                                old_invested = trade.net_amount_usdc
                                old_won = old_pnl > -old_invested + 0.01
                                old_payout = old_invested + old_pnl if old_won else 0.0
                                # Remove old payout, add new one
                                user.paper_balance = (user.paper_balance or 0) - old_payout + payout
                                logger.info(
                                    f"Re-settled paper trade {trade.trade_id}: "
                                    f"old_pnl={old_pnl:+.2f} → new_pnl={pnl:+.2f}"
                                )
                            else:
                                user.paper_balance = (user.paper_balance or 0) + payout

                    # Auto-redeem on-chain for live winning trades
                    if not trade.is_paper and won and payout > 0:
                        redeem_result = await _try_redeem_position(
                            session, trade, market_id
                        )
                        if redeem_result:
                            redeemed_count += 1

                    settled_count += 1
                    logger.info(
                        f"Settled {'paper' if trade.is_paper else 'live'} "
                        f"trade {trade.trade_id}: "
                        f"{'WIN' if won else 'LOSS'} "
                        f"pnl={pnl:+.2f} payout={payout:.2f}"
                    )

                    # Notify user
                    if bot:
                        await _notify_settlement(
                            bot, session, trade, won, pnl, payout
                        )

            if settled_count > 0:
                await session.commit()
                log_msg = f"Settled {settled_count} trade(s) (checked {checked_count}/{len(by_market)} markets)"
                if redeemed_count > 0:
                    log_msg += f", redeemed {redeemed_count} position(s) on-chain"
                logger.info(log_msg)
            elif checked_count > 0:
                logger.debug(f"Checked {checked_count}/{len(by_market)} markets — none resolved yet")

    except Exception as e:
        logger.error(f"Error settling trades: {e}", exc_info=True)


async def _check_resolution_by_price(polymarket_client, trades: list[Trade]) -> dict | None:
    """Fallback: check if a market resolved by looking at master trader's positions.

    Uses the Data API positions endpoint to check if the master's position
    on this token is redeemable or has a resolved price (1.0 or 0.0).
    This works even for short-lived markets where the orderbook is empty.
    """
    # Get unique master wallets from trades
    master_wallets = set()
    for t in trades:
        if t.master_wallet:
            master_wallets.add(t.master_wallet)

    # Check master's positions for resolution data
    for wallet in master_wallets:
        try:
            positions = await polymarket_client.get_positions_by_address(wallet)
            if not positions:
                continue

            # Build token_id → position lookup
            pos_by_token = {p.token_id: p for p in positions}

            for trade in trades:
                pos = pos_by_token.get(trade.token_id)
                if not pos:
                    continue

                # If position is redeemable → market resolved
                if pos.redeemable:
                    # curPrice ~1.0 = winner, ~0.0 = loser
                    if pos.current_price >= 0.90:
                        logger.info(
                            f"Master position fallback: {trade.token_id[:12]}... "
                            f"redeemable=True, price={pos.current_price:.2f} → WINNER"
                        )
                        return {
                            "resolved": True,
                            "winning_token_id": trade.token_id,
                            "winning_outcome": pos.outcome or "Yes",
                            "outcome_prices": {},
                        }
                    else:
                        logger.info(
                            f"Master position fallback: {trade.token_id[:12]}... "
                            f"redeemable=True, price={pos.current_price:.2f} → LOSER"
                        )
                        return {
                            "resolved": True,
                            "winning_token_id": "OTHER",
                            "winning_outcome": "No",
                            "outcome_prices": {},
                        }

                # Also check if curPrice is definitively 0 or 1
                if pos.current_price >= 0.99:
                    logger.info(
                        f"Master position fallback: {trade.token_id[:12]}... "
                        f"price={pos.current_price:.2f} → WINNER"
                    )
                    return {
                        "resolved": True,
                        "winning_token_id": trade.token_id,
                        "winning_outcome": pos.outcome or "Yes",
                        "outcome_prices": {},
                    }
                elif pos.current_price <= 0.01 and pos.size > 0:
                    logger.info(
                        f"Master position fallback: {trade.token_id[:12]}... "
                        f"price={pos.current_price:.2f} → LOSER"
                    )
                    return {
                        "resolved": True,
                        "winning_token_id": "OTHER",
                        "winning_outcome": "No",
                        "outcome_prices": {},
                    }

        except Exception as e:
            logger.warning(f"Master position fallback failed for {wallet[:10]}...: {e}")
            continue

    return None


async def _try_redeem_position(session, trade: Trade, condition_id: str) -> bool:
    """Try to redeem a winning position on-chain. Returns True on success."""
    from bot.services.web3_client import polygon_client
    from bot.services.crypto import decrypt_private_key

    try:
        user = await session.get(User, trade.user_id)
        if not user or not user.encrypted_private_key:
            logger.warning(f"Cannot redeem trade {trade.trade_id}: no wallet/key")
            return False

        # Decrypt the user's private key
        private_key = decrypt_private_key(
            user.encrypted_private_key,
            user.key_salt,
        )

        # Determine if NegRisk market (heuristic: NegRisk markets have
        # condition_ids that were routed through the NegRisk adapter)
        # For now, try standard CTF first, it handles most markets.
        # If it fails, try NegRisk adapter.
        result = await polygon_client.redeem_positions(
            wallet_address=user.wallet_address,
            private_key=private_key,
            condition_id=condition_id,
            is_neg_risk=False,
        )

        if not result.success and "reverted" in (result.error or "").lower():
            # Might be a NegRisk market, retry with adapter
            logger.info(
                f"Standard redeem failed for {condition_id[:12]}..., "
                f"trying NegRisk adapter..."
            )
            result = await polygon_client.redeem_positions(
                wallet_address=user.wallet_address,
                private_key=private_key,
                condition_id=condition_id,
                is_neg_risk=True,
            )

        if result.success:
            trade.is_redeemed = True
            trade.redeem_tx_hash = result.tx_hash
            logger.info(
                f"✅ Redeemed trade {trade.trade_id} "
                f"(conditionId={condition_id[:12]}...) "
                f"tx={result.tx_hash}"
            )
            return True
        else:
            # Don't block settlement if redeem fails
            logger.warning(
                f"Redeem failed for trade {trade.trade_id}: {result.error} "
                f"(will retry next cycle)"
            )
            # Mark settled but not redeemed — will be picked up by redeem_pending
            return False

    except Exception as e:
        logger.error(f"Redeem error for trade {trade.trade_id}: {e}", exc_info=True)
        return False


# Keep old name as alias for backward compat with main.py
settle_paper_trades = settle_trades


async def _notify_settlement(bot, session, trade, won, pnl, payout):
    """Send settlement notification to user."""
    import asyncio

    try:
        user = await session.get(User, trade.user_id)
        if not user or not user.telegram_id:
            return

        emoji = "🟢" if won else "🔴"
        result_text = "GAGNÉ" if won else "PERDU"
        paper = " 📝 PAPER" if trade.is_paper else ""
        q = trade.market_question or trade.market_id[:20]
        outcome = trade.market_outcome or "?"

        # Redeem status for live trades
        redeem_line = ""
        if not trade.is_paper and won:
            if trade.is_redeemed and trade.redeem_tx_hash:
                redeem_line = (
                    f"\n✅ **USDC récupérés** — "
                    f"[tx](https://polygonscan.com/tx/{trade.redeem_tx_hash})"
                )
            else:
                redeem_line = "\n⏳ Récupération USDC en cours…"

        text = (
            f"{emoji} **MARCHÉ RÉSOLU**{paper}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"📊 {q}\n"
            f"🏆 Résultat : **{outcome}** → **{result_text}**\n"
            f"💰 Mise : {trade.net_amount_usdc:.2f} USDC\n"
            f"💵 Payout : {payout:.2f} USDC\n"
            f"📈 P&L : **{pnl:+.2f} USDC**{redeem_line}"
        )

        msg = await bot.send_message(
            chat_id=user.telegram_id,
            text=text,
            parse_mode="Markdown",
        )

        # Auto-delete after 120s
        async def _auto_del():
            await asyncio.sleep(120)
            try:
                await msg.delete()
            except Exception:
                pass
        asyncio.create_task(_auto_del())

    except Exception as e:
        logger.error(f"Settlement notification error: {e}")


async def redeem_pending_positions() -> None:
    """Retry redemption for settled winning trades that failed to redeem.

    Runs every 5 minutes. Picks up trades where is_settled=True,
    is_redeemed=False, settlement_pnl > 0, and is_paper=False.
    """
    try:
        async with async_session() as session:
            result = await session.execute(
                select(Trade).where(
                    Trade.is_settled == True,  # noqa: E712
                    Trade.is_redeemed == False,  # noqa: E712
                    Trade.is_paper == False,  # noqa: E712
                    Trade.settlement_pnl > 0,
                )
            )
            pending = list(result.scalars().all())
            if not pending:
                return

            logger.info(f"Retrying redemption for {len(pending)} pending trade(s)")
            redeemed = 0
            for trade in pending:
                success = await _try_redeem_position(
                    session, trade, trade.market_id
                )
                if success:
                    redeemed += 1

            if redeemed > 0:
                await session.commit()
                logger.info(f"Redeemed {redeemed}/{len(pending)} pending position(s)")

    except Exception as e:
        logger.error(f"Error in redeem_pending_positions: {e}", exc_info=True)


async def health_check() -> None:
    """Periodic health check — verify DB and services. Runs every 5 minutes."""
    try:
        async with async_session() as session:
            from sqlalchemy import text
            await session.execute(text("SELECT 1"))
        logger.debug("Health check: DB OK")
    except Exception as e:
        logger.error(f"Health check failed: {e}")
