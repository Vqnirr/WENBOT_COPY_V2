"""Multi-master position monitor — V2 SPEED-OPTIMIZED.

Architecture (4 layers, fastest wins):
    L1 — CLOB WebSocket (0 bloc):
         Detects trades BEFORE on-chain settlement.
         CLOB WS says "trade on token X" → we check ALL wallets that hold X.
         Latency: ~200-500ms total.

    L2 — Blockchain events (1 bloc):
         OrderFilled events from CTF Exchange contracts.
         Knows WHO traded (maker/taker address) → check only that wallet.
         Latency: ~2.5-3.5s total.

    L3 — Fast polling positions (configurable):
         Safety net. Polls ALL wallets every N seconds.
         Catches anything L1/L2 missed (WS reconnect, etc.)

    L4 — Activity polling (1s):
         Polls /activity endpoint for each wallet every second.
         Detects trades DIRECTLY (not via position diffs).
         Most reliable for fast-resolving markets (5-min BTC, etc.)
         because it catches trades even if the position opens and closes
         between two L3 position polls.

All layers run in parallel. The fastest one to detect a trade wins.
Duplicate signals are deduplicated via the _recent_signals set.
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Optional, Callable, Awaitable

from bot.services.polymarket import polymarket_client, Position

logger = logging.getLogger(__name__)

# Ignore new positions smaller than this (in shares) to avoid dust
MIN_SIGNAL_SIZE = 0.01

# Minimum USDC value for activity-based detection
MIN_ACTIVITY_USDC = 0.10


@dataclass
class TradeSignal:
    """A trade detected from a followed master trader."""
    master_wallet: str
    market_id: str
    token_id: str
    outcome: str
    side: str  # "BUY" or "SELL"
    size: float  # shares
    price: float
    master_pnl_pct: float = 0.0
    market_question: str = ""
    # V2: source of detection
    detection_source: str = "poll"  # "blockchain", "poll", "activity", "clob_ws"


@dataclass
class WalletState:
    """Tracks a single wallet's known positions."""
    positions: dict[str, Position] = field(default_factory=dict)
    initialized: bool = False
    # L4: last activity timestamp (unix seconds) for activity-based detection
    last_activity_ts: int = 0
    # L4: seen tx hashes to avoid re-processing same trade
    seen_tx_hashes: set = field(default_factory=set)


