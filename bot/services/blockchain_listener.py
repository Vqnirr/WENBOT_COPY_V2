"""Real-time Polygon blockchain listener for Polymarket trade detection.

Listens to OrderFilled events from Polymarket's CTF Exchange contracts
via WebSocket. When a watched wallet appears as maker or taker, triggers
an instant position check for that specific wallet.

Performance: <2s detection latency vs 15s with polling.

Architecture:
    BlockchainListener (WS events) ---> on_trade_detected(wallet)
                                              |
                                    MultiMasterMonitor._check_wallet(wallet)
                                              |
                                    CopyTradeEngine.handle_signal(signal)
"""

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional, Set

from web3 import AsyncWeb3
from web3.providers import WebSocketProvider

logger = logging.getLogger(__name__)

# ═══════════════════════════════════════════════════════════════════
# Polymarket Contracts on Polygon
# ═══════════════════════════════════════════════════════════════════

# Standard CTF Exchange
CTF_EXCHANGE = "0x4bFb41d5B3570DeFd03C39a9A4D8dE6Bd8B8982E"

# NegRisk CTF Exchange (for multi-outcome markets)
NEGRISK_CTF_EXCHANGE = "0xC5d563A36AE78145C45a50134d48A1215220f80a"

# OrderFilled event signature:
# event OrderFilled(
#     bytes32 indexed orderHash,
#     address indexed maker,
#     address indexed taker,
#     uint256 makerAssetId,
#     uint256 takerAssetId,
#     uint256 makerAmountFilled,
#     uint256 takerAmountFilled,
#     uint256 fee
# )
#
# Topic0 = keccak256("OrderFilled(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)")
ORDER_FILLED_TOPIC = "0x" + AsyncWeb3.keccak(
    text="OrderFilled(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)"
).hex()

# Minimal ABI for decoding OrderFilled non-indexed params
ORDER_FILLED_ABI_INPUTS = [
    {"name": "makerAssetId", "type": "uint256"},
    {"name": "takerAssetId", "type": "uint256"},
    {"name": "makerAmountFilled", "type": "uint256"},
    {"name": "takerAmountFilled", "type": "uint256"},
    {"name": "fee", "type": "uint256"},
]


@dataclass
class OrderFilledEvent:
    """Decoded OrderFilled event from the blockchain."""

    tx_hash: str
    block_number: int
    contract: str  # which exchange contract
    order_hash: str
    maker: str  # checksummed address
    taker: str  # checksummed address
    maker_asset_id: int
    taker_asset_id: int
    maker_amount_filled: int
    taker_amount_filled: int
    fee: int


