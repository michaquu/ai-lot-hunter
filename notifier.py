import json
import logging
from typing import Dict, List, Optional
import requests

from analyzer import VisionAnalysisResult
from config import (
    FIREBASE_API_KEY,
    FIREBASE_PROJECT_ID,
    TELEGRAM_BOT_TOKEN,
    TELEGRAM_CHAT_ID,
    get_rtdb_urls,
)
from scraper import VehicleListing

logger = logging.getLogger(__name__)


def _discover_chat_id_from_updates(bot_token: str) -> Optional[str]:
    """
    Query Telegram getUpdates API to automatically find the chat_id of the user
    who most recently messaged the bot (e.g., sent /start).
    """
    try:
        url = f"https://api.telegram.org/bot{bot_token}/getUpdates"
        resp = requests.get(url, timeout=10)
        if not resp.ok:
            return None
        data = resp.json()
        results = data.get("result", [])
        for update in reversed(results):
            for key in ("message", "edited_message", "my_chat_member", "channel_post"):
                msg = update.get(key)
                if isinstance(msg, dict) and "chat" in msg and "id" in msg["chat"]:
                    return str(msg["chat"]["id"])
    except Exception as exc:
        logger.debug("[Telegram] Nie udało się pobrać getUpdates: %s", exc)
    return None


def send_telegram_alert(listing: VehicleListing, analysis: VisionAnalysisResult) -> bool:
    """
    Send a Telegram message when a vehicle passes inspection.
    """
    if not TELEGRAM_BOT_TOKEN or TELEGRAM_BOT_TOKEN == "your_telegram_bot_token_here":
        logger.info(
            "[Telegram] Pominięto wysyłkę na Telegram (brak TELEGRAM_BOT_TOKEN) — auto zapisane w logach."
        )
        return False

    mods_line = (
        f"🔥 Przeróbki / Tuning: TAK ({analysis.modifications_detected})\n"
        if analysis.is_modified
        else "Przeróbki / Tuning: Brak (seria)\n"
    )
    vin_display = listing.vin or analysis.vin_from_photo or "Ukryty (sprawdź po Lot ID)"
    bidcars_prefix = "0" if listing.source.lower() == "iaai" else "1"
    bidcars_url = f"https://bid.cars/pl/lot/{bidcars_prefix}-{listing.lot_id}"

    message = (
        f"✅ DODGE CHALLENGER MATCH ({listing.source})\n\n"
        f"Title: {listing.title}\n"
        f"Lot ID: {listing.lot_id}\n"
        f"VIN: {vin_display}\n"
        f"Identified Color: {analysis.identified_color}\n"
        f"{mods_line}"
        f"Damage Assessment: {analysis.damage_assessment}\n\n"
        f"🔗 Link do aukcji: {listing.url}\n"
        f"💰 Sprawdź cenę sprzedaży: {bidcars_url}"
    )

    api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    chat_id = (
        TELEGRAM_CHAT_ID
        if (TELEGRAM_CHAT_ID and TELEGRAM_CHAT_ID != "your_telegram_chat_id_here")
        else _discover_chat_id_from_updates(TELEGRAM_BOT_TOKEN)
    )

    if not chat_id:
        logger.error("[Telegram] Brak skonfigurowanego TELEGRAM_CHAT_ID w Secrets.")
        return False

    payload = {
        "chat_id": chat_id,
        "text": message,
        "disable_web_page_preview": False,
    }

    try:
        response = requests.post(api_url, json=payload, timeout=10)
        if not response.ok and "chat not found" in response.text.lower():
            discovered_id = _discover_chat_id_from_updates(TELEGRAM_BOT_TOKEN)
            if discovered_id and discovered_id != str(chat_id):
                payload["chat_id"] = discovered_id
                response = requests.post(api_url, json=payload, timeout=10)

        if not response.ok:
            logger.error(
                "[Telegram] Błąd wysyłania powiadomienia (%s): %s",
                response.status_code,
                response.text,
            )
            return False

        logger.info(
            "📨 [Telegram] Wysłano powiadomienie dla %s Lot #%s (%s)",
            listing.source,
            listing.lot_id,
            listing.url,
        )
        return True
    except Exception as exc:
        logger.error("[Telegram] Błąd połączenia z Telegram API: %s", exc)
        return False


