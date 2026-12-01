"""
TP20Interface — a ``BaseInterface`` that runs KWP2000 over VW TP 2.0 on a raw
CAN bus (Bosch MED9.1).

It composes two things: a raw CAN interface that implements
``protocols.tp20.RawCANBus`` (today ``J2534Interface(protocol="can")``) and a
``TP20Channel`` that does the channel setup, segmentation, acknowledgements
and keep-alive.  The platform layer sees the same ``transact(payload)`` it
sees for K-line and ISO-TP; the payload is the KWP service payload (SID +
parameters) with no ISO 14230-2 header or checksum, as TP 2.0 carries it.

FunkBridge is not usable here: its WebSocket wire protocol carries whole
ISO-TP payloads that the ESP32 frames itself, and this client has no way to
send or receive a raw CAN frame through it.  See README "MED9.1 notes".
"""
from __future__ import annotations

from ..protocols.tp20 import LOGICAL_ADDRESS_ENGINE, RawCANBus, TP20Channel, TP20Error
from .base import BaseInterface, InterfaceError


class TP20Interface(BaseInterface):
    """KWP2000 request/response over a TP 2.0 channel on a raw CAN bus."""

    def __init__(self, bus: RawCANBus, logical_address: int = LOGICAL_ADDRESS_ENGINE,
                 channel: TP20Channel | None = None):
        self.bus = bus
        self.logical_address = logical_address
        self.channel = channel or TP20Channel(bus)

    async def open(self) -> None:
        opener = getattr(self.bus, "open", None)
        if opener is not None:
            await opener()
        try:
            await self.channel.connect(self.logical_address)
        except TP20Error as e:
            await self.close()
            raise InterfaceError(str(e)) from e

    async def close(self) -> None:
        try:
            await self.channel.disconnect()
        except (TP20Error, InterfaceError):
            pass
        closer = getattr(self.bus, "close", None)
        if closer is not None:
            await closer()

    async def transact(self, request: bytes, timeout_ms: int = 2000) -> bytes:
        try:
            return await self.channel.transact(request, timeout_ms)
        except TP20Error as e:
            raise InterfaceError(str(e)) from e

    async def receive(self, timeout_ms: int = 2000) -> bytes:
        """A further response without a new request (KWP 0x78 responsePending)."""
        try:
            return await self.channel.receive_message(timeout_ms)
        except TP20Error as e:
            raise InterfaceError(str(e)) from e

    async def keepalive(self) -> None:
        try:
            await self.channel.keepalive()
        except TP20Error as e:
            raise InterfaceError(str(e)) from e

    @property
    def ids(self):
        return self.channel.ids

    def __repr__(self) -> str:
        state = f"tx 0x{self.ids.tester_tx:03X} rx 0x{self.ids.tester_rx:03X}" if self.ids else "closed"
        return f"TP20Interface({self.bus!r}, addr 0x{self.logical_address:02X}, {state})"
