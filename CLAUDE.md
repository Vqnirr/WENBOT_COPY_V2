# CLAUDE.md — WENBOT_COPY_V2 (Bot Polymarket Copytrading)

## Vue d'ensemble

Bot Telegram de copytrading sur Polymarket. Il surveille les wallets de traders experts ("leaders"), détecte leurs trades en temps réel, et les reproduit automatiquement pour les utilisateurs ("followers").

**Stack** : Python 3.11+ / python-telegram-bot / SQLAlchemy async / PostgreSQL / Redis / Web3.py / Polygon

---

## Architecture du projet

```
bot/
├── main.py                  # Point d'entrée, registration des handlers
├── config.py                # Settings Pydantic (chargé depuis .env)
├── middleware.py             # Middleware Telegram
├── db/                      # Session async SQLAlchemy, migrations
├── handlers/                # Handlers Telegram
│   ├── menu.py              # Menu principal + positions + historique + traders + scanner + paper
│   ├── start.py             # Onboarding (/start) + création/import wallet
│   ├── settings.py          # Paramètres utilisateur (sizing, stop-loss, etc.)
│   ├── deposit.py           # Dépôt (carte, exchange, bridge)
│   ├── withdraw.py          # Retrait (conversation multi-étapes)
│   ├── balance.py           # /balance, /positions, /history (commandes directes)
│   ├── controls.py          # /pause, /resume, /stop, /help, /stats
│   ├── bridge.py            # Guide bridge SOL/ETH → Polygon
│   └── admin.py             # Panel admin (followers, frais, trades)
├── models/
│   ├── base.py              # DeclarativeBase + utcnow()
│   ├── user.py              # User (telegram_id, wallet, paper_balance, role)
│   ├── settings.py          # UserSettings (sizing, stop-loss, categories, followed_wallets)
│   ├── trade.py             # Trade (status, side, prix, PNL, settlement)
│   ├── fee.py               # FeeRecord (frais plateforme)
│   └── user_wallet.py       # UserWallet (multi-wallet, chain, encrypted_key)
├── services/
│   ├── polymarket.py         # Client API Polymarket (CLOB, prix, activité, ordres)
│   ├── copytrading.py        # Logique de copie (détection leader → exécution)
│   ├── scheduler.py          # Tâches planifiées (settlement, monitoring)
│   ├── report.py             # Génération rapports HTML/PDF (recap, stats)
│   ├── execution.py          # Exécution des trades (paper + live)
│   └── ...                   # Wallet, bridge, blockchain, etc.
├── utils/                    # Helpers (crypto, formatting, etc.)
└── web/                      # Dashboard web (templates HTML)
```

---

## Modèles de données clés

### Trade
- **Statuts** : `pending` → `confirmed` → `fee_paid` → `executing` → `filled` / `failed` / `cancelled` / `partially_filled`
- **Sides** : `buy` / `sell`
- **Champs critiques** : `is_settled` (marché résolu), `settlement_pnl`, `market_outcome`, `is_paper`, `token_id`, `shares`, `net_amount_usdc`, `price`
- **Relations** : `user` (FK), `fee_record` (1:1)

### User
- **Modes** : `paper_trading` (bool) — bascule paper/live
- **Wallet** : `wallet_address`, `encrypted_private_key` (AES-256-GCM)
- **Relations** : `settings` (1:1), `wallets` (1:N), `trades` (1:N), `fees` (1:N)

### UserSettings
- **Sizing** : `fixed` / `percent` / `proportional` / `kelly`
- **Risk** : `stop_loss_pct`, `take_profit_pct`, `max_trade_usdc`, `min_trade_usdc`, `max_slippage_cents`
- **Filtres** : `followed_wallets` (JSON list), `categories` (JSON), `blacklisted_markets` (JSON), `trader_filters` (JSON dict par wallet)

---

## Flux de navigation (callback_data)