class MultiMasterMonitor:
    """4-layer hybrid monitor: CLOB WS + blockchain events + position poll + activity poll.

    L1 (CLOB WS):    on_clob_trade(token_id) → check wallets holding that token
    L2 (Blockchain):  check_single_wallet(wallet) → check specific wallet
    L3 (Positions):   every Ns → diff positions for all wallets
    L4 (Activity):    every 1s → check /activity for new trades (most reliable)
    """

    # Circuit breaker constants
    _CB_ERROR_THRESHOLD = 5
    _CB_DEGRADED_INTERVAL = 15

    # Dedup window: ignore duplicate signals within N seconds
    _DEDUP_WINDOW = 10

    def __init__(
        self,
        poll_interval: int = 2,  # L3: position polling interval
        on_signal: Optional[Callable[[TradeSignal], Awaitable[None]]] = None,
    ):
        self._poll_interval = poll_interval
        self._on_signal = on_signal
        self._wallet_states: dict[str, WalletState] = {}
        self._is_running = False
        self._task: Optional[asyncio.Task] = None
        self._activity_task: Optional[asyncio.Task] = None
        # Circuit breaker state
        self._consecutive_errors = 0
        self._degraded_mode = False
        # V2: per-wallet lock to prevent concurrent checks
        self._wallet_locks: dict[str, asyncio.Lock] = {}
        # V2: signal deduplication — (wallet, token_id, side) → timestamp
        self._recent_signals: dict[tuple[str, str, str], float] = {}
        # V2: token→wallets index for L1 fast lookup
        self._token_to_wallets: dict[str, set[str]] = {}
        # V2: stats
        self._clob_signals = 0
        self._blockchain_signals = 0
        self._poll_signals = 0
        self._activity_signals = 0
        self._dedup_count = 0
        # Callback for live token subscription (set by main.py)
        self._on_new_token: Optional[Callable[[str], None]] = None

    async def start(self) -> None:
        """Start monitoring in background."""
        if self._is_running:
            logger.warning("Monitor already running")
            return

        self._is_running = True
        await self.refresh_watched_wallets()
        self._task = asyncio.create_task(self._poll_loop())
        # L4: Start activity polling loop
        self._activity_task = asyncio.create_task(self._activity_poll_loop())
        logger.info(
            f"Multi-master monitor V2 started "
            f"(L3 poll: {self._poll_interval}s, L4 activity: 1s, "
            f"wallets: {len(self._wallet_states)})"
        )

    async def stop(self) -> None:
        """Stop monitoring."""
        self._is_running = False
        for task in [self._task, self._activity_task]:
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        logger.info(
            f"Monitor V2 stopped — "
            f"activity signals: {self._activity_signals}, "
            f"poll signals: {self._poll_signals}, "
            f"blockchain signals: {self._blockchain_signals}, "
            f"clob signals: {self._clob_signals}, "
            f"dedup: {self._dedup_count}"
        )

    async def refresh_watched_wallets(self) -> None:
        """Refresh the set of wallets to watch from the database."""
        from bot.db.session import async_session
        from bot.services.user_service import get_all_followed_wallets

        try:
            async with async_session() as session:
                active_wallets = await get_all_followed_wallets(session)
        except Exception as e:
            logger.error(f"Failed to refresh watched wallets: {e}")
            return

        active_set = {w.lower() for w in active_wallets}
        current_set = set(self._wallet_states.keys())

        added = active_set - current_set
        removed = current_set - active_set

        for wallet in added:
            # Initialize with current timestamp so we only detect NEW trades
            # (not historical ones that happened before we started watching)
            state = WalletState(last_activity_ts=int(time.time()))
            # Try to get the actual latest activity timestamp
            try:
                activities = await polymarket_client.get_activity_by_address(
                    wallet, limit=1
                )
                if activities:
                    state.last_activity_ts = activities[0].timestamp
                    logger.info(
                        f"New wallet {wallet[:10]}...: synced last_activity_ts="
                        f"{state.last_activity_ts}"
                    )
            except Exception as e:
                logger.debug(f"Could not init activity ts for {wallet[:10]}...: {e}")
            self._wallet_states[wallet] = state
            self._wallet_locks[wallet] = asyncio.Lock()

        for wallet in removed:
            del self._wallet_states[wallet]
            self._wallet_locks.pop(wallet, None)

        if added or removed:
            logger.info(
                f"Watched wallets updated: +{len(added)} -{len(removed)} "
                f"= {len(self._wallet_states)} total"
            )

    # ── L1: CLOB WebSocket — 0 bloc, fastest ─────────────────

    async def on_clob_trade(self, token_id: str) -> None:
        """L1: Called by ClobWsMonitor when a trade happens on a token.

        Checks ONLY wallets that currently hold this token.
        This is the "0 bloc" path — trade detected before on-chain settlement.

        SPEED: Uses create_task to fire-and-forget — doesn't block the WS listener
        so we can process the next WS message immediately.
        """
        if not self._is_running:
            return

        # Find wallets holding this token
        wallets_with_token = self._token_to_wallets.get(token_id, set())
        if not wallets_with_token:
            # Token not in index — might be a new position we haven't seen yet
            # Only check all wallets if we have few (< 20), otherwise skip
            if len(self._wallet_states) <= 20:
                wallets_with_token = set(self._wallet_states.keys())
            else:
                return  # too many wallets to check blindly

        for wallet in wallets_with_token:
            lock = self._wallet_locks.get(wallet)
            if lock and lock.locked():
                continue  # skip if already being checked
            # SPEED: fire-and-forget — don't await, process next WS msg immediately
            asyncio.create_task(self._safe_check_wallet(wallet, source="clob_ws"))

    def rebuild_token_index(self) -> None:
        """Rebuild the token→wallets reverse index from current positions."""
        self._token_to_wallets.clear()
        for wallet, state in self._wallet_states.items():
            if not state.initialized:
                continue
            for token_id in state.positions:
                if token_id not in self._token_to_wallets:
                    self._token_to_wallets[token_id] = set()
                self._token_to_wallets[token_id].add(wallet)

    # ── L2: Blockchain events — 1 bloc ─────────────────────────

    async def check_single_wallet(self, wallet: str) -> None:
        """L2: Called by BlockchainListener when a watched wallet trades on-chain.

        We know exactly which wallet traded — check only that one.
        """
        wallet = wallet.lower()
        if wallet not in self._wallet_states:
            return
        await self._safe_check_wallet(wallet, source="blockchain")

    # ── Shared safe check with locking ─────────────────────────

    async def _safe_check_wallet(self, wallet: str, source: str) -> None:
        """Check wallet with per-wallet locking to prevent concurrent checks."""
        lock = self._wallet_locks.get(wallet)
        if lock is None:
            lock = asyncio.Lock()
            self._wallet_locks[wallet] = lock

        if lock.locked():
            logger.debug(f"Wallet {wallet[:10]}... already being checked — skipping")
            return

        async with lock:
            await self._check_wallet(wallet, source=source)

    async def fast_check_all_wallets(self) -> None:
        """Legacy compatibility: force an immediate check of all wallets."""
        if not self._is_running:
            return
        await self._check_all_wallets(source="fast")

    # ── L3: Position polling loop (safety net) ──────────────────

    async def _poll_loop(self) -> None:
        """L3: Position diff polling — SILENT safety net.

        Only logs when it actually catches something L1/L4 missed.
        Runs every 60s by default. Not the primary detection method.
        """
        # Initial snapshot for all wallets
        await self._snapshot_all(initial=True)

        while self._is_running:
            try:
                if not self._wallet_states:
                    await asyncio.sleep(60)
                    continue

                interval = (
                    self._CB_DEGRADED_INTERVAL
                    if self._degraded_mode
                    else self._poll_interval
                )
                await asyncio.sleep(interval)
                await self._check_all_wallets(source="poll")

                # Reset circuit breaker on success (silent)
                if self._consecutive_errors > 0:
                    logger.debug(
                        f"L3 recovered after {self._consecutive_errors} errors"
                    )
                self._consecutive_errors = 0
                if self._degraded_mode:
                    self._degraded_mode = False
                    logger.info("L3 exiting degraded mode")
            except asyncio.CancelledError:
                break
            except Exception as e:
                self._consecutive_errors += 1
                logger.debug(
                    f"L3 poll error ({self._consecutive_errors}/"
                    f"{self._CB_ERROR_THRESHOLD}): {e}"
                )
                if (
                    self._consecutive_errors >= self._CB_ERROR_THRESHOLD
                    and not self._degraded_mode
                ):
                    self._degraded_mode = True
                    logger.warning(
                        f"L3 entering DEGRADED mode after "
                        f"{self._consecutive_errors} errors."
                    )
                await asyncio.sleep(5)

    # ── L4: Activity polling loop (most reliable) ───────────────

    async def _activity_poll_loop(self) -> None:
        """L4: Poll /activity endpoint for each wallet every 1s.

        This is the most reliable detection method for fast-resolving markets
        because it checks actual trade events, not position snapshots.
        Even if a position opens and closes between two L3 polls, L4 catches it.
        """
        # Initialize last_activity_ts for all wallets
        await self._init_activity_timestamps()

        while self._is_running:
            try:
                if not self._wallet_states:
                    await asyncio.sleep(10)
                    continue

                await asyncio.sleep(0.5)  # L4: 500ms interval

                # Check all wallets for new activity in parallel
                wallets = list(self._wallet_states.keys())
                tasks = [self._check_wallet_activity(w) for w in wallets]
                await asyncio.gather(*tasks, return_exceptions=True)

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Monitor L4 activity poll error: {e}")
                await asyncio.sleep(3)

    async def _init_activity_timestamps(self) -> None:
        """Initialize last_activity_ts for wallets that don't have one yet."""
        for wallet, state in self._wallet_states.items():
            if state.last_activity_ts > 0:
                continue  # Already initialized (e.g., by refresh_watched_wallets)
            try:
                activities = await polymarket_client.get_activity_by_address(
                    wallet, limit=1
                )
                if activities:
                    state.last_activity_ts = activities[0].timestamp
                    logger.info(
                        f"L4 init {wallet[:10]}...: last_activity_ts={state.last_activity_ts}"
                    )
                else:
                    state.last_activity_ts = int(time.time())
            except Exception as e:
                logger.warning(f"L4 init failed for {wallet[:10]}...: {e}")
                state.last_activity_ts = int(time.time())

    async def _check_wallet_activity(self, wallet: str) -> None:
        """L4: Check /activity endpoint for new trades on this wallet."""
        state = self._wallet_states.get(wallet)
        if state is None:
            return

        try:
            # Fetch activity since last check
            activities = await polymarket_client.get_activity_by_address(
                wallet,
                limit=20,
                start=state.last_activity_ts,
            )

            if not activities:
                return

            # Process new activities (newest first, so iterate in reverse for chronological)
            new_count = 0
            for act in reversed(activities):
                # Skip if strictly older than last seen
                if act.timestamp < state.last_activity_ts:
                    continue

                # Skip already-processed trades (dedup by tx_hash)
                if act.tx_hash and act.tx_hash in state.seen_tx_hashes:
                    continue

                # Skip dust trades
                if act.usdc_size < MIN_ACTIVITY_USDC:
                    continue

                new_count += 1

                # Use token_id directly from activity API (asset field)
                token_id = act.token_id or await self._resolve_token_id(act.market_id, act.outcome)

                signal = TradeSignal(
                    master_wallet=wallet,
                    market_id=act.market_id,
                    token_id=token_id or act.market_id,  # fallback to market_id
                    outcome=act.outcome,
                    side=act.side.upper(),
                    size=act.size,
                    price=act.price,
                    market_question=act.title,
                    detection_source="activity",
                )

                logger.info(
                    f"🚨 L4 Activity [{wallet[:10]}...]: "
                    f"{act.side} {act.size:.2f} shares @ ${act.price:.4f} "
                    f"({act.usdc_size:.2f} USDC) — {act.title[:50]}"
                )

                # Mark tx as seen (prevent re-processing on next poll)
                if act.tx_hash:
                    state.seen_tx_hashes.add(act.tx_hash)
                    # Keep set bounded (last 500 tx hashes)
                    if len(state.seen_tx_hashes) > 500:
                        state.seen_tx_hashes = set(list(state.seen_tx_hashes)[-250:])

                # Immediately queue this token for CLOB WS subscription
                # so future trades on the same market are caught by L1 (~200ms)
                if token_id:
                    self._live_subscribe_token(token_id)

                await self._emit_signal(signal)

            # Update last seen timestamp
            if activities:
                max_ts = max(a.timestamp for a in activities)
                if max_ts > state.last_activity_ts:
                    state.last_activity_ts = max_ts

            if new_count:
                logger.info(
                    f"L4: {new_count} new trade(s) detected for {wallet[:10]}..."
                )

        except Exception as e:
            logger.debug(f"L4 activity check failed for {wallet[:10]}...: {e}")

    async def _resolve_token_id(self, market_id: str, outcome: str) -> Optional[str]:
        """Resolve market_id + outcome to a token_id via market info or CLOB API."""
        try:
            # Try cached market info first
            market = await polymarket_client.get_market_by_condition_id(market_id)
            if market and market.tokens:
                for token in market.tokens:
                    if isinstance(token, dict):
                        tok_outcome = token.get("outcome", "").lower()
                        if tok_outcome == outcome.lower():
                            return token.get("token_id", "")
                    elif hasattr(token, "outcome"):
                        if token.outcome.lower() == outcome.lower():
                            return token.token_id
        except Exception:
            pass

        # Fallback: try CLOB API directly
        try:
            http = await polymarket_client._get_http()
            resp = await http.get(
                f"https://clob.polymarket.com/markets/{market_id}"
            )
            if resp.status_code == 200:
                data = resp.json()
                tokens = data.get("tokens", [])
                for t in tokens:
                    if t.get("outcome", "").lower() == outcome.lower():
                        return t.get("token_id", "")
        except Exception:
            pass

        return None

    # ── L3: Position snapshot and diff ──────────────────────────

    async def _snapshot_all(self, initial: bool = False) -> None:
        """Fetch positions for all watched wallets."""
        tasks = [
            self._snapshot_wallet(wallet, initial)
            for wallet in list(self._wallet_states.keys())
        ]
        await asyncio.gather(*tasks, return_exceptions=True)
        # Rebuild L1 index after snapshot
        self.rebuild_token_index()

    async def _snapshot_wallet(self, wallet: str, initial: bool = False) -> None:
        """Fetch positions for a single wallet."""
        state = self._wallet_states.get(wallet)
        if state is None:
            return

        positions = await polymarket_client.get_positions_by_address(wallet)

        if initial or not state.initialized:
            state.positions = {p.token_id: p for p in positions}
            state.initialized = True
            logger.info(
                f"Snapshot {wallet[:10]}...: {len(positions)} positions"
            )

    async def _check_all_wallets(self, source: str = "poll") -> None:
        """Check all wallets for position changes — parallel fetch."""
        wallets = list(self._wallet_states.keys())
        if not wallets:
            return
        # SPEED: batch all wallet checks in parallel
        tasks = [self._safe_check_wallet(w, source=source) for w in wallets]
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _check_wallet(self, wallet: str, source: str = "poll") -> None:
        """Compare current positions with known state for one wallet."""
        state = self._wallet_states.get(wallet)
        if state is None or not state.initialized:
            return

        current_positions = await polymarket_client.get_positions_by_address(wallet)
        current_map = {p.token_id: p for p in current_positions}
        known = state.positions

        # New positions or size increases → BUY signal
        for token_id, pos in current_map.items():
            if token_id not in known:
                if pos.size < MIN_SIGNAL_SIZE:
                    continue
                signal = TradeSignal(
                    master_wallet=wallet,
                    market_id=pos.market_id,
                    token_id=pos.token_id,
                    outcome=pos.outcome,
                    side="BUY",
                    size=pos.size,
                    price=pos.current_price,
                    master_pnl_pct=pos.pnl_pct,
                    market_question=pos.title,
                    detection_source=source,
                )
                await self._emit_signal(signal)
            else:
                old_pos = known[token_id]
                size_delta = pos.size - old_pos.size
                if size_delta >= MIN_SIGNAL_SIZE:
                    # L3 poll logs are debug (silent safety net)
                    # L1/L2 signals log at info level
                    log_fn = logger.debug if source == "poll" else logger.info
                    log_fn(
                        f"[{wallet[:10]}...] Position increase: "
                        f"{old_pos.size:.4f} -> {pos.size:.4f} (+{size_delta:.4f}) "
                        f"[{source}]"
                    )
                    signal = TradeSignal(
                        master_wallet=wallet,
                        market_id=pos.market_id,
                        token_id=pos.token_id,
                        outcome=pos.outcome,
                        side="BUY",
                        size=size_delta,
                        price=pos.current_price,
                        master_pnl_pct=pos.pnl_pct,
                        market_question=pos.title,
                        detection_source=source,
                    )
                    await self._emit_signal(signal)

        # Detect partial position decreases → SELL
        for token_id, pos in current_map.items():
            if token_id in known:
                old_pos = known[token_id]
                size_decrease = old_pos.size - pos.size
                if size_decrease >= MIN_SIGNAL_SIZE:
                    signal = TradeSignal(
                        master_wallet=wallet,
                        market_id=pos.market_id,
                        token_id=pos.token_id,
                        outcome=pos.outcome,
                        side="SELL",
                        size=size_decrease,
                        price=pos.current_price,
                        master_pnl_pct=pos.pnl_pct,
                        market_question=pos.title,
                        detection_source=source,
                    )
                    await self._emit_signal(signal)

        # Closed positions → SELL signal
        for token_id, pos in known.items():
            if token_id not in current_map:
                signal = TradeSignal(
                    master_wallet=wallet,
                    market_id=pos.market_id,
                    token_id=pos.token_id,
                    outcome=pos.outcome,
                    side="SELL",
                    size=pos.size,
                    price=pos.current_price,
                    master_pnl_pct=pos.pnl_pct,
                    market_question=pos.title,
                    detection_source=source,
                )
                await self._emit_signal(signal)

        state.positions = current_map

        # Update L1 token→wallet index for this wallet
        for token_id in current_map:
            if token_id not in self._token_to_wallets:
                self._token_to_wallets[token_id] = set()
            self._token_to_wallets[token_id].add(wallet)
        # Remove wallet from tokens it no longer holds
        for token_id in set(known.keys()) - set(current_map.keys()):
            if token_id in self._token_to_wallets:
                self._token_to_wallets[token_id].discard(wallet)

    async def _emit_signal(self, signal: TradeSignal) -> None:
        """Emit a trade signal with deduplication.

        The 4 detection layers may detect the same trade. We deduplicate
        by (wallet, token_id, side) within a 10-second window.
        """
        dedup_key = (signal.master_wallet, signal.token_id, signal.side)
        now = time.monotonic()

        # Clean old entries
        expired = [k for k, t in self._recent_signals.items() if now - t > self._DEDUP_WINDOW]
        for k in expired:
            del self._recent_signals[k]

        # Check for duplicate
        if dedup_key in self._recent_signals:
            self._dedup_count += 1
            logger.debug(
                f"Dedup [{signal.detection_source}]: "
                f"{signal.side} {signal.token_id[:12]}... "
                f"(already detected {now - self._recent_signals[dedup_key]:.1f}s ago)"
            )
            return

        self._recent_signals[dedup_key] = now

        # Track stats
        if signal.detection_source == "clob_ws":
            self._clob_signals += 1
        elif signal.detection_source == "blockchain":
            self._blockchain_signals += 1
        elif signal.detection_source == "activity":
            self._activity_signals += 1
        else:
            self._poll_signals += 1

        # L3 poll signals are notable — it means L1/L4 missed something
        if signal.detection_source == "poll":
            logger.warning(
                f"🛡️ L3 SAFETY NET catch [{signal.master_wallet[:10]}...]: "
                f"{signal.side} {signal.size:.4f} shares "
                f"of {signal.token_id[:12]}... @ {signal.price:.4f} "
                f"— {signal.market_question[:50]}"
            )
        else:
            logger.info(
                f"🚨 Signal [{signal.detection_source}] "
                f"[{signal.master_wallet[:10]}...]: "
                f"{signal.side} {signal.size:.4f} shares "
                f"of {signal.token_id[:12]}... @ {signal.price:.4f} "
                f"— {signal.market_question[:50]}"
            )
        if self._on_signal:
            try:
                await self._on_signal(signal)
            except Exception as e:
                logger.error(f"Signal handler error: {e}")

    def _live_subscribe_token(self, token_id: str) -> None:
        """Immediately queue a new token for CLOB WS subscription.

        Called by L4 when a new trade is detected on a token we weren't
        subscribed to. This ensures future trades on the same market
        are caught by L1 (~200ms) instead of waiting for the next sync.
        """
        if self._on_new_token:
            try:
                self._on_new_token(token_id)
            except Exception as e:
                logger.debug(f"Live subscribe failed for {token_id[:16]}...: {e}")

    @property
    def watched_wallets(self) -> list[str]:
        return list(self._wallet_states.keys())

    @property
    def is_running(self) -> bool:
        return self._is_running
