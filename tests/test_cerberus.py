"""CerberusCAN interface against a scripted fake serial port (no real port is ever opened).

The fake answers commands the way the firmware does (CerberusCAN d630c4c, src/main.cpp):
INFO -> CERBERUS: line, PING -> PONG, UDS/TP20/KWP -> OK:<hex> or ERR:<reason>.
"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from vagflasher.interfaces import cerberus as cb
from vagflasher.interfaces.base import InterfaceError
from vagflasher.protocols import kwp2000 as kwp

INFO_LINE = ("CERBERUS:0.9.25 board=T4.1 product=Cerberus CAN1=500000 CAN2=500000 "
             "tmo=6000 respmax=4096 monring=16384 kline2=raw")


class FakeSerial:
    """Scripted serial port.  ``script`` maps a command line (without ``\\n``) to a
    reply (str), a list of lines, a callable(cmd) -> reply, or None for silence."""

    def __init__(self, port, script, *, answer_info=True):
        self.port = port
        self.name = port
        self.script = dict(script)
        self.answer_info = answer_info
        self.sent: list[str] = []
        self.rx = bytearray()
        self.timeout = 0.02
        self.closed = False
        self.is_open = True

    # pyserial surface used by the interface
    @property
    def in_waiting(self):
        return len(self.rx)

    def reset_input_buffer(self):
        self.rx.clear()

    def flush(self):
        pass

    def write(self, data: bytes):
        for raw in data.split(b"\n"):
            cmd = raw.decode().strip()
            if not cmd:
                continue
            self.sent.append(cmd)
            self._answer(cmd)
        return len(data)

    def _answer(self, cmd):
        if cmd == "INFO":
            reply = INFO_LINE if self.answer_info else None
        elif cmd == "PING":
            reply = "PONG"
        elif cmd in self.script:
            reply = self.script[cmd]
        else:
            # prefix match for things like KWP:raw:<hex>
            reply = "ERR:unknown"
            for key, val in self.script.items():
                if key.endswith("*") and cmd.startswith(key[:-1]):
                    reply = val
                    break
        if callable(reply):
            reply = reply(cmd)
        if reply is None:
            return
        if isinstance(reply, str):
            reply = [reply]
        for line in reply:
            self.rx += (line + "\r\n").encode()

    def read(self, n=1):
        if not self.rx:
            time.sleep(self.timeout)
            return b""
        out = bytes(self.rx[:n])
        del self.rx[:n]
        return out

    def close(self):
        self.closed = True
        self.is_open = False


@pytest.fixture(autouse=True)
def _no_probe_settle(monkeypatch):
    """The real port needs a 250 ms settle after open; the fake does not."""
    monkeypatch.setattr(cb, "PROBE_SETTLE_S", 0.0)


def make(mode, script=None, port="COM7", **kw):
    """Interface wired to one FakeSerial; returns (iface, fake)."""
    fakes = []

    def factory(device, baud, timeout):
        assert baud == cb.SERIAL_BAUD
        f = FakeSerial(device, script or {})
        fakes.append(f)
        return f

    iface = cb.CerberusInterface(port, mode=mode, serial_factory=factory, command_timeout_s=1.0, **kw)
    return iface, fakes


def run(coro):
    return asyncio.run(coro)


# ── INFO / open / close ───────────────────────────────────────────────────────

def test_info_parse():
    info = cb.CerberusInfo.parse(INFO_LINE)
    assert info.version == "0.9.25" and info.board == "T4.1" and info.product == "Cerberus"
    assert info.can1 == 500000 and info.can2 == 500000
    assert info.tmo_ms == 6000 and info.respmax == 4096 and info.monring == 16384
    assert info.kline2 == "raw"
    with pytest.raises(ValueError):
        cb.CerberusInfo.parse("PONG")


def test_open_probes_info_and_pings():
    iface, fakes = make("uds")

    async def go():
        async with iface:
            assert iface.info.version == "0.9.25"
            assert iface.device == "COM7"
            assert fakes[0].sent[:2] == ["INFO", "PING"]
    run(go())
    assert fakes[0].closed


def test_open_refuses_port_without_info():
    def factory(device, baud, timeout):
        return FakeSerial(device, {}, answer_info=False)
    iface = cb.CerberusInterface("COM9", mode="uds", serial_factory=factory)
    with pytest.raises(InterfaceError, match="COM9 did not answer INFO"):
        run(iface.open())


def test_open_failure_names_port():
    def factory(device, baud, timeout):
        raise OSError("could not open port")
    iface = cb.CerberusInterface("COM3", mode="uds", serial_factory=factory)
    with pytest.raises(InterfaceError, match="cannot open COM3"):
        run(iface.open())


def test_bad_arguments():
    with pytest.raises(InterfaceError):
        cb.CerberusInterface("COM1", mode="isotp")
    with pytest.raises(InterfaceError):
        cb.CerberusInterface("COM1", mode="uds", bus=3)
    with pytest.raises(InterfaceError):
        cb.CerberusInterface("COM1", mode="kline", kline_framing="magic")


def test_transact_before_open():
    iface, _ = make("uds")
    with pytest.raises(InterfaceError, match="not connected"):
        run(iface.transact(b"\x3e\x00"))


# ── UDS mode (ME17) ──────────────────────────────────────────────────────────

def test_uds_exchange_and_command_shape():
    pn = b"06A906032DL".hex().upper()
    script = {"UDS:1:7E0:7E8:22F187": "OK:62F187" + pn}
    iface, fakes = make("uds", script)

    async def go():
        async with iface:
            resp = await iface.transact(bytes([0x22, 0xF1, 0x87]))
            assert resp == bytes([0x62, 0xF1, 0x87]) + b"06A906032DL"
    run(go())
    assert "UDS:1:7E0:7E8:22F187" in fakes[0].sent


def test_uds_negative_response_is_returned_not_raised():
    script = {"UDS:2:7E0:7E8:1002": "OK:7F1022"}
    iface, _ = make("uds", script, bus=2)

    async def go():
        async with iface:
            assert await iface.transact(bytes([0x10, 0x02])) == bytes([0x7F, 0x10, 0x22])
    run(go())


def test_uds_custom_ids():
    script = {"UDS:1:17FC0076:17FE0076:3E00": "OK:7E00"}
    iface, _ = make("uds", script, tx_id=0x17FC0076, rx_id=0x17FE0076)

    async def go():
        async with iface:
            assert await iface.transact(bytes([0x3E, 0x00])) == bytes([0x7E, 0x00])
    run(go())


def test_uds_err_raises():
    script = {"UDS:1:7E0:7E8:3E00": "ERR:no-response (NOTHING on RXID — wrong id / not routed / module silent)"}
    iface, _ = make("uds", script)

    async def go():
        async with iface:
            with pytest.raises(cb.CerberusError, match="ERR:no-response"):
                await iface.transact(bytes([0x3E, 0x00]))
    run(go())


def test_uds_request_cap():
    iface, _ = make("uds")

    async def go():
        async with iface:
            with pytest.raises(InterfaceError, match="520-byte request buffer"):
                await iface.transact(b"\x36" + bytes(cb.UDS_REQUEST_MAX))
    run(go())


def test_uds_response_cap_from_info():
    big = "OK:" + "62" + "00" * 4096
    script = {"UDS:1:7E0:7E8:22F190": big}
    iface, _ = make("uds", script)

    async def go():
        async with iface:
            with pytest.raises(InterfaceError, match="respmax"):
                await iface.transact(bytes([0x22, 0xF1, 0x90]))
    run(go())


def test_uds_timeout_when_board_silent():
    script = {"UDS:1:7E0:7E8:3E00": None}
    iface, _ = make("uds", script)
    cb_margin = cb.COMMAND_MARGIN_S

    async def go():
        async with iface:
            cb.COMMAND_MARGIN_S = 0.05
            iface.info.tmo_ms = 50
            t0 = time.monotonic()
            with pytest.raises(cb.CerberusTimeout, match="no reply"):
                await iface.transact(bytes([0x3E, 0x00]), timeout_ms=50)
            assert time.monotonic() - t0 < 2.0
    try:
        run(go())
    finally:
        cb.COMMAND_MARGIN_S = cb_margin


def test_rx_lines_are_skipped_until_terminal_line():
    script = {"UDS:1:7E0:7E8:3E00": ["RX:7E8:027E00", "OK:7E00"]}
    iface, _ = make("uds", script)

    async def go():
        async with iface:
            assert await iface.transact(bytes([0x3E, 0x00])) == bytes([0x7E, 0x00])
    run(go())


# ── TP 2.0 mode (MED9.1) ─────────────────────────────────────────────────────

def test_tp20_exchange_close_and_dest():
    script = {"TP20:1:01:1A9B": "OK:5A9B3330393036303332", "TP20:CLOSE": "OK:tp20-closed"}
    iface, fakes = make("tp20", script)

    async def go():
        async with iface:
            resp = await iface.transact(bytes([0x1A, 0x9B]))
            assert resp[:2] == bytes([0x5A, 0x9B])
    run(go())
    assert fakes[0].sent[-1] == "TP20:CLOSE"
    assert "TP20:1:01:1A9B" in fakes[0].sent


def test_tp20_negative_response_returned():
    script = {"TP20:2:1F:2701": "OK:7F2733", "TP20:CLOSE": "OK:tp20-closed"}
    iface, _ = make("tp20", script, bus=2, tp20_dest=0x1F)

    async def go():
        async with iface:
            assert await iface.transact(bytes([0x27, 0x01])) == bytes([0x7F, 0x27, 0x33])
    run(go())


@pytest.mark.parametrize("line, exc", [
    ("ERR:tp20-connect (no D0 -- module absent, asleep, or not routed)", cb.CerberusTP20ConnectError),
    ("ERR:tp20-send (no block ack)", cb.CerberusTP20SendError),
    ("ERR:tp20-timeout", cb.CerberusTP20TimeoutError),
    ("ERR:bus (1|2)", cb.CerberusError),
])
def test_tp20_err_variants(line, exc):
    script = {"TP20:1:01:3E01": line, "TP20:CLOSE": "OK:tp20-closed"}
    iface, _ = make("tp20", script)

    async def go():
        async with iface:
            with pytest.raises(exc):
                await iface.transact(bytes([0x3E, 0x01]))
    run(go())


def test_tp20_request_cap_before_sending():
    script = {"TP20:CLOSE": "OK:tp20-closed"}
    iface, fakes = make("tp20", script)

    async def go():
        async with iface:
            with pytest.raises(InterfaceError, match="520-byte request buffer"):
                await iface.transact(b"\x36" + bytes(520))
    run(go())
    assert not any(s.startswith("TP20:1") for s in fakes[0].sent)


def test_tp20_response_cap():
    script = {"TP20:1:01:2300400000FF": "OK:63" + "00" * 1024, "TP20:CLOSE": "OK:tp20-closed"}
    iface, _ = make("tp20", script)

    async def go():
        async with iface:
            with pytest.raises(InterfaceError, match="1024-byte response buffer"):
                await iface.transact(bytes.fromhex("2300400000FF"))
    run(go())


def test_tp20_status_and_no_receive():
    script = {"TP20": "TP20:bus=1 dest=1 rx=300 tx=740", "TP20:CLOSE": "OK:tp20-closed"}
    iface, _ = make("tp20", script)

    async def go():
        async with iface:
            assert await iface.tp20_status() == {"bus": "1", "dest": "1", "rx": "300", "tx": "740"}
            with pytest.raises(InterfaceError, match="receive"):
                await iface.receive(100)
    run(go())


def test_tp20_close_error_is_swallowed():
    script = {"TP20:CLOSE": "ERR:format (TP20:bus:DEST:HEX | TP20:CLOSE | TP20)"}
    iface, fakes = make("tp20", script)
    run(iface.__aenter__())
    run(iface.close())
    assert fakes[0].closed


# ── K-line mode (ME7), PROVISIONAL ───────────────────────────────────────────

def kline_frame_reply(payload: bytes, *, target=0xF1, source=0x01) -> str:
    """ECU reply as the board's KWP:raw would print it (3-byte header, length in
    the format byte, checksum)."""
    frame = kwp.build_frame(payload, target=target, source=source, one_byte_header=False)
    return "OK:" + frame.hex().upper()


START_COMM_01 = "KWP:raw:" + kwp.build_frame(kwp.req_start_communication(), target=0x01,
                                            one_byte_header=False).hex().upper()
START_COMM_10 = "KWP:raw:" + kwp.build_frame(kwp.req_start_communication(), target=0x10,
                                            one_byte_header=False).hex().upper()
START_COMM_11 = "KWP:raw:" + kwp.build_frame(kwp.req_start_communication(), target=0x11,
                                            one_byte_header=False).hex().upper()
FAST_READY = "OK:kwp-fast-ready (now send the session: KWP:1089 for ME7, or KWP:81 StartComm)"


def kline_script(extra=None, *, answer_target=0x01, key_bytes=b"\xEF\x8F"):
    script = {
        "KWP:baud:10400": "OK:kwp-baud=10400",
        "KWP:fast:10": FAST_READY, "KWP:fast:01": FAST_READY, "KWP:fast:11": FAST_READY,
        START_COMM_10: "OK:(no response)", START_COMM_01: "OK:(no response)", START_COMM_11: "OK:(no response)",
        "KWP:off": "OK:kwp-off",
    }
    sc = {0x10: START_COMM_10, 0x01: START_COMM_01, 0x11: START_COMM_11}[answer_target]
    script[sc] = kline_frame_reply(bytes([0xC1]) + key_bytes, source=answer_target)
    script.update(extra or {})
    return script


def raw_cmd(payload: bytes, *, target=0x01, one_byte=True) -> str:
    return "KWP:raw:" + kwp.build_frame(payload, target=target, one_byte_header=one_byte).hex().upper()


def test_kline_fast_init_tries_targets_in_order():
    iface, fakes = make("kline", kline_script(answer_target=0x01))

    async def go():
        async with iface:
            assert iface.key_bytes == b"\xEF\x8F"
            assert iface.ecu_address == 0x01
            assert iface.one_byte_header is True
    run(go())
    sent = fakes[0].sent
    assert sent[:3] == ["INFO", "PING", "KWP:baud:10400"]
    assert sent[3] == "KWP:fast:10" and sent[4] == START_COMM_10
    assert sent[5] == "KWP:fast:01" and sent[6] == START_COMM_01
    assert sent[-1] == "KWP:off"


def test_kline_fast_init_fails_when_nobody_answers():
    script = kline_script()
    script[START_COMM_01] = "OK:(no response)"
    iface, fakes = make("kline", script)
    with pytest.raises(InterfaceError, match="fast init failed"):
        run(iface.open())
    assert fakes[0].closed


def test_kline_request_uses_host_framing_and_strips_reply_header():
    req = kwp.req_read_ecu_identification(0x87)
    reply_payload = bytes([0x5A, 0x87]) + b"8D0907551M  "
    script = kline_script({raw_cmd(req): kline_frame_reply(reply_payload)})
    iface, fakes = make("kline", script)

    async def go():
        async with iface:
            assert await iface.transact(req) == reply_payload
    run(go())
    # 1-byte header (key bytes EF 8F allow it), software checksum: 02 1A 87 A3
    assert raw_cmd(req) == "KWP:raw:021A87A3" and raw_cmd(req) in fakes[0].sent


def test_kline_three_byte_header_when_key_bytes_demand_it():
    req = kwp.req_tester_present()
    script = kline_script(key_bytes=b"\xEB\x8F")  # HB0 (KB1 bit 2, 0x04) clear: no 1-byte header
    script[raw_cmd(req, one_byte=False)] = kline_frame_reply(bytes([0x7E]))
    iface, fakes = make("kline", script)

    async def go():
        async with iface:
            assert iface.one_byte_header is False
            assert await iface.transact(req) == bytes([0x7E])
    run(go())
    assert raw_cmd(req, one_byte=False) in fakes[0].sent


def test_kline_no_response_raises_clear_error():
    req = kwp.req_tester_present()
    script = kline_script({raw_cmd(req): "OK:(no response)"})
    iface, _ = make("kline", script)

    async def go():
        async with iface:
            with pytest.raises(cb.CerberusKLineNoResponse, match="500 ms window"):
                await iface.transact(req, timeout_ms=5000)
    run(go())


def test_kline_firmware_framing_sends_kwp_hex_and_maps_no_response():
    script = kline_script({"KWP:1A87": "OK:5A87384430393037353531", "KWP:3E01": "ERR:no-response"})
    iface, fakes = make("kline", script, kline_framing="firmware")

    async def go():
        async with iface:
            assert (await iface.transact(bytes([0x1A, 0x87])))[:2] == bytes([0x5A, 0x87])
            with pytest.raises(cb.CerberusKLineNoResponse):
                await iface.transact(bytes([0x3E, 0x01]))
    run(go())
    assert "KWP:1A87" in fakes[0].sent


def test_kline_pending_then_receive_polls_listen_only():
    req = kwp.req_erase_flash(0x800000, 0x803FFF)
    final = kline_frame_reply(bytes([0x71, 0xC4]))
    polls = []

    def listen(cmd):
        polls.append(cmd)
        return "OK:(no response)" if len(polls) < 2 else final

    script = kline_script({raw_cmd(req): kline_frame_reply(bytes([0x7F, 0x31, 0x78])), "KWP:raw:": listen})
    iface, _ = make("kline", script)

    async def go():
        async with iface:
            first = await iface.transact(req)
            assert kwp.parse_response(first).pending
            assert await iface.receive(5000) == bytes([0x71, 0xC4])
    run(go())
    assert polls == ["KWP:raw:", "KWP:raw:"]


def test_kline_receive_times_out():
    script = kline_script({"KWP:raw:": "OK:(no response)"})
    iface, _ = make("kline", script)

    async def go():
        async with iface:
            with pytest.raises(cb.CerberusKLineNoResponse):
                await iface.receive(10)
    run(go())


def test_kline_size_caps():
    iface, _ = make("kline", kline_script())

    async def go():
        async with iface:
            with pytest.raises(InterfaceError, match="exceeds ISO 14230-2"):
                await iface.transact(b"\x36" + bytes(kwp.MAX_PAYLOAD))
    run(go())


def test_kline_largest_me7_transfer_block_fits_the_board_buffer():
    chunk = bytes(range(254))
    req = kwp.req_transfer_data(chunk)                       # 255-byte payload
    script = kline_script({raw_cmd(req): kline_frame_reply(bytes([0x76]))})
    iface, fakes = make("kline", script)

    async def go():
        async with iface:
            assert await iface.transact(req) == bytes([0x76])
    run(go())
    frame_hex = raw_cmd(req)[len("KWP:raw:"):]
    # 1-byte header + additional length byte + 255 + checksum = 258 (260 with a 3-byte header)
    assert len(frame_hex) // 2 == 258 <= cb.KLINE_BUFFER
    three = kwp.build_frame(req, target=0x01, one_byte_header=False)
    assert len(three) == 260 <= cb.KLINE_BUFFER


def test_kline_busy_and_not_initialized_errors():
    script = kline_script({"KWP:baud:10400": "ERR:kline-busy (raw passthrough active on the 2nd USB port)"})
    iface, _ = make("kline", script)
    with pytest.raises(InterfaceError, match="second USB port"):
        run(iface.open())


def test_kline_reconnect_reinits_current_address_first():
    iface, fakes = make("kline", kline_script(answer_target=0x01))

    async def go():
        async with iface:
            n = len(fakes[0].sent)
            await iface.reconnect()
            assert fakes[0].sent[n] == "KWP:fast:01"
            assert iface.key_bytes == b"\xEF\x8F"
    run(go())


def test_kline_slow_init_parses_sync_and_key_bytes():
    script = kline_script({"KWP:slow:11": "OK:kwp-slowinit 55EF8F"})
    iface, fakes = make("kline", script, kline_init="slow")

    async def go():
        async with iface:
            assert iface.key_bytes == b"\xEF\x8F" and iface.ecu_address == 0x11
    run(go())
    assert "KWP:slow:11" in fakes[0].sent and not any(s.startswith("KWP:fast") for s in fakes[0].sent)


def test_kline_slow_init_rejects_kwp1281():
    script = kline_script({"KWP:slow:01": "OK:kwp-slowinit 55018A"})
    iface, _ = make("kline", script, kline_init="slow", kline_slow_address=0x01)
    with pytest.raises(InterfaceError, match="KWP1281"):
        run(iface.open())


def test_me7_platform_identify_over_cerberus():
    """The ME7 platform's own identify() runs unchanged over the K-line mode."""
    from vagflasher.platforms.me7 import IDENT_OPTIONS, ME7Platform
    extra = {}
    for opt in IDENT_OPTIONS:
        req = kwp.req_read_ecu_identification(opt)
        if opt == 0x87:
            extra[raw_cmd(req)] = kline_frame_reply(bytes([0x5A, 0x87]) + b"8D0907551M  ")
        elif opt == 0x9C:
            extra[raw_cmd(req)] = kline_frame_reply(bytes([0x5A, 0x9C, 0x00, 0x03, 0x03, 0x00]))
        else:
            extra[raw_cmd(req)] = kline_frame_reply(bytes([0x7F, 0x1A, 0x12]))
    iface, _ = make("kline", kline_script(extra))
    logs = []

    async def go():
        async with iface:
            ident = await ME7Platform(iface, on_progress=logs.append).identify()
            assert ident.part_number == "8D0907551M"
            assert ident.flash_status.attempts == 3
    run(go())