### Menu principal (`menu_back`)
```
🏠 Menu principal
├── 👛 Wallets          → menu_balance
├── 📊 Positions        → menu_positions     (positions ouvertes, is_settled=False)
├── 📜 Historique       → menu_history       (marchés résolus + autres trades)
├── 💳 Déposer          → menu_deposit
├── 💸 Retirer          → menu_withdraw
├── 👥 Traders suivis   → menu_traders
├── 📡 Activité traders → menu_dashboard
├── 📋 Mes copies       → menu_recap
├── 🔍 Scanner traders  → menu_scanner
├── 📝 Paper Wallet     → menu_paper
├── ⚙️ Paramètres       → menu_settings
└── ❓ Aide             → menu_help
```

### Positions (`menu_positions`)
- Affiche UNIQUEMENT les trades `FILLED` + `BUY` + `is_settled=False`
- Boutons : `claim_positions`, `menu_history`, refresh, retour

### Historique (`menu_history`)
- **Section 1** : Marchés résolus (`FILLED` + `BUY` + `is_settled=True`) avec PNL
- **Section 2** : Autres trades (sells, failed, cancelled)

---

## API Polymarket — Points critiques

### Timestamps
- **L'API Polymarket attend des timestamps en MILLISECONDES**
- `get_activity_by_address()` : multiplie correctement par 1000 ✅
- `get_activity_paginated()` : multiplie par 1000 ✅ (corrigé — était en secondes avant)
- **REGLE** : Toujours vérifier que les timestamps envoyés à l'API sont en millisecondes

### Endpoints principaux
- `DATA_HOST/activity` : Historique d'activité (params: user, limit, type, start, end)
- `CLOB_HOST` : Ordres, prix, book
- Prix via `get_price(token_id)` → prix mid-book

---

## Rapports (report.py)

### build_recap_report_data
- Calcule les stats par timeframe : 1h, 24h, 7j, Tout
- **PNL réalisé** : Somme des `settlement_pnl` des trades settled dans le timeframe
- **PNL non-réalisé** : Calculé par trade ouvert dans le timeframe (pas le total global)
- **REGLE** : Les stats par timeframe doivent filtrer les données PAR timeframe, jamais utiliser un total global

---

## Agents de vérification

Les agents suivants doivent être utilisés pour valider toute modification du bot :

### Agent 1 : Audit des flux et boutons
**Objectif** : Vérifier que tous les boutons/callbacks mènent à des handlers existants et fonctionnels.

**Checklist** :
- [ ] Chaque `callback_data` dans un `InlineKeyboardButton` a un handler enregistré
- [ ] Chaque handler référencé dans `get_menu_handlers()`, `get_balance_handlers()`, etc. existe
- [ ] Les boutons de navigation (`menu_back`, `menu_positions`, `menu_history`) fonctionnent dans les deux sens
- [ ] Les ConversationHandlers ont des fallbacks corrects
- [ ] Aucun callback_data orphelin (bouton sans handler ou handler sans bouton)
- [ ] Les `_safe_edit` ne dépassent pas la limite Telegram (4096 chars)

**Commande** : Après toute modification de handlers/, lancer cet audit.

### Agent 2 : Cohérence inter-fonctionnalités
**Objectif** : S'assurer que les modifications dans un module n'introduisent pas d'incohérences dans les autres.

**Checklist** :
- [ ] Si on modifie la query dans `menu_positions`, vérifier que `menu_history` affiche le complémentaire
- [ ] Si on modifie le modèle Trade (champs, enums), vérifier TOUS les fichiers qui utilisent Trade
- [ ] Si on modifie `polymarket.py` (API calls), vérifier `report.py`, `copytrading.py`, `scheduler.py`
- [ ] Les données affichées dans Positions + Historique = totalité des trades (rien ne disparaît)
- [ ] Le PNL calculé dans positions correspond au PNL dans les rapports
- [ ] Le paper trading et le live trading utilisent les mêmes chemins d'affichage
- [ ] Les filtres de catégories/blacklist sont respectés partout