def send_web_push_alert(listing: VehicleListing, analysis: VisionAnalysisResult) -> int:
    """
    Send true Background Web Push (VAPID) notifications to all subscribed PWA devices
    stored in Firebase so phones/desktops receive alerts even when the app is closed.
    """
    if not FIREBASE_PROJECT_ID:
        return 0

    try:
        from pywebpush import webpush, WebPushException
    except ImportError:
        logger.debug("[WebPush] pywebpush not installed, skipping background push.")
        return 0

    vapid_private_key: Optional[str] = None
    subscriptions: List[Dict] = []

    # 1. Fetch VAPID key and subscriptions from Firebase Realtime Database
    for rtdb_base in get_rtdb_urls():
        try:
            v_res = requests.get(f"{rtdb_base}/web_push/vapid.json", timeout=6)
            if v_res.ok:
                v_data = v_res.json()
                if isinstance(v_data, dict) and v_data.get("privateKey"):
                    vapid_private_key = v_data["privateKey"]

            s_res = requests.get(f"{rtdb_base}/web_push/subscriptions.json", timeout=6)
            if s_res.ok:
                s_data = s_res.json()
                if isinstance(s_data, dict):
                    for val in s_data.values():
                        if isinstance(val, dict) and isinstance(val.get("subscription"), dict):
                            subscriptions.append(val["subscription"])
            if vapid_private_key or subscriptions:
                break
        except Exception:
            pass

    # 2. Also check Firestore fallback (`settings/web_push` & `push_subscriptions`)
    key_param = f"?key={FIREBASE_API_KEY}" if FIREBASE_API_KEY else ""
    fs_base = f"https://firestore.googleapis.com/v1/projects/{FIREBASE_PROJECT_ID}/databases/(default)/documents"
    if not vapid_private_key:
        try:
            r = requests.get(f"{fs_base}/settings/web_push{key_param}", timeout=6)
            if r.ok:
                fields = r.json().get("fields", {})
                vapid_private_key = fields.get("privateKey", {}).get("stringValue")
        except Exception:
            pass

    if not subscriptions:
        try:
            r = requests.get(f"{fs_base}/push_subscriptions{key_param}", timeout=6)
            if r.ok:
                for doc_item in r.json().get("documents", []):
                    sub_str = doc_item.get("fields", {}).get("subscription_json", {}).get("stringValue")
                    if sub_str:
                        subscriptions.append(json.loads(sub_str))
        except Exception:
            pass

    if not vapid_private_key or not subscriptions:
        logger.debug("[WebPush] Brak zarejestrowanych urządzeń Web Push w Firebase.")
        return 0

    bidcars_prefix = "0" if listing.source.lower() == "iaai" else "1"
    bidcars_url = f"https://bid.cars/pl/lot/{bidcars_prefix}-{listing.lot_id}"
    mods_suffix = f" • 🔥 {analysis.modifications_detected}" if analysis.is_modified else ""
    payload = json.dumps(
        {
            "title": f"🚨 Nowe auto (PASS): {listing.title}",
            "body": f"{listing.source} #{listing.lot_id} • {analysis.identified_color}{mods_suffix}",
            "url": f"https://{FIREBASE_PROJECT_ID}.web.app",
            "bidCarsUrl": bidcars_url,
            "image": listing.image_urls[0] if listing.image_urls else "",
            "tag": f"car-{listing.source.lower()}_{listing.lot_id}",
        },
        ensure_ascii=False,
    )

    sent_count = 0
    seen_endpoints = set()
    for sub in subscriptions:
        endpoint = sub.get("endpoint")
        if not endpoint or endpoint in seen_endpoints:
            continue
        seen_endpoints.add(endpoint)
        try:
            webpush(
                subscription_info=sub,
                data=payload,
                vapid_private_key=vapid_private_key,
                vapid_claims={"sub": f"mailto:alerts@{FIREBASE_PROJECT_ID}.web.app"},
                timeout=10,
            )
            sent_count += 1
        except WebPushException as exc:
            logger.debug("[WebPush] Urządzenie odrzuciło push (%s): %s", endpoint[:40], exc)
        except Exception as exc:
            logger.debug("[WebPush] Błąd wysyłki Web Push: %s", exc)

    if sent_count > 0:
        logger.info(
            "📲 [WebPush] Wysłano powiadomienie w tle na %d urządzenie(a) dla %s #%s",
            sent_count,
            listing.source,
            listing.lot_id,
        )
    return sent_count


def notify_result(listing: VehicleListing, analysis: VisionAnalysisResult) -> None:
    """
    Log live evaluation result immediately (for GitHub Actions real-time logs)
    and trigger Telegram alert when a car is selected (PASS).
    """
    divider = "=" * 72
    mods_info = (
        f"TAK ({analysis.modifications_detected or 'Wykryto modyfikacje'})"
        if analysis.is_modified
        else "Nie (seria)"
    )
    vin_display = listing.vin or analysis.vin_from_photo or "Ukryty (sprawdź po Lot ID)"

    if analysis.decision == "PASS":
        pass_type = (
            "🔥 WYBRANO DO WYSŁANIA (TUNING/MODYFIKACJE)"
            if (analysis.is_modified and not analysis.color_approved)
            else "✅ WYBRANO DO WYSŁANIA (PASS)"
        )
        logger.info(
            "%s | %s #%s | VIN: %s | URL: %s | Kolor: %s | Tuning: %s | Stan: %s",
            pass_type,
            listing.source,
            listing.lot_id,
            vin_display,
            listing.url,
            analysis.identified_color,
            mods_info,
            analysis.damage_assessment,
        )
        print(
            f"\n{divider}\n"
            f"🚨 {pass_type}: {listing.source.upper()} #{listing.lot_id}\n"
            f"{divider}\n"
            f"  Title             : {listing.title}\n"
            f"  VIN               : {vin_display}\n"
            f"  Listing URL       : {listing.url}\n"
            f"  Identified Color  : {analysis.identified_color} (Color OK: {analysis.color_approved})\n"
            f"  Modified / Tuning : {mods_info}\n"
            f"  Damage Assessment : {analysis.damage_assessment}\n"
            f"{divider}\n",
            flush=True,
        )
        send_telegram_alert(listing, analysis)
        send_web_push_alert(listing, analysis)
    else:
        logger.info(
            "❌ ODRZUCONO (REJECT) | %s #%s (VIN: %s, %s) | Kolor: %s (OK=%s) | Tuning: %s | Poduszki: %s | Belka/Dzwon: %s | Powód: %s",
            listing.source,
            listing.lot_id,
            vin_display,
            listing.url,
            analysis.identified_color,
            analysis.color_approved,
            mods_info,
            analysis.airbags_deployed,
            analysis.structural_or_beam_damage,
            analysis.rejection_reason or analysis.damage_assessment,
        )
