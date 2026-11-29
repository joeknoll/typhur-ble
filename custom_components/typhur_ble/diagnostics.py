"""Diagnostics support: the latest messages, to help with unknown fields."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import TyphurConfigEntry
from .const import CONF_USER_ID
from .zstd import BACKEND

TO_REDACT = {CONF_USER_ID, "userId", "deviceSn", "serial", "deviceId", "cookUuid", "ssid", "password"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: TyphurConfigEntry
) -> dict[str, Any]:
    base = entry.runtime_data.base
    status = base.status
    return async_redact_data(
        {
            "entry_data": dict(entry.data),
            "entry_options": dict(entry.options),
            "address": base.address,
            "model": base.model,
            "connected": base.connected,
            "trusted": base.trusted,
            "zstd_backend": BACKEND,
            "advertisement": asdict(base.advertisement) if base.advertisement else None,
            "last_receipt": asdict(base.last_receipt) if base.last_receipt else None,
            "last_status_message": status.raw if status else None,
            "last_unknown_message": base.last_unknown_message,
        },
        TO_REDACT,
    )
