"""KWP2000 (ISO 14230) builders, framing and response parsing."""
import pytest

from vagflasher.protocols import kwp2000 as kwp
from vagflasher.protocols.kwp2000 import NRC, AddressMode, IdentOption, Service, Session


class TestFraming:
    def test_one_byte_header_short(self):
        f = kwp.build_frame(bytes([0x1A, 0x87]))
        # Fmt = 0x00 | len 2, payload, checksum
        assert f == bytes([0x02, 0x1A, 0x87, 0x02 + 0x1A + 0x87])

    def test_three_byte_physical_header(self):
        f = kwp.build_frame(bytes([0x81]), target=0x10, source=0xF1, one_byte_header=False)
        assert f[:4] == bytes([0x81, 0x10, 0xF1, 0x81])
        assert f[4] == sum(f[:4]) & 0xFF

    def test_no_checksum_for_dll(self):
        f = kwp.build_frame(bytes([0x3E, 0x01]), with_checksum=False)
        assert f == bytes([0x02, 0x3E, 0x01])

    def test_extra_length_byte_over_63(self):
        payload = bytes([0x36]) + bytes(range(100))
        f = kwp.build_frame(payload)
        assert f[0] == 0x00            # length nibble 0
        assert f[1] == 101             # extra length byte
        assert f[2:-1] == payload
        payload2, info = kwp.split_frame(f)
        assert payload2 == payload and info["length"] == 101

    def test_roundtrip_three_byte(self):
        payload = bytes([0xC1, 0xEF, 0x8F])
        f = kwp.build_frame(payload, target=0xF1, source=0x01, one_byte_header=False)
        p, info = kwp.split_frame(f)
        assert p == payload
        assert info == {"mode": AddressMode.PHYSICAL, "target": 0xF1, "source": 0x01, "length": 3}

    def test_bad_checksum_raises(self):
        f = bytearray(kwp.build_frame(bytes([0x3E, 0x01])))
        f[-1] ^= 0xFF
        with pytest.raises(ValueError, match="checksum"):
            kwp.split_frame(bytes(f))

    def test_empty_payload_rejected(self):
        with pytest.raises(ValueError):
            kwp.build_frame(b"")

    def test_key_bytes_one_byte_header(self):
        assert kwp.one_byte_header_supported(kwp.ME7_KEY_BYTES)        # EF: HB0 set
        assert kwp.one_byte_header_supported(bytes([0x6F, 0x0F]))
        assert not kwp.one_byte_header_supported(bytes([0x6B, 0x8F]))  # NefMoto's 0x6B case


class TestBuilders:
    def test_start_session_standard_no_baud(self):
        assert kwp.req_start_diagnostic_session(Session.STANDARD) == bytes([0x10, 0x81])

    def test_start_session_programming_with_baud(self):
        r = kwp.req_start_diagnostic_session(Session.PROGRAMMING, 10400)
        assert r[:2] == bytes([0x10, 0x85])
        assert kwp.decode_baud_rate_byte(r[2]) == 10400

    @pytest.mark.parametrize("baud", [10400, 38400, 124800])
    def test_baud_byte_roundtrip(self, baud):
        b = kwp.baud_rate_byte(baud)
        assert abs(kwp.decode_baud_rate_byte(b) - baud) <= baud * 0.02

    def test_tester_present(self):
        assert kwp.req_tester_present(True) == bytes([0x3E, 0x01])
        assert kwp.req_tester_present(False) == bytes([0x3E, 0x02])

    def test_ecu_reset(self):
        assert kwp.req_ecu_reset() == bytes([0x11, 0x01])

    def test_read_ident(self):
        assert kwp.req_read_ecu_identification(IdentOption.VAG_SPARE_PART_NUMBER) == bytes([0x1A, 0x87])

    def test_security_seed_and_key(self):
        assert kwp.req_security_access_seed(0x01) == bytes([0x27, 0x01])
        assert kwp.req_security_access_key(0x01, b"\x11\x22\x33\x44") == bytes([0x27, 0x02, 0x11, 0x22, 0x33, 0x44])
        with pytest.raises(ValueError):
            kwp.req_security_access_seed(0x02)

    def test_request_download_me7_layout(self):
        r = kwp.req_request_download(0x800000, 0x10000)
        assert r == bytes([0x34, 0x80, 0x00, 0x00, 0x00, 0x01, 0x00, 0x00])

    def test_request_upload(self):
        r = kwp.req_request_upload(0x810000, 0x4000)
        assert r == bytes([0x35, 0x81, 0x00, 0x00, 0x00, 0x00, 0x40, 0x00])

    def test_transfer_data_no_sequence_counter(self):
        assert kwp.req_transfer_data(b"\xAA\xBB") == bytes([0x36, 0xAA, 0xBB])
        assert kwp.req_transfer_data() == bytes([0x36])

    def test_transfer_exit(self):
        assert kwp.req_request_transfer_exit() == bytes([0x37])

    def test_erase_flash_layout(self):
        r = kwp.req_erase_flash(0x800000, 0x803FFF, b"NEFMTO")
        assert r == bytes([0x31, 0xC4, 0x80, 0x00, 0x00, 0x80, 0x3F, 0xFF]) + b"NEFMTO"
        assert kwp.req_erase_flash_result() == bytes([0x33, 0xC4])
        with pytest.raises(ValueError):
            kwp.req_erase_flash(0, 1, b"SHORT")

    def test_validate_checksum_layout(self):
        r = kwp.req_validate_flash_checksum(0x800000, 0x80FFFF, 0xBEEF)
        assert r == bytes([0x31, 0xC5, 0x80, 0x00, 0x00, 0x80, 0xFF, 0xFF, 0xBE, 0xEF])
        with pytest.raises(ValueError):
            kwp.req_validate_flash_checksum(0x800001, 0x80FFFF, 0)

    def test_range_crc32_is_standard_crc32(self):
        # NefMoto BootmodeRangeChecksum: poly 0xEDB88320, init/xorout 0xFFFFFFFF == zlib.crc32
        assert kwp.range_crc32(b"123456789") == 0xCBF43926


class TestParsing:
    def test_positive(self):
        r = kwp.parse_response(bytes([0x50, 0x85, 0x01]))
        assert r.ok and r.service == Service.START_DIAGNOSTIC_SESSION and r.data == b"\x85\x01"

    def test_negative(self):
        r = kwp.parse_response(bytes([0x7F, 0x10, 0x22]))
        assert r.negative and r.nrc == NRC.CONDITIONS_NOT_CORRECT and r.service == 0x10
        assert r.nrc_name() == "CONDITIONS_NOT_CORRECT"

    def test_pending(self):
        assert kwp.parse_response(bytes([0x7F, 0x31, 0x78])).pending

    def test_vag_no_program(self):
        assert kwp.parse_response(bytes([0x7F, 0x35, 0x90])).nrc_name() == "NO_PROGRAM"

    def test_unknown_nrc(self):
        assert kwp.parse_response(bytes([0x7F, 0x10, 0xEE])).nrc_name() == "0xEE"

    def test_empty(self):
        with pytest.raises(ValueError):
            kwp.parse_response(b"")

    def test_ident_ascii_and_flash_status(self):
        assert kwp.ident_ascii(b"\x00 8D0907551M \xff") == "8D0907551M"
        fs = kwp.FlashStatus.parse(bytes([0x00, 0x03, 0x02, 0x00]))
        assert (fs.consistency, fs.attempts, fs.successful, fs.preconditions) == (0, 3, 2, 0)
