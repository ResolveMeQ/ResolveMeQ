"""PSA provider adapters."""

from __future__ import annotations

from psa.adapters.autotask import AutotaskAdapter
from psa.adapters.base import (
    PSAAdapter,
    PSACompany,
    PSAContact,
    PSANoteRef,
    PSANotImplementedError,
    PSATicketRef,
    PSAWebhookEvent,
)
from psa.adapters.connectwise import ConnectWiseAdapter
from psa.adapters.halopsa import HaloPSAAdapter
from psa.adapters.ninjaone import NinjaOneAdapter

ADAPTERS: dict[str, type[PSAAdapter]] = {
    ConnectWiseAdapter.name: ConnectWiseAdapter,
    AutotaskAdapter.name: AutotaskAdapter,
    HaloPSAAdapter.name: HaloPSAAdapter,
    NinjaOneAdapter.name: NinjaOneAdapter,
}


def get_adapter(provider: str, connection) -> PSAAdapter:
    key = (provider or "").strip().lower()
    cls = ADAPTERS.get(key)
    if cls is None:
        raise ValueError(f"Unknown PSA provider: {provider}")
    return cls(connection)


__all__ = [
    "ADAPTERS",
    "AutotaskAdapter",
    "ConnectWiseAdapter",
    "HaloPSAAdapter",
    "NinjaOneAdapter",
    "PSAAdapter",
    "PSACompany",
    "PSAContact",
    "PSANoteRef",
    "PSANotImplementedError",
    "PSATicketRef",
    "PSAWebhookEvent",
    "get_adapter",
]
