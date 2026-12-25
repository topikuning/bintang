"""Endpoint WhatsApp via WAHA:
  GET  /api/v1/whatsapp/health           - status integrasi
  GET  /api/v1/whatsapp/session          - status session WAHA (admin)
  GET  /api/v1/whatsapp/qr               - PNG QR code untuk pairing (admin)
  POST /api/v1/whatsapp/restart          - restart session (admin)
  POST /api/v1/whatsapp/logout           - logout/unpair (admin)
  POST /api/v1/whatsapp/webhook          - receiver event dari WAHA
  POST /api/v1/whatsapp/me/link-code     - terbitkan kode 6 digit utk user
  POST /api/v1/whatsapp/me/unlink        - putuskan tautan
  GET  /api/v1/whatsapp/me/status        - status link user

Integrasi config (toggle):
  GET  /api/v1/messaging/config          - baca toggle TG/WA
  PATCH /api/v1/messaging/config         - ubah toggle (admin)
"""

from __future__ import annotations

import hashlib
import hmac
import logging

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_current_user, require_admin, require_superadmin
from app.core.rate_limit import telegram_link_limiter as _link_limiter
from app.db.session import get_db
from app.models.models import User
from app.services import messaging
from app.services.app_settings import get_setting
from app.services.whatsapp import client as wa
from app.services.whatsapp.commands import dispatch_command, handle_media
from app.services.whatsapp.linking import LINK_TTL_MINUTES, issue_code

logger = logging.getLogger(__name__)

router = APIRouter()


async def _handle_doc_session_reply(
    db: AsyncSession,
    user: User,
    chat_id: str,
    text: str,
) -> str:
    """Handle "ya"/"batal" utk PO/Invoice session WA. Audit 2026-06-02."""
    from app.services.bot_doc_photo import handle_session_reply

    return await handle_session_reply(
        db,
        user=user,
        channel="whatsapp",
        chat_id=chat_id,
        text=text,
    )


# ---------------------------------------------------------------------------
# Health & session admin endpoints
# ---------------------------------------------------------------------------


@router.get("/health")
async def health(
    db: AsyncSession = Depends(get_db),
    # Audit 2026-06-13 #S-10: lihat catatan yang sama di telegram.py.
    _admin: User = Depends(require_admin),
) -> dict:
    cfg = await messaging.get_config(db)
    await db.commit()
    return {
        "configured": wa.is_enabled(),
        "enabled_toggle": cfg.whatsapp_enabled,
        "webhook_secret_set": bool(await get_setting(db, "WHATSAPP_WEBHOOK_SECRET")),
        # Nilai efektif (dashboard > env), sama dengan yang dipakai klien.
        "base_url": wa.config_info()["base_url"],
        "session": wa.config_info()["session"],
    }


@router.get("/session")
async def whatsapp_session(_: User = Depends(require_superadmin)) -> dict:
    if not wa.is_enabled():
        raise HTTPException(503, "whatsapp_not_configured")
    info = await wa.session_status()
    if info is None:
        raise HTTPException(502, "waha_unreachable")
    return info


@router.get("/qr")
async def whatsapp_qr(_: User = Depends(require_superadmin)) -> Response:
    if not wa.is_enabled():
        raise HTTPException(503, "whatsapp_not_configured")
    payload = await wa.fetch_qr()
    if payload is None:
        raise HTTPException(502, "qr_unavailable")
    content, mime = payload
    return Response(content, media_type=mime or "image/png")


@router.post("/restart")
async def whatsapp_restart(_: User = Depends(require_superadmin)) -> dict:
    if not wa.is_enabled():
        raise HTTPException(503, "whatsapp_not_configured")
    ok = await wa.restart_session()
    return {"ok": ok}


@router.post("/logout")
async def whatsapp_logout(_: User = Depends(require_superadmin)) -> dict:
    if not wa.is_enabled():
        raise HTTPException(503, "whatsapp_not_configured")
    ok = await wa.logout_session()
    return {"ok": ok}


