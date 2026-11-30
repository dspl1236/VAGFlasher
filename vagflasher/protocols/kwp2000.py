"""
KWP2000 (ISO 14230) service layer for K-line ECUs (Bosch ME7.x).

Stateless helpers, same shape as ``uds.py``: request builders return the
service payload (SID + parameters, no header, no checksum); ``parse_response``
takes the service payload of the reply.  Header and checksum framing for
ISO 14230-2 lives in ``build_frame`` / ``split_frame`` and is used by the
K-line interfaces (a J2534 ISO14230 channel adds/strips only the checksum).

Sources (every constant below is taken from one of these):
  [ISO]  ISO 14230-2 (data link: header/length/checksum) and ISO 14230-3
         (service IDs, negative response codes, TesterPresent/ECUReset
         parameters).  Section references are given per item.
  [NEF]  NefMoto ME7 ECU Flasher, open source (GPLv3),
         github.com/NefMoto/NefMotoOpenSource, read 2026-11-30:
           Communication/KWP2000Constants.cs     service IDs, NRCs, session
                                                 types, ident options, VAG
                                                 routines 0xC4/0xC5
           Communication/KWP2000Message.cs       frame build + checksum,
                                                 RequestDownload/Upload and
                                                 erase/checksum routine layouts
           Communication/KWP2000Actions.cs       baud-rate byte formula,
                                                 TransferData, security access,
                                                 ident requests, TesterPresent
           Communication/KWP2000Interface.cs     tester address 0xF1, fast-init
                                                 physical targets, 1-byte headers
           Communication/FirstWakeFlash.cs       ECUReset 0x11 0x01
           docs/KWP2000.md, docs/ME7-K-line-addresses.md
                                                 session semantics, slow-init
                                                 key bytes EF 8F, timing

Anything that could not be tied to one of those is marked PROVISIONAL in its
docstring.  The ME7 flash sequence that uses these builders is in
``vagflasher/platforms/me7.py``.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum

# ── Addresses ─────────────────────────────────────────────────────────────────

TESTER_ADDRESS = 0xF1          # [NEF] KWP2000Interface.cs TESTER_ADDRESS
ECU_PHYSICAL_ADDRESS = 0x01    # [NEF] docs/KWP2000.md: slow-init address 0x01 (engine)
# [NEF] KWP2000Interface.cs FASTINIT_KWP2000_PHYSICAL_TARGETS = {0x10, 0x01, 0x11};
# the tool tries 0x10, then the connect address, then 0x01, then 0x11.
FASTINIT_PHYSICAL_TARGETS: tuple[int, ...] = (0x10, 0x01, 0x11)
# [NEF] docs/KWP2000.md: slow init 0x11 = direct KWP2000 (keys EF 8F);
# 0x01 may answer KWP1281 first (keys 01 8A) on "handoff" images.
SLOWINIT_KWP2000_ADDRESS = 0x11
SLOWINIT_HANDOFF_ADDRESS = 0x01

# ── Key bytes (ISO 14230-2 §5.2.4.1 key byte 1 bit layout) ───────────────────
# bit0 AL0 length in format byte, bit1 AL1 additional length byte,
# bit2 HB0 one-byte header, bit3 HB1 header with address information,
# bit4 TP0 / bit5 TP1 timing, bit6 always 1, bit7 parity.
# [NEF] docs/KWP2000.md: ME7 answers EF 8F (= 6F 0F without the parity bit);
# KB1 0x6B does not allow 1-byte headers.
KB1_AL0 = 0x01
KB1_AL1 = 0x02
KB1_HB0 = 0x04
KB1_HB1 = 0x08
ME7_KEY_BYTES = bytes([0xEF, 0x8F])
KWP1281_KEY_BYTES = bytes([0x01, 0x8A])

MAX_PAYLOAD_IN_FORMAT_BYTE = 0x3F   # [NEF] MAX_MESSAGE_DATA_SIZE_WITHOUT_LENGTH_BYTE (incl. SID)
MAX_PAYLOAD = 0xFF                  # [NEF] MAX_MESSAGE_DATA_SIZE_WITH_LENGTH_BYTE (incl. SID)


class AddressMode(IntEnum):
    """Format byte bits 7..6. [NEF] KWP2000Constants.cs KWP2000AddressMode."""
    NONE       = 0x00   # 1-byte header, no address information
    CARB       = 0x40   # ISO 9141-2 / SAE J1979 exception mode
    PHYSICAL   = 0x80
    FUNCTIONAL = 0xC0


class Service(IntEnum):
    """[ISO 14230-3 §6 table 1] / [NEF] KWP2000Constants.cs KWP2000ServiceID."""
    START_DIAGNOSTIC_SESSION      = 0x10
    ECU_RESET                     = 0x11
    READ_ECU_IDENTIFICATION       = 0x1A
    READ_MEMORY_BY_ADDRESS        = 0x23
    SECURITY_ACCESS               = 0x27
    START_ROUTINE_BY_LOCAL_ID     = 0x31
    STOP_ROUTINE_BY_LOCAL_ID      = 0x32
    REQUEST_ROUTINE_RESULTS_BY_LOCAL_ID = 0x33
    REQUEST_DOWNLOAD              = 0x34
    REQUEST_UPLOAD                = 0x35
    TRANSFER_DATA                 = 0x36
    REQUEST_TRANSFER_EXIT         = 0x37
    TESTER_PRESENT                = 0x3E
    NEGATIVE_RESPONSE             = 0x7F
    START_COMMUNICATION           = 0x81
    STOP_COMMUNICATION            = 0x82
    ACCESS_TIMING_PARAMETERS      = 0x83


POSITIVE_RESPONSE_OFFSET = 0x40     # [ISO 14230-3 §5.3] positive SID = request SID + 0x40


class Session(IntEnum):
    """[NEF] KWP2000Constants.cs KWP2000DiagnosticSessionType (VAG usage)."""
    STANDARD    = 0x81
    PROGRAMMING = 0x85   # [NEF] docs/KWP2000.md: 0x85 = programming, NRC 0x22 if engine turning
    DEVELOPMENT = 0x86
    ADJUSTMENT  = 0x87


class NRC(IntEnum):
    """Negative response codes. [NEF] KWP2000Constants.cs KWP2000ResponseCode
    (ISO 14230-3 Annex A plus VAG-specific 0x90)."""
    GENERAL_REJECT                       = 0x10
    SERVICE_NOT_SUPPORTED                = 0x11
    SUB_FUNCTION_NOT_SUPPORTED           = 0x12   # also "invalid format"
    BUSY_REPEAT_REQUEST                  = 0x21
    CONDITIONS_NOT_CORRECT               = 0x22   # also "request sequence error"
    ROUTINE_NOT_COMPLETE                 = 0x23
    REQUEST_OUT_OF_RANGE                 = 0x31
    SECURITY_ACCESS_DENIED               = 0x33
    INVALID_KEY                          = 0x35
    EXCEEDED_NUMBER_OF_ATTEMPTS          = 0x36
    REQUIRED_TIME_DELAY_NOT_EXPIRED      = 0x37
    DOWNLOAD_NOT_ACCEPTED                = 0x40
    IMPROPER_DOWNLOAD_TYPE               = 0x41
    CANNOT_DOWNLOAD_TO_SPECIFIED_ADDRESS = 0x42
    CANNOT_DOWNLOAD_NUMBER_OF_BYTES      = 0x43
    UPLOAD_NOT_ACCEPTED                  = 0x50
    IMPROPER_UPLOAD_TYPE                 = 0x51
    CANNOT_UPLOAD_FROM_SPECIFIED_ADDRESS = 0x52
    CANNOT_UPLOAD_NUMBER_OF_BYTES        = 0x53
    TRANSFER_SUSPENDED                   = 0x71
    TRANSFER_ABORTED                     = 0x72
    ILLEGAL_ADDRESS_IN_BLOCK_TRANSFER    = 0x74
    ILLEGAL_BYTE_COUNT_IN_BLOCK_TRANSFER = 0x75
    ILLEGAL_BLOCK_TRANSFER_TYPE          = 0x76
    BLOCK_TRANSFER_DATA_CHECKSUM_ERROR   = 0x77
    RESPONSE_PENDING                     = 0x78
    INCORRECT_BYTE_COUNT_DURING_BLOCK_TRANSFER = 0x79
    SERVICE_NOT_SUPPORTED_IN_ACTIVE_SESSION    = 0x80
    NO_PROGRAM                           = 0x90   # VAG specific


class IdentOption(IntEnum):
    """ReadEcuIdentification options. [NEF] KWP2000Constants.cs
    KWP2000IdentificationOption, with the VAG meanings noted there."""
    ECU_IDENTIFICATION_DATA_TABLE   = 0x80
    ECU_IDENTIFICATION_SCALING_TABLE = 0x81
    VAG_SPARE_PART_NUMBER           = 0x87   # e.g. "8D0907551M"
    VAG_ECU_SOFTWARE_NUMBER         = 0x88
    VAG_ECU_SOFTWARE_VERSION        = 0x89
    SYSTEM_SUPPLIER                 = 0x8A
    ECU_SERIAL_NUMBER               = 0x8C
    VAG_ECU_HARDWARE_NUMBER         = 0x91
    SUPPLIER_ECU_HARDWARE_NUMBER    = 0x92   # Bosch 0261xxxxxx
    SUPPLIER_ECU_SOFTWARE_NUMBER    = 0x94
    SYSTEM_NAME_OR_ENGINE_TYPE      = 0x97
    CALIBRATION_IDENTIFIER          = 0x9B   # VAG uses ISO's "calibration date" slot as ident
    FLASH_STATUS                    = 0x9C   # VAG: 4 bytes, see FlashStatus


class VAGRoutine(IntEnum):
    """StartRoutineByLocalIdentifier routine IDs. [NEF] KWP2000Constants.cs
    KWP2000VAGLocalIdentifierRoutine."""
    ERASE_FLASH             = 0xC4
    VALIDATE_FLASH_CHECKSUM = 0xC5


# [NEF] KWP2000Actions.cs TransferDataAction: data-format byte, high nibble
# compression, low nibble encryption; 0x00 = uncompressed, unencrypted, which
# is what NefMoto's KWP write uses (KWP2000Operations.cs lines 1319-1320).
DATA_FORMAT_PLAIN = 0x00

# [NEF] KWP2000Operations.cs DEFAULT_MAX_BLOCK_SIZE = 254 (incl. SID); the
# RequestDownload/Upload positive response carries the ECU's max block size.
DEFAULT_MAX_BLOCK_SIZE = 254

# [NEF] KWP2000Message.cs SendRequestEraseFlashMessage: 6 ASCII "flash tool
# code" bytes follow the address range (NefMoto sends "NEFMTO").
FLASH_TOOL_CODE = b"VAGFLA"


# ── Response container ────────────────────────────────────────────────────────

@dataclass
class KWPResponse:
    service: int          # request SID this answers
    data: bytes           # parameters after the SID (positive) or full 7F frame (negative)
    negative: bool = False
    nrc: int = 0

    @property
    def ok(self) -> bool:
        return not self.negative

    @property
    def pending(self) -> bool:
        return self.negative and self.nrc == NRC.RESPONSE_PENDING

    def nrc_name(self) -> str:
        try:
            return NRC(self.nrc).name
        except ValueError:
            return f"0x{self.nrc:02X}"

    def __repr__(self) -> str:
        if self.negative:
            return f"KWPResponse(svc=0x{self.service:02X} NRC={self.nrc_name()})"
        return f"KWPResponse(svc=0x{self.service:02X} data={self.data.hex()})"


def parse_response(payload: bytes) -> KWPResponse:
    """Parse a service payload (header and checksum already removed).

    Positive: ``SID+0x40, params...``; negative: ``7F, SID, NRC``
    [ISO 14230-3 §5.3 / Annex A].
    """
    if not payload:
        raise ValueError("Empty KWP2000 response")
    if payload[0] == Service.NEGATIVE_RESPONSE:
        return KWPResponse(
            service=payload[1] if len(payload) > 1 else 0,
            data=bytes(payload),
            negative=True,
            nrc=payload[2] if len(payload) > 2 else 0,
        )
    return KWPResponse(service=(payload[0] - POSITIVE_RESPONSE_OFFSET) & 0xFF,
                       data=bytes(payload[1:]))


# ── Framing (ISO 14230-2) ─────────────────────────────────────────────────────

def one_byte_header_supported(key_bytes: bytes) -> bool:
    """True when key byte 1 has HB0 set (ISO 14230-2 §5.2.4.1).
    [NEF] KWP2000Interface.cs IsOneByteHeaderSupported does the same check."""
    return len(key_bytes) >= 1 and bool(key_bytes[0] & KB1_HB0)


def build_frame(payload: bytes, *, target: int = ECU_PHYSICAL_ADDRESS,
                source: int = TESTER_ADDRESS,
                mode: AddressMode = AddressMode.PHYSICAL,
                one_byte_header: bool = True,
                with_checksum: bool = True) -> bytes:
    """Wrap a service payload in an ISO 14230-2 frame.

    Layout ([NEF] KWP2000Message.cs GetMessageDataBytes):
      1-byte header:  Fmt(0x00|len) [Len] payload [CS]
      3-byte header:  Fmt(mode|len) Tgt Src [Len] payload [CS]
    ``len`` is the payload length when it fits in 6 bits (<= 0x3F), else the
    length nibble is 0 and an extra length byte follows the header.
    CS = 8-bit sum of all preceding bytes.  A J2534 ISO14230 channel computes
    the checksum itself, so pass ``with_checksum=False`` there.
    """
    n = len(payload)
    if n == 0 or n > MAX_PAYLOAD:
        raise ValueError(f"KWP payload length {n} out of range 1..{MAX_PAYLOAD}")
    fmt = AddressMode.NONE if one_byte_header else int(mode)
    extra_len = n > MAX_PAYLOAD_IN_FORMAT_BYTE
    header = bytearray([fmt | (0 if extra_len else n)])
    if not one_byte_header:
        header += bytes([target, source])
    if extra_len:
        header.append(n)
    frame = bytes(header) + payload
    if with_checksum:
        frame += bytes([sum(frame) & 0xFF])
    return frame


def split_frame(frame: bytes, *, has_checksum: bool = True) -> tuple[bytes, dict]:
    """Inverse of ``build_frame``: return (payload, info) where info has
    ``mode``, ``target``, ``source`` (None for 1-byte headers) and ``length``.
    Raises ValueError on a bad length or checksum."""
    if not frame:
        raise ValueError("Empty KWP2000 frame")
    body = frame[:-1] if has_checksum else frame
    if has_checksum and (sum(body) & 0xFF) != frame[-1]:
        raise ValueError(f"KWP2000 checksum mismatch in {frame.hex()}")
    fmt = body[0]
    mode = fmt & 0xC0
    idx = 1 if mode == AddressMode.NONE else 3
    target = source = None
    if mode != AddressMode.NONE:
        if len(body) < 3:
            raise ValueError("KWP2000 frame too short for 3-byte header")
        target, source = body[1], body[2]
    length = fmt & 0x3F
    if length == 0:
        if len(body) <= idx:
            raise ValueError("KWP2000 frame missing length byte")
        length = body[idx]
        idx += 1
    payload = body[idx:idx + length]
    if len(payload) != length:
        raise ValueError(f"KWP2000 frame length {length} but {len(payload)} bytes present")
    return bytes(payload), {"mode": mode, "target": target, "source": source, "length": length}


# ── Request builders (service payloads) ──────────────────────────────────────

def req_start_communication() -> bytes:
    """StartCommunication [ISO 14230-2 §6.2]. Sent inside the fast-init wake-up
    (J2534 FAST_INIT input message is the whole frame, 3-byte header)."""
    return bytes([Service.START_COMMUNICATION])


def baud_rate_byte(baud: int) -> int:
    """VAG StartDiagnosticSession baud-rate byte.
    [NEF] KWP2000Actions.cs CalculateBaudRateByte:
        baud = (2**X * (Y + 32) * 6400) >> 5,  byte = XXXYYYYY  (X 0..7, Y 0..31)
    Returns the byte whose decoded rate is closest to ``baud``."""
    best, best_err = 0, None
    for x in range(8):
        for y in range(32):
            rate = ((1 << x) * (y + 32) * 6400) >> 5
            err = abs(rate - baud)
            if best_err is None or err < best_err:
                best, best_err = (x << 5) | y, err
    return best


def decode_baud_rate_byte(b: int) -> int:
    """Inverse of ``baud_rate_byte`` ([NEF] same formula)."""
    return ((1 << ((b >> 5) & 0x07)) * ((b & 0x1F) + 32) * 6400) >> 5


def req_start_diagnostic_session(session: int, baud: int | None = None) -> bytes:
    """StartDiagnosticSession 0x10 [ISO 14230-3 §6.1].
    [NEF] KWP2000Actions.cs SendStartDiagnosticSessionMessageData: the
    standard session (0x81) is sent without a baud byte; programming (0x85) and
    development (0x86) sessions carry the VAG baud-rate byte."""
    if baud is None:
        return bytes([Service.START_DIAGNOSTIC_SESSION, session & 0xFF])
    return bytes([Service.START_DIAGNOSTIC_SESSION, session & 0xFF, baud_rate_byte(baud)])


def req_tester_present(response_required: bool = True) -> bytes:
    """TesterPresent 0x3E [ISO 14230-3 §6.9]. [NEF] KWP2000Interface.cs:
    "01 response required, 02 response not required"."""
    return bytes([Service.TESTER_PRESENT, 0x01 if response_required else 0x02])


def req_ecu_reset(reset_mode: int = 0x01) -> bytes:
    """ECUReset 0x11 [ISO 14230-3 §6.2]; 0x01 = power-on reset.
    [NEF] FirstWakeFlash.cs sends 0x11 0x01."""
    return bytes([Service.ECU_RESET, reset_mode & 0xFF])


def req_read_ecu_identification(option: int) -> bytes:
    """ReadEcuIdentification 0x1A [ISO 14230-3 §6.6].
    [NEF] KWP2000Actions.cs ReadECUIdentificationAction: payload is 1A <option>."""
    return bytes([Service.READ_ECU_IDENTIFICATION, option & 0xFF])


def req_security_access_seed(level: int = 0x01) -> bytes:
    """SecurityAccess requestSeed [ISO 14230-3 §6.10]; VAG uses level 0x01.
    [NEF] KWP2000Actions.cs DEFAULT_REQUEST_SEED = 0x01 ("VAG flashing
    documentation only refers to using seed 0x01")."""
    if level % 2 == 0:
        raise ValueError("requestSeed level must be odd")
    return bytes([Service.SECURITY_ACCESS, level & 0xFF])


def req_security_access_key(level: int, key: bytes) -> bytes:
    """SecurityAccess sendKey: level + 1, followed by the 4-byte key.
    [NEF] KWP2000Actions.cs: mSendKey = mRequestSeed + 1."""
    return bytes([Service.SECURITY_ACCESS, (level + 1) & 0xFF]) + bytes(key)


SECURITY_ACCESS_GRANTED = 0x34
"""Byte after the sendKey echo in a positive SecurityAccess reply when VAG
grants access. [NEF] KWP2000Actions.cs: "we succeed if we get a response 0x34
as defined in the VAG flashing document"."""


def req_request_download(address: int, size: int, data_format: int = DATA_FORMAT_PLAIN) -> bytes:
    """RequestDownload 0x34 [ISO 14230-3 §6.14], ME7 encoding:
    ``34 AAAAAA FF SSSSSS`` (3-byte address, format byte, 3-byte size).
    [NEF] KWP2000Message.cs SendRequestDownloadMessage."""
    return (bytes([Service.REQUEST_DOWNLOAD]) + _u24(address)
            + bytes([data_format & 0xFF]) + _u24(size))


def req_request_upload(address: int, size: int, data_format: int = DATA_FORMAT_PLAIN) -> bytes:
    """RequestUpload 0x35, same layout as RequestDownload.
    [NEF] KWP2000Message.cs SendRequestUploadMessage."""
    return (bytes([Service.REQUEST_UPLOAD]) + _u24(address)
            + bytes([data_format & 0xFF]) + _u24(size))


def req_transfer_data(chunk: bytes = b"") -> bytes:
    """TransferData 0x36 [ISO 14230-3 §6.16]. KWP2000 has no block sequence
    counter (unlike UDS): download = ``36 data...``, upload = bare ``36`` and
    the ECU answers ``76 data...``. [NEF] KWP2000Actions.cs TransferDataAction
    SendNextMessage.  ``len(chunk)`` must be <= max_block_size - 1."""
    return bytes([Service.TRANSFER_DATA]) + bytes(chunk)


def req_request_transfer_exit() -> bytes:
    """RequestTransferExit 0x37 [ISO 14230-3 §6.17], no parameters.
    [NEF] KWP2000Actions.cs RequestTransferExitAction."""
    return bytes([Service.REQUEST_TRANSFER_EXIT])


def req_erase_flash(start: int, end: int, tool_code: bytes = FLASH_TOOL_CODE) -> bytes:
    """VAG EraseFlash routine: ``31 C4 SSSSSS EEEEEE T1..T6``; end is the last
    byte address (inclusive); T1..T6 is a 6-char ASCII flash tool code.
    [NEF] KWP2000Message.cs SendRequestEraseFlashMessage."""
    if len(tool_code) != 6:
        raise ValueError("flash tool code must be exactly 6 bytes")
    return (bytes([Service.START_ROUTINE_BY_LOCAL_ID, VAGRoutine.ERASE_FLASH])
            + _u24(start) + _u24(end) + bytes(tool_code))


def req_erase_flash_result() -> bytes:
    """Poll the erase routine: ``33 C4`` → ``73 C4 <status>``; status 0 = done.
    [NEF] KWP2000Message.cs SendRequestEraseFlashResultMessage and
    KWP2000Actions.cs EraseFlashAction (``success = mData[1] == 0``)."""
    return bytes([Service.REQUEST_ROUTINE_RESULTS_BY_LOCAL_ID, VAGRoutine.ERASE_FLASH])


def req_validate_flash_checksum(start: int, end: int, checksum16: int) -> bytes:
    """VAG ValidateFlashChecksum routine: ``31 C5 SSSSSS EEEEEE CCCC``; start
    even, end odd (inclusive), CCCC = low 16 bits of ``range_crc32``.
    [NEF] KWP2000Message.cs SendValidateFlashChecksumMessage and
    KWP2000Actions.cs ValidateFlashChecksumAction.CalculateChecksum."""
    if start % 2 or end % 2 == 0:
        raise ValueError("checksum range must start even and end odd")
    return (bytes([Service.START_ROUTINE_BY_LOCAL_ID, VAGRoutine.VALIDATE_FLASH_CHECKSUM])
            + _u24(start) + _u24(end) + (checksum16 & 0xFFFF).to_bytes(2, "big"))


def req_validate_flash_checksum_result() -> bytes:
    """``33 C5`` → ``73 C5 <status>``. [NEF] KWP2000Message.cs
    SendRequestValidateFlashChecksumResultMessage."""
    return bytes([Service.REQUEST_ROUTINE_RESULTS_BY_LOCAL_ID, VAGRoutine.VALIDATE_FLASH_CHECKSUM])


def range_crc32(data: bytes) -> int:
    """CRC-32 (poly 0xEDB88320 reflected, init/xorout 0xFFFFFFFF) of a flash
    range; the ECU's checksum routine keeps the low 16 bits.
    [NEF] Communication/BootmodeRangeChecksum.cs Compute."""
    import zlib
    return zlib.crc32(data) & 0xFFFFFFFF


# ── Identification decoding ──────────────────────────────────────────────────

def ident_ascii(data: bytes) -> str:
    """Printable-ASCII view of an ident value (option echo already stripped).
    [NEF] KWP2000Operations.cs ReadConnectIdentOperation keeps 0x20..0x7E."""
    return "".join(chr(b) for b in data if 0x20 <= b < 0x7F).strip()


@dataclass
class FlashStatus:
    """VAG ident option 0x9C: 4 status bytes.
    [NEF] KWP2000Constants.cs: byte 0 flash consistency, byte 1 flash
    attempts, byte 2 successful attempts, byte 3 programming preconditions."""
    consistency: int
    attempts: int
    successful: int
    preconditions: int

    @classmethod
    def parse(cls, data: bytes) -> FlashStatus:
        if len(data) < 4:
            raise ValueError(f"flash status needs 4 bytes, got {len(data)}")
        return cls(data[0], data[1], data[2], data[3])


def _u24(v: int) -> bytes:
    if not 0 <= v <= 0xFFFFFF:
        raise ValueError(f"value 0x{v:X} does not fit in 24 bits")
    return v.to_bytes(3, "big")
