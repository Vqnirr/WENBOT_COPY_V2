"""Application configuration loaded from environment variables."""

from pydantic_settings import BaseSettings
from pydantic import Field


class Settings(BaseSettings):
    # Telegram
    telegram_token: str = ""
    admin_chat_id: str = ""

    # Fees
    fees_wallet: str = ""
    platform_fee_rate: float = Field(default=0.01, ge=0, le=0.1)

    # Encryption
    encryption_key: str = ""

    # Monitoring
    # Default 2s for fast copy-trading. WebSocket handles instant detection;
    # L3 polling is the safety net. L1 CLOB WS handles fast detection.
    # 15s is enough as backup — saves API calls vs 2s.
    monitor_poll_interval: int = Field(default=15, ge=1, le=120)

    # DB & Redis
    postgres_password: str = ""  # used by docker-compose for PostgreSQL container
    db_url: str = "sqlite+aiosqlite:///./polybot.db"
    redis_url: str = "redis://redis:6379"

    # Bridge / On-ramp
    lifi_api_key: str = ""
    across_api_url: str = "https://across.to/api"
    bridge_slippage: float = 0.005
    transak_api_key: str = ""

    # Execution tuning
    max_concurrent_trades: int = Field(default=20, ge=1, le=200)
    collect_fees_onchain: bool = False

    # Polygon / Web3
    # RPC dédié pour Polygon (Alchemy, QuickNode, Ankr, etc.)
    # Exemple : https://polygon-mainnet.g.alchemy.com/v2/VOTRE_CLE
    polygon_rpc_url: str = ""

    # WebSocket RPC Polygon — pour écouter les événements blockchain en temps réel
    # Exemple : wss://polygon-mainnet.g.alchemy.com/v2/VOTRE_CLE
    # Si vide, le blockchain listener ne démarre pas (fallback polling seul)
    polygon_wss_url: str = ""

    # L2 Blockchain Listener — consomme beaucoup de quota Alchemy (1 get_logs par bloc)
    # Désactivé par défaut car L1 CLOB WS est plus rapide ET gratuit.
    # Activer seulement avec Alchemy Growth plan ou node dédié.
    enable_l2_blockchain: bool = False

    # Dashboard web
    dashboard_enabled: bool = True
    dashboard_port: int = Field(default=8080, ge=1024, le=65535)
    # URL publique du dashboard (si déployé derrière un reverse proxy)
    # Ex: https://dashboard.monbot.com — sinon on affiche localhost:<port>
    dashboard_url: str = ""

    # UI / Branding
    # URL d'une bannière (logo) pour le message d'accueil Telegram
    welcome_banner_url: str = ""

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8"}


settings = Settings()
