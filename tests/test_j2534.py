"""J2534 struct packing and constants (no DLL needed)."""
import ctypes
import struct

import pytest

from vagflasher.interfaces import j2534 as j
from vagflasher.interfaces.base import InterfaceError


class TestPassThruMsg:
    def test_struct_size_is_24_plus_4128(self):
        assert ctypes.sizeof(j.PASSTHRU_MSG) == 24 + 4128

    def test_field_order(self):
        names = [f[0] for f in j.PASSTHRU_MSG._fields_]
        assert names == ["ProtocolID", "RxStatus", "TxFlags", "Timestamp", "DataSize",
                         "ExtraDataIndex", "Data"]

    def test_make_and_payload(self):
        m = j.PASSTHRU_MSG.make(j.ISO14230, bytes([0x81, 0x10, 0xF1, 0x81]), tx_flags=0)
        assert m.ProtocolID == 4 and m.DataSize == 4 and m.payload() == bytes([0x81, 0x10, 0xF1, 0x81])
        raw = bytes(m)
        assert struct.unpack_from("<6L", raw) == (4, 0, 0, 0, 4, 0)
        assert raw[24:28] == bytes([0x81, 0x10, 0xF1, 0x81])

    def test_pack_matches_ctypes(self):
        data = bytes([0x00, 0x00, 0x07, 0xE0, 0x10, 0x03])
        m = j.PASSTHRU_MSG.make(j.ISO15765, data, j.TX_ISO15765_FRAME_PAD)
        assert bytes(m) == j.pack_passthru_msg(j.ISO15765, data, j.TX_ISO15765_FRAME_PAD)

    def test_too_long(self):
        with pytest.raises(ValueError):
            j.PASSTHRU_MSG.make(j.ISO14230, bytes(5000))

    def test_sconfig_structs(self):
        assert ctypes.sizeof(j.SCONFIG) == 8
        lst = j.SCONFIG_LIST()
        # NumOfParams (4) + pointer (4 or 8), padded to pointer alignment
        assert ctypes.sizeof(lst) in (8, 16)
        assert ctypes.sizeof(j.SBYTE_ARRAY) in (8, 16)


class TestConstants:
    def test_protocol_ids_j2534_1(self):
        assert (j.ISO9141, j.ISO14230, j.CAN, j.ISO15765) == (3, 4, 5, 6)

    def test_ioctl_ids(self):
        assert (j.SET_CONFIG, j.FIVE_BAUD_INIT, j.FAST_INIT, j.CLEAR_RX_BUFFER) == (2, 4, 5, 8)

    def test_config_params(self):
        assert (j.DATA_RATE, j.LOOPBACK, j.P1_MAX, j.P3_MIN, j.P4_MIN) == (1, 3, 7, 10, 12)
        assert (j.ISO15765_BS, j.ISO15765_STMIN, j.FIVE_BAUD_MOD) == (0x1E, 0x1F, 0x21)

    def test_filters_and_flags(self):
        assert (j.PASS_FILTER, j.BLOCK_FILTER, j.FLOW_CONTROL_FILTER) == (1, 2, 3)
        assert j.TX_ISO15765_FRAME_PAD == 0x40
        assert j.RX_START_OF_MESSAGE == 0x02 and j.RX_TX_INDICATION == 0x08

    def test_error_names(self):
        assert j.ERROR_NAMES[0x09] == "ERR_TIMEOUT" and j.ERROR_NAMES[0x1A] == "ERR_INVALID_DEVICE_ID"


class TestInterfaceConstruction:
    def test_protocol_selection(self):
        k = j.J2534Interface(dll_path="x.dll", protocol="iso14230")
        c = j.J2534Interface(dll_path="x.dll", protocol="iso15765")
        assert k.is_kline and k.protocol_id == 4 and k.baud == 10400
        assert not c.is_kline and c.protocol_id == 6 and c.baud == 500000

    def test_bad_protocol(self):
        with pytest.raises(InterfaceError):
            j.J2534Interface(dll_path="x.dll", protocol="lin")

    def test_kline_frame_uses_kwp_header_without_checksum(self):
        k = j.J2534Interface(dll_path="x.dll", protocol="iso14230")
        assert k._kline_frame(bytes([0x1A, 0x87])) == bytes([0x02, 0x1A, 0x87])
        k._apply_key_bytes(bytes([0x6B, 0x8F]))   # no 1-byte headers
        assert k._kline_frame(bytes([0x3E, 0x01])) == bytes([0x82, 0x01, 0xF1, 0x3E, 0x01])

    def test_kline_unframe(self):
        k = j.J2534Interface(dll_path="x.dll", protocol="iso14230")
        assert k._kline_unframe(bytes([0x83, 0xF1, 0x01, 0xC1, 0xEF, 0x8F])) == bytes([0xC1, 0xEF, 0x8F])

    def test_dll_machine_reads_pe_header(self, tmp_path):
        pe = bytearray(0x50)
        pe[:2] = b"MZ"
        struct.pack_into("<L", pe, 0x3C, 0x40)
        pe[0x40:0x44] = b"PE\x00\x00"
        struct.pack_into("<H", pe, 0x44, 0x014C)
        p = tmp_path / "a.dll"
        p.write_bytes(pe)
        assert j.dll_machine(str(p)) == "x86"
        struct.pack_into("<H", pe, 0x44, 0x8664)
        p.write_bytes(pe)
        assert j.dll_machine(str(p)) == "x64"
        assert j.dll_machine(str(tmp_path / "missing.dll")) is None

    def test_32bit_dll_on_64bit_python_is_reported(self, tmp_path, monkeypatch):
        pe = bytearray(0x50)
        pe[:2] = b"MZ"
        struct.pack_into("<L", pe, 0x3C, 0x40)
        pe[0x40:0x44] = b"PE\x00\x00"
        struct.pack_into("<H", pe, 0x44, 0x014C)
        p = tmp_path / "op20pt32.dll"
        p.write_bytes(pe)
        monkeypatch.setattr(j, "python_is_32bit", lambda: False)
        k = j.J2534Interface(dll_path=str(p), protocol="iso14230")
        with pytest.raises(InterfaceError, match="32-bit DLL"):
            k._load_dll()
