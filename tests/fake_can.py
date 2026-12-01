"""
FakeTP20ECU — a scripted MED9-style ECU on a fake raw CAN bus (no hardware).

Implements ``protocols.tp20.RawCANBus`` for the tester side and plays the ECU
side of VW TP 2.0: channel setup on 0x200 -> 0x201, parameter exchange,
sequence numbers, acknowledgements, keep-alive, disconnect.  KWP requests are
matched against rules (exact bytes or a prefix) like ``FakeKLineInterface``;
the response payload is segmented into data frames and, past the tester's
block size, the ECU stops and waits for the tester's ACK before continuing.

Knobs for fault injection:
  * ``drop_acks``: the ECU never acknowledges tester data (lost-ACK timeout).
  * ``refuse_setup``: answer the setup request with a negative opcode.
  * ``not_ready_first``: answer the first ACK-expected frame with 9x then Bx.
  * ``spontaneous_channel_test``: ECU sends A3 before its next response.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from vagflasher.interfaces.base import InterfaceError
from vagflasher.protocols import tp20

ECU_TX_ID_ASSIGNED_TO_TESTER = 0x740     # what the fake tells the tester to transmit on


@dataclass
class Rule:
    request: bytes
    responses: list
    prefix: bool = False
    hits: int = 0

    def matches(self, req: bytes) -> bool:
        return req.startswith(self.request) if self.prefix else req == self.request


@dataclass
class FakeTP20ECU:
    logical_address: int = tp20.LOGICAL_ADDRESS_ENGINE
    block_size: int = 0x0F                 # the block size the ECU announces in A1
    rules: list[Rule] = field(default_factory=list)
    drop_acks: bool = False
    refuse_setup: bool = False
    not_ready_first: bool = False
    spontaneous_channel_test: bool = False
    silent_params: bool = False            # never answer A0 (Cerberus: not fatal)
    frames_from_tester: list[tuple[int, bytes]] = field(default_factory=list)
    rx_ids: tuple[int, ...] = ()
    opened: bool = False
    connected: bool = False
    disconnects: int = 0
    kwp_requests: list[bytes] = field(default_factory=list)
    _out: list[tuple[int, bytes]] = field(default_factory=list)
    _tester_tx: int = ECU_TX_ID_ASSIGNED_TO_TESTER
    _ecu_tx: int = 0
    _rx_seq: int = 0            # next sequence number expected from the tester
    _tx_seq: int = 0            # next sequence number the ECU sends
    _rx_buf: bytearray = field(default_factory=bytearray)
    _pending_frames: list[bytes] = field(default_factory=list)   # response frames not yet released
    _tester_block_size: int = 0x0F
    _not_ready_done: bool = False

    # ── scripting ─────────────────────────────────────────────────────────

    def on(self, request: bytes, *responses, prefix: bool = False) -> FakeTP20ECU:
        self.rules.append(Rule(bytes(request), list(responses), prefix))
        return self

    def _respond_to(self, req: bytes):
        for rule in self.rules:
            if rule.matches(req):
                rule.hits += 1
                if not rule.responses:
                    return None
                resp = rule.responses[0] if len(rule.responses) == 1 else rule.responses.pop(0)
                return resp(req) if callable(resp) else bytes(resp)
        raise AssertionError(f"fake ECU: no rule for KWP request {req.hex()}")

    # ── RawCANBus (tester side) ────────────────────────────────────────────

    async def open(self) -> None:
        self.opened = True

    async def close(self) -> None:
        self.opened = False

    async def can_set_rx_ids(self, ids: tuple[int, ...]) -> None:
        self.rx_ids = tuple(ids)

    async def can_send(self, can_id: int, data: bytes) -> None:
        self.frames_from_tester.append((can_id, bytes(data)))
        self._ecu_handle(can_id, bytes(data))

    async def can_recv(self, timeout_ms: int) -> tuple[int, bytes]:
        if not self._out:
            raise InterfaceError(f"fake bus: nothing to receive within {timeout_ms} ms")
        can_id, data = self._out.pop(0)
        return can_id, data

    # ── the ECU ───────────────────────────────────────────────────────────

    def _emit(self, data: bytes) -> None:
        self._out.append((self._ecu_tx, data))

    def _ecu_handle(self, can_id: int, data: bytes) -> None:
        if can_id == tp20.BROADCAST_ID:
            if data[0] != self.logical_address or data[1] != tp20.Opcode.SETUP_REQUEST:
                return
            resp_id = tp20.SETUP_RESPONSE_BASE + self.logical_address
            if self.refuse_setup:
                self._out.append((resp_id, bytes([0x00, tp20.Opcode.SETUP_NEGATIVE_8, 0, 0, 0, 0, data[6]])))
                return
            self._ecu_tx = tp20.decode_can_id(data[4], data[5]) or 0x300
            self.connected = True
            self._rx_seq = self._tx_seq = 0
            self._out.append((resp_id, bytes([tp20.TESTER_LOGICAL_ADDRESS, tp20.Opcode.SETUP_POSITIVE])
                              + tp20.encode_can_id(self._ecu_tx) + tp20.encode_can_id(self._tester_tx)
                              + bytes([data[6]])))
            return
        if not self.connected or can_id != self._tester_tx:
            return
        op = data[0]
        if op == tp20.Opcode.PARAMS_REQUEST:
            self._tester_block_size = data[1]
            if self.silent_params:
                return
            self._emit(tp20.build_params(tp20.Opcode.PARAMS_RESPONSE, self.block_size, 100, 10))
            return
        if op == tp20.Opcode.CHANNEL_TEST:
            self._emit(tp20.build_params(tp20.Opcode.PARAMS_RESPONSE, self.block_size, 100, 10))
            return
        if op == tp20.Opcode.PARAMS_RESPONSE:
            return                      # tester answered our channel test
        if op == tp20.Opcode.DISCONNECT:
            self.disconnects += 1
            self.connected = False
            self._emit(bytes([tp20.Opcode.DISCONNECT]))
            return
        hi, seq = tp20.frame_op(data), tp20.frame_seq(data)
        if hi in tp20.ACK_OPS:
            # tester acknowledged a block of our response: release the next block
            assert seq == self._tx_seq, f"fake ECU: tester ACK {seq}, expected {self._tx_seq}"
            self._release_block()
            return
        if hi in tp20.DATA_OPS:
            if self.drop_acks:
                return                  # the frame is lost: no ACK, no answer
            assert seq == self._rx_seq, f"fake ECU: sequence {seq}, expected {self._rx_seq}"
            self._rx_seq = (seq + 1) & 0x0F
            self._rx_buf += data[1:]
            if hi in (tp20.DataOp.ACK_MORE, tp20.DataOp.ACK_LAST) and not self.drop_acks:
                if self.not_ready_first and not self._not_ready_done:
                    self._not_ready_done = True
                    self._emit(tp20.build_ack(self._rx_seq, ready=False))
                self._emit(tp20.build_ack(self._rx_seq))
            if hi in (tp20.DataOp.ACK_LAST, tp20.DataOp.NOACK_LAST):
                n = int.from_bytes(self._rx_buf[:2], "big")
                req = bytes(self._rx_buf[2:2 + n])
                self._rx_buf = bytearray()
                self.kwp_requests.append(req)
                self._answer(req)

    def _answer(self, req: bytes) -> None:
        resp = self._respond_to(req)
        if resp is None:
            return                      # scripted silence
        if self.spontaneous_channel_test:
            self._emit(bytes([tp20.Opcode.CHANNEL_TEST]))
        self._pending_frames = tp20.segment(resp, self._tx_seq, self._tester_block_size)
        self._release_block()

    def _release_block(self) -> None:
        """Send frames up to and including the next ACK-expected one."""
        while self._pending_frames:
            frame = self._pending_frames.pop(0)
            self._tx_seq = (tp20.frame_seq(frame) + 1) & 0x0F
            self._emit(frame)
            if tp20.frame_op(frame) in (tp20.DataOp.ACK_MORE, tp20.DataOp.ACK_LAST):
                break


def positive(sid: int, *data: int) -> bytes:
    return bytes([sid + 0x40, *data])


def negative(sid: int, nrc: int) -> bytes:
    return bytes([0x7F, sid, nrc])