# ── Auto-detect ──────────────────────────────────────────────────────────────

def port(device, vid=None, pid=None, product=None, sn=None, description=""):
    return SimpleNamespace(device=device, vid=vid, pid=pid, product=product,
                           serial_number=sn, description=description, manufacturer=None, interface=None)


def test_candidate_ports_selection_and_grouping():
    ports = [
        port("COM3", 0x0403, 0x6001, "FT232R USB UART", "A1"),
        port("COM12", cb.PJRC_VID, cb.DUAL_SERIAL_PID, "CerberusCAN", "12345"),
        port("COM11", cb.PJRC_VID, cb.DUAL_SERIAL_PID, "CerberusCAN", "12345"),
        port("COM5", 0x1234, 0x0001, "Orthrus Dual Serial", "777"),
        port("COM4", cb.PJRC_VID, 0x0483, "USB Serial", "999"),         # single-serial Teensy: no
    ]
    assert cb.candidate_ports(ports) == [["COM5"], ["COM11", "COM12"]]
    assert cb.looks_like_cerberus(ports[1]) and not cb.looks_like_cerberus(ports[0])
    assert not cb.looks_like_cerberus(ports[4])


def test_autodetect_probes_pair_and_picks_the_port_that_answers_info():
    ports = [port("COM11", cb.PJRC_VID, cb.DUAL_SERIAL_PID, "CerberusCAN", "sn1"),
             port("COM12", cb.PJRC_VID, cb.DUAL_SERIAL_PID, "CerberusCAN", "sn1")]
    opened = []

    def factory(device, baud, timeout):
        f = FakeSerial(device, {}, answer_info=(device == "COM12"))   # COM11 is the raw K-line CDC
        opened.append(f)
        return f

    iface = cb.CerberusInterface("auto", mode="uds", serial_factory=factory, comports=lambda: ports,
                                 command_timeout_s=1.0)

    async def go():
        async with iface:
            assert iface.device == "COM12"
    run(go())
    assert [f.port for f in opened] == ["COM11", "COM12"]
    assert opened[0].closed and opened[1].closed


