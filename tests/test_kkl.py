"""KKLInterface against a fake serial port with a KWP2000 ECU behind it.

The fake behaves like the bench ME7.5 (2026-12-02): answers StartCommunication
only at header 0x10 and only with the length in the format byte, key bytes
EF 8F, takes 1-byte headers afterwards and answers in kind, echoes TX.
"""
from __future__ import annotations

import asyncio

import pytest

from vagflasher.interfaces import kkl as kklmod
from vagflasher.interfaces.base import InterfaceError
from vagflasher.interfaces.kkl import KKLError, KKLInterface, KKLNoResponse, kwp_keyword
from vagflasher.protocols import kwp2000 as kwp

IDENT_9B = bytes.fromhex(
    "30 36 41 55 4e 49 30 33 32 42 54 20 30 30 30 31 00 00 1d 56 00 00 00 01"
    "30 35 31 2e 38 4c 20 52 34 2f 38 37 30 20 20 20 20 20 47 30 39 20")


def run(coro):
    return asyncio.run(coro)


class FakeSerial:
    answers_at = {0x10}
    key_bytes = bytes([0xEF, 0x8F])
    echo = True
    reply_header = "mirror"          # mirror the request's header form, or "long"
    pending_first = False            # answer 1A 9B with 7F 1A 78 once, then the data
    slow_keys = bytes([0xEF, 0x8F])  # what a 5-baud init returns

    def __init__(self, port, baud, **kw):
        self.port, self.baud = port, baud
        self.is_open = True
        self.timeout = kw.get("timeout", 0.05)
        self.break_log: list[bool] = []
        self.frames: list[bytes] = []
        self._rx = b""
        self._deferred = b""
        self._pending_done = False

    # -- pyserial surface ---------------------------------------------------
    @property
    def break_condition(self):
        return self.break_log[-1] if self.break_log else False

    @break_condition.setter
    def break_condition(self, v):
        self.break_log.append(bool(v))
        if len(self.break_log) >= 11 and not v and self.break_log[-11:] == self._slow_pattern():
            self._deferred = b"\x55" + self.slow_keys

    wake_address = 0x11

    def _slow_pattern(self, addr=None):
        addr = self.wake_address if addr is None else addr
        bits = [(addr >> i) & 1 for i in range(8)]       # 8N1: bit 7 = 0, no parity bit
        return [lvl == 0 for lvl in [0] + bits + [1]] + [False]

    def reset_input_buffer(self):
        self._rx = b""

    def read(self, n):
        if not self._rx and self._deferred:
            self._rx, self._deferred = self._deferred, b""
        out, self._rx = self._rx[:n], self._rx[n:]
        return out

    def close(self):
        self.is_open = False

    # -- ECU ----------------------------------------------------------------
    def write(self, data):
        data = bytes(data)
        echo = data if self.echo else b""
        if len(data) == 1:                              # ~KB2 after a slow init
            self._rx += echo + bytes([~0x11 & 0xFF])
            return
        self.frames.append(data)
        try:
            payload, info = kwp.split_frame(data)
        except ValueError:
            self._rx += echo
            return
        tgt = info["target"]
        fmt = data[0]
        if info["mode"] != kwp.AddressMode.NONE and tgt not in self.answers_at:
            self._rx += echo                            # silent target
            return
        if fmt & 0x3F == 0:                             # separate length byte: bench says 7F xx 11
            reply = bytes([0x7F, payload[0], 0x11])
        else:
            reply = self._service(payload)
        if reply is None:
            self._rx += echo
            return
        self._rx += echo + self._wrap(reply, info)

    def _service(self, p):
        sid = p[0]
        if sid == 0x81:
            return bytes([0xC1]) + self.key_bytes
        if sid == 0x10:
            return bytes([0x50, p[1]]) if p[1] in (0x81, 0x86) else bytes([0x7F, 0x10, 0x12])
        if sid == 0x3E:
            return bytes([0x7E])
        if sid == 0x1A and p[1] == 0x9B:
            if self.pending_first and not self._pending_done:
                self._pending_done = True
                self._deferred = self._wrap(bytes([0x5A, 0x9B]) + IDENT_9B, self._last_info)
                return bytes([0x7F, 0x1A, 0x78])
            return bytes([0x5A, 0x9B]) + IDENT_9B
        if sid == 0x21:
            return bytes([0x7F, 0x21, 0x12])
        if sid == 0x82:
            return bytes([0xC2])
        return bytes([0x7F, sid, 0x11])

    def _wrap(self, payload, info):
        self._last_info = info
        if self.reply_header == "long":
            body = [0x80, 0xF1, 0x10, len(payload), *payload]
        elif info["mode"] == kwp.AddressMode.NONE:
            body = [len(payload), *payload]
        else:
            body = [0x80 | len(payload), 0xF1, info["target"], *payload]
        return bytes(body + [sum(body) & 0xFF])


