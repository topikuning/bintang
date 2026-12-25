"""Konfigurasi WhatsApp: pengaturan dashboard menang, env Railway cadangan.

Dulu nilainya bercampur:
- cache pengaturan kedaluwarsa tiap 60 detik lalu pembaca sync (klien
  WAHA) jatuh ke env, jadi WhatsApp pindah sendiri dari URL/sesi/API key
  dashboard ke env Railway;
- halaman status WhatsApp dan konfigurasi messaging membaca env mentah;
- simpan pengaturan baru berlaku setelah cache kedaluwarsa dan webhook
  WAHA tidak didaftarkan ulang.
"""

from __future__ import annotations

import pytest

from app.core.config import settings
from app.models.models import User, UserRole
from app.services import app_settings
from app.services.whatsapp import client as wa

ENV_URL = "http://waha-env.internal:3000"
DASH_URL = "https://waha-dashboard.example.com"


@pytest.fixture(autouse=True)
def _env_wa(monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_BASE_URL", ENV_URL, raising=False)
    monkeypatch.setattr(settings, "WHATSAPP_SESSION", "sesi-env", raising=False)
    monkeypatch.setattr(settings, "WHATSAPP_API_KEY", "kunci-env", raising=False)
    app_settings.invalidate_all()
    yield
    app_settings.invalidate_all()


async def _isi_dashboard(db):
    await app_settings.set_setting(db, "WHATSAPP_BASE_URL", DASH_URL)
    await app_settings.set_setting(db, "WHATSAPP_SESSION", "sesi-dashboard")
    await app_settings.set_setting(db, "WHATSAPP_API_KEY", "kunci-dashboard")
    await app_settings.bootstrap_cache(db)


async def test_klien_tetap_pakai_dashboard_setelah_cache_kedaluwarsa(db):
    await _isi_dashboard(db)
    assert wa.config_info()["base_url"] == DASH_URL

    # Semua entri lewat TTL (seperti 60 detik setelah startup).
    for key, (nilai, _exp) in list(app_settings._cache.items()):
        app_settings._cache[key] = (nilai, 0.0)

    assert wa.config_info() == {
        "base_url": DASH_URL,
        "session": "sesi-dashboard",
        "has_api_key": True,
    }
    assert wa._headers()["X-Api-Key"] == "kunci-dashboard"


async def test_env_dipakai_bila_dashboard_kosong(db):
    await app_settings.bootstrap_cache(db)
    assert wa.config_info()["base_url"] == ENV_URL
    assert wa._session() == "sesi-env"


async def test_status_whatsapp_dan_messaging_pakai_nilai_efektif(db):
    from app.api.v1 import messaging as messaging_api
    from app.api.v1 import whatsapp as wa_api

    await _isi_dashboard(db)
    admin = User(email="a@x.id", name="A", role=UserRole.SUPERADMIN, password_hash="x")

    health = await wa_api.health(db=db, _admin=admin)
    assert health["base_url"] == DASH_URL and health["session"] == "sesi-dashboard"

    cfg = await messaging_api.get_messaging_config(db=db, _=admin)
    assert cfg.whatsapp_base_url == DASH_URL and cfg.whatsapp_session == "sesi-dashboard"


async def test_simpan_pengaturan_langsung_berlaku_dan_daftar_ulang_webhook(db, monkeypatch):
    from app.api.v1 import admin_settings

    await app_settings.bootstrap_cache(db)
    assert wa.config_info()["base_url"] == ENV_URL

    didaftarkan: list[str] = []

    async def _set_webhook(url):
        didaftarkan.append(url)
        return True

    monkeypatch.setattr(wa, "set_webhook", _set_webhook)
    admin = User(email="s@x.id", name="S", role=UserRole.SUPERADMIN, password_hash="x")
    db.add(admin)
    await db.commit()

    await admin_settings.bulk_update(
        admin_settings.BulkUpdateIn(
            items=[
                admin_settings.SettingUpdateIn(key="WHATSAPP_BASE_URL", value=DASH_URL),
                admin_settings.SettingUpdateIn(
                    key="PUBLIC_BASE_URL", value="https://proyek.example.com"
                ),
            ]
        ),
        db=db,
        admin=admin,
    )
    # Tanpa menunggu TTL.
    assert wa.config_info()["base_url"] == DASH_URL
    assert didaftarkan == ["https://proyek.example.com/api/v1/whatsapp/webhook"]

    # Hapus dari dashboard -> kembali ke env, juga langsung.
    await admin_settings.delete_setting("WHATSAPP_BASE_URL", db=db, admin=admin)
    assert wa.config_info()["base_url"] == ENV_URL