@router.post("/test")
async def whatsapp_test(
    _: User = Depends(require_superadmin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Cek koneksi WhatsApp end-to-end: konfigurasi → toggle → WAHA session."""
    cfg = await messaging.get_config(db)
    await db.commit()

    configured = wa.is_enabled()
    info = wa.config_info()

    result: dict = {
        "configured": configured,
        "toggle_enabled": cfg.whatsapp_enabled,
        "waha_reachable": False,
        "session_status": None,
        "session_name": info["session"],
        "waha_url": info["base_url"],
        "engine": None,
    }

    if configured:
        session_data = await wa.session_status()
        if session_data is not None:
            result["waha_reachable"] = True
            result["session_status"] = session_data.get("status") or session_data.get("state")
            result["engine"] = session_data.get("engine") or (
                (session_data.get("config") or {}).get("engine")
            )

    return result


# ---------------------------------------------------------------------------
# Webhook receiver
# ---------------------------------------------------------------------------


async def _verify_webhook_signature(db: AsyncSession, raw_body: bytes, header: str | None) -> bool:
    """Verifikasi HMAC-SHA512 di header `X-Webhook-Hmac` dari WAHA.

    Audit 2026-06-13 #S-04: secret sekarang dibaca lewat app_settings
    (DB > env), bukan `settings.*` saja. Sebelumnya key ini tidak ada di
    SETTING_REGISTRY sehingga admin yang setup lewat UI selalu berakhir
    dengan secret kosong -- dan fungsi ini `return True` untuk secret
    kosong, jadi webhook terbuka untuk siapa pun.

    Secret kosong = verifikasi DILEWATI, di environment mana pun.
    """
    secret = await get_setting(db, "WHATSAPP_WEBHOOK_SECRET")
    if not secret:
        # Keputusan operasional yang disengaja (2026-08-30), bukan
        # kelalaian.
        #
        # WAHA Core menyimpan konfigurasi session -- termasuk HMAC key --
        # di MEMORI, sehingga kuncinya hilang tiap restart/reconnect
        # session. Dalam praktik di deployment ini: tiap beberapa menit.
        # Mewajibkan HMAC berarti webhook mati berkala tanpa sebab yang
        # terlihat dari sisi Bintang, dan itu lebih merugikan daripada
        # risiko yang ditutupnya.
        #
        # Aktifkan verifikasi dgn mengisi WHATSAPP_WEBHOOK_SECRET
        # (Pengaturan > Integrasi) HANYA kalau WAHA sudah berjalan dgn
        # penyimpanan persisten -- mis. WAHA Plus, atau WAHA Core dgn
        # volume yang di-mount -- supaya kuncinya tidak hilang lagi.
        return True
    if not header:
        return False
    digest = hmac.new(
        secret.encode("utf-8"),
        raw_body,
        hashlib.sha512,
    ).hexdigest()
    return hmac.compare_digest(digest, header)


def _extract_text(message: dict) -> str:
    """WAHA payload bisa beda-beda per engine (WEBJS/NOWEB). Coba beberapa
    field umum.
    """
    if not isinstance(message, dict):
        return ""
    body = message.get("body")
    if isinstance(body, str):
        return body
    text_obj = message.get("text")
    if isinstance(text_obj, dict):
        b = text_obj.get("body")
        if isinstance(b, str):
            return b
    if isinstance(text_obj, str):
        return text_obj
    cap = message.get("caption")
    if isinstance(cap, str):
        return cap
    return ""


def _sanitize_for_log(obj, max_len: int = 80):
    """Versi ringkas dict/list utk logging: string base64 panjang dipotong."""
    if isinstance(obj, str):
        return obj if len(obj) <= max_len else f"<str len={len(obj)}>"
    if isinstance(obj, dict):
        return {k: _sanitize_for_log(v, max_len) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_for_log(x, max_len) for x in obj[:5]]
    return obj


def _extract_media(message: dict) -> tuple[str, str | None, str | None] | None:
    """Cari sumber media di payload WAHA. Return (source, mime, filename).

    `source` bisa berupa URL HTTP, path relatif "/api/...", atau data URI
    `data:image/...;base64,...` -- semua ditangani oleh `download_media`.
    """
    if not isinstance(message, dict):
        return None

    media = message.get("media")
    if isinstance(media, dict):
        url = media.get("url") or media.get("link")
        if url:
            return url, media.get("mimetype"), media.get("filename")
        # base64 inline (WAHA dengan downloadMedia=false bisa pakai data)
        b64 = media.get("data") or media.get("body")
        if isinstance(b64, str) and b64:
            mime = media.get("mimetype") or "application/octet-stream"
            return f"data:{mime};base64,{b64}", mime, media.get("filename")

    # Field-field alternatif tergantung engine WAHA
    if message.get("hasMedia") or message.get("type") in ("image", "video", "document", "audio"):
        url = message.get("mediaUrl") or message.get("downloadUrl") or message.get("url")
        if url:
            return url, message.get("mimetype"), message.get("filename")

    return None


@router.post("/webhook")
async def webhook(
    request: Request,
    x_webhook_hmac: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
) -> dict:
    if not wa.is_enabled():
        raise HTTPException(503, "whatsapp_disabled")

    raw = await request.body()
    if not await _verify_webhook_signature(db, raw, x_webhook_hmac):
        raise HTTPException(401, "bad_signature")

    try:
        event = await request.json()
    except Exception:
        raise HTTPException(400, "invalid_json")

    # Cek toggle MessagingConfig: kalau dimatikan dari UI, abaikan.
    cfg = await messaging.get_config(db)
    if not cfg.whatsapp_enabled:
        return {"ok": True, "skipped": "whatsapp_disabled_via_toggle"}

    # WAHA membungkus dalam { event: "message", session, payload: {...} } atau
    # langsung object pesan bergantung versi. Kita support keduanya.
    event_name = event.get("event")
    payload = event.get("payload") if "payload" in event else event
    if event_name and event_name != "message":
        # event lain (session.status dll) belum kita pakai
        return {"ok": True, "skipped": event_name}

    if not isinstance(payload, dict):
        return {"ok": True, "skipped": "no payload"}

    # Hanya proses pesan masuk dari user (bukan echo dari kita sendiri)
    if payload.get("fromMe") or payload.get("from_me"):
        return {"ok": True, "skipped": "fromMe"}

    chat_id = payload.get("from") or payload.get("chatId") or ""
    chat_id = str(chat_id)
    if not chat_id:
        return {"ok": True, "skipped": "no chat_id"}

    # Pesan ganda (kiriman ulang WAHA, foto HD kedua) tidak diproses lagi.
    from app.services import wa_pesan_masuk

    msg_id = payload.get("id") or payload.get("messageId") or (payload.get("key") or {}).get("id")
    if isinstance(msg_id, dict):  # WEBJS: {"_serialized": "..."}
        msg_id = msg_id.get("_serialized") or msg_id.get("id")
    # Pencocokan isi hanya untuk pesan berfoto (foto HD kedua); balasan teks
    # seperti "ya" boleh dikirim berulang dan cukup disaring lewat msg_id.
    ber_media = bool(
        payload.get("hasMedia")
        or payload.get("type") in ("image", "video", "document")
        or _extract_media(payload)
    )
    baris_id, lewati = await wa_pesan_masuk.catat(
        db,
        chat_id=chat_id,
        msg_id=str(msg_id) if msg_id else None,
        teks=_extract_text(payload) if ber_media else None,
    )
    if lewati:
        logger.info("WA pesan %s dilewati (%s) dari %s", msg_id, lewati, chat_id)
        return {"ok": True, "skipped": lewati}
    try:
        return await _proses_pesan(db, payload, chat_id)
    except Exception:
        await wa_pesan_masuk.lupakan(db, baris_id)
        raise


async def _proses_pesan(db: AsyncSession, payload: dict, chat_id: str) -> dict:
    # WhatsApp bisa mengirim ID '…@lid' alih-alih nomor. `nomor` = nomor asli
    # ('62…@c.us') bila bisa diketahui; dipakai untuk mencocokkan pengguna
    # dan pemasok (pemasok tidak perlu terdaftar, cukup nomornya).
    nomor = await wa.nomor_pengirim(chat_id, payload)
    user = (
        (
            await db.execute(
                select(User).where(User.whatsapp_chat_id.in_({chat_id, nomor or chat_id}))
            )
        )
        .scalars()
        .first()
    )

    text = _extract_text(payload)
    reply: str = ""

    msg_id = (
        payload.get("id") or payload.get("messageId") or (payload.get("key") or {}).get("id")
        if isinstance(payload, dict)
        else None
    )
    media = _extract_media(payload)
    is_media_msg = bool(
        media
        or payload.get("hasMedia")
        or payload.get("type") in ("image", "video", "document", "audio")
    )
    # `text` di WAHA pas message punya media biasanya = caption.
    caption = text

    # Alur PO lewat WhatsApp: pesan keluar dikumpulkan dan baru dikirim
    # setelah commit (lihat services/wa_po_flow.py).
    from app.services import wa_po_flow
    from app.services.whatsapp import client as wa_media

    wa_po_flow.buka_kotak()

    # Peminta material tidak perlu mendaftar: nomor tak tertaut yang mengirim
    # /po ditautkan ke akun bernomor sama, atau dibuatkan akun lalu ditanya
    # namanya (services/wa_pendaftaran.py).
    from app.services import wa_pendaftaran

    if user is None and wa_pendaftaran.minta_po(text):
        daftar = await wa_pendaftaran.tautkan_atau_daftar(
            db, chat_id=chat_id, nomor=nomor, teks=text, ada_foto=is_media_msg
        )
        if daftar.user is None or daftar.baru:
            await db.commit()
            if daftar.pesan:
                await wa.send_text(chat_id, daftar.pesan)
            return {"ok": True}
        user = daftar.user
    elif user is not None and user.wa_tunda is not None:
        # Akun baru sedang menunggu nama.
        balasan, tunda = await wa_pendaftaran.terima_nama(db, user, text)
        if tunda:
            lanjut = await dispatch_command(db, user, chat_id, tunda, {"body": tunda})
            balasan = f"{balasan}\n\n{lanjut}" if lanjut else balasan
        await db.commit()
        await wa_po_flow.kirim_kotak()
        await wa.send_text(chat_id, balasan)
        return {"ok": True}

    async def _ambil_media() -> tuple[bytes, str] | None:
        dl = None
        mime_hint = None
        if media:
            url, mime_hint, _fname = media
            dl = await wa_media.download_media(url)
        if dl is None and msg_id:
            got = await wa_media.download_message_media(str(msg_id))
            if got is not None:
                dl = (got[0], got[1])
        if dl is None:
            return None
        content, mime = dl
        return content, (mime or mime_hint or "image/jpeg")

    alur_po = await wa_po_flow.tangani_perintah(
        db,
        user=user,
        teks=text,
        ambil_media=_ambil_media if is_media_msg else None,
        chat_id=chat_id,
    )

    # Audit 2026-06-02: foto + caption /po atau /invoice -> OCR flow.
    from app.services.bot_doc_photo import parse_doc_cmd

    doc_cmd_spec = parse_doc_cmd(caption) if is_media_msg else None

    if alur_po:
        reply = alur_po
    elif doc_cmd_spec is not None and is_media_msg and media:
        url, mime_hint, _fname = media
        from app.services.bot_doc_photo import handle_doc_photo
        from app.services.whatsapp import client as wa_client

        dl = await wa_client.download_media(url)
        if dl is None:
            reply = "Gagal download foto dari WhatsApp. Coba kirim ulang."
        else:
            content, mime = dl
            media_type = mime or mime_hint or "image/jpeg"
            reply = await handle_doc_photo(
                db,
                user=user,
                channel="whatsapp",
                chat_id=chat_id,
                content=content,
                media_type=media_type,
                source_url=url,
                spec=doc_cmd_spec,
            )
    else:
        # Audit 2026-05-30: intercept "ya"/"batal" kalau ada session.
        if user and text.strip() and not text.startswith("/"):
            reply = await _handle_doc_session_reply(db, user, chat_id, text)

        # Balasan pemasok (SETUJU / UBAH / TOLAK) untuk PO yang menunggunya.
        if not reply and text.strip() and not text.startswith("/"):
            reply = await wa_po_flow.tangani_balasan_pemasok(db, nomor or chat_id, text) or ""

        if not reply and text.startswith("/"):
            reply = await dispatch_command(db, user, chat_id, text, payload)

        if is_media_msg:
            url, mime, fname = media if media else (None, None, None)
            if not media:
                logger.warning(
                    "WAHA webhook media without url; msg_id=%s payload=%s",
                    msg_id,
                    _sanitize_for_log(payload),
                )
            media_reply = await handle_media(
                db, user, chat_id, url, mime, fname, message_id=str(msg_id) if msg_id else None
            )
            if reply and media_reply:
                reply = f"{reply}\n\n{media_reply}"
            else:
                reply = reply or media_reply

    await db.commit()
    await wa_po_flow.kirim_kotak()

    if reply:
        await wa.send_text(chat_id, reply)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Linking (per-user)
# ---------------------------------------------------------------------------


@router.post("/me/link-code")
async def issue_my_link_code(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    # Audit #H10: share rate-limit dgn Telegram link-code (sama-sama
    # generate code 6 digit yg invalidate previous).
    allowed, _ = _link_limiter.check(f"walink:{user.id}")
    if not allowed:
        raise HTTPException(429, "rate_limited: tunggu sebentar sebelum generate ulang kode link.")
    if not wa.is_enabled():
        raise HTTPException(503, "whatsapp_disabled")
    cfg = await messaging.get_config(db)
    if not cfg.whatsapp_enabled:
        raise HTTPException(503, "whatsapp_disabled_by_admin")
    row = await issue_code(db, user)
    await db.commit()
    return {
        "code": row.code,
        "expires_at": row.expires_at.isoformat(),
        "ttl_minutes": LINK_TTL_MINUTES,
        "already_linked": bool(user.whatsapp_chat_id),
    }


@router.post("/me/unlink")
async def unlink_me(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    user.whatsapp_chat_id = None
    await db.commit()
    return {"ok": True}


@router.get("/me/status")
async def my_whatsapp_status(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    cfg = await messaging.get_config(db)
    await db.commit()
    return {
        "linked": bool(user.whatsapp_chat_id),
        "enabled": wa.is_enabled() and cfg.whatsapp_enabled,
        "configured": wa.is_enabled(),
    }
