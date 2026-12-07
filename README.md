# VAGFlasher

[![CI](https://github.com/dspl1236/VAGFlasher/actions/workflows/ci.yml/badge.svg)](https://github.com/dspl1236/VAGFlasher/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

**Open-source VAG ECU/TCU flash tool. No cloud. No subscriptions. No phone-home.**

Works with a J2534 PassThru cable (Tactrix OpenPort 2.0 or any other cable that
ships a PassThru DLL) or, for CAN ECUs, the
[FunkBridge ESP32 OBD dongle](https://github.com/dspl1236/esp32-isotp-ble-bridge-c7vag).
VCDS/HEX interfaces are not J2534 devices and cannot be used.

## Supported platforms

| ECU | Engine | Bus | Status |
|-----|--------|-----|--------|
| ME7.1 / ME7.1.1 / ME7.5 | 1.8T, 2.7T, 2.8 30v, 4.2 (C167, 1 MB 29F800) | K-line KWP2000: dumb KKL cable (`kkl`), J2534, or CerberusCAN K-line head (PROVISIONAL); ME7.5 boot mode (`bsl read`) over the KKL cable | **K-line flash bench-verified 2026-12-03** on a 4B0906018CM (full 1 MB written, ECU checksums matched); **boot-mode read bench-verified** on the same ECU (mask ROM and 1 MB flash, byte for byte); K-line read is refused by the ME7.5 firmware, see [ME7 notes](#me7-notes) |
| ME17.5 (MED17.5) | EA888 Gen1/1.5 CCTA/CCZA 200HP | CAN / ISO-TP: FunkBridge, J2534, CerberusCAN | Sequence in place; **security access PROVISIONAL** (needs the SA2 bytecode interpreter), see [ME17 notes](#me17-notes) |
| ME17.5.2 | EA888 Gen2 / 07K | CAN / ISO-TP | same as ME17.5 |
| EDC17C46 / EDC17CP44 | TDI 2.0 / 3.0 | CAN / ISO-TP | planned |
| MED9.1 | 2.0 TFSI (Golf V / A3 8P / Passat B6), VR6 3.2/3.6, Cayenne 4.5 (MPC5xx, 2 MB) | KWP2000 over VW TP 2.0 (CAN): J2534 (TP 2.0 in software) or CerberusCAN (TP 2.0 on the board) | **Read-only, PROVISIONAL, bench run pending** — `identify`, `read --dry-run`; flash refused, see [MED9.1 notes](#med91-notes) |

| Interface | `--interface` | Bus | ME7 (K-line) | ME17 (ISO-TP) | MED9.1 (TP 2.0) | Notes |
|-----------|---------------|-----|--------------|---------------|-----------------|-------|
| Dumb KKL cable (FTDI FT232R / CH340 USB serial, K-line transceiver) | `kkl` | K-line | yes — **bench-verified** (fast init, ident) | refused | refused | any Python, Linux or Windows; `--port auto` picks the one FTDI/CH340 port; `--init slow` for 5-baud |
| J2534 PassThru cable | `j2534` | K-line, CAN | yes | yes | yes (raw CAN, TP 2.0 in software) | 32-bit Python; Windows |
| FunkBridge (ESP32, WebSocket) | `funkbridge` | CAN / ISO-TP only | refused | yes | refused (no raw-frame mode) | any Python |
| [CerberusCAN / Orthrus](#cerberuscan) (Teensy 4.x, USB serial) | `cerberus` | 2x CAN + K-line | PROVISIONAL (K-line head bench-untested) | yes (ISO-TP on the board) | yes (TP 2.0 on the board) | any Python; `--port auto` |

## Quick start

VAGFlasher is not on PyPI yet. Install from a clone:

```powershell
git clone https://github.com/dspl1236/VAGFlasher.git
cd VAGFlasher
python -m venv .venv
.venv\Scripts\activate
pip install -e .
vagflasher --help
```

Or download `VAGFlasher.exe` from the latest CI run / release and run it from a
terminal; the commands below are the same with `VAGFlasher.exe` in place of
`vagflasher`.

**J2534 needs a 32-bit Python.** Almost every PassThru DLL (Tactrix
`op20pt32.dll` included) is 32-bit, and a 64-bit Python cannot load a 32-bit
DLL. Install the "Windows installer (32-bit)" from python.org, create the venv
with it (`py -3-32 -m venv .venv`), and VAGFlasher will find the DLL. With a
64-bit Python `vagflasher devices --interface j2534` lists the installed
cables and marks the ones that need 32-bit Python; a flash attempt stops with a
clear error instead of a ctypes crash. The CI-built `VAGFlasher.exe` is 32-bit
for this reason. FunkBridge (WebSocket) works from any Python.

```powershell
# 1. What J2534 cables are installed, and is this Python 32-bit?
vagflasher devices --interface j2534

# 2. ME7: connect read-only and print the ECU's part number / software / flash status
vagflasher identify --ecu me7 --interface j2534

# 3. ME7: validate a file and show the sector plan without connecting
vagflasher flash --ecu me7 --interface j2534 --dry-run tuned.bin

# 4. ME7: read the whole 1 MB flash to a file
vagflasher read --ecu me7 --interface j2534 --output stock.bin

# 5. ME7: flash (ECU must report the same part number as the file, or pass --force)
vagflasher flash --ecu me7 --interface j2534 tuned.bin
vagflasher flash --ecu me711 --interface j2534 tuned.bin   # ME7.1.1 variant

# ME17 via FunkBridge or J2534 (CAN)
vagflasher flash --ecu me17 --interface funkbridge tuned.bin
vagflasher read  --ecu me17 --interface j2534 --output stock.bin

# MED9.1 (KWP2000 over TP 2.0, read-only, PROVISIONAL): identify, and the read plan
vagflasher identify --ecu med9 --interface j2534
vagflasher read --ecu med9 --interface j2534 --dry-run --output stock.bin

# CerberusCAN board (auto-detected on USB; --port COMx to pin it, --cerberus-bus 2 for the second head)
vagflasher devices  --interface cerberus
vagflasher flash    --ecu me17 --interface cerberus tuned.bin
vagflasher identify --ecu med9 --interface cerberus
vagflasher identify --ecu me7  --interface cerberus          # K-line head: PROVISIONAL, bench ECU only
```

[MESevenTool](https://github.com/dspl1236/MeSevenTool)'s **Save and Flash**
button runs step 5 for you with `--ecu me7` or `--ecu me711` taken from the
loaded ROM; it only hands over a full 1 MB image with valid checksums.

## Desktop GUI

For flashing without the command line: `vagflasher-gui` (PySide6, an optional extra).

```powershell
pip install -e ".[gui]"
vagflasher-gui
```

One window, ME7 for now: pick the ECU (ME7.1 / ME7.5 or ME7.1.1), the flash
layout, the interface (KKL cable with its COM port, or J2534) and the K-line
init, then:

- **Identify**: part number, software number and version, supplier number,
  VIN when the ECU reports one, the ident 0x9C flash status field by field
  (only the immobilizer bit 0x02 is decoded; other set bits are shown as bits),
  and hints the library draws from it (RAM kernel still running, immobilizer
  not authenticated, kernel woken by the 5-baud fallback).
- **Read / backup**: the whole flash to a file with live progress, over K-line
  or in boot mode (flash, mask ROM or EEPROM). Ranges the ECU refuses are
  listed and left 0xFF in the file.
- **Flash**: pick a file; the checksum gate runs first (check, fix with a
  `.csfixed` copy, or ignore) and its report is shown, tolerated multipoint
  mismatches highlighted. After a confirmation the sector table shows each
  sector as matched (unchanged, skipped), erasing, writing, written + verified.
  K-line or boot mode.
- **Programming flag**: the closing checksums alone (`clear-flag`).

Every operation runs on a worker thread and calls the same library code as the
CLI; the log pane shows the library's own messages, and errors keep the
library's hints (seed lockout, login stub, immobilizer). **Cancel** stops at
the next safe point until the first sector is erased; from then on it is
refused and the write runs to the end. A cancelled read writes no file.

PySide6 ships no 32-bit Windows wheels, and J2534 DLLs need a 32-bit Python
(see Quick start), so in practice the GUI drives a KKL cable (K-line and boot
mode); use the CLI for J2534.

## ME7 notes

Read this before the first flash.

**Hardware.** K-line (OBD pin 7) through a dumb KKL cable (`--interface kkl`:
FTDI FT232R or CH340 USB serial with a K-line transceiver, the 15-dollar
"409.1" cable; the fast init and framing are done in software and this is the
path that has run on the bench) or a J2534 cable (Tactrix OpenPort 2.0 class).
FunkBridge is CAN only and is refused for ME7.
Bench ECU first: power pins 3/21/62 (and pin 121 on ME7.5 121-pin ECUs) from
switched +12 V, K-line to pin 43 (ME7.5) / per the pinout of your ECU, ground.
Never a car first.

**Order of operations for a first bench run:** `identify` → `flash --dry-run`
→ `read` (keep this file) → `flash` of the file you just read back → power
cycle → `identify` again. Then a modified file.

**What the tool does** (the VAG KWP2000 flash procedure as the ECU implements it):
fast init on the physical targets 0x10, 0x01, 0x11 (or `--init slow` for
5-baud init, by default at 0x01 then 0x11: ME7 images answer KWP2000 at one or
the other, and the 5-baud address goes out as 8N1); ReadEcuIdentification 0x87/0x88/0x89/0x94/0x9B/0x9C;
SecurityAccess 0x27 in the standard session; StartDiagnosticSession 0x85
(programming) at 10400 baud; SecurityAccess again in the programming kernel;
per sector EraseFlash (0x31 0xC4) → RequestDownload (0x34) → TransferData
(0x36, no block counter) → RequestTransferExit (0x37) → range checksum
(0x31 0xC5); ECUReset 0x11 0x01. The file is mapped at 0x800000; the default
sector table is the 29F800BB (bottom boot: 16/8/8/32 KB then 15 × 64 KB).
Use `--layout 29F800BT` for a top-boot chip and `--layout 29F800` for a
uniform one; a wrong layout fails at the erase of the small sectors and the
tool says so before anything else is touched.

**Checksum gate.** Before anything connects, the file's ME7 checksums are
verified: the main checksum, the multipoint block sums and, where the image
has one, the main CRC32 (ported from MESevenTool, which ports ME7RomTool's
`fixsums.c` and ME7Sum; checked byte for byte against `me7sum`). A file that
does not verify is refused. `--fix-checksums` corrects them, saves
`<name>.csfixed.bin` next to the input (the input is never changed) and
flashes that; `--ignore-checksums` skips the check. `--dry-run` shows the
result.

**Safety gates.** The file must be exactly 1 MB (512 KB files are calibration
extracts and are refused, even in `--dry-run`). The ECU's part number (ident
0x87) must match a part number found in the file; `--force` overrides that
check and nothing else. If the ECU still runs its RAM programming kernel from
an earlier attempt (ident text "THIS-IS-THE-RAM-PROGRAM"), power-cycle before
flashing. If the security key is refused the tool stops before any erase.
StartDiagnosticSession 0x85 refused with NRC 0x22 means the engine is turning:
engine off, ignition on.

**Programming flag (P0602 / 16986).** The kernel's login sets bit 7 of byte 8
on 95040 pages 30/31 (after the flash tool code); the kernel clears it only
after three matching `33 C5` checksums in a row with no upload open
(nyetwurk, NefMoto/NefMotoOpenSource issue #5). With the look-ahead, changed
sectors alternate mismatch/match, so every flash now ends with three closing
checksums over 0x804000–0x805FFF, 0x806000–0x807FFF and 0x808000–0x80FFFF,
also after a failed write. `vagflasher clear-flag FILE` runs only those
(programming session, login, three checksums; FILE must be what the ECU
holds). `bsl read --what eeprom` prints the flag. Bench 4B0906018CM after a
VAGFlasher flash: tool code `VAGFLA`, flag clear.

**Status of each part:**

| Part | Status |
|------|--------|
| KWP2000 service IDs, NRCs, framing, TesterPresent/ECUReset parameters | Sourced: ISO 14230-2 / 14230-3 |
| Fast init, header target 0x10, 3-byte header for StartCommunication then 1-byte header (KB1 EF has HB0), StopCommunication 0x82 on close | **Confirmed on the bench ME7.5** 06AUNI032BT (FT232R KKL, 2026-12-02): `81 10 F1 81 03` → `C1 EF 8F`; headers 0x01 and 0x11 silent; the separate-length-byte form gets `7F 81 11`; `02 10 81 93` → `02 50 81 D3`; `0x20` refused (NRC 0x11), `0x82` → `C2` |
| Ident options | On that ECU 0x87 is a version record (`P0000` / `A4.0.2`), 0x88/0x89 NRC 0x12, 0x94 `1000011111`, 0x9B the 46-byte record (part number, SW version, coding, WSC, component), 0x9C flash status. Part number is taken from 0x9B when 0x87 is not one; the coding/WSC split is PROVISIONAL (one ECU) |
| SecurityAccess in the standard session ("PreNegotiateSecurity") | On that ECU refused with NRC 0x10 in sessions 0x81 and 0x86, levels 0x01 and 0x03; the tool logs it and continues to 0x85 instead of stopping |
| StartDiagnosticSession 0x85 | **Reached on the bench 4B0906018CM (2026-12-03)** with pin 121 at switched +12 V: `10 85` → `50 85`, then SecurityAccess again (seed `00 00 00 00`). Without pin 121 the ECU answers `7F 10 78` about 100 times and resets (the earlier `8E0909518AK` failure; the `06AUNI032BT` refused the login before that). Each `10 85` raises the 0x9C attempt counter; after it the ECU is silent until a key cycle |
| Development session 0x86 for reads | On the stock ECU `10 86` is refused (`7F 10 33`) until the standard-session login, then accepted; inside it RequestUpload 0x35 and ReadMemoryByAddress 0x23 are refused with NRC 0x11, so an ME7.5 read needs the programming session |
| Standard session 0x81 | Refused (`7F 10 12`) by the stock ECU; the tool never requests it, SecurityAccess works straight after the init |
| VAG extensions: erase 0x31 C4 / checksum 0x31 C5 routine layouts, 6-byte tool code, 0x34 "access granted" byte | PROVISIONAL: publicly documented ECU behaviour, consistent across community flashers, not reached on the bench |
| ME7 security-access key table | **Confirmed from our own firmware dumps**: the 64-word table is present verbatim in 230 of 233 ME7 images in the corpus (`tools/me7_key_table.py`, fixture `tests/data/me7_key_table.bin`) |
| ME7 key schedule (table index 0x3F, 5 rounds) | **Confirmed on the bench 2026-12-02**: a stock ME7.5 `8E0909518AK` (A4 B6 1.8T) accepted the key (`67 02 34`) in the standard session on every attempt, e.g. seed `D0 CC 3C 1A` → key `61 4D C3 90`. A refused key still stops the tool before any erase |
| Sector tables | Sourced: AMD Am29F800B datasheet (BB / BT sector architecture) |
| J2534 constants and structs | Sourced: Qt `j2534passthru.h`, quantexlab J2534 reference |
| J2534 ISO14230 checksum done by the DLL | PROVISIONAL (J2534-1 rule, unverified with a capture; `kline_dll_checksum=False` switches to software) |
| ME7.1.1 link drop after 0x85 and re-init | PROVISIONAL (user bench note; other flashers have no such step); applied only if the link actually drops |
| Faster programming baud | Not implemented; the session stays at 10400 (about 20 minutes for 1 MB) |

### Boot mode (C167 bootstrap loader, ME7.5)

`vagflasher bsl read` reads an ME7.5 without any KWP2000 login, through the
same KKL cable: the C167's bootstrap loader (Infineon C167CR User's Manual,
ch. 14) takes 32 bytes into internal RAM, VAGFlasher loads a small reader
there, sets the Bosch bus configuration (from the mask ROM's startup code) and
reads.

```
vagflasher bsl read --port /dev/ttyUSB0 --what flash   --output flash.bin    # 1 MB at 0x800000
vagflasher bsl read --port /dev/ttyUSB0 --what maskrom --output maskrom.bin  # 32 KB internal ROM
vagflasher bsl read --port /dev/ttyUSB0 --what eeprom  --output eeprom.bin   # 512 B 95040 (SSC)
```

* **Entry:** power the ECU up with the boot pin (P0L.4) grounded. On the
  4B0906018CM it is a via between the Bosch 30380 ASIC and the flash. Pin 121
  is not needed in boot mode.
* **Bench, 2026-12-03:** 4B0906018CM (Infineon B59233 C167), FT232R KKL. ID
  byte `C5` at 9600 baud; the mask ROM matched the KTAG `.MPC` and the full
  1 MB flash matched the file flashed over the K-line. About 71 s per 64 KB
  (19 minutes for 1 MB) at 9600.
* `--baud` raises the link after loading: S0BG is computed from the CPU clock
  (async baud = f_CPU / (32 × (S0BG+1)), C167CR UM ch. 11). f_CPU is **24 MHz,
  measured** on the 4B0906018CM (S0BG 18/12/5 answered at ~39.5 k, 57600 and
  125000). The mask ROM read takes 41 s at 9600, 7.2 s at 57600 and 4.2 s at
  **125000** (about 2¼ minutes for 1 MB). At 250000 the FT232R cable's own echo
  is corrupt. Rates more than 1 % off a reachable S0BG are refused; if the link
  is lost, power-cycle into boot mode and use a lower rate.
* `--what eeprom` reads the 95040 over the C167's SSC with the settings the
  4B0906018CM firmware's own driver uses (CS P4.7 active low, SSCCON 4637h,
  SSCBR 000Bh = 1 MHz, READ 03h/0Bh). Bench: 512 B in 17 s at 125000; the part
  number and software version in it are those of the file flashed over the
  K-line. Other ME7.5 builds are assumed to wire the EEPROM the same way
  (**unverified**).
* `vagflasher bsl write FILE` writes in boot mode, no KWP2000 login: checksum
  gate as for `flash`, then it reads the whole flash and saves it as a backup,
  checks the part number (`--force` to override), and erases, programs and
  read-back verifies only the sectors that differ. The flash stage uses the
  AM29F800 word-mode command cycles the Bosch programming kernel uses
  (AA to 0x80AAAA, 55 to 0x805554). Bench, 4B0906018CM: sector 0x810000
  (63 KB of code) erased in 0.4 s, programmed in 9.2 s at 125000 baud, read
  back identical; 0x8F0000 likewise. Full round trip with `bsl write`: stock
  -> Unitronic Stage 2 file (6 of 19 sectors, 2 min 36 s including the 1 MB
  backup read; the ECU then booted and answered identify) -> stock again; each
  backup equalled the previous file byte for byte.
* By default `bsl write` does not read the whole flash: the loader computes a
  per-sector sum on the ECU (Fletcher-style, all 19 sectors in 1.1 s), only the
  sectors that differ are read before they are erased, and the backup is still
  the complete old flash (unchanged sectors equal the file). Bench: the same
  stock <-> Unitronic round trip took 1 min 37 s per write instead of 2 min 36 s,
  and both reconstructed backups equalled the previous file byte for byte.
  `--full-read` reads everything as before.
* `vagflasher bsl write-eeprom FILE` writes a 512 B 95040 image: it saves the
  current EEPROM as a backup, refuses a file whose page checksum fails on a
  page where the ECU's copy passes (`--force` to override), writes only the
  16-byte pages that differ (WREN, WRITE `02`/`0A`, WIP poll; refused if the
  block-protect bits are set) and reads back. Bench, 4B0906018CM: page 31
  changed, verified and restored to the original byte for byte; about 17 s per
  run, mostly the 512 B read-back. The EEPROM holds immobilizer and adaptation
  data: keep the backup.
* `bsl read` is read-only: its only writes are to on-chip SFRs and internal RAM. No erase,
  no programming. ME7.1.1 boards with an ST10F275 are not covered.

## ME17 notes

The ME17 / EDC17 (TriCore, UDS over CAN) path has the flash sequence
(DiagnosticSession, SecurityAccess, RequestDownload, TransferData,
TransferExit, CheckMemory) but **cannot unlock a real ECU yet**:

- **Security access is PROVISIONAL.** The `BiWbBuD101` and `CodeRobert`
  routines in `protocols/sa2.py` are unsourced placeholders. "BiWbBuD101" is
  the RLE text-mask of the Bosch BCB Type1 container, not a seed/key
  algorithm; VAG UDS ECUs derive the key with an SA2 bytecode program carried
  in the `.frf`/`.odx` SECURITY section. `protocols/sa2_vm.py` is the
  interface stub for that interpreter; it raises until the opcode set is
  taken from a documented source. The CLI prints a warning before sending a
  placeholder key, and the ECU is expected to refuse it (NRC 0x35).
- **CheckMemory after each block** is RoutineControl `31 01 02 02` with the
  block's `crc32 & 0xFFFF`, following the LamboTool reverse engineering of
  MED17.1.1 firmware (the ECU compares only the low 16 bits). The routine id
  and semantics are sourced; the parameter byte layout (4-byte address,
  4-byte size, 2-byte CRC) is PROVISIONAL until checked against a flash log.
  An ECU that answers NRC 0x12/0x31 is treated as "no such routine" and the
  step is skipped.
- The Bosch `0xFF` erase service and the erase-by-RequestDownload retry loop
  in `platforms/me17.py` are unsourced.

Do not point the ME17 path at a car.

## MED9.1 notes

**Read-only and PROVISIONAL; no bench run yet.** MED9.1 (Bosch, MPC5xx
PowerPC, 2 MB flash) speaks KWP2000 (ISO 14230-3 services) over **VW TP 2.0
on CAN**, not UDS over ISO-TP. The earlier status row and the reply on
issue #4 ("CAN / ISO-TP, reuse ME17 interfaces") were wrong: a J2534
ISO15765 channel cannot carry TP 2.0, so this path opens a **raw CAN**
J2534 channel (500 kbit/s, 11-bit IDs) and does TP 2.0 in software
(`protocols/tp20.py`, `interfaces/tp20.py`). **FunkBridge cannot be used**:
its WebSocket protocol carries whole ISO-TP payloads framed by the ESP32 and
has no raw-frame mode in this client; the CLI refuses it for `--ecu med9`.

What works today, against a fake ECU in the tests only:

- `identify --ecu med9`: TP 2.0 channel setup, parameter exchange,
  ReadEcuIdentification 0x1A for a set of options, disconnect.
- `read --ecu med9 --dry-run`: prints the ReadMemoryByAddress plan for the
  2 MB window and sends nothing. **A live read is refused** until the read
  service has been seen in a capture.
- `flash --ecu med9`: **refused**, also with `--dry-run`. The erase/program
  sequence for MED9.1 is not known from any source this project holds and is
  not guessed; a bench run or a captured known-good flash is needed first.

**Status of each part:**

| Part | Status |
|------|--------|
| KWP2000 service payloads (0x1A, 0x27, 0x23, 0x3E), NRCs | Sourced: ISO 14230-3 |
| TP 2.0 frame format: 4-bit opcode / 4-bit sequence number, 2-byte length prefix, 7 data bytes per frame, ACK carries the next expected sequence number, 12-bit CAN ID with validity flag | Follows from the frame format; exercised by `tests/test_tp20.py` |
| TP 2.0 framing: setup `dest C0 00 10 rxlo rxhi 01` on 0x200, D0 answer on 0x200 + dest with the ECU's receive ID in bytes 4-5, parameter frame `A0 0F 8A FF 00 FF` / A1, data PDU opcodes 1 (last, ACK) and 2 (more), length only in the first PDU, sequence numbers continuous per direction, `B<seq>` ACKs, A3 keep-alive every 900 ms / A1, A8 close, 600 / 400 / 300 ms waits, 60 ms settle after A8 | **From our own CerberusCAN firmware** (`D:\CerberusCAN src/main.cpp` 655-770 and 1371-1435, commits f8a8c0c / d630c4c): framing taken from a captured dealer-tool session and verified live on a 958.2 Cayenne. Caveat: comfort modules behind the gateway, not an engine ECU |
| MED9.1-specific TP 2.0 behaviour: destination byte 0x01, whether it answers on 0x201, timing tolerance; opcodes D6-D8 / A4 / 0 / 3 / 9 and the timing-byte encoding | PROVISIONAL: from a community description (jazdw.net/tp20); SAE J2819 not consulted; no MED9.1 capture yet |
| TP 2.0 tester policy: our receive block size 15, T1 100 ms | This project's choices; PROVISIONAL as to what the ECU tolerates |
| Flash window 0x400000..0x5FFFFF | **From our own 3C0907115F dump**: absolute pointers to the identification strings (e.g. 0x5D14CE stored at file offset 0xA3E34) |
| Identification strings and Bosch version string in the image | **From our own dump** (fixtures `tests/data/med9_3C0907115F_*.bin`); which 0x1A option returns which string is PROVISIONAL |
| SA2 programming-level routine (`sa2_med91`, constant 0x5FBD5DBD) | PROVISIONAL: the constant is in our firmware (0x5F94, 0x880BC, 0xA4A18 in 3C0907115F; it is also ME7 key-table word 0x3F), the 5-round schedule has never been accepted by an ECU |
| Read-level key `seed + 0x11170` (`med9_read_key`) | PROVISIONAL: community claim (KWPBridge README). The word 0x00011170 sits right after 0x5FBD5DBD at 0xA4A1C in the stock image and is 0x00012008 in the Robeh tune of the same ECU, so it is per-image; the routine has not been disassembled |
| Read service 0x23 ReadMemoryByAddress, security level 0x01, 128-byte chunks | PROVISIONAL: ISO-defined, but not seen on this ECU; live read refused |
| Flash write | Not implemented; refused |

Note on the dumps: the folder called "115G" holds images that identify as
**3C0907115F** (Passat B6 2.0 TFSI, Bosch `57/1/MED91/5/4420.01//D9158_N41WE24`);
no `1K0907115G` string exists in them. The "115al" and "019cm" dumps are
MED17.1 and EDC17, not MED9.1.

## CerberusCAN

[CerberusCAN](https://github.com/dspl1236/CerberusCAN) (MIT) is a Teensy 4.1
tri-head VCI (two CAN heads and a K-line head); the Teensy 4.0 build is
called Orthrus. VAGFlasher drives it through its ASCII command port
(`--interface cerberus`, `vagflasher/interfaces/cerberus.py`, firmware
0.9.25 / commit d630c4c read on 2026-12-01). The board frames the bus
protocols itself, so one request/response line per service call:

| `--ecu` | Mode | Board command | Reply | Board limits |
|---------|------|---------------|-------|--------------|
| me17 | `uds` | `UDS:<bus>:<TX>:<RX>:<hex>` | `OK:<payload>` (a negative response comes back as `OK:7F..`, 0x78 pending handled on the board) | request 520 B, response 4096 B, 6000 ms per frame |
| med9 | `tp20` | `TP20:<bus>:<dest>:<hex>` (dest `01` engine, PROVISIONAL for MED9.1), `TP20:CLOSE` on exit | `OK:<KWP payload>`; `ERR:tp20-connect` / `ERR:tp20-send` / `ERR:tp20-timeout` raise distinct errors | request 520 B, response 1024 B, channel kept open with a firmware keep-alive |
| me7 | `kline` | `KWP:baud:10400`, `KWP:fast:<tgt>` (wake-up pattern only) then StartCommunication and every request as `KWP:raw:<ISO 14230 frame>` built by `protocols/kwp2000.py`; `KWP:raw:` with no bytes listens for a late 7F xx 78 answer | `OK:<frame bytes>` / `OK:(no response)` | 264 B frames, **500 ms** reply window fixed in the firmware |

**What is verified.** The board's UDS and TP 2.0 paths ran on a live car
(958.2 Cayenne comfort modules, CerberusCAN commits f8a8c0c / d630c4c); the
ME17 and MED9.1 modes here reuse exactly those commands, and the MED9.1
destination 0x01 stays PROVISIONAL as before. **The K-line head is
bench-untested in the firmware itself** (its own words; the TJA1021
transceiver is not fitted yet), so `--ecu me7 --interface cerberus` is
PROVISIONAL end to end. Known K-line caveats, from the firmware source, not
from a bench run:

- The firmware waits 500 ms for the first reply byte and the host cannot
  extend that. ME7 answers within P2 or sends 7F xx 78 first, so the flash
  steps should fit; a step whose first byte arrives later is reported as
  "no K-line reply within the board's 500 ms window".
- `KWP:<hex>` (the board's own framing, `--interface cerberus` with
  `kline_framing="firmware"` in code) assumes the ECU replies with a 4-byte
  header and reads the length from byte 3; a reply with the length in the
  format byte (`83 F1 01 C1 EF 8F`) loses its first payload byte. The
  default therefore frames on the host (`KWP:raw`) and parses any header
  form, the same code path the J2534 interface uses.
- Fast init: the board waits 300 ms after the 25 ms / 25 ms wake-up pattern
  and the host's StartCommunication follows a USB round trip later; ISO
  14230-2 has it follow directly. 5-baud init: the board does not send the
  inverted key byte 2 (W4), so `--init slow` is incomplete.
- Frames over 264 bytes are refused before sending; the largest ME7
  TransferData block (255-byte payload) fits.

**Two COM ports.** The board enumerates as a PJRC dual-serial device (VID
`16C0`, PID `048B`): the first port is the command port, the second is an
always-transparent K-line "KKL cable" for other tools. `--port auto` lists
the ports, groups the pair by USB serial number and probes each with `INFO`
until one answers `CERBERUS:...`; `vagflasher devices --interface cerberus`
shows the candidates. While another program holds the second port open, the
board answers `ERR:kline-busy` and the ME7 mode says so. Needs `pyserial`
(installed with the package).

## Hardware

- **Any J2534 PassThru device** (Tactrix OpenPort 2.0, other cables that ship a PassThru DLL) — use `--interface j2534`. VCDS/HEX interfaces are not J2534 devices and cannot be used.
- **[CerberusCAN / Orthrus](https://github.com/dspl1236/CerberusCAN)** — Teensy 4.x tri-head VCI over USB serial; `--interface cerberus` for ME17 (UDS), MED9.1 (TP 2.0) and, PROVISIONALLY, ME7 (K-line head, not yet bench-tested). See [CerberusCAN](#cerberuscan).
- **[FunkBridge OBD dongle](https://github.com/dspl1236/esp32-isotp-ble-bridge-c7vag)** — ESP32-based wireless OBD bridge for CAN ECUs (ME17 and friends; not ME7).
  Flash the firmware with [FunkFlash-ESP](https://github.com/dspl1236/FunkFlash-ESP).
  Works wirelessly from phone or laptop, no drivers required.

## Part of the VAG open-source toolchain

```
TriCoreTool / MED9Tool / MESevenTool   ←  ROM editors, produce .bin
             ↓ verified .bin
          VAGFlasher                   ←  this tool, puts it in the car
             ↓ CAN bus / K-line
    FunkBridge / J2534 cable / CerberusCAN   ←  hardware layer
```

## Architecture

```
vagflasher/
├── protocols/
│   ├── uds.py       UDS (ISO 14229) request/response primitives (CAN ECUs)
│   ├── kwp2000.py   KWP2000 (ISO 14230) framing, services, VAG routines (ME7, MED9)
│   ├── tp20.py      VW TP 2.0 transport on raw CAN (MED9.1)
│   └── sa2.py       seed/key algorithms (BiWbBuD101, CodeRobert, MED9, ME7)
├── interfaces/
│   ├── funkbridge.py   ESP32 WebSocket interface (CAN / ISO-TP)
│   ├── j2534.py        J2534 PassThru DLL: ISO15765 (CAN), ISO14230 (K-line), raw CAN
│   ├── cerberus.py     CerberusCAN board over USB serial: UDS / TP 2.0 on the board, K-line head
│   └── tp20.py         KWP2000 over a TP 2.0 channel on a raw CAN interface
└── platforms/
    ├── me17.py         ME17.5 / EDC17 flash sequence
    ├── me7.py          ME7.x flash sequence
    └── med9.py         MED9.1 identify / read plan (read-only, PROVISIONAL)
```

## Development

```powershell
pip install -e ".[dev,gui]"
ruff check vagflasher/ tests/
pytest
```

The GUI tests run offscreen (`QT_QPA_PLATFORM=offscreen`, set by the tests)
and are skipped when PySide6 is not installed.

The tests run without hardware: a scripted fake K-line ECU plays back
positive, negative, pending and link-drop replies, a scripted fake TP 2.0
ECU on a fake CAN bus plays channel setup, sequence numbers, acknowledgements,
keep-alive and lost-ACK cases, and a scripted fake CerberusCAN serial port
answers the board's command lines (no COM port is ever opened).

## License

MIT — free to use, modify, and distribute. Contributions welcome.

**Provenance.** All code in this repository is this project's own. The ME7
path is written against ISO 14230 and the publicly documented behaviour of
the ECU; the ME7 security-access key table is read from this project's own
firmware dumps (`tools/me7_key_table.py`). No source code from GPL-licensed
flashers (NefMoto ME7 ECU Flasher or others) is included. Their public
write-ups were read as documentation of the protocol, which is why several
protocol facts are marked PROVISIONAL until confirmed on our own bench ECU.