@pytest.fixture
def fake(monkeypatch):
    created: list[FakeSerial] = []

    def install(**attrs):
        for k, v in attrs.items():
            setattr(FakeSerial, k, v)

        def factory(*a, **kw):
            s = FakeSerial(*a, **kw)
            created.append(s)
            return s
        monkeypatch.setattr(kklmod.serial, "Serial", factory)
        return created

    monkeypatch.setattr(kklmod.time, "sleep", lambda s: None)
    clock = [0.0]

    def tick():
        clock[0] += 0.1
        return clock[0]
    monkeypatch.setattr(kklmod.time, "monotonic", tick)
    yield install
    FakeSerial.answers_at = {0x10}
    FakeSerial.key_bytes = bytes([0xEF, 0x8F])
    FakeSerial.echo = True
    FakeSerial.reply_header = "mirror"
    FakeSerial.pending_first = False
    FakeSerial.slow_keys = bytes([0xEF, 0x8F])
    FakeSerial.wake_address = 0x11


class TestFastInit:

    def test_targets_in_order_then_0x10_answers(self, fake):
        ports = fake()
        iface = KKLInterface("COMX")
        run(iface.open())
        try:
            assert iface.ecu_address == 0x10
            assert iface.key_bytes == bytes([0xEF, 0x8F]) and kwp_keyword(iface.key_bytes) == 2031
            assert iface.one_byte_header is True
            # 0x10 is tried first and answers: one wake-up pattern, one
            # StartCommunication with a 3-byte header, length in the format byte
            assert ports[0].frames == [bytes.fromhex("81 10 f1 81 03")]
            assert ports[0].break_log == [True, False]
        finally:
            run(iface.close())

    def test_silent_first_target_falls_through(self, fake):
        ports = fake(answers_at={0x01})
        iface = KKLInterface("COMX")
        run(iface.open())
        try:
            assert iface.ecu_address == 0x01
            assert ports[0].frames[:2] == [bytes.fromhex("81 10 f1 81 03"), bytes.fromhex("81 01 f1 81 f4")]
            assert ports[0].break_log == [True, False, True, False]
        finally:
            run(iface.close())

    def test_no_answer_raises_and_closes(self, fake, monkeypatch):
        monkeypatch.setattr(kklmod, "SLOW_RETRY_GAP_S", 0)
        ports = fake(answers_at=set())
        iface = KKLInterface("COMX")
        with pytest.raises(KKLError) as ei:
            run(iface.open())
        assert "0x10" in str(ei.value) and "0x11" in str(ei.value)
        assert "programming kernel" in str(ei.value)          # the 5-baud 0x01 fallback was tried
        assert ports[0].is_open is False

    def test_kernel_wake_fallback(self, fake, monkeypatch):
        """An ME7 left in its programming kernel ignores fast init and answers
        5-baud at 0x01 (bench 06A906032DL, 4B0906018CM)."""
        monkeypatch.setattr(kklmod, "SLOW_RETRY_GAP_S", 0)
        fake(answers_at=set(), wake_address=0x01)
        iface = KKLInterface("COMX")
        run(iface.open())
        try:
            assert iface.woke_kernel is True
            assert iface.init == "slow" and iface.slow_address == 0x01 and iface.ecu_address == 0x01
        finally:
            run(iface.close())

    def test_kernel_fallback_off(self, fake, monkeypatch):
        monkeypatch.setattr(kklmod, "SLOW_RETRY_GAP_S", 0)
        fake(answers_at=set(), wake_address=0x01)
        iface = KKLInterface("COMX", kernel_fallback=False)
        with pytest.raises(KKLError) as ei:
            run(iface.open())
        assert "programming kernel" not in str(ei.value)

    def test_kb1_without_hb0_keeps_3_byte_header(self, fake):
        ports = fake(key_bytes=bytes([0x6B, 0x8F]))
        iface = KKLInterface("COMX")
        run(iface.open())
        try:
            assert iface.one_byte_header is False
            run(iface.transact(bytes([0x3E])))
            assert ports[0].frames[-1] == bytes.fromhex("81 10 f1 3e c0")
        finally:
            run(iface.close())