def test_autodetect_uses_patched_list_ports(monkeypatch):
    from types import ModuleType
    tools = ModuleType("serial.tools")
    lp = ModuleType("serial.tools.list_ports")
    lp.comports = lambda: [port("COM8", cb.PJRC_VID, cb.DUAL_SERIAL_PID, "Orthrus", "s")]
    serial_mod = ModuleType("serial")
    serial_mod.tools = tools
    tools.list_ports = lp
    monkeypatch.setitem(__import__("sys").modules, "serial", serial_mod)
    monkeypatch.setitem(__import__("sys").modules, "serial.tools", tools)
    monkeypatch.setitem(__import__("sys").modules, "serial.tools.list_ports", lp)
    iface = cb.CerberusInterface("auto", mode="uds", serial_factory=lambda d, b, t: FakeSerial(d, {}),
                                 command_timeout_s=1.0)
    run(iface.open())
    assert iface.device == "COM8"
    run(iface.close())


def test_autodetect_no_board():
    iface = cb.CerberusInterface("auto", mode="uds", comports=lambda: [port("COM3", 0x0403, 0x6001)],
                                 serial_factory=lambda d, b, t: FakeSerial(d, {}))
    with pytest.raises(InterfaceError, match="no board found"):
        run(iface.open())


def test_autodetect_candidates_but_none_answer():
    ports = [port("COM11", cb.PJRC_VID, cb.DUAL_SERIAL_PID, "CerberusCAN", "sn1")]
    iface = cb.CerberusInterface("auto", mode="uds", comports=lambda: ports,
                                 serial_factory=lambda d, b, t: FakeSerial(d, {}, answer_info=False))
    with pytest.raises(InterfaceError, match="none answered INFO"):
        run(iface.open())