**Matrice de dépendances** :
```
menu_positions ←→ menu_history       (complémentaires : unsettled vs settled)
menu_positions ←→ report.py          (même calcul PNL non-réalisé)
polymarket.py  ←→ report.py          (timestamps, activité)
polymarket.py  ←→ copytrading.py     (exécution trades)
trade.py       ←→ TOUS les handlers  (champs du modèle)
settings.py    ←→ copytrading.py     (paramètres de sizing/filtres)
```

### Agent 3 : Expert Polymarket / Performance
**Objectif** : Contrôle de cohérence sur la rapidité et l'efficacité du bot.

**Checklist** :
- [ ] Latence de détection : temps entre trade du leader et détection par le bot
- [ ] Latence d'exécution : temps entre détection et ordre passé sur Polymarket
- [ ] Slippage réel vs configuré
- [ ] Les prix sont fetchés en parallèle (`asyncio.gather`) pas séquentiellement
- [ ] Pas de requêtes API redondantes (ex: même prix fetché 2 fois)
- [ ] Rate limiting respecté (pas de ban API)
- [ ] Settlement vérifié régulièrement (scheduler)
- [ ] Les WebSocket sont préférés au polling quand disponibles
- [ ] Gas mode correctement appliqué (normal/fast/ultra/instant)

---

## Erreurs connues et corrections — Registre

### [2026-03-23] Positions fermées restent dans "Positions"
- **Cause** : `menu_positions` requêtait tous les trades FILLED/BUY sans filtrer `is_settled`
- **Fix** : Ajout filtre `Trade.is_settled == False` dans la query
- **Leçon** : Positions = UNIQUEMENT unsettled. Historique = settled + autres.
- **Fichier** : `bot/handlers/menu.py`

### [2026-03-23] Rapports affichent 60 trades au lieu de quelques-uns
- **Cause** : `get_activity_paginated()` envoyait les timestamps en secondes au lieu de millisecondes
- **Fix** : Multiplier `start` et `end_cursor` par 1000
- **Leçon** : L'API Polymarket attend TOUJOURS des millisecondes. Vérifier toute nouvelle utilisation de timestamps.
- **Fichier** : `bot/services/polymarket.py`

### [2026-03-23] PNL non-réalisé identique pour tous les timeframes
- **Cause** : Utilisait `sum(p.pnl_usdc for p in open_positions)` (total global) au lieu de filtrer par timeframe
- **Fix** : Calcul du PNL non-réalisé uniquement pour les `tf_open_buys` (buys ouverts dans le timeframe)
- **Leçon** : Chaque stat par timeframe doit être calculée à partir des trades de CE timeframe, jamais un total pré-calculé.
- **Fichier** : `bot/services/report.py`

---

## Règles de développement

### Règles absolues
1. **Timestamps Polymarket** : Toujours en millisecondes (× 1000)
2. **Positions vs Historique** : Positions = `is_settled=False` UNIQUEMENT. Historique = `is_settled=True` + autres.
3. **PNL par timeframe** : Toujours filtrer les trades par timeframe, ne jamais utiliser un total global
4. **Cohérence** : Toute modification dans un handler doit être vérifiée dans les handlers liés (voir matrice)
5. **Pas de données perdues** : Positions + Historique doit couvrir 100% des trades

### Bonnes pratiques
- Fetch des prix en parallèle avec `asyncio.gather`
- Limiter les résultats Telegram à < 4096 caractères
- Toujours tester paper ET live mode
- Utiliser `_safe_edit` pour les éditions de messages
- Les `noqa: E712` sont nécessaires pour les comparaisons SQLAlchemy booléennes (`== True` / `== False`)
- Toujours importer `TradeSide` en plus de `TradeStatus` quand on filtre par `side`

### Avant chaque commit
1. Vérifier la matrice de dépendances ci-dessus
2. S'assurer que les boutons de navigation sont bidirectionnels
3. Vérifier que les timestamps sont en millisecondes
4. Confirmer que les stats par timeframe sont bien filtrées
5. Tester les cas limites : 0 trades, 1 trade, trades mixtes (paper + live)