class TestTransact:

    def test_one_byte_header_after_ef(self, fake):
        ports = fake()
        iface = KKLInterface("COMX")
        run(iface.open())
        try:
            resp = run(iface.transact(bytes([0x10, 0x81])))
            assert resp == bytes([0x50, 0x81])
            assert ports[0].frames[-1] == bytes.fromhex("02 10 81 93")   # bench TX
        finally:
            run(iface.close())

    def test_ident_record(self, fake):
        fake()
        iface = KKLInterface("COMX")
        run(iface.open())
        try:
            resp = run(iface.transact(bytes([0x1A, 0x9B])))
            assert resp[:2] == bytes([0x5A, 0x9B]) and resp[2:14] == b"06AUNI032BT "
        finally:
            run(iface.close())

    def test_negative_response_passes_through(self, fake):
        fake()
        iface = KKLInterface("COMX")
        run(iface.open())
        try:
            assert run(iface.transact(bytes([0x21, 0x01]))) == bytes([0x7F, 0x21, 0x12])
        finally:
            run(iface.close())

    def test_long_header_reply_parsed(self, fake):
        fake(reply_header="long")
        iface = KKLInterface("COMX")
        run(iface.open())
        try:
            assert run(iface.transact(bytes([0x3E]))) == bytes([0x7E])
        finally:
            run(iface.close())

    def test_adapter_without_echo(self, fake):
        fake(echo=False)
        iface = KKLInterface("COMX")
        run(iface.open())
        try:
            assert run(iface.transact(bytes([0x3E]))) == bytes([0x7E])
            assert run(iface.transact(bytes([0x10, 0x81]))) == bytes([0x50, 0x81])
        finally:
            run(iface.close())

    def test_pending_then_receive(self, fake):
        fake(pending_first=True)
        iface = KKLInterface("COMX")
        run(iface.open())
        try:
            first = run(iface.transact(bytes([0x1A, 0x9B])))
            assert first == bytes([0x7F, 0x1A, 0x78])
            later = run(iface.receive(2000))
            assert later[:2] == bytes([0x5A, 0x9B])
        finally:
            run(iface.close())

    def test_timeout_is_interface_error(self, fake):
        fake()
        iface = KKLInterface("COMX")
        run(iface.open())
        try:
            iface.ecu_address = 0x01          # silent after init
            iface.one_byte_header = False
            with pytest.raises(KKLNoResponse) as ei:
                run(iface.transact(bytes([0x3E]), timeout_ms=300))
            assert isinstance(ei.value, InterfaceError)
        finally:
            run(iface.close())

    def test_close_sends_stop_communication(self, fake):
        ports = fake()
        iface = KKLInterface("COMX")
        run(iface.open())
        run(iface.close())
        assert ports[0].frames[-1] == bytes.fromhex("01 82 83")
        assert ports[0].is_open is False

    def test_reconnect_reuses_address_first(self, fake):
        ports = fake()
        iface = KKLInterface("COMX")
        run(iface.open())
        try:
            n = len(ports[0].frames)
            run(iface.reconnect())
            assert ports[0].frames[n] == bytes.fromhex("81 10 f1 81 03")
        finally:
            run(iface.close())


class TestSlowInit:

    def test_five_baud_kwp2000(self, fake):
        ports = fake()
        iface = KKLInterface("COMX", init="slow", slow_address=0x11)
        run(iface.open())
        try:
            assert iface.ecu_address == 0x11 and iface.key_bytes == bytes([0xEF, 0x8F])
            assert ports[0].break_log[:11] == ports[0]._slow_pattern()
        finally:
            run(iface.close())

    def test_auto_tries_01_then_11(self, fake, monkeypatch):
        monkeypatch.setattr(kklmod, "SLOW_RETRY_GAP_S", 0)
        ports = fake()                                       # answers only at 0x11
        iface = KKLInterface("COMX", init="slow")
        run(iface.open())
        try:
            assert iface.ecu_address == 0x11
            log = ports[0].break_log
            assert log[:11] == ports[0]._slow_pattern(0x01)
            assert log[11:22] == ports[0]._slow_pattern(0x11)
        finally:
            run(iface.close())

    def test_auto_stops_at_01_when_it_answers(self, fake, monkeypatch):
        monkeypatch.setattr(FakeSerial, "wake_address", 0x01)   # 4B0906018CM shape
        ports = fake()
        iface = KKLInterface("COMX", init="slow")
        run(iface.open())
        try:
            assert iface.ecu_address == 0x01
            assert len(ports[0].break_log) == 11
        finally:
            run(iface.close())

    def test_auto_reports_both_addresses(self, fake, monkeypatch):
        monkeypatch.setattr(kklmod, "SLOW_RETRY_GAP_S", 0)
        monkeypatch.setattr(FakeSerial, "wake_address", 0x33)    # answers neither
        fake()
        iface = KKLInterface("COMX", init="slow")
        with pytest.raises(KKLError, match="0x01.*0x11"):
            run(iface.open())

    def test_five_baud_address_is_8n1(self, fake):
        # ME7 ignores parity and compares 8 bits: 0x11 must not go out as 0x91
        ports = fake()
        iface = KKLInterface("COMX", init="slow", slow_address=0x11)
        run(iface.open())
        try:
            low = ports[0].break_log[:10]                 # start + 8 data + stop
            bits = [0 if b else 1 for b in low]
            assert bits[0] == 0 and bits[9] == 1
            assert sum(v << i for i, v in enumerate(bits[1:9])) == 0x11
        finally:
            run(iface.close())

    def test_five_baud_address_above_7f_refused(self, fake):
        fake()
        iface = KKLInterface("COMX", init="slow", slow_address=0x91)
        with pytest.raises(KKLError, match="out of range"):
            run(iface.open())

    def test_five_baud_kwp1281_refused(self, fake):
        fake(slow_keys=bytes([0x01, 0x8A]))
        iface = KKLInterface("COMX", init="slow")
        with pytest.raises(KKLError) as ei:
            run(iface.open())
        assert "KWP1281" in str(ei.value)


def test_port_kinds():
    assert kklmod.KKL_USB_IDS[(0x0403, 0x6001)].startswith("FTDI")
    assert kwp_keyword(b"") == 0