class BlockchainListener:
    """Listens to OrderFilled events from Polymarket CTF Exchange contracts.

    Uses eth_subscribe (newLogs) via WebSocket for instant event detection.
    Falls back to eth_getLogs polling if subscriptions aren't supported.

    Usage:
        listener = BlockchainListener(
            wss_url="wss://polygon-mainnet.g.alchemy.com/v2/KEY",
            watched_wallets={"0xabc...", "0xdef..."},
            on_trade_detected=my_callback,
        )
        await listener.start()
    """

    def __init__(
        self,
        wss_url: str,
        watched_wallets: Optional[Set[str]] = None,
        on_trade_detected: Optional[
            Callable[[str, OrderFilledEvent], Awaitable[None]]
        ] = None,
    ):
        self._wss_url = wss_url
        self._watched_wallets: Set[str] = {
            w.lower() for w in (watched_wallets or set())
        }
        self._on_trade_detected = on_trade_detected
        self._running = False
        self._task: Optional[asyncio.Task] = None
        self._w3: Optional[AsyncWeb3] = None

        # Stats
        self._events_processed = 0
        self._events_matched = 0
        self._reconnect_count = 0

    # ── Public API ──────────────────────────────────────────────

    async def start(self) -> None:
        """Start listening to blockchain events."""
        if self._running:
            logger.warning("BlockchainListener already running")
            return

        if not self._wss_url:
            logger.warning(
                "No POLYGON_WSS_URL configured — BlockchainListener disabled"
            )
            return

        self._running = True
        self._task = asyncio.create_task(self._run_loop())
        logger.info(
            f"BlockchainListener started — watching {len(self._watched_wallets)} wallet(s)"
        )

    async def stop(self) -> None:
        """Stop the listener."""
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info(
            f"BlockchainListener stopped — processed {self._events_processed} events, "
            f"matched {self._events_matched}, reconnects {self._reconnect_count}"
        )

    def update_watched_wallets(self, wallets: Set[str]) -> None:
        """Update the set of wallets to watch (thread-safe for asyncio)."""
        old_count = len(self._watched_wallets)
        self._watched_wallets = {w.lower() for w in wallets}
        new_count = len(self._watched_wallets)
        if old_count != new_count:
            logger.info(
                f"BlockchainListener wallets updated: {old_count} → {new_count}"
            )

    @property
    def stats(self) -> dict:
        return {
            "running": self._running,
            "events_processed": self._events_processed,
            "events_matched": self._events_matched,
            "reconnects": self._reconnect_count,
            "watched_wallets": len(self._watched_wallets),
        }

    # ── Internal ────────────────────────────────────────────────

    async def _run_loop(self) -> None:
        """Main loop: connect, subscribe, listen, reconnect on failure."""
        backoff = 2

        while self._running:
            try:
                logger.info("Connecting to Polygon WebSocket...")
                async with AsyncWeb3(
                    WebSocketProvider(self._wss_url)
                ) as w3:
                    self._w3 = w3

                    # Verify connection
                    chain_id = await w3.eth.chain_id
                    block = await w3.eth.block_number
                    logger.info(
                        f"Connected to Polygon (chain={chain_id}, block={block})"
                    )

                    backoff = 2  # reset on success

                    # Try subscription-based approach first (fastest)
                    try:
                        await self._listen_with_subscription(w3)
                    except Exception as sub_err:
                        logger.warning(
                            f"Subscription failed ({sub_err}), "
                            "falling back to polling..."
                        )
                        await self._listen_with_polling(w3)

            except asyncio.CancelledError:
                break
            except Exception as e:
                self._reconnect_count += 1
                logger.error(
                    f"BlockchainListener connection error "
                    f"(reconnect #{self._reconnect_count}): {e}"
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)

    async def _listen_with_subscription(self, w3: AsyncWeb3) -> None:
        """Use eth_subscribe for real-time log streaming (preferred).

        Strategy:
        1. Try eth_subscribe("logs") — direct log subscription (fastest,
           but requires Alchemy Growth plan or compatible node).
        2. Fallback to eth_subscribe("newHeads") — subscribe to new blocks,
           then fetch OrderFilled logs for each block instantly. Works on
           ALL Alchemy plans including free. Nearly as fast (~0.5s extra).
        """
        contracts = [
            w3.to_checksum_address(CTF_EXCHANGE),
            w3.to_checksum_address(NEGRISK_CTF_EXCHANGE),
        ]

        # ── Attempt 1: direct log subscription ──
        try:
            filter_params = {
                "address": contracts,
                "topics": [ORDER_FILLED_TOPIC],
            }
            logger.info("Subscribing to OrderFilled logs directly...")
            sub_id = await w3.eth.subscribe("logs", filter_params)
            logger.info(f"✅ Subscribed to logs (sub_id={sub_id})")

            try:
                async for msg in w3.socket.process_subscriptions():
                    if not self._running:
                        break
                    try:
                        result = msg.get("result", msg)
                        await self._handle_log(result)
                    except Exception as e:
                        logger.error(f"Error processing log event: {e}")
            finally:
                try:
                    await w3.eth.unsubscribe(sub_id)
                except Exception:
                    pass
            return  # if we get here cleanly, done

        except Exception as log_err:
            logger.warning(
                f"eth_subscribe('logs') not supported ({log_err}), "
                "using newHeads + getLogs strategy..."
            )

        # ── Attempt 2: newHeads subscription + getLogs per block ──
        await self._listen_with_new_heads(w3, contracts)

    async def _listen_with_new_heads(
        self, w3: AsyncWeb3, contracts: list
    ) -> None:
        """Subscribe to newHeads and fetch OrderFilled logs for each block.

        Works on all Alchemy plans (including free).
        Latency: block time (~2s) + 1 RPC call (~200ms) ≈ 2.2s.

        OPTIMIZATION: Skips get_logs when 0 wallets are watched (saves RPC quota).
        """
        sub_id = await w3.eth.subscribe("newHeads")
        logger.info(f"✅ Subscribed to newHeads (sub_id={sub_id}) — "
                     "will fetch OrderFilled logs per block")

        try:
            async for msg in w3.socket.process_subscriptions():
                if not self._running:
                    break
                try:
                    # OPTIMIZATION: Skip RPC call if no wallets to watch
                    if not self._watched_wallets:
                        continue

                    result = msg.get("result", msg)
                    block_num = result.get("number")
                    if block_num is None:
                        continue

                    # Convert hex block number if needed
                    if isinstance(block_num, str):
                        block_num = int(block_num, 16)

                    # Fetch OrderFilled logs for this specific block
                    logs = await w3.eth.get_logs({
                        "fromBlock": block_num,
                        "toBlock": block_num,
                        "address": contracts,
                        "topics": [ORDER_FILLED_TOPIC],
                    })

                    for log in logs:
                        try:
                            await self._handle_log(log)
                        except Exception as e:
                            logger.error(f"Error processing log: {e}")

                except Exception as e:
                    logger.error(f"Error processing newHead: {e}")
        finally:
            try:
                await w3.eth.unsubscribe(sub_id)
            except Exception:
                pass

    async def _listen_with_polling(self, w3: AsyncWeb3) -> None:
        """Fallback: poll for new logs every 2 seconds.

        OPTIMIZATION: Skips RPC calls when 0 wallets are watched.
        """
        contracts = [
            w3.to_checksum_address(CTF_EXCHANGE),
            w3.to_checksum_address(NEGRISK_CTF_EXCHANGE),
        ]

        last_block = await w3.eth.block_number
        logger.info(f"Polling mode starting from block {last_block}")

        while self._running:
            try:
                # OPTIMIZATION: Sleep longer if no wallets to watch
                if not self._watched_wallets:
                    await asyncio.sleep(10)
                    continue

                current_block = await w3.eth.block_number
                if current_block <= last_block:
                    await asyncio.sleep(2)
                    continue

                # Fetch logs for new blocks
                logs = await w3.eth.get_logs(
                    {
                        "fromBlock": last_block + 1,
                        "toBlock": current_block,
                        "address": contracts,
                        "topics": [ORDER_FILLED_TOPIC],
                    }
                )

                for log in logs:
                    try:
                        await self._handle_log(log)
                    except Exception as e:
                        logger.error(f"Error processing polled log: {e}")

                last_block = current_block
                await asyncio.sleep(2)  # Polygon block time ~2s

            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Polling error: {e}")
                await asyncio.sleep(5)

    async def _handle_log(self, log) -> None:
        """Decode an OrderFilled log and check if it involves a watched wallet."""
        self._events_processed += 1

        try:
            event = self._decode_order_filled(log)
        except Exception as e:
            logger.debug(f"Failed to decode OrderFilled: {e}")
            return

        if not event:
            return

        # Check if maker or taker is a watched wallet
        maker_lower = event.maker.lower()
        taker_lower = event.taker.lower()

        matched_wallet = None
        if maker_lower in self._watched_wallets:
            matched_wallet = maker_lower
        elif taker_lower in self._watched_wallets:
            matched_wallet = taker_lower

        if matched_wallet:
            self._events_matched += 1
            logger.info(
                f"🎯 MATCH! Wallet {matched_wallet[:10]}... "
                f"traded in tx {event.tx_hash[:16]}... "
                f"(block {event.block_number}, "
                f"contract={event.contract[:10]}...)"
            )

            if self._on_trade_detected:
                try:
                    await self._on_trade_detected(matched_wallet, event)
                except Exception as e:
                    logger.error(
                        f"Error in on_trade_detected callback: {e}"
                    )
        else:
            # Log occasionally for monitoring (every 100th event)
            if self._events_processed % 100 == 0:
                logger.debug(
                    f"BlockchainListener: {self._events_processed} events processed, "
                    f"{self._events_matched} matched"
                )

    def _decode_order_filled(self, log) -> Optional[OrderFilledEvent]:
        """Decode an OrderFilled event from raw log data."""
        # Handle both dict-like and AttributeDict
        topics = log.get("topics", []) if isinstance(log, dict) else getattr(log, "topics", [])
        data = log.get("data", b"") if isinstance(log, dict) else getattr(log, "data", b"")
        tx_hash = log.get("transactionHash", b"") if isinstance(log, dict) else getattr(log, "transactionHash", b"")
        block_num = log.get("blockNumber", 0) if isinstance(log, dict) else getattr(log, "blockNumber", 0)
        address = log.get("address", "") if isinstance(log, dict) else getattr(log, "address", "")

        if len(topics) < 3:
            return None

        # topic[0] = event signature (already matched by filter)
        # topic[1] = orderHash (indexed bytes32)
        # topic[2] = maker (indexed address) — padded to 32 bytes
        # topic[3] = taker (indexed address) — padded to 32 bytes

        def _topic_to_hex(t) -> str:
            if isinstance(t, bytes):
                return "0x" + t.hex()
            return str(t)

        def _topic_to_address(t) -> str:
            """Extract address from 32-byte topic (last 20 bytes)."""
            if isinstance(t, bytes):
                return AsyncWeb3.to_checksum_address("0x" + t[-20:].hex())
            hex_str = str(t)
            if hex_str.startswith("0x"):
                hex_str = hex_str[2:]
            return AsyncWeb3.to_checksum_address("0x" + hex_str[-40:])

        order_hash = _topic_to_hex(topics[1])
        maker = _topic_to_address(topics[2])

        # topic[3] might not exist if only 3 topics (shouldn't happen for OrderFilled)
        if len(topics) >= 4:
            taker = _topic_to_address(topics[3])
        else:
            taker = "0x" + "0" * 40

        # Decode non-indexed data:
        # makerAssetId (uint256) | takerAssetId (uint256) |
        # makerAmountFilled (uint256) | takerAmountFilled (uint256) | fee (uint256)
        if isinstance(data, str):
            data_bytes = bytes.fromhex(data[2:] if data.startswith("0x") else data)
        elif isinstance(data, bytes):
            data_bytes = data
        else:
            data_bytes = bytes(data)

        if len(data_bytes) < 160:  # 5 * 32 bytes
            logger.debug(f"OrderFilled data too short: {len(data_bytes)} bytes")
            return None

        maker_asset_id = int.from_bytes(data_bytes[0:32], "big")
        taker_asset_id = int.from_bytes(data_bytes[32:64], "big")
        maker_amount = int.from_bytes(data_bytes[64:96], "big")
        taker_amount = int.from_bytes(data_bytes[96:128], "big")
        fee = int.from_bytes(data_bytes[128:160], "big")

        # Format tx hash
        if isinstance(tx_hash, bytes):
            tx_hash_str = "0x" + tx_hash.hex()
        else:
            tx_hash_str = str(tx_hash)

        return OrderFilledEvent(
            tx_hash=tx_hash_str,
            block_number=int(block_num) if block_num else 0,
            contract=str(address),
            order_hash=order_hash,
            maker=maker,
            taker=taker,
            maker_asset_id=maker_asset_id,
            taker_asset_id=taker_asset_id,
            maker_amount_filled=maker_amount,
            taker_amount_filled=taker_amount,
            fee=fee,
        )
