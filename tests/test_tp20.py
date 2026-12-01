"""VW TP 2.0 transport against the scripted FakeTP20ECU."""
import pytest

from tests.fake_can import FakeTP20ECU, positive
from vagflasher.protocols import tp20
from vagflasher.protocols.tp20 import TP20Channel, TP20Error


async def no_sleep(_s: float) -> None:
    return None


def make_channel(fake: FakeTP20ECU, **kw) -> TP20Channel:
    # a fixed clock: no keep-alive fires unless a test moves it
    clock = kw.pop("clock", lambda: 1000.0)
    return TP20Channel(fake, clock=clock, sleep=no_sleep, **kw)


class TestFrameHelpers:
    def test_setup_request_matches_documented_example(self):
        assert tp20.build_setup_request() == bytes.fromhex("01C00010000301")

    def test_setup_response_example_gives_tester_ids(self):
        ids = tp20.parse_setup_response(bytes.fromhex("00D000034007 01".replace(" ", "")))
        assert ids.tester_rx == 0x300 and ids.tester_tx == 0x740

    def test_setup_response_negative_and_invalid(self):
        with pytest.raises(TP20Error, match="refused"):
            tp20.parse_setup_response(bytes.fromhex("00D60000000001"))
        with pytest.raises(TP20Error, match="invalid CAN ID"):
            tp20.parse_setup_response(bytes.fromhex("00D000104007 01".replace(" ", "")))

    def test_can_id_encoding(self):
        assert tp20.encode_can_id(0x300) == bytes([0x00, 0x03])
        assert tp20.encode_can_id(None) == bytes([0x00, 0x10])
        assert tp20.decode_can_id(0x40, 0x07) == 0x740
        assert tp20.decode_can_id(0x00, 0x10) is None
        with pytest.raises(ValueError):
            tp20.encode_can_id(0x800)

    def test_time_bytes(self):
        assert tp20.encode_time(100) == 0x8A        # 10 ms x 10
        assert tp20.encode_time(5) == 0x32          # 0.1 ms x 50
        assert tp20.decode_time(0x8A) == 100.0
        assert tp20.decode_time(0x32) == pytest.approx(5.0)
        assert tp20.decode_time(0x4A) == 10.0
        assert tp20.decode_time(0xFF) is None
        assert tp20.encode_time(0) == 0x00 and tp20.decode_time(0x00) == 0.0

    def test_default_params_frame(self):
        assert tp20.build_params() == bytes.fromhex("A00F8AFF00FF")     # the dealer tool's frame [CERB]
        assert tp20.build_params(t3_ms=5) == bytes.fromhex("A00F8AFF32FF")
        p = tp20.parse_params(bytes.fromhex("A10F8AFF4AFF"))
        assert p.block_size == 15 and p.t1_ms == 100.0 and p.t3_ms == 10.0

    def test_segment_single_frame(self):
        frames = tp20.segment(bytes([0x1A, 0x87]), 0, 15)
        assert frames == [bytes([0x10, 0x00, 0x02, 0x1A, 0x87])]

    def test_segment_multi_frame_opcodes_and_sequence_wrap(self):
        payload = bytes(range(40))             # 42 bytes with length -> 6 frames
        frames = tp20.segment(payload, 14, 3)
        assert [tp20.frame_seq(f) for f in frames] == [14, 15, 0, 1, 2, 3]
        assert [tp20.frame_op(f) for f in frames] == [2, 2, 0, 2, 2, 1]
        assert b"".join(f[1:] for f in frames) == len(payload).to_bytes(2, "big") + payload
        assert all(len(f) <= 8 for f in frames)

    def test_reassembler(self):
        frames = tp20.segment(bytes(range(20)), 3, 15)
        rx = tp20.Reassembler(3)
        wants = [rx.feed(f) for f in frames]
        assert wants == [False, False, False, True] and rx.complete   # 22 bytes -> 4 frames
        assert rx.payload() == bytes(range(20))
        with pytest.raises(TP20Error, match="sequence"):
            tp20.Reassembler(0).feed(frames[0])


