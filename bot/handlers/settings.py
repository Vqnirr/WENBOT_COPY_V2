"""Settings handler — /settings command with inline keyboard menus."""

import logging
import re
import time as _time
from typing import Optional

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    CommandHandler,
    CallbackQueryHandler,
    ConversationHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from bot.db.session import async_session
from bot.models.settings import SizingMode, GasMode, GAS_MODE_LABELS, GAS_PRIORITY_FEES
from bot.services.user_service import get_user_by_telegram_id, get_or_create_settings, update_setting

logger = logging.getLogger(__name__)


async def _analyze_trader_markets(wallet_address: str) -> dict:
    """Analyze a trader's recent activity and subscribe to their market patterns.

    Returns dict with analysis results:
        username, trade_count, patterns, total_subscribed
    """
    from bot.services.polymarket import polymarket_client

    result = {
        "username": "",
        "trade_count": 0,
        "patterns": {},
        "total_subscribed": 0,
    }

    try:
        # Get trader profile
        try:
            http = await polymarket_client._get_http()
            resp = await http.get(
                "https://polymarket.com/api/profile/userData",
                params={"address": wallet_address},
            )
            if resp.status_code == 200:
                profile = resp.json()
                result["username"] = (
                    profile.get("name")
                    or profile.get("pseudonym")
                    or profile.get("username")
                    or ""
                )
        except Exception:
            pass

        # Get recent activity
        activities = await polymarket_client.get_activity_by_address(
            wallet_address, limit=100
        )
        result["trade_count"] = len(activities)

        # Extract slug patterns
        slug_patterns: dict[str, dict] = {}
        token_ids: set[str] = set()

        for act in activities:
            if act.token_id:
                token_ids.add(act.token_id)
            if act.slug:
                pattern = re.sub(r"-\d{8,}$", "", act.slug)
                if pattern and pattern != act.slug:
                    if pattern not in slug_patterns:
                        slug_patterns[pattern] = {"count": 0}
                    slug_patterns[pattern]["count"] += 1

        # For each pattern, detect interval and fetch upcoming tokens
        for pattern, info in slug_patterns.items():
            if "5m" in pattern:
                interval = 300
                interval_label = "5 min"
            elif "15m" in pattern:
                interval = 900
                interval_label = "15 min"
            elif "1h" in pattern:
                interval = 3600
                interval_label = "1 heure"
            else:
                interval = 300
                interval_label = "récurrent"

            info["interval"] = interval_label
            info["token_count"] = 0

            # Fetch upcoming market tokens for this pattern
            now = int(_time.time())
            current_slot = (now // interval) * interval

            for offset in range(-1, 12):
                ts = current_slot + (offset * interval)
                slug = f"{pattern}-{ts}"
                try:
                    resp = await http.get(
                        "https://gamma-api.polymarket.com/events",
                        params={"slug": slug},
                    )
                    if resp.status_code == 200:
                        events = resp.json()
                        for ev in events:
                            for mkt in ev.get("markets", []):
                                if mkt.get("active") and not mkt.get("closed"):
                                    tids_raw = mkt.get("clobTokenIds", "")
                                    for tid in re.findall(r"\d{10,}", tids_raw):
                                        token_ids.add(tid)
                                        info["token_count"] += 1
                except Exception:
                    continue

        result["patterns"] = slug_patterns

        # Also get current positions tokens
        positions = await polymarket_client.get_positions_by_address(wallet_address)
        for p in positions:
            if p.token_id:
                token_ids.add(p.token_id)

        result["total_subscribed"] = len(token_ids)

        # Subscribe to all tokens immediately via L4's live subscription
        # (calls _on_new_token → instant CLOB WS subscribe, no 60s wait)
        if token_ids:
            try:
                import bot.services.monitor as monitor_mod
                # Find the running monitor instance to use its live subscribe
                for obj in vars(monitor_mod).values():
                    if isinstance(obj, monitor_mod.MultiMasterMonitor):
                        for tid in token_ids:
                            obj._live_subscribe_token(tid)
                        break
                logger.info(
                    f"Trader analysis: {len(token_ids)} tokens live-subscribed to L1"
                )
            except Exception as e:
                logger.warning(f"Failed to live-subscribe tokens: {e}")

    except Exception as e:
        logger.error(f"Trader analysis failed for {wallet_address[:10]}...: {e}")

    return result

# Conversation states
MAIN_MENU, EDIT_VALUE, ADD_WALLET = range(3)

# Setting display config
SETTING_LABELS = {
    "allocated_capital": ("💰 Capital alloué", "USDC"),
    "sizing_mode": ("📊 Mode de sizing", ""),
    "fixed_amount": ("💵 Mise fixe", "USDC"),
    "percent_per_trade": ("📈 % par trade", "%"),
    "multiplier": ("🎚️ Multiplicateur", "x"),
    "stop_loss_pct": ("🛑 Stop-loss global", "%"),
    "take_profit_pct": ("🎯 Take-profit global", "%"),
    "max_trade_usdc": ("✅ Mise max", "USDC"),
    "min_trade_usdc": ("❌ Mise min", "USDC"),
    "max_slippage_cents": ("📏 Slippage max", "centimes"),
    "copy_delay_seconds": ("⏱️ Délai de copie", "s"),
    "manual_confirmation": ("🔔 Confirmation manuelle", ""),
    "confirmation_threshold_usdc": ("🔔 Seuil confirmation", "USDC"),
    "auto_bridge_sol": ("🌉 Auto-bridge SOL", ""),
}

# Descriptions détaillées avec exemples pour chaque option
SETTING_DESCRIPTIONS = {
    "allocated_capital": (
        "💰 **Capital alloué**\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "Le budget total que le bot peut utiliser pour copier des trades.\n\n"
        "**Comment ça marche :**\n"
        "Le bot utilise ce montant pour calculer la taille de vos positions "
        "(en mode % ou proportionnel).\n\n"
        "**Exemple :**\n"
        "Capital = 500 USDC, mode % à 10%\n"
        "→ Chaque trade fera 50 USDC\n\n"
        "📊 Valeurs possibles : **0.01 — 1 000 000 USDC**\n\n"
        "Envoyez le nouveau montant en USDC :"
    ),
    "fixed_amount": (
        "💵 **Mise fixe par trade**\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "Chaque trade copié utilisera exactement ce montant.\n\n"
        "**Comment ça marche :**\n"
        "Peu importe combien le master trader mise, votre trade "
        "sera toujours de ce montant fixe.\n\n"
        "**Exemple :**\n"
        "Mise fixe = 10 USDC\n"
        "→ Le master mise 500 USDC ? Vous misez 10 USDC\n"
        "→ Le master mise 5 USDC ? Vous misez 10 USDC\n\n"
        "📊 Valeurs possibles : **0.01 — 100 000 USDC**\n\n"
        "Envoyez le nouveau montant en USDC :"
    ),
    "percent_per_trade": (
        "📈 **Pourcentage par trade**\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "Chaque trade = un pourcentage de votre capital alloué.\n\n"
        "**Comment ça marche :**\n"
        "Le bot calcule automatiquement la mise à partir de votre "
        "capital alloué et du % choisi.\n\n"
        "**Exemple :**\n"
        "Capital = 1000 USDC, % par trade = 5%\n"
        "→ Chaque trade fera 50 USDC (5% de 1000)\n\n"
        "📊 Valeurs possibles : **0.1 — 100 %**\n\n"
        "Envoyez le nouveau pourcentage :"
    ),
    "multiplier": (
        "🎚️ **Multiplicateur**\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "Multiplie la taille de vos trades par rapport au master.\n\n"
        "**Comment ça marche :**\n"
        "En mode proportionnel ou Kelly, la taille calculée est "
        "multipliée par ce facteur.\n\n"
        "**Exemples :**\n"
        "• 0.5x = moitié de la taille du master\n"
        "• 1.0x = même taille que le master\n"
        "• 2.0x = le double du master\n\n"
        "📊 Valeurs possibles : **0.1 — 5.0**\n\n"
        "Envoyez le nouveau multiplicateur :"
    ),
    "stop_loss_pct": (
        "🛑 **Seuil du Stop-Loss**\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "Si vos pertes totales dépassent ce pourcentage de votre "
        "capital, le bot arrête automatiquement de copier.\n\n"
        "**Comment ça marche :**\n"
        "Le bot calcule la perte globale sur TOUTES vos positions. "
        "Si elle dépasse le seuil → arrêt complet du copytrading.\n\n"
        "**Exemple :**\n"
        "Capital = 1000 USDC, Stop-loss = 20%\n"
        "→ Arrêt si vos pertes atteignent 200 USDC\n\n"
        "📊 Valeurs possibles : **1 — 100 %**\n\n"
        "Envoyez le nouveau seuil en % :"
    ),
    "take_profit_pct": (
        "🎯 **Seuil du Take-Profit**\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "Si vos gains totaux dépassent ce pourcentage de votre "
        "capital, le bot arrête automatiquement de copier.\n\n"
        "**Comment ça marche :**\n"
        "Le bot calcule le gain global sur TOUTES vos positions. "
        "Si il dépasse le seuil → arrêt du copytrading pour "
        "sécuriser les profits.\n\n"
        "**Exemple :**\n"
        "Capital = 1000 USDC, Take-profit = 50%\n"
        "→ Arrêt si vos gains atteignent 500 USDC\n\n"
        "📊 Valeurs possibles : **1 — 1000 %**\n\n"
        "Envoyez le nouveau seuil en % :"
    ),
    "max_trade_usdc": (
        "✅ **Mise maximale par trade**\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "Plafond de sécurité : aucun trade ne dépassera ce montant.\n\n"
        "**Comment ça marche :**\n"
        "Peu importe le mode de sizing, si le montant calculé "
        "dépasse cette limite, il sera réduit au plafond.\n\n"
        "**Exemple :**\n"
        "Mode % = 10%, Capital = 5000 USDC, Mise max = 100 USDC\n"
        "→ Calcul = 500 USDC, mais plafond = 100 USDC\n\n"
        "📊 Valeurs possibles : **0.1 — 100 000 USDC**\n\n"
        "Envoyez le nouveau plafond en USDC :"
    ),
    "max_slippage_cents": (
        "📏 **Slippage maximum (centimes)**\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "Écart de prix maximum accepté entre le prix du master "
        "et le prix actuel du marché.\n\n"
        "**Comment ça marche :**\n"
        "Quand le master achète à 0.55, si le prix actuel est "
        "monté à 0.62 (+7¢), le trade est bloqué car trop cher.\n\n"
        "**Exemples :**\n"
        "• 5¢ = bloque si le prix a bougé de plus de 5 centimes\n"
        "• 10¢ = plus tolérant, accepte des écarts plus grands\n"
        "• 3¢ = très strict, très peu de slippage accepté\n\n"
        "📊 Valeurs possibles : **1 — 50 centimes**\n\n"
        "Envoyez le slippage max en centimes :"
    ),
    "min_trade_usdc": (
        "❌ **Mise minimale par trade**\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "Plancher de sécurité : les trades trop petits sont ignorés.\n\n"
        "**Comment ça marche :**\n"
        "Si le montant calculé est en-dessous de cette limite, "
        "le trade n'est pas copié (trop petit pour être rentable "
        "après les frais).\n\n"
        "**Exemple :**\n"
        "Mise min = 5 USDC\n"
        "→ Un trade de 2 USDC sera ignoré\n"
        "→ Un trade de 10 USDC sera copié\n\n"
        "📊 Valeurs possibles : **0.01 — 10 000 USDC**\n\n"
        "Envoyez le nouveau plancher en USDC :"
    ),
    "copy_delay_seconds": (
        "⏱️ **Délai de copie**\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "Temps d'attente avant de copier un trade du master.\n\n"
        "**Comment ça marche :**\n"
        "Quand le master ouvre une position, le bot attend ce "
        "délai avant de copier. Utile pour éviter de copier des "
        "trades que le master annule rapidement.\n\n"
        "**Exemples :**\n"
        "• 0s = copie instantanée (recommandé)\n"
        "• 30s = attend 30 secondes avant de copier\n"
        "• 300s = attend 5 minutes\n\n"
        "📊 Valeurs possibles : **0 — 3600 secondes**\n\n"
        "Envoyez le nouveau délai en secondes :"
    ),
    "confirmation_threshold_usdc": (
        "🔔 **Seuil de confirmation**\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "Au-dessus de ce montant, le bot demande votre confirmation "
        "avant de copier un trade.\n\n"
        "**Comment ça marche :**\n"
        "Même si la confirmation manuelle est désactivée, les trades "
        "dépassant ce seuil nécessitent votre approbation.\n\n"
        "**Exemple :**\n"
        "Seuil = 50 USDC\n"
        "→ Trade de 30 USDC = copié automatiquement\n"
        "→ Trade de 100 USDC = le bot vous demande avant\n\n"
        "📊 Valeurs possibles : **0.01 — 100 000 USDC**\n\n"
        "Envoyez le nouveau seuil en USDC :"
    ),
    "max_expiry_days": (
        "📅 **Expiration maximale**\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "Ne copie que les marchés qui expirent dans les N prochains jours.\n\n"
        "**Comment ça marche :**\n"
        "Filtre les marchés trop lointains pour concentrer le capital "
        "sur des résolutions proches.\n\n"
        "**Exemple :**\n"
        "Expiry max = 30 jours\n"
        "→ Marché qui expire dans 7 jours = copié\n"
        "→ Marché qui expire dans 90 jours = ignoré\n\n"
        "📊 Valeurs possibles : **1 — 365 jours**\n\n"
        "Envoyez le nombre de jours maximum :"
    ),
}


async def settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Afficher le menu principal des paramètres.

    Fonctionne à la fois via /settings et via le bouton \"⚙️ Paramètres\" du menu.
    """
    tg_user = update.effective_user

    async with async_session() as session:
        user = await get_user_by_telegram_id(session, tg_user.id)
        if not user:
            # Commande directe
            if update.message:
                await update.message.reply_text(
                    "❌ Compte non trouvé. Utilisez /start pour vous inscrire."
                )
            else:
                # Depuis un callback, on édite simplement le message courant
                query = update.callback_query
                if query:
                    await query.answer()
                    await query.edit_message_text(
                        "❌ Compte non trouvé. Utilisez /start pour vous inscrire."
                    )
            return ConversationHandler.END

        us = await get_or_create_settings(session, user)
        text, keyboard = _build_main_menu(us, user.paper_trading)

    # Si on vient d'une commande /settings
    if update.message:
        await update.message.reply_text(
            text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(keyboard)
        )
    else:
        # Si on vient du bouton \"⚙️ Paramètres\" (callback menu_settings)
        query = update.callback_query
        if query:
            await query.answer()
            await query.edit_message_text(
                text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(keyboard)
            )

    return MAIN_MENU


def _build_main_menu(us, paper_trading: bool) -> tuple[str, list]:
    """Build the settings display text and keyboard."""

    wallets = us.followed_wallets or []
    wallet_display = f"**{len(wallets)}** trader(s)" if wallets else "**Aucun**"

    # Ligne descriptive selon le mode de sizing
    if us.sizing_mode == SizingMode.FIXED:
        sizing_line = (
            f"📊 Sizing : **Fixe** — **{us.fixed_amount:.2f} USDC** par trade\n"
        )
    elif us.sizing_mode == SizingMode.PERCENT:
        sizing_line = (
            f"📊 Sizing : **% du capital** — "
            f"**{us.percent_per_trade:.1f}%** de {us.allocated_capital:.0f} USDC\n"
        )
    elif us.sizing_mode == SizingMode.PROPORTIONAL:
        sizing_line = (
            f"📊 Sizing : **Proportionnel** — **{us.multiplier}x** du master\n"
        )
    else:
        sizing_line = (
            f"📊 Sizing : **Kelly** — multiplicateur **{us.multiplier}x**\n"
        )

    # Stop-loss display
    sl_enabled = getattr(us, "stop_loss_enabled", True)
    if sl_enabled:
        sl_line = f"🛑 Stop-loss : **Activé — {us.stop_loss_pct:.0f}%**\n"
    else:
        sl_line = "🛑 Stop-loss : **Désactivé**\n"

    # Take-profit display
    tp_enabled = getattr(us, "take_profit_enabled", False)
    tp_pct = getattr(us, "take_profit_pct", 50.0)
    if tp_enabled:
        tp_line = f"🎯 Take-profit : **Activé — {tp_pct:.0f}%**\n"
    else:
        tp_line = "🎯 Take-profit : **Désactivé**\n"

    # Gas mode display
    gas_mode = getattr(us, "gas_mode", GasMode.FAST)
    gas_label = GAS_MODE_LABELS.get(gas_mode, "🚀 Fast")

    text = (
        "⚙️ **PARAMÈTRES DE COPYTRADE**\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"👤 Traders suivis : {wallet_display}\n"
        f"💰 Capital alloué : **{us.allocated_capital:.2f} USDC**\n"
        f"{sizing_line}"
        f"{sl_line}"
        f"{tp_line}"
        f"📏 Bornes : **{us.min_trade_usdc:.2f}** — **{us.max_trade_usdc:.2f} USDC**\n"
        f"⏱️ Délai de copie : **{us.copy_delay_seconds}s**\n"
        f"🔔 Confirmation : **{'Oui' if us.manual_confirmation else 'Non'}**\n"
        f"⛽ Gas : **{gas_label}**\n"
        f"🌉 Auto-bridge SOL : **{'Activé' if us.auto_bridge_sol else 'Désactivé'}**\n"
        f"📝 Paper Trading : **{'Oui (simulation)' if paper_trading else 'Non (réel)'}**\n"
    )

    keyboard: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton("👤 Traders suivis", callback_data="set_followed")],
        [
            InlineKeyboardButton("💰 Capital", callback_data="set_allocated_capital"),
            InlineKeyboardButton("📊 Sizing", callback_data="set_sizing_mode"),
        ],
    ]

    # Bouton dédié pour régler le montant clé selon le mode choisi
    if us.sizing_mode == SizingMode.FIXED:
        keyboard.append(
            [InlineKeyboardButton("💵 Montant fixe par trade", callback_data="set_fixed_amount")]
        )
    elif us.sizing_mode == SizingMode.PERCENT:
        keyboard.append(
            [InlineKeyboardButton("📈 % du capital par trade", callback_data="set_percent_per_trade")]
        )

    # SL / TP
    sl_btn_label = f"🛑 Stop-loss {'ON' if sl_enabled else 'OFF'}"
    tp_btn_label = f"🎯 Take-profit {'ON' if tp_enabled else 'OFF'}"
    keyboard.append([
        InlineKeyboardButton(sl_btn_label, callback_data="set_stop_loss_menu"),
        InlineKeyboardButton(tp_btn_label, callback_data="set_take_profit_menu"),
    ])

    keyboard.extend([
        [InlineKeyboardButton("📏 Bornes min/max", callback_data="set_advanced_limits")],
        [
            InlineKeyboardButton("⏱️ Délai copie", callback_data="set_copy_delay_seconds"),
            InlineKeyboardButton("🔔 Confirmation", callback_data="set_manual_confirmation"),
        ],
        [
            InlineKeyboardButton("⛽ Vitesse Gas", callback_data="set_gas_mode"),
            InlineKeyboardButton("🌉 Bridge SOL", callback_data="set_auto_bridge_sol"),
        ],
        [
            InlineKeyboardButton(
                f"📝 Paper {'ON' if paper_trading else 'OFF'}",
                callback_data="set_paper_trading",
            ),
        ],
        [InlineKeyboardButton("⚙️ Avancé", callback_data="set_advanced")],
        [InlineKeyboardButton("🏠 Menu principal", callback_data="set_close")],
    ])
    return text, keyboard


async def setting_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle a setting button press."""
    query = update.callback_query
    await query.answer()

    data = query.data  # e.g., "set_allocated_capital"
    field = context.user_data.pop("_force_field", None) or data.replace("set_", "")

    if field == "close":
        from bot.handlers.menu import _send_main_menu
        await _send_main_menu(query.message, query.from_user)
        return ConversationHandler.END

    if field == "advanced":
        keyboard = [
            [
                InlineKeyboardButton("📋 Catégories", callback_data="set_categories"),
                InlineKeyboardButton("🚫 Blacklist", callback_data="set_blacklisted_markets"),
            ],
            [
                InlineKeyboardButton("📅 Expiry max", callback_data="set_max_expiry_days"),
                InlineKeyboardButton("🔔 Seuil confirm.", callback_data="set_confirmation_threshold_usdc"),
            ],
            [
                InlineKeyboardButton(
                    "🔍 Gamma ON/OFF", callback_data="set_use_gamma_monitor"
                ),
                InlineKeyboardButton(
                    "🔍 WebSocket ON/OFF", callback_data="set_use_ws_monitor"
                ),
            ],
            [InlineKeyboardButton("⬅️ Retour", callback_data="set_back_main")],
        ]
        await query.edit_message_text(
            "⚙️ **Paramètres avancés**\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "**📋 Catégories** — Filtrer par catégorie de marché\n"
            "**🚫 Blacklist** — Exclure des marchés spécifiques\n"
            "**📅 Expiry max** — Ne copier que les marchés proches\n"
            "**🔔 Seuil confirm.** — Montant au-dessus duquel le bot demande confirmation\n"
            "**🔍 Gamma/WebSocket** — Choisir comment suivre les masters",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        return MAIN_MENU

    if field == "advanced_limits":
        async with async_session() as session:
            user = await get_user_by_telegram_id(session, query.from_user.id)
            us = await get_or_create_settings(session, user)

        slip = getattr(us, 'max_slippage_cents', 5.0)
        keyboard = [
            [InlineKeyboardButton(
                f"✅ Mise max : {us.max_trade_usdc:.2f} USDC",
                callback_data="set_max_trade_usdc",
            )],
            [InlineKeyboardButton(
                f"❌ Mise min : {us.min_trade_usdc:.2f} USDC",
                callback_data="set_min_trade_usdc",
            )],
            [InlineKeyboardButton(
                f"📏 Slippage max : {slip:.0f}¢",
                callback_data="set_max_slippage_cents",
            )],
            [InlineKeyboardButton("⬅️ Retour", callback_data="set_back_main")],
        ]
        await query.edit_message_text(
            "📏 **Bornes & protections**\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "Ces limites s'appliquent quel que soit le mode de sizing.\n"
            "Elles servent de garde-fou pour protéger votre capital.\n\n"
            f"• **Mise max** : plafond à **{us.max_trade_usdc:.2f} USDC**\n"
            "  → Aucun trade ne dépassera ce montant\n\n"
            f"• **Mise min** : plancher à **{us.min_trade_usdc:.2f} USDC**\n"
            "  → Les trades trop petits seront ignorés\n\n"
            f"• **Slippage max** : **{slip:.0f} centimes**\n"
            "  → Si le prix a bougé de plus de X¢ vs le master, trade bloqué",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        return MAIN_MENU

    # ── Stop-loss sub-menu ──
    if field == "stop_loss_menu":
        async with async_session() as session:
            user = await get_user_by_telegram_id(session, query.from_user.id)
            us = await get_or_create_settings(session, user)

        sl_enabled = getattr(us, "stop_loss_enabled", True)
        toggle_label = "❌ Désactiver" if sl_enabled else "✅ Activer"

        keyboard = [
            [InlineKeyboardButton(toggle_label, callback_data="set_stop_loss_toggle")],
            [InlineKeyboardButton(
                f"✏️ Modifier le seuil ({us.stop_loss_pct:.0f}%)",
                callback_data="set_stop_loss_pct",
            )],
            [InlineKeyboardButton("⬅️ Retour", callback_data="set_back_main")],
        ]

        status = f"**Activé — {us.stop_loss_pct:.0f}%**" if sl_enabled else "**Désactivé**"
        await query.edit_message_text(
            "🛑 **Stop-Loss Global**\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            f"État actuel : {status}\n\n"
            "**Comment ça marche :**\n"
            "Si vos pertes totales sur TOUTES vos positions dépassent "
            "le seuil choisi, le bot arrête automatiquement de copier "
            "de nouveaux trades. Vos positions existantes restent ouvertes.\n\n"
            "**Exemple :**\n"
            f"Capital = {us.allocated_capital:.0f} USDC, Stop-loss = {us.stop_loss_pct:.0f}%\n"
            f"→ Arrêt si vos pertes atteignent "
            f"{us.allocated_capital * us.stop_loss_pct / 100:.0f} USDC\n\n"
            "💡 Le stop-loss se réinitialise automatiquement après 1h.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        return MAIN_MENU

    if field == "stop_loss_toggle":
        async with async_session() as session:
            user = await get_user_by_telegram_id(session, query.from_user.id)
            us = await get_or_create_settings(session, user)
            current = getattr(us, "stop_loss_enabled", True)
            await update_setting(session, us, "stop_loss_enabled", not current)
            await session.refresh(us)
            text, keyboard = _build_main_menu(us, user.paper_trading)
        status = "désactivé" if current else "activé"
        await query.edit_message_text(
            f"✅ Stop-loss **{status}**\n\n" + text,
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        return MAIN_MENU

    # ── Take-profit sub-menu ──
    if field == "take_profit_menu":
        async with async_session() as session:
            user = await get_user_by_telegram_id(session, query.from_user.id)
            us = await get_or_create_settings(session, user)

        tp_enabled = getattr(us, "take_profit_enabled", False)
        tp_pct = getattr(us, "take_profit_pct", 50.0)
        toggle_label = "❌ Désactiver" if tp_enabled else "✅ Activer"

        keyboard = [
            [InlineKeyboardButton(toggle_label, callback_data="set_take_profit_toggle")],
            [InlineKeyboardButton(
                f"✏️ Modifier le seuil ({tp_pct:.0f}%)",
                callback_data="set_take_profit_pct",
            )],
            [InlineKeyboardButton("⬅️ Retour", callback_data="set_back_main")],
        ]

        status = f"**Activé — {tp_pct:.0f}%**" if tp_enabled else "**Désactivé**"
        await query.edit_message_text(
            "🎯 **Take-Profit Global**\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            f"État actuel : {status}\n\n"
            "**Comment ça marche :**\n"
            "Si vos gains totaux sur TOUTES vos positions dépassent "
            "le seuil choisi, le bot arrête automatiquement de copier "
            "pour sécuriser vos profits. Vos positions restent ouvertes.\n\n"
            "**Exemple :**\n"
            f"Capital = {us.allocated_capital:.0f} USDC, Take-profit = {tp_pct:.0f}%\n"
            f"→ Arrêt si vos gains atteignent "
            f"{us.allocated_capital * tp_pct / 100:.0f} USDC\n\n"
            "💡 Idéal pour sécuriser les gains et réinvestir manuellement.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        return MAIN_MENU

    if field == "take_profit_toggle":
        async with async_session() as session:
            user = await get_user_by_telegram_id(session, query.from_user.id)
            us = await get_or_create_settings(session, user)
            current = getattr(us, "take_profit_enabled", False)
            await update_setting(session, us, "take_profit_enabled", not current)
            await session.refresh(us)
            text, keyboard = _build_main_menu(us, user.paper_trading)
        status = "désactivé" if current else "activé"
        await query.edit_message_text(
            f"✅ Take-profit **{status}**\n\n" + text,
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        return MAIN_MENU

    # ── Gas mode sub-menu ──
    if field == "gas_mode":
        async with async_session() as session:
            user = await get_user_by_telegram_id(session, query.from_user.id)
            us = await get_or_create_settings(session, user)

        current_mode = getattr(us, "gas_mode", GasMode.FAST)
        keyboard = []
        for mode in GasMode:
            label = GAS_MODE_LABELS[mode]
            if mode == current_mode:
                label = f"✅ {label}"
            keyboard.append([InlineKeyboardButton(label, callback_data=f"set_gas_{mode.value}")])
        keyboard.append([InlineKeyboardButton("⬅️ Retour", callback_data="set_back_main")])

        await query.edit_message_text(
            "⛽ **Vitesse du Gas (Priority Fee)**\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "Contrôle la vitesse de confirmation de vos transactions sur Polygon.\n\n"
            "**Comment ça marche :**\n"
            "Plus le priority fee est élevé, plus vos transactions sont "
            "incluses rapidement dans un bloc. Cela coûte un peu plus de POL.\n\n"
            f"**Mode actuel : {GAS_MODE_LABELS[current_mode]}**\n\n"
            "💡 **Normal** = ~0.001 POL/tx\n"
            "💡 **Instant** = ~0.005 POL/tx\n\n"
            "La différence est minime (< $0.01), mais le gain de vitesse "
            "peut être significatif pour le copytrading.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        return MAIN_MENU

    # Handle gas mode selection (set_gas_normal, set_gas_fast, etc.)
    if field.startswith("gas_"):
        gas_value = field.replace("gas_", "")
        try:
            new_mode = GasMode(gas_value)
        except ValueError:
            await query.edit_message_text("❌ Mode de gas invalide.")
            return MAIN_MENU

        async with async_session() as session:
            user = await get_user_by_telegram_id(session, query.from_user.id)
            us = await get_or_create_settings(session, user)
            await update_setting(session, us, "gas_mode", new_mode)
            await session.refresh(us)
            text, keyboard = _build_main_menu(us, user.paper_trading)
        await query.edit_message_text(
            f"✅ Gas passé en **{GAS_MODE_LABELS[new_mode]}**\n\n" + text,
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        return MAIN_MENU

    if field == "back_main":
        async with async_session() as session:
            user = await get_user_by_telegram_id(session, query.from_user.id)
            us = await get_or_create_settings(session, user)
            text, keyboard = _build_main_menu(us, user.paper_trading)
        await query.edit_message_text(
            text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(keyboard)
        )
        return MAIN_MENU

    # ── Categories filter sub-menu ──
    if field == "categories":
        ALL_CATEGORIES = [
            ("🪙 Crypto", "Crypto"),
            ("🏛️ Politics", "Politics"),
            ("⚽ Sports", "Sports"),
            ("📈 Economy", "Economy"),
            ("🎬 Entertainment", "Entertainment"),
            ("💻 Tech", "Tech"),
            ("🌤️ Weather", "Weather"),
            ("🔬 Science", "Science"),
        ]
        async with async_session() as session:
            user = await get_user_by_telegram_id(session, query.from_user.id)
            us = await get_or_create_settings(session, user)
            active_cats = list(us.categories or [])

        keyboard = []
        for label, cat_key in ALL_CATEGORIES:
            is_active = cat_key in active_cats
            btn_label = f"✅ {label}" if is_active else f"⬜ {label}"
            keyboard.append([InlineKeyboardButton(
                btn_label, callback_data=f"set_cat_toggle_{cat_key}"
            )])
        keyboard.append([InlineKeyboardButton("🔄 Tout activer", callback_data="set_cat_all")])
        keyboard.append([InlineKeyboardButton("❌ Tout désactiver", callback_data="set_cat_none")])
        keyboard.append([InlineKeyboardButton("⬅️ Retour", callback_data="set_advanced")])

        n_active = len(active_cats)
        filter_status = f"**{n_active}/{len(ALL_CATEGORIES)}** catégories actives" if active_cats else "**Aucun filtre** (tous les marchés copiés)"
        await query.edit_message_text(
            "📋 **Filtre par catégorie de marché**\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            f"État : {filter_status}\n\n"
            "**Comment ça marche :**\n"
            "Si vous activez des catégories, seuls les marchés "
            "correspondants seront copiés. Si aucune catégorie n'est "
            "sélectionnée, tous les marchés sont copiés.\n\n"
            "Cliquez pour activer/désactiver :",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        return MAIN_MENU

    # Handle category toggle
    if field.startswith("cat_toggle_"):
        cat_key = field.replace("cat_toggle_", "")
        async with async_session() as session:
            user = await get_user_by_telegram_id(session, query.from_user.id)
            us = await get_or_create_settings(session, user)
            cats = list(us.categories or [])
            if cat_key in cats:
                cats.remove(cat_key)
            else:
                cats.append(cat_key)
            await update_setting(session, us, "categories", cats)
        # Re-display the categories menu
        context.user_data["_force_field"] = "categories"
        return await setting_selected(update, context)

    if field == "cat_all":
        ALL_CAT_KEYS = ["Crypto", "Politics", "Sports", "Economy", "Entertainment", "Tech", "Weather", "Science"]
        async with async_session() as session:
            user = await get_user_by_telegram_id(session, query.from_user.id)
            us = await get_or_create_settings(session, user)
            await update_setting(session, us, "categories", ALL_CAT_KEYS)
        context.user_data["_force_field"] = "categories"
        return await setting_selected(update, context)

    if field == "cat_none":
        async with async_session() as session:
            user = await get_user_by_telegram_id(session, query.from_user.id)
            us = await get_or_create_settings(session, user)
            await update_setting(session, us, "categories", [])
        context.user_data["_force_field"] = "categories"
        return await setting_selected(update, context)

    # ── Blacklisted markets sub-menu ──
    if field == "blacklisted_markets":
        async with async_session() as session:
            user = await get_user_by_telegram_id(session, query.from_user.id)
            us = await get_or_create_settings(session, user)
            blacklist = list(us.blacklisted_markets or [])

        keyboard = []
        for i, market_id in enumerate(blacklist):
            short = f"{market_id[:8]}...{market_id[-4:]}" if len(market_id) > 14 else market_id
            keyboard.append([InlineKeyboardButton(
                f"❌ Retirer {short}", callback_data=f"set_bl_rm_{i}"
            )])
        keyboard.append([InlineKeyboardButton("➕ Ajouter un marché", callback_data="set_bl_add")])
        keyboard.append([InlineKeyboardButton("⬅️ Retour", callback_data="set_advanced")])

        n = len(blacklist)
        await query.edit_message_text(
            "🚫 **Marchés blacklistés**\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            f"**{n}** marché(s) blacklisté(s)\n\n"
            "**Comment ça marche :**\n"
            "Les trades sur ces marchés ne seront jamais copiés, "
            "même si le master trader y entre.\n\n"
            "Pour ajouter un marché, cliquez « ➕ Ajouter » et "
            "envoyez l'ID du marché (condition_id Polymarket).",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        return MAIN_MENU

    if field.startswith("bl_rm_"):
        idx = int(field.replace("bl_rm_", ""))
        async with async_session() as session:
            user = await get_user_by_telegram_id(session, query.from_user.id)
            us = await get_or_create_settings(session, user)
            blacklist = list(us.blacklisted_markets or [])
            if 0 <= idx < len(blacklist):
                removed = blacklist.pop(idx)
                await update_setting(session, us, "blacklisted_markets", blacklist)
        context.user_data["_force_field"] = "blacklisted_markets"
        return await setting_selected(update, context)

    if field == "bl_add":
        context.user_data["editing_field"] = "blacklist_add"
        keyboard = [[InlineKeyboardButton("⬅️ Retour", callback_data="set_blacklisted_markets")]]
        await query.edit_message_text(
            "🚫 **Ajouter un marché à la blacklist**\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "Envoyez l'ID du marché (condition_id) à blacklister.\n\n"
            "💡 Vous trouverez cet ID dans l'URL Polymarket du marché "
            "ou dans les détails d'un trade copié.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        return EDIT_VALUE

    # Toggle fields (boolean)
    if field in ("manual_confirmation", "auto_bridge_sol", "use_gamma_monitor", "use_ws_monitor"):
        async with async_session() as session:
            user = await get_user_by_telegram_id(session, query.from_user.id)
            us = await get_or_create_settings(session, user)
            current = getattr(us, field)

            if field == "use_gamma_monitor" and current and not getattr(us, "use_ws_monitor", False):
                await update_setting(session, us, "use_gamma_monitor", False)
                await update_setting(session, us, "use_ws_monitor", True)
            elif field == "use_ws_monitor" and current and not getattr(us, "use_gamma_monitor", True):
                await update_setting(session, us, "use_ws_monitor", False)
                await update_setting(session, us, "use_gamma_monitor", True)
            else:
                new_val = not current
                await update_setting(session, us, field, new_val)

            await session.refresh(us)
            text, keyboard = _build_main_menu(us, user.paper_trading)
        await query.edit_message_text(
            text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(keyboard)
        )
        return MAIN_MENU

    if field == "paper_trading":
        async with async_session() as session:
            user = await get_user_by_telegram_id(session, query.from_user.id)

            if user.paper_trading:
                # Switching from PAPER → LIVE: show warning, require confirmation
                keyboard = [
                    [InlineKeyboardButton(
                        "⚠️ OUI, passer en LIVE (argent réel)",
                        callback_data="set_confirm_live_mode",
                    )],
                    [InlineKeyboardButton("❌ Non, rester en Paper", callback_data="set_back_main")],
                ]
                await query.edit_message_text(
                    "🚨 **ATTENTION — MODE LIVE (ARGENT RÉEL)**\n"
                    "━━━━━━━━━━━━━━━━━━━━\n\n"
                    "⚠️ **Vous êtes sur le point de passer en mode LIVE.**\n\n"
                    "En mode LIVE :\n"
                    "• Le bot utilisera vos **vrais USDC** pour trader\n"
                    "• Les frais de gas (POL) seront **réellement dépensés**\n"
                    "• Les trades seront **irréversibles**\n"
                    "• 1% de frais sera prélevé **en USDC réel**\n\n"
                    "💰 Votre wallet actif : `" + (user.wallet_address or "non configuré")[:20] + "...`\n\n"
                    "**Êtes-vous absolument sûr(e) ?**",
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup(keyboard),
                )
                return MAIN_MENU
            else:
                # Switching from LIVE → PAPER: safe, no confirmation needed
                user.paper_trading = True
                user.live_mode_confirmed = False
                await session.commit()
                us = await get_or_create_settings(session, user)
                text, keyboard = _build_main_menu(us, user.paper_trading)

        await query.edit_message_text(
            "✅ Mode **Paper Trading (simulation)** activé.\n"
            "Vos vrais USDC ne seront plus utilisés.\n\n" + text,
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        return MAIN_MENU

    if field == "confirm_live_mode":
        # Second confirmation step — actually switch to live
        async with async_session() as session:
            user = await get_user_by_telegram_id(session, query.from_user.id)
            user.paper_trading = False
            user.live_mode_confirmed = True
            await session.commit()
            us = await get_or_create_settings(session, user)
            text, keyboard = _build_main_menu(us, user.paper_trading)

        logger.warning(
            f"⚠️ User {query.from_user.id} switched to LIVE mode "
            f"(wallet: {user.wallet_address})"
        )

        await query.edit_message_text(
            "🔴 **MODE LIVE ACTIVÉ**\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "Le bot utilisera désormais vos **vrais USDC** pour copier les trades.\n\n"
            "💡 Pour revenir en mode simulation, appuyez sur "
            "« 📝 Paper OFF » dans les paramètres.\n\n" + text,
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        return MAIN_MENU

    # Sizing mode — special multi-choice
    if field == "sizing_mode":
        keyboard = [
            [InlineKeyboardButton("💵 Fixe", callback_data="sizing_fixed")],
            [InlineKeyboardButton("📈 % Capital", callback_data="sizing_percent")],
            [InlineKeyboardButton("📊 Proportionnel", callback_data="sizing_proportional")],
            [InlineKeyboardButton("🧮 Kelly", callback_data="sizing_kelly")],
            [InlineKeyboardButton("⬅️ Retour", callback_data="set_back_main")],
        ]
        await query.edit_message_text(
            "📊 **Mode de sizing**\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "Choisissez comment calculer la taille de vos positions :\n\n"
            "**💵 Fixe** — Même montant USDC à chaque trade\n"
            "  _Ex: 10 USDC par trade, peu importe le master_\n\n"
            "**📈 % Capital** — Pourcentage de votre capital alloué\n"
            "  _Ex: 5% de 1000 USDC = 50 USDC par trade_\n\n"
            "**📊 Proportionnel** — Proportionnel au master trader\n"
            "  _Ex: Le master mise 2% de son capital → vous aussi_\n\n"
            "**🧮 Kelly** — Half-Kelly (avancé)\n"
            "  _Calcule la mise optimale via les cotes du marché._\n"
            "  _Mise plus grosse quand les odds sont favorables,_\n"
            "  _plus petite quand le risque est élevé. Max 25% du capital._",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        return MAIN_MENU

    # Numeric input — ask user for value with detailed description
    label = SETTING_LABELS.get(field, (field, ""))[0]
    context.user_data["editing_field"] = field

    # Use rich description if available, else fallback
    description = SETTING_DESCRIPTIONS.get(field)
    if description:
        edit_text = description
    else:
        edit_text = (
            f"✏️ **Modifier : {label}**\n\n"
            "Envoyez la nouvelle valeur :"
        )

    keyboard = [
        [InlineKeyboardButton("⬅️ Retour", callback_data="set_back_main")],
    ]
    await query.edit_message_text(
        edit_text,
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )
    return EDIT_VALUE


async def followed_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Go directly to the add-trader prompt (the list is managed in menu_traders)."""
    # Skip the intermediate list — menu_traders already shows it.
    # Go straight to add prompt.
    return await follow_add_prompt(update, context)


async def follow_add_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Ask user to send a wallet address to follow."""
    query = update.callback_query
    await query.answer()

    keyboard = [
        [InlineKeyboardButton("👥 Annuler — Traders suivis", callback_data="menu_traders")],
    ]
    await query.edit_message_text(
        "➕ **AJOUTER UN TRADER**\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "Envoyez l'adresse Polygon (0x…) du trader à copier.\n\n"
        "**Où trouver l'adresse :**\n"
        "1. Allez sur le profil Polymarket du trader\n"
        "2. Copiez l'adresse de son wallet\n"
        "3. Collez-la ici\n\n"
        "**Format :** `0x1234...abcd` (42 caractères)",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )
    return ADD_WALLET


async def follow_add_receive(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Receive and validate a wallet address to follow."""
    address = update.message.text.strip()

    if not address.startswith("0x") or len(address) != 42:
        await update.message.reply_text(
            "❌ Adresse invalide. Elle doit commencer par `0x` et faire 42 caractères.\n\n"
            "Réessayez ou cliquez sur « ⚙️ Paramètres » dans le menu principal pour annuler.",
            parse_mode="Markdown",
        )
        return ADD_WALLET

    try:
        int(address, 16)
    except ValueError:
        await update.message.reply_text(
            "❌ Adresse invalide — caractères non-hexadécimaux.\n\nRéessayez :",
        )
        return ADD_WALLET

    async with async_session() as session:
        user = await get_user_by_telegram_id(session, update.effective_user.id)
        us = await get_or_create_settings(session, user)
        wallets = list(us.followed_wallets or [])

        addr_lower = address.lower()
        if addr_lower in [w.lower() for w in wallets]:
            await update.message.reply_text(
                "⚠️ Vous suivez déjà ce trader !",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("👥 Traders suivis", callback_data="menu_traders")],
                ]),
            )
            return MAIN_MENU

        wallets.append(address)
        await update_setting(session, us, "followed_wallets", wallets)

        # ── Analyze trader's markets and subscribe instantly ──
        await update.message.reply_text(
            f"✅ Trader `{address[:6]}...{address[-4:]}` ajouté !\n"
            f"🔍 Analyse des marchés en cours...",
            parse_mode="Markdown",
        )

        analysis = await _analyze_trader_markets(address)

        # Build success message with analysis results
        msg_parts = [
            f"✅ **Trader analysé avec succès !**\n",
            f"👤 `{address[:6]}...{address[-4:]}`",
        ]
        if analysis.get("username"):
            msg_parts.append(f"📛 {analysis['username']}")

        msg_parts.append(f"\n📊 **Activité récente :**")
        msg_parts.append(f"• {analysis.get('trade_count', 0)} trades détectés")

        if analysis.get("patterns"):
            msg_parts.append(f"\n🎯 **Marchés identifiés :**")
            for pattern, info in analysis["patterns"].items():
                msg_parts.append(
                    f"• `{pattern}` — {info.get('interval', '?')} "
                    f"({info.get('token_count', 0)} tokens abonnés)"
                )
        else:
            msg_parts.append(f"\n⚠️ Aucun pattern récurrent détecté — "
                           f"L4 backup actif (500ms)")

        if analysis.get("total_subscribed", 0) > 0:
            msg_parts.append(
                f"\n⚡ **{analysis['total_subscribed']} tokens** "
                f"abonnés sur le CLOB WebSocket"
            )
            msg_parts.append(f"🚀 Détection instantanée (~200ms)")
        msg_parts.append(f"\n👥 Vous suivez **{len(wallets)}** trader(s).")

        await update.message.reply_text(
            "\n".join(msg_parts),
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("👥 Traders suivis", callback_data="menu_traders")],
                [InlineKeyboardButton("➕ Ajouter un autre", callback_data="follow_add")],
            ]),
        )
    return MAIN_MENU


async def follow_remove(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Remove a followed wallet by index."""
    query = update.callback_query
    await query.answer()

    idx_str = query.data.replace("follow_rm_", "")
    try:
        idx = int(idx_str)
    except ValueError:
        return MAIN_MENU

    async with async_session() as session:
        user = await get_user_by_telegram_id(session, query.from_user.id)
        us = await get_or_create_settings(session, user)
        wallets = list(us.followed_wallets or [])

        if 0 <= idx < len(wallets):
            removed = wallets.pop(idx)
            await update_setting(session, us, "followed_wallets", wallets)
            await query.edit_message_text(
                f"✅ Trader `{removed[:6]}...{removed[-4:]}` retiré.\n\n"
                f"Vous suivez maintenant **{len(wallets)}** trader(s).",
                parse_mode="Markdown",
            )
        else:
            await query.edit_message_text("❌ Index invalide.")

        text, keyboard = _build_main_menu(us, user.paper_trading)
        await query.message.reply_text(
            text, parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
    return MAIN_MENU


async def sizing_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle sizing mode selection."""
    query = update.callback_query
    await query.answer()

    mode_map = {
        "sizing_fixed": SizingMode.FIXED,
        "sizing_percent": SizingMode.PERCENT,
        "sizing_proportional": SizingMode.PROPORTIONAL,
        "sizing_kelly": SizingMode.KELLY,
    }
    mode = mode_map.get(query.data)
    if not mode:
        return MAIN_MENU

    async with async_session() as session:
        user = await get_user_by_telegram_id(session, query.from_user.id)
        us = await get_or_create_settings(session, user)
        await update_setting(session, us, "sizing_mode", mode)
        text, keyboard = _build_main_menu(us, user.paper_trading)

    await query.edit_message_text(
        f"✅ Mode de sizing mis à jour : **{mode.value}**\n\n" + text,
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )
    return MAIN_MENU


async def receive_setting_value(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """Receive a numeric value for a setting."""
    field = context.user_data.get("editing_field")
    if not field:
        await update.message.reply_text("❌ Erreur — pas de paramètre en cours d'édition.")
        return ConversationHandler.END

    raw = update.message.text.strip()

    # Special case: blacklist add (text input, not numeric)
    if field == "blacklist_add":
        market_id = raw.strip()
        if len(market_id) < 10:
            await update.message.reply_text("❌ ID de marché trop court. Réessayez.")
            return EDIT_VALUE
        async with async_session() as session:
            user = await get_user_by_telegram_id(session, update.effective_user.id)
            us = await get_or_create_settings(session, user)
            blacklist = list(us.blacklisted_markets or [])
            if market_id not in blacklist:
                blacklist.append(market_id)
                await update_setting(session, us, "blacklisted_markets", blacklist)
            text, keyboard = _build_main_menu(us, user.paper_trading)
        await update.message.reply_text(
            f"✅ Marché `{market_id[:12]}...` ajouté à la blacklist.\n\n" + text,
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        context.user_data.pop("editing_field", None)
        return MAIN_MENU

    # Parse value
    try:
        if field in ("copy_delay_seconds", "max_expiry_days"):
            value = int(raw)
        else:
            value = float(raw)
    except ValueError:
        await update.message.reply_text("❌ Valeur invalide. Envoyez un nombre.")
        return EDIT_VALUE

    # Validation
    validations = {
        "allocated_capital": (0.01, 1_000_000),
        "fixed_amount": (0.01, 100_000),
        "percent_per_trade": (0.1, 100),
        "multiplier": (0.1, 5.0),
        "stop_loss_pct": (1, 100),
        "take_profit_pct": (1, 1000),
        "max_trade_usdc": (0.1, 100_000),
        "min_trade_usdc": (0.01, 10_000),
        "max_slippage_cents": (1, 50),
        "copy_delay_seconds": (0, 3600),
        "confirmation_threshold_usdc": (0.01, 100_000),
        "max_expiry_days": (1, 365),
    }

    bounds = validations.get(field)
    if bounds:
        min_val, max_val = bounds
        if not (min_val <= value <= max_val):
            await update.message.reply_text(
                f"❌ Valeur hors limites. Min: {min_val}, Max: {max_val}"
            )
            return EDIT_VALUE

    async with async_session() as session:
        user = await get_user_by_telegram_id(session, update.effective_user.id)
        us = await get_or_create_settings(session, user)
        await update_setting(session, us, field, value)

        # Sync allocated_capital → paper_balance when in paper mode
        if field == "allocated_capital" and user.paper_trading:
            user.paper_balance = value
            user.paper_initial_balance = value
            # Reset daily spent since capital changed
            user.daily_spent_usdc = 0.0
            await session.commit()

        text, keyboard = _build_main_menu(us, user.paper_trading)

    label = SETTING_LABELS.get(field, (field, ""))[0]
    extra = ""
    if field == "allocated_capital" and user.paper_trading:
        extra = f"\n💰 Solde paper mis à jour : **{value:.0f} USDC**\n"
    await update.message.reply_text(
        f"✅ **{label}** mis à jour : **{value}**\n{extra}\n" + text,
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )
    context.user_data.pop("editing_field", None)
    return MAIN_MENU


async def _exit_to_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Exit ConversationHandler and let menu.py handle the callback."""
    # End the conversation so menu_traders handler in menu.py can pick it up
    return ConversationHandler.END


async def settings_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Cancel settings edit."""
    await update.message.reply_text("✅ Paramètres fermés.")
    return ConversationHandler.END


def get_settings_handler() -> ConversationHandler:
    """Build the /settings conversation handler."""
    return ConversationHandler(
        entry_points=[
            CommandHandler("settings", settings_command),
            CallbackQueryHandler(settings_command, pattern="^menu_settings$"),
            CallbackQueryHandler(followed_menu, pattern="^set_followed$"),
            CallbackQueryHandler(follow_add_prompt, pattern="^follow_add$"),
        ],
        states={
            MAIN_MENU: [
                CallbackQueryHandler(followed_menu, pattern="^set_followed$"),
                CallbackQueryHandler(follow_add_prompt, pattern="^follow_add$"),
                CallbackQueryHandler(follow_remove, pattern="^follow_rm_"),
                CallbackQueryHandler(sizing_selected, pattern="^sizing_"),
                CallbackQueryHandler(setting_selected, pattern="^set_"),
            ],
            EDIT_VALUE: [
                CallbackQueryHandler(setting_selected, pattern="^set_"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_setting_value),
            ],
            ADD_WALLET: [
                CallbackQueryHandler(setting_selected, pattern="^set_back_main$"),
                CallbackQueryHandler(_exit_to_menu, pattern="^menu_traders$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, follow_add_receive),
            ],
        },
        fallbacks=[
            CommandHandler("settings", settings_command),
            CallbackQueryHandler(_exit_to_menu, pattern="^menu_traders$"),
        ],
        per_user=True,
        per_message=False,
    )