# ── CLI wiring ───────────────────────────────────────────────────────────────

def test_cli_mode_per_platform():
    from vagflasher import cli
    assert cli._cerberus_mode_for("me17") == "uds"
    assert cli._cerberus_mode_for("med9") == "tp20"
    assert cli._cerberus_mode_for("me7") == "kline"


def test_cli_cerberus_allowed_for_all_three_and_funkbridge_still_refused_for_med9():
    from vagflasher import cli
    for fam in ("me17", "med9", "me7"):
        iface = cli._make_interface("cerberus", fam, port="COM1", cerberus_bus=2)
        assert isinstance(iface, cb.CerberusInterface)
        assert iface.mode == cli._cerberus_mode_for(fam) and iface.bus == 2 and iface.port == "COM1"
    import click
    with pytest.raises(click.ClickException):
        cli._make_interface("funkbridge", "med9")


def test_cli_identify_med9_over_cerberus_reports_board_error(monkeypatch):
    from click.testing import CliRunner

    from vagflasher import cli

    def factory(device, baud, timeout):
        return FakeSerial(device, {}, answer_info=False)
    monkeypatch.setattr(cb, "_default_serial_factory", factory)
    r = CliRunner().invoke(cli.main, ["identify", "--ecu", "med9", "--interface", "cerberus",
                                      "--port", "COM42"])
    assert r.exit_code != 0
    assert "COM42 did not answer INFO" in r.output
    assert "Traceback" not in r.output