class TestChannel:
    async def test_connect_sequence(self):
        fake = FakeTP20ECU()
        ch = make_channel(fake)
        ids = await ch.connect(0x01)
        assert ids.tester_tx == 0x740 and ids.tester_rx == 0x300
        assert fake.frames_from_tester[0] == (0x200, bytes.fromhex("01C00010000301"))
        assert fake.frames_from_tester[1] == (0x740, bytes.fromhex("A00F8AFF00FF"))
        assert fake.rx_ids == (0x300,)
        assert ch.ecu_params.block_size == 15 and ch.ecu_params.t3_ms == 10.0

    async def test_missed_params_response_is_not_fatal(self):
        fake = FakeTP20ECU(silent_params=True).on(bytes([0x3E, 0x01]), positive(0x3E))
        ch = make_channel(fake)
        await ch.connect()
        assert ch.connected and ch.ecu_params is None and "params_missed" in ch.stats
        assert await ch.transact(bytes([0x3E, 0x01])) == positive(0x3E)

    async def test_cerberus_captured_sequence_replayed(self):
        """Byte-for-byte the exchange CerberusCAN does live (src/main.cpp 655-770):
        setup, A0 0F 8A FF 00 FF, single-PDU request 1s LL LL ..., B<seq> ACKs."""
        fake = FakeTP20ECU(logical_address=0x42).on(bytes([0x18, 0x02, 0xFF, 0x00]), positive(0x18, 0x00))
        ch = make_channel(fake, ecu_tx_id=0x302)
        await ch.connect(0x42)
        assert fake.frames_from_tester[0] == (0x200, bytes.fromhex("42C00010020301"))
        assert fake.frames_from_tester[1] == (0x740, bytes.fromhex("A00F8AFF00FF"))
        assert await ch.transact(bytes([0x18, 0x02, 0xFF, 0x00])) == bytes([0x58, 0x00])
        assert fake.frames_from_tester[2] == (0x740, bytes.fromhex("1000041802FF00"))
        assert fake.frames_from_tester[3] == (0x740, bytes([0xB1]))
        # sequence numbers continue across messages per direction
        await ch.transact(bytes([0x18, 0x02, 0xFF, 0x00]))
        assert fake.frames_from_tester[4][1][0] == 0x11
        assert fake.frames_from_tester[5] == (0x740, bytes([0xB2]))

    async def test_setup_refused(self):
        fake = FakeTP20ECU(refuse_setup=True)
        with pytest.raises(TP20Error, match="refused"):
            await make_channel(fake).connect()

    async def test_no_ecu_on_bus(self):
        fake = FakeTP20ECU(logical_address=0x02)       # nobody answers 0x01
        with pytest.raises(TP20Error, match="no channel setup response"):
            await make_channel(fake).connect(0x01)

    async def test_single_frame_transact(self):
        fake = FakeTP20ECU().on(bytes([0x1A, 0x87]), positive(0x1A, 0x87, *b"3C0907115F  "))
        ch = make_channel(fake)
        await ch.connect()
        resp = await ch.transact(bytes([0x1A, 0x87]))
        assert resp == positive(0x1A, 0x87, *b"3C0907115F  ")
        # our request: one data frame 10 00 02 1A 87, then our ACKs for the ECU's 3 frames
        data_frames = [d for cid, d in fake.frames_from_tester if cid == 0x740 and tp20.frame_op(d) in tp20.DATA_OPS]
        assert data_frames == [bytes([0x10, 0x00, 0x02, 0x1A, 0x87])]
        acks = [d for cid, d in fake.frames_from_tester if tp20.frame_op(d) in tp20.ACK_OPS]
        assert acks == [bytes([0xB3])]           # 3 ECU frames (seq 0,1,2) -> next expected 3
        assert ch.tx_seq == 1 and ch.rx_seq == 3

    async def test_multi_frame_request_and_long_response_with_block_acks(self):
        payload = bytes(range(200))
        fake = FakeTP20ECU(block_size=4).on(bytes([0x36]), positive(0x36, *payload), prefix=True)
        ch = make_channel(fake, block_size=5)
        await ch.connect()
        req = bytes([0x36]) + bytes(range(50))      # 53 bytes with length -> 8 frames
        resp = await ch.transact(req)
        assert resp == positive(0x36, *payload)
        assert fake.kwp_requests == [req]
        sent = [d for cid, d in fake.frames_from_tester if cid == 0x740 and tp20.frame_op(d) in tp20.DATA_OPS]
        # ECU block size 4: frames 4 and 8 ask for an ACK (ops 0 and 1)
        assert [tp20.frame_op(d) for d in sent] == [2, 2, 2, 0, 2, 2, 2, 1]
        # our block size 5: the ECU's 203-byte body is 29 frames; we ACK after frames 5, 10,
        # 15, 20, 25 and after the last one
        acks = [d for cid, d in fake.frames_from_tester if tp20.frame_op(d) in tp20.ACK_OPS]
        assert len(acks) == 6
        assert acks[-1] == tp20.build_ack(ch.rx_seq)

    async def test_lost_ack_times_out(self):
        fake = FakeTP20ECU(drop_acks=True).on(bytes([0x3E, 0x01]), positive(0x3E))
        ch = make_channel(fake)
        await ch.connect()
        with pytest.raises(TP20Error, match="acknowledgement lost"):
            await ch.transact(bytes([0x3E, 0x01]))

    async def test_not_ready_ack_then_ready(self):
        fake = FakeTP20ECU(not_ready_first=True).on(bytes([0x3E, 0x01]), positive(0x3E))
        ch = make_channel(fake)
        await ch.connect()
        assert await ch.transact(bytes([0x3E, 0x01])) == positive(0x3E)

    async def test_keepalive_explicit_and_on_idle(self):
        fake = FakeTP20ECU().on(bytes([0x3E, 0x01]), positive(0x3E))
        now = [1000.0]
        ch = make_channel(fake, clock=lambda: now[0], keepalive_interval_s=1.0)
        await ch.connect()
        await ch.keepalive()
        assert fake.frames_from_tester[-1] == (0x740, bytes([0xA3]))
        assert ch.stats["keepalives"] == 1
        await ch.transact(bytes([0x3E, 0x01]))      # idle 0 s: no keep-alive
        assert ch.stats["keepalives"] == 1
        now[0] += 5.0
        await ch.transact(bytes([0x3E, 0x01]))      # idle 5 s: A3 first
        assert ch.stats["keepalives"] == 2
        a3 = [d for _, d in fake.frames_from_tester if d == bytes([0xA3])]
        assert len(a3) == 2

    async def test_ecu_channel_test_is_answered(self):
        fake = FakeTP20ECU(spontaneous_channel_test=True).on(bytes([0x3E, 0x01]), positive(0x3E))
        ch = make_channel(fake)
        await ch.connect()
        assert await ch.transact(bytes([0x3E, 0x01])) == positive(0x3E)
        a1 = [d for cid, d in fake.frames_from_tester if cid == 0x740 and d[0] == 0xA1]
        assert a1 == [bytes.fromhex("A10F8AFF00FF")]

    async def test_disconnect(self):
        fake = FakeTP20ECU()
        ch = make_channel(fake)
        await ch.connect()
        await ch.disconnect()
        assert fake.disconnects == 1 and not ch.connected
        with pytest.raises(TP20Error, match="not connected"):
            await ch.transact(bytes([0x3E, 0x01]))

    async def test_no_response_times_out(self):
        fake = FakeTP20ECU().on(bytes([0x3E, 0x01]))        # scripted silence
        ch = make_channel(fake)
        await ch.connect()
        with pytest.raises(TP20Error, match="no frame from the ECU"):
            await ch.transact(bytes([0x3E, 0x01]))


class TestTP20Interface:
    async def test_interface_wraps_channel(self):
        from vagflasher.interfaces.base import InterfaceError
        from vagflasher.interfaces.tp20 import TP20Interface
        fake = FakeTP20ECU().on(bytes([0x1A, 0x87]), positive(0x1A, 0x87, *b"3C0907115F  "))
        iface = TP20Interface(fake, channel=make_channel(fake))
        async with iface:
            assert fake.opened and iface.ids.tester_tx == 0x740
            assert await iface.transact(bytes([0x1A, 0x87])) == positive(0x1A, 0x87, *b"3C0907115F  ")
        assert fake.disconnects == 1 and not fake.opened
        with pytest.raises(InterfaceError):
            await iface.transact(bytes([0x1A, 0x87]))
