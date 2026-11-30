"""
FakeKLineInterface — scripted K-line ECU for tests (no hardware).

Scripts are a list of rules; each rule matches a request (exact bytes, or a
prefix with ``prefix=True``) and yields one or more responses in order.
Special responses:
  * ``PENDING`` — a 7F <sid> 78 is returned by transact(), the following
    entries are delivered by receive() (K-line behaviour).
  * ``DROP``    — the link is dropped: transact() raises InterfaceError until
    reconnect() is called; reconnect increments ``reconnects``.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from vagflasher.interfaces.base import BaseInterface, InterfaceError

PENDING = "PENDING"
DROP = "DROP"


@dataclass
class Rule:
    request: bytes
    responses: list
    prefix: bool = False
    hits: int = 0

    def matches(self, req: bytes) -> bool:
        return req.startswith(self.request) if self.prefix else req == self.request


@dataclass
class FakeKLineInterface(BaseInterface):
    rules: list[Rule] = field(default_factory=list)
    log: list[bytes] = field(default_factory=list)
    key_bytes: bytes = bytes([0xEF, 0x8F])
    ecu_address: int = 0x01
    opened: bool = False
    dropped: bool = False
    reconnects: int = 0
    _queue: list = field(default_factory=list)

    def on(self, request: bytes, *responses, prefix: bool = False) -> FakeKLineInterface:
        self.rules.append(Rule(bytes(request), list(responses), prefix))
        return self

    async def open(self) -> None:
        self.opened = True

    async def close(self) -> None:
        self.opened = False

    async def reconnect(self) -> None:
        self.reconnects += 1
        self.dropped = False

    def _next_for(self, req: bytes):
        for rule in self.rules:
            if rule.matches(req):
                rule.hits += 1
                if not rule.responses:
                    raise InterfaceError(f"fake: timeout for {req.hex()}")
                # consume responses in order; the last one repeats
                resp = rule.responses[0] if len(rule.responses) == 1 else rule.responses.pop(0)
                return resp
        raise InterfaceError(f"fake: no rule for request {req.hex()}")

    async def transact(self, request: bytes, timeout_ms: int = 2000) -> bytes:
        self.log.append(bytes(request))
        if self.dropped:
            raise InterfaceError("fake: link is down")
        resp = self._next_for(request)
        return self._deliver(request, resp)

    def _deliver(self, request: bytes, resp) -> bytes:
        if isinstance(resp, list):           # a sequence: first now, rest via receive()
            first, *rest = resp
            self._queue.extend(rest)
            return self._deliver(request, first)
        if resp == PENDING:
            return bytes([0x7F, request[0], 0x78])
        if resp == DROP:
            self.dropped = True
            raise InterfaceError("fake: link dropped")
        if callable(resp):
            return resp(request)
        return bytes(resp)

    async def receive(self, timeout_ms: int = 2000) -> bytes:
        if self.dropped:
            raise InterfaceError("fake: link is down")
        if not self._queue:
            raise InterfaceError("fake: nothing queued for receive()")
        resp = self._queue.pop(0)
        if resp == PENDING:
            return bytes([0x7F, 0x00, 0x78])
        if resp == DROP:
            self.dropped = True
            raise InterfaceError("fake: link dropped")
        return bytes(resp)

    def requests(self, sid: int) -> list[bytes]:
        return [r for r in self.log if r and r[0] == sid]


def positive(sid: int, *data: int) -> bytes:
    return bytes([sid + 0x40, *data])


def negative(sid: int, nrc: int) -> bytes:
    return bytes([0x7F, sid, nrc])
