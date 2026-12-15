# FMheadend Controller firmware (RP2354)

Firmware for the FMheadend Controller, based on the RP2354 with **2 MiB flash** (`rp2354-qn8x-v1`). It controls **1–8 physical FM transmitters**, receives PCM over SPI, handles host-generated RDS groups and supports A/B firmware updates over UART and I²C. RF is OFF at startup; unavailable PCM is replaced with silence.

- Controller protocol: **version 1**
- Firmware application version: **1.0.0** (`firmware_config.h`)
- Standard host audio format: **128 stereo frames per TX per SPI packet**, 48 kHz

This repository can be built, tested and provisioned independently. The host application and Linux I²C OTA updater are maintained in [csalotzky/fmheadend](https://github.com/csalotzky/fmheadend).

QN startup holds all populated CEN pins LOW for 100 ms after bus initialization, then pulses all CEN pins HIGH for 100 ms and LOW for 100 ms without I2C transactions. Devices initialize in ascending TX order, with 100 ms CEN settling per attempt and up to three attempts separated by 250 ms in reset. Failed devices remain isolated; successful devices remain enabled with RF OFF. `qn_boot_results` retains each device's final result and attempt count for SWD inspection. The initial 100 ms hold still requires hardware validation.

Manual RF attenuation uses the unchanged V1 unsigned 16-bit field at
`SET_TX_CONFIG` payload bytes 4-5, in tenths of a dB. All values 0..405
(0..40.5 dB) are accepted; larger values are rejected before QN access.
Requests are rounded to the nearest available 1.5 dB nominal level, with
0.7 dB rounding down and 0.8 dB rounding up within each interval.
The firmware programs manual PA control in register `0x5A` using
`A = 1.5 * PAGAIN + 6 * IPOW`, selecting the lowest IPOW code that fits
PAGAIN (0..15). IPOW codes 0..3 select 4, 2, 1 and 0.5 mA respectively.
Status reports the applied nominal value from both fields, not the unrounded
request; automatic PA mode continues to report unknown. The 6 dB/IPOW
weighting is an approximation supported by initial hardware experiments,
not a calibrated RF scale. Multi-frequency, temperature and eight-channel
measurements remain necessary. Both fields are now set explicitly, so an
old configuration that retained a nonzero IPOW can change absolute output.
No automatic PAC_TARGET calibration is used. The separate host application
must accept the extended range and account for quantized status; existing
host validation/UI limits are outside this Controller change.

## 1. Build

### Prerequisites

The supplied PowerShell workflow uses the Raspberry Pi Pico VS Code extension's Windows toolchain:

| Tool | Configured version |
|---|---|
| Pico SDK / picotool | 2.3.1 |
| ARM GCC | 15_2_Rel1 |
| CMake / Ninja | 4.3.4 / 1.13.2 |
| OpenOCD (SWD/debug) | 0.12.0+dev |
| Python | 3.11+ |

Open **this repository root** as the VS Code workspace. **Compile Project** runs:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File tools/rp2354_build.ps1
```

Or, with Pico SDK, ARM compiler, picotool and Ninja already configured:

```sh
cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Release
cmake --build build --parallel
```

Set `PICO_SDK_PATH`, `PICO_TOOLCHAIN_PATH` and, if needed, `picotool_DIR` for a custom toolchain. Use a fresh `build/` directory when changing machines or toolchains. **Building does not program the device.**

### Output files

Each transport build creates eight factory images and eight OTA images (TX1–TX8). Use separate build directories to keep the sets distinct. CMake caches the selection.

```powershell
.\tools\rp2354_build.ps1 -BuildDirectory "$PWD/build-serial" -Transport UART
.\tools\rp2354_build.ps1 -BuildDirectory "$PWD/build-i2c" -Transport I2C
```

The paths below use `build` for the selected directory. OTA images are tied to the selected transport.

```text
build/factory/fmheadend_rp2354_txN.bin
build/factory/fmheadend_rp2354_txN.bin.json
build/ota/fmheadend_rp2354_txN.bin
build/ota/fmheadend_rp2354_txN.bin.json
build/partitions.bin
```

Each binary must stay with its matching `.bin.json` manifest. The filename determines the intended TX population; the manifest does **not** independently encode the TX count. Matching ELF files are generated for debugging.

### Build options

| Setting | Default | Description |
|---|---|---|
| `TX_COUNT` | 8 in `firmware_config.h` | Standard build generates separate TX1–TX8 targets |
| `FRAMES_PER_PACKET` | 128 | Stereo frames per TX; standard host requires 128 |
| `HOST_TRANSPORT` | UART | Exactly one of UART (rev 1.1) or I2C (also rev 1.0) |
| `DEBUG_UART_ENABLED` | OFF | Optional 115200 8N1 debug output on I2C builds only |
| `FMHEADEND_HOST_I2C_ADDRESS` | `0x62` | Controller 7-bit I²C address (`0x08..0x77`) |

The standard host sends `4 + 512*N` SPI bytes per packet at **375 packets/s**. A different `FRAMES_PER_PACKET` value requires a matching host sender; it is not negotiated at runtime.

Enable or disable UART diagnostics in an existing build:

```sh
cmake -S . -B build -DHOST_TRANSPORT=I2C -DDEBUG_UART_ENABLED=ON
cmake --build build --parallel
# To disable again:
cmake -S . -B build -DHOST_TRANSPORT=I2C -DDEBUG_UART_ENABLED=OFF
cmake --build build --parallel
```

### UART host protocol

UART0 uses RP GPIO28 TX and GPIO29 RX (Pi header pins 10 and 8), 115200 8N1 with no flow control. Reserve the port for binary traffic. CMake rejects debug logging on UART builds. The internal QN I²C bus is unchanged.

Send one complete V1 request at a time (command, target, length, payload, CRC16). The controller replies once execution finishes (status, length, payload, CRC16). Read the two-byte header and then length + 2 bytes from the same stream. There is no I²C polling delay or second request. A 20 ms inter-byte gap abandons an incomplete request. After a timeout, discard stale input and handshake again before further commands. Never blindly replay a write.

UART and I²C carry the same FLASH_UPDATE requests and replies. Use SWD to change transport. The existing I²C daemon requires an I²C image.

## 2. Initial installation (SWD)

> **Destructive:** provisioning erases the **entire 2 MiB flash**, including both application slots and update journals. The supplied provisioning script installs **TX8 factory firmware only**. Do not use it on a TX1–TX7 board.

Connect a suitable Debug Probe. **Rev 1.1** supports direct SWD from normal boot. **Rev 1.0** requires BOOTSEL due to a hardware issue. After building, optionally validate artifacts without accessing hardware:

```powershell
python tools/rp2354_provision.py --build-dir build --dry-run
```

To erase and program the device (starts **without a confirmation prompt**):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File tools/rp2354_build.ps1 -Provision
```

The VS Code **Flash RP2354 Factory (SWD)** task performs the same operation.

The script checks the chip family and 2 MiB flash size, then:

| Physical address | Operation |
|---|---|
| `0x10000000` | Write `build/partitions.bin` |
| `0x10004000` | Write `build/factory/fmheadend_rp2354_tx8.bin` |

It verifies the **entire flash by readback** before requesting a cold reset. Results are saved to `build/provision-openocd.log` and `build/provision-readback.bin`.

If readback succeeds but the reset is not acknowledged, release BOOTSEL if held, reset manually and check Controller status; **do not erase again solely because the reset failed**. Failed readback means provisioning is not verified.

**Never flash the ELF or UF2 as a flat image at `0x10000000`:** that overwrites the partition table. The ROM maps the selected A/B application image to that runtime address; factory firmware is physically installed at `0x10004000`.

## 3. Debugging and tests

The supplied Cortex-Debug configurations **attach without loading firmware**. They default to TX8 factory symbols (`build/factory/fmheadend_rp2354_tx8.elf`); select the ELF matching the running image. Debug attachment may halt the Controller.

Offline native tests use fake hardware. With a host C compiler, CMake and Python:

```sh
cmake -S tests -B build/tests-debug -DCMAKE_BUILD_TYPE=Debug
cmake --build build/tests-debug
ctest --test-dir build/tests-debug --output-on-failure

cmake -S tests -B build/tests-release -DCMAKE_BUILD_TYPE=Release
cmake --build build/tests-release
ctest --test-dir build/tests-release --output-on-failure
```

Use a single-configuration generator (such as Ninja or Unix Makefiles). Additional offline Python tests:

```sh
python -m pytest tests/test_rp2354_provision.py tests/test_rp2354_partitions.py
```

Install `pytest` separately. Set `PICOTOOL` to picotool 2.3.1 for partition tests; otherwise those checks skip. The optional bench tools under `tools/` may access hardware and enable RF; **do not run them as offline tests**. Tools requiring Pydantic models use `tools/requirements-bench.txt`.

### Raspberry Pi factory fixture

Run the factory tool from the fixture with the rev 1.1 HAT attached. It uses
GPIO24/25 for SWD, `/dev/serial0` (UART) or `/dev/i2c-8` at `0x62` (I²C), and the `muxd`
sockets in `/run/fmheadend`. It needs the Raspberry Pi OpenOCD package, an
ARM-capable GDB for live diagnostics, and the bench Python requirements. Keep
`fmheadendd` inactive and leave the PCM sockets free. The RF sequence requires
the operator's RF measurement setup to be connected before running it.

```sh
python3 tools/rp2354_factory.py --mode flash --firmware build/factory/fmheadend_rp2354_tx8.bin
python3 tools/rp2354_factory.py --mode flash+test --firmware build/factory/fmheadend_rp2354_tx8.bin --transport uart --tx-num 8
python3 tools/rp2354_factory.py --mode test --transport uart --tx-num 8
```

Rev 1.1 needs no manual BOOTSEL step. Flashing erases the full
device, verifies the full readback, and requests normal boot. Supply the factory
binary with its `.bin.json` manifest and the stock `partitions.bin`. The tool
finds the partition file beside the image or one level above `factory/`.

Both test modes use the same test sequence. The optional `--tx-num` checks the
expected board population. The tool reads the boot attempts by SWD, performs
100 CID2 reads per initialized QN, and checks the hidden QN bus error counters.
It then tests each available transmitter individually at 87.5 MHz and 40.5 dB
attenuation, sending a 1 kHz PCM tone through `muxd`. It logs status for three
seconds, then verifies TX OFF and repeats a short ON/OFF cycle before moving to
the next channel. The operator reads
the RF instrument. Reports are written to `logs/<run>/report.jsonl`; a failed
run stops at the first detected fault and exits nonzero. Boot retries and internal
QN bus errors fail the test even when the final operation succeeds. If a
transmitter was enabled, the tool attempts to switch it off and verify the OFF
state before exiting. A previously unconfigured `muxd` is left configured and
paused so a subsequent run can reuse it.

Test modes require the ELF belonging to the running build. Keep it alongside
the factory image for `flash+test`; successful flash runs cache a matching ELF.
For `test` on an existing board, the tool also checks `build*/factory`,
`build*/ota` and `symbols/<running-build-id>.elf`. Use `--transport i2c` for I²C firmware. Factory manifests identify the transport, with legacy images treated as I²C. A mismatch aborts before erase. For UART enable the Pi hardware serial port and keep the serial console and login getty off that port.

## 4. Firmware updates over UART or I²C

Provision an explicit-ACK capable factory image once using SWD. Use the same
transport and TX population for subsequent OTA updates. Keep the matching
`.bin.json` and `.elf` beside each OTA image. Stop other controller clients
before updating. The tester checks that RF is OFF before and after the update.

```sh
python3 tools/rp2354_factory.py --mode ota --transport uart --tx-num 8 --firmware build-serial/ota/fmheadend_rp2354_tx8.bin
python3 tools/rp2354_factory.py --mode ota --transport i2c --tx-num 8 --firmware build-i2c/ota/fmheadend_rp2354_tx8.bin
```

Both transports use BEGIN, WRITE, VERIFY, ACTIVATE, ACK, CONFIRM and ACK in
that order, with STATUS checks across the two reboots. ACTIVATE prepares a
trial boot and CONFIRM records the ROM buy. ACK is FLASH_UPDATE subcommand
`7`, followed by the acknowledged subcommand byte and the 16-byte verified
build ID. Its reply is the standard OTA status. STATUS byte 111 is `1` for
explicit-ACK support. A matching ACK schedules reboot after 500 ms. Reading an
ACTIVATE or CONFIRM reply alone never triggers reboot. The legacy host updater
requires an update for this handshake.

If a transaction fails, use STATUS to identify the running slot and the state
before taking recovery action. The fixture stops on failure and does not
blindly repeat side-effecting messages.
