"""FMheadend factory programming and test tool for the Raspberry Pi 4 fixture."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

from bench_support import protocol
from bench_support.errors import DependencyUnavailable
from bench_support.linux_client import Rp2354Client
from rp2354_artifact import load_artifact
from rp2354_provision import OpenOcd, program_factory

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = Path('/run/fmheadend')
I2C_DEVICE = '/dev/i2c-8'
I2C_ADDRESS = 0x62
# Canonical 2 MiB A/B layout generated from partitions.json by picotool 2.3.1.
PARTITIONS_SHA256 = '712ca8196c81d6eb5d0c6a09bcc3e10765898c556d5c3adb8a90df84867419be'
BUILD_MARKER = b'FMHEADEND-OTA-V1'
CID_READS = 100
FREQUENCY = 87500
ATTENUATION = 40.5
TX_SECONDS = 3
CHECK_ERRORS = (OSError, RuntimeError, ValueError, DependencyUnavailable, subprocess.SubprocessError)
RUN_ERRORS = (*CHECK_ERRORS, KeyboardInterrupt)


class RfOffNotConfirmed(RuntimeError):
    pass


class TestFailed(Exception):
    pass


class Report:
    def __init__(self, path):
        self.path = path
        self.failed = False

    def record(self, test, result, **details):
        self.failed |= result == 'FAIL'
        entry = {'time': datetime.now(timezone.utc).isoformat(), 'test': test,
                 'result': result, **details}
        line = json.dumps(entry, ensure_ascii=False)
        with self.path.open('a', encoding='utf-8') as report:
            report.write(line + '\n')
        tx = f'QN{details["tx"]}  ' if 'tx' in details else ''
        if test == 'controller':
            message = f'Controller: {details["hardware_target"]}, firmware {details["rp_firmware_version"]}'
        elif test == 'tx-count':
            message = f'Transmitter count: {details["reported"]}, expected: {details["expected"]}'
        elif test == 'boot':
            state = 'ready' if details['ready'] else 'failed to initialize'
            message = f'Boot: {state}, attempts: {details["attempts"]}'
        elif test == 'cid-progress':
            message = f'CID2 reads: {details["rounds"]}/{details["total_rounds"]} rounds'
            if 'estimated_seconds' in details:
                message += f', about {details["estimated_seconds"]} seconds'
        elif test == 'cid':
            message = f'CID2: {details["reads"]}/{CID_READS} successful reads, {details["qn_i2c_failures"]} internal I2C errors'
        elif test == 'tx-start':
            message = 'Starting RF test: 87.5 MHz, 1 kHz test tone'
        elif test == 'tx-sample':
            message = f'TX ON, {details["seconds"]}/{TX_SECONDS} s, SPI frames: {details["spi_frames_sent"]}'
        elif test == 'tx-off':
            message = f'TX OFF confirmed (cycle {details["cycle"]})'
        elif test == 'tx-reenable':
            message = 'Second TX ON confirmed'
        elif test == 'tx':
            message = 'RF test'
            if 'qn_i2c_failures' in details:
                message += f', {details["qn_i2c_failures"]} internal I2C errors'
        elif test == 'flash-readback':
            message = 'Full flash readback verified'
        elif test == 'ota-begin':
            message = f'OTA upload started in slot {details["slot"]}, {details["size"]} bytes'
        elif test == 'ota-write':
            message = f'OTA upload committed, {details["size"]} bytes'
        elif test == 'ota-verify':
            message = f'OTA image verified, build {details["build"]}'
        elif test == 'ota-ack':
            message = f'OTA {details["operation"]} acknowledged'
        elif test in ('ota-trial-boot', 'ota-confirmed-boot'):
            stage = 'trial' if test == 'ota-trial-boot' else 'confirmed'
            message = f'OTA {stage} boot verified in slot {details["slot"]}, build {details["build"]}'
        elif test == 'overall':
            message = f'Overall result\nReport: {details["report"]}'
        elif test == 'availability':
            message = f'Channel state: {details["state"]}'
        else:
            message = {'cid/tx': 'CID2 and RF test', 'run': 'Run stopped'}.get(test, test)
        explanation = details.get('error') or details.get('reason')
        if explanation:
            message += f' - {explanation}'
        print(f'[{result}] {tx}{message}', flush=True)
        if result == 'FAIL' and test not in ('run', 'overall'):
            raise TestFailed


def factory_artifacts(image):
    data, metadata = load_artifact(image, factory=True)
    if metadata['rom_version'] != [1, 0]:
        raise ValueError('Expected RP2354 factory ROM image version 1.0')
    partitions = image.with_name('partitions.bin')
    if not partitions.is_file() and image.parent.name == 'factory':
        partitions = image.parent.parent / 'partitions.bin'
    partition_data = partitions.read_bytes()
    if hashlib.sha256(partition_data).hexdigest() != PARTITIONS_SHA256:
        raise ValueError('Unrecognized partitions.bin for the 2 MiB FMheadend layout')
    return data, metadata, partition_data


def matching_elf(path, build):
    return path.is_file() and BUILD_MARKER + build in path.read_bytes()


def locate_elf(build, image=None):
    candidates = [ROOT / 'symbols' / f'{build.hex()}.elf']
    if image is not None:
        candidates.insert(0, image.with_suffix('.elf'))
    for folder in ('factory', 'ota'):
        candidates.extend(sorted(ROOT.glob(f'build*/{folder}/fmheadend_rp2354_tx*.elf')))
    for candidate in candidates:
        if matching_elf(candidate, build):
            return candidate
    raise ValueError(f'No ELF for running build {build.hex()} in the factory tool directory')


class Diagnostics:
    """Use DWARF from the running image and read its RAM without reset or halt."""
    def __init__(self, elf, openocd, directory):
        gdb = shutil.which('gdb-multiarch') or shutil.which('gdb')
        if not gdb:
            raise RuntimeError('Install gdb-multiarch (or an ARM-capable gdb) for the factory test')
        expressions = (
            '&qn_boot_results', 'sizeof(qn_boot_results)', 'sizeof(qn_boot_results[0])',
            '&qn_boot_results[0].address', '&qn_boot_results[0].cid2',
            '&qn_boot_results[0].cid2_read', '&qn_boot_results[0].ready',
            '&qn_boot_results[0].attempts', '&qn_boot_results[0].bus_status',
            '&host.qn.channel[0].failed_transactions', 'sizeof(host.qn.channel[0])',
        )
        fields = ', '.join(f'(unsigned int)({item})' for item in expressions)
        formatting = 'layout ' + ' '.join(['%u'] * len(expressions)) + '\\n'
        command = f'printf "{formatting}", {fields}'
        output = subprocess.run([gdb, '--nx', '--batch', '-iex', 'set auto-load off',
                                 '-ex', command, str(elf)], check=True, text=True,
                                capture_output=True, timeout=15).stdout
        line = next((line for line in output.splitlines() if line.startswith('layout ')), None)
        if line is None:
            raise ValueError(f'Could not read factory diagnostics symbols from {elf}')
        (self.boot, self.boot_size, self.boot_stride, *addresses,
         self.failures, self.channel_stride) = map(int, line.split()[1:])
        self.offsets = [address - self.boot for address in addresses]
        if (self.boot_stride < 8 or self.boot_size % self.boot_stride
                or not 1 <= self.boot_size // self.boot_stride <= 8
                or not all(0 <= offset < self.boot_stride for offset in self.offsets)
                or self.offsets[-1] + 4 > self.boot_stride or not 4 <= self.channel_stride <= 256
                or not 0x20000000 <= self.boot < self.boot + self.boot_size <= 0x20082000
                or not 0x20000000 <= self.failures < self.failures + 8 * self.channel_stride <= 0x20082000):
            raise ValueError('Invalid RP2354 diagnostic memory layout')
        self.count = self.boot_size // self.boot_stride
        self.openocd, self.directory = openocd, directory
        self.read_index = 0

    def read(self, address, length):
        self.read_index += 1
        log = self.directory / f'swd-{self.read_index:02d}.log'
        try:
            with OpenOcd(self.openocd, log, pi_gpio=True, reset=False) as ocd:
                values = ocd.command(f'read_memory {address:#x} 8 {length}')
            result = bytes(int(value, 0) for value in values.split())
            if len(result) != length:
                raise ValueError('Incomplete SWD memory read')
            log.unlink()
            return result
        except CHECK_ERRORS as exc:
            raise RuntimeError(f'SWD RAM read failed. See {log}: {exc}') from exc

    def boot_results(self):
        data = self.read(self.boot, self.boot_size)
        for tx in range(self.count):
            row = data[tx * self.boot_stride:(tx + 1) * self.boot_stride]
            address, cid, cid_read, ready, attempts = (row[offset] for offset in self.offsets[:-1])
            bus, = struct.unpack_from('<I', row, self.offsets[-1])
            if (address != 0x21 + tx or cid_read not in (0, 1) or ready not in (0, 1)
                    or not 1 <= attempts <= 3 or bus > 5):
                raise ValueError(f'QN{tx}: invalid boot result in RP RAM')
            yield dict(address=f'{address:#04x}', cid=f'{cid:#04x}' if cid_read else None,
                       ready=bool(ready), attempts=attempts, bus_status=bus)

    def counters(self):
        data = self.read(self.failures, (self.count - 1) * self.channel_stride + 4)
        return [struct.unpack_from('<I', data, tx * self.channel_stride)[0] for tx in range(self.count)]


def mux_request(command='get_status', **fields):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(2.5)
        peer.connect(str(RUNTIME / 'mux-control.sock'))
        peer.sendall((json.dumps(dict(command=command, **fields), separators=(',', ':')) + '\n').encode())
        with peer.makefile('rb') as stream:
            line = stream.readline(16385)
    if not line.endswith(b'\n') or len(line) > 16384:
        raise ValueError('Incomplete muxd response')
    reply = json.loads(line)
    if not isinstance(reply, dict) or 'error' in reply or (command != 'get_status' and reply != {'ok': True}):
        raise ValueError(f'Muxd {command}: {reply}')
    return reply


@contextmanager
def mux_for_test(count):
    previous = mux_request()
    if previous['mocked'] or any(channel['connected'] for channel in previous['channels']):
        raise RuntimeError('Use the hardware muxd with no PCM producers connected')
    changed_count = previous['tx_count'] != count
    was_streaming = previous['stream_state'] == 'STREAMING'
    if changed_count or not was_streaming:
        try:
            if was_streaming:
                mux_request('pause')
            if changed_count:
                mux_request('set_tx_count', count=count)
            mux_request('resume')
            yield
        finally:
            mux_request('pause')
            if changed_count and previous['tx_count'] is not None:
                mux_request('set_tx_count', count=previous['tx_count'])
            if was_streaming:
                mux_request('resume')
    else:
        yield


@contextmanager
def send_tone(tx):
    from pcm_smoke import pcm_block

    # One period divides 480 frames exactly, so the same 10 ms block can be repeated.
    block = pcm_block(0, 0, 480, 'tone')
    stop = threading.Event()
    errors = []
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(0.5)
        peer.connect(str(RUNTIME / f'pcm{tx}.sock'))

        # Keep 40 ms in reserve for Linux scheduling jitter. Do not lose
        # playback time on late wakeups or suppress an underrun on the mux.
        peer.sendall(block * 4)

        def produce():
            deadline = time.monotonic()
            try:
                while not stop.is_set():
                    peer.sendall(block)
                    deadline += 0.01
                    stop.wait(max(0, deadline - time.monotonic()))
            except OSError as exc:
                errors.append(exc)

        thread = threading.Thread(target=produce, daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join()
        if errors:
            raise errors[0]


def cid_test(client, diagnostics, enabled, report):
    before = diagnostics.counters()
    totals = dict.fromkeys(enabled, 0)
    progress = dict(rounds=0, total_rounds=CID_READS, channels=len(enabled))
    if not hasattr(client, 'uart_errors'):
        progress['estimated_seconds'] = round(0.102 * CID_READS * len(enabled))
    report.record('cid-progress', 'INFO', **progress)
    for round_number in range(1, CID_READS + 1):
        for tx in enabled:
            try:
                value = client.qn_read_register(tx, 0x06)
                if value != 0x11:
                    raise ValueError(f'Unexpected CID2 {value:#04x}')
                totals[tx] += 1
            except CHECK_ERRORS as exc:
                report.record('cid', 'FAIL', tx=tx, reads=totals[tx],
                              qn_i2c_failures='unknown', error=str(exc))
        if round_number % 10 == 0:
            report.record('cid-progress', 'INFO', rounds=round_number,
                          total_rounds=CID_READS, successful_reads=sum(totals.values()))
            after = diagnostics.counters()
            for tx in enabled:
                if after[tx] != before[tx] or after[tx] == 0xffffffff:
                    report.record('cid', 'FAIL', tx=tx, reads=totals[tx],
                                  qn_i2c_failures=after[tx] - before[tx],
                                  error='QN bus failure or saturated counter')
    for tx in enabled:
        report.record('cid', 'PASS', tx=tx, reads=totals[tx], qn_i2c_failures=0)


def verify_rf_state(status, expected_on=None):
    active = [tx['id'] for tx in status['modulators'] if tx['tx_state'] == 'ON']
    if active != ([] if expected_on is None else [expected_on]):
        raise RuntimeError(f'Unexpected active transmitters: {active}, expected {expected_on}')


def verify_controller(status):
    errors = status.get('uart_errors', status.get('i2c_errors', 0))
    if status['state'] != 'OK' or status['last_error_code'] is not None or errors:
        raise RuntimeError(f'Controller fault: state={status["state"]}, '
                           f'last_error={status["last_error_code"]}, host link errors={errors}')


@contextmanager
def transmitter_on(client, tx, cycle, report):
    try:
        client.set_tx_enabled(tx, True)
        yield
    finally:
        try:
            time.sleep(client.retry_delay)
            client.set_tx_enabled(tx, False)
        finally:
            try:
                time.sleep(client.retry_delay)
                off = client.get_status()
                verify_rf_state(off)
                if off['modulators'][tx]['tx_state'] != 'OFF':
                    raise RuntimeError(f'QN{tx} state is {off["modulators"][tx]["tx_state"]}')
            except CHECK_ERRORS as exc:
                raise RfOffNotConfirmed(f'QN{tx}: unable to confirm TX OFF: {exc}') from exc
            report.record('tx-off', 'PASS', tx=tx, cycle=cycle)


def tx_test(client, diagnostics, tx, config, report):
    report.record('tx-start', 'INFO', tx=tx, frequency_khz=FREQUENCY, tone_hz=1000)
    before = diagnostics.counters()[tx]
    verify_rf_state(client.get_status())
    client.set_tx_config(tx, config)
    observed = client.get_status()
    verify_rf_state(observed)
    verify_controller(observed)
    if observed['modulators'][tx]['rf_attenuation_db'] != ATTENUATION:
        raise RuntimeError('Attenuation readback differs from 40.5 dB')
    initial = mux_request()
    before_channel = initial['channels'][tx]
    with send_tone(tx):
        deadline = time.monotonic() + 1
        while mux_request()['channels'][tx]['bytes_consumed'] <= before_channel['bytes_consumed']:
            if time.monotonic() >= deadline:
                raise RuntimeError('Muxd did not consume the tone on the selected lane')
            time.sleep(0.025)
        tone_start = mux_request()['channels'][tx]
        with transmitter_on(client, tx, 1, report):
            system1 = client.qn_read_register(tx, 0x00)
            channel = client.qn_read_register(tx, 0x08) | (client.qn_read_register(tx, 0x0b) & 3) << 8
            if (system1 & 0x46) != 0x44 or 76000 + 50 * channel != FREQUENCY:
                raise RuntimeError(f'QN configuration readback differs: SYSTEM1={system1:#x}, channel={channel}')
            start = time.monotonic()
            for second in range(TX_SECONDS + 1):
                time.sleep(max(0, start + second - time.monotonic()))
                status = client.get_status()
                verify_rf_state(status, tx)
                verify_controller(status)
                mux = mux_request()
                if not mux['spi_ok'] or mux['spi_errors'] != initial['spi_errors']:
                    raise RuntimeError('Muxd SPI error during tone')
                for counter in ('underruns', 'overruns'):
                    if mux['channels'][tx][counter] != tone_start[counter]:
                        raise RuntimeError(f'Muxd PCM {counter} changed during tone')
                report.record('tx-sample', 'INFO', tx=tx, seconds=second,
                              controller=status['modulators'][tx], mux=mux['channels'][tx],
                              spi_frames_sent=mux['frames_sent'],
                              controller_spi_errors=status['rp_spi_audio_link_error_count'])
                if status['rp_spi_audio_link_error_count'] != observed['rp_spi_audio_link_error_count']:
                    raise RuntimeError('Controller SPI error during tone')
                if status['modulators'][tx]['audio_underrun_count'] != observed['modulators'][tx]['audio_underrun_count']:
                    raise RuntimeError('QN audio underrun during tone')
            if (mux['channels'][tx]['bytes_consumed'] <= before_channel['bytes_consumed']
                    or mux['frames_sent'] <= initial['frames_sent']):
                raise RuntimeError('Tone or SPI frame count did not advance')
        with transmitter_on(client, tx, 2, report):
            time.sleep(1)
            status = client.get_status()
            verify_rf_state(status, tx)
            verify_controller(status)
            report.record('tx-reenable', 'PASS', tx=tx)
    after = diagnostics.counters()[tx]
    verify_controller(client.get_status())
    report.record('tx', 'PASS' if after == before and after != 0xffffffff else 'FAIL',
                  tx=tx, frequency_khz=FREQUENCY, attenuation_db=ATTENUATION,
                  tone_hz=1000, qn_i2c_failures=after - before, rf='instrument reading by operator')


def run_tests(client, args, image_metadata, openocd, directory, report):
    from bench_support.client import TxConfig

    info = client.get_info()
    status = client.get_status()
    verify_rf_state(status)
    count = info['modulator_count']
    if info['hardware_target'] != 'rp2354-qn8x-v1':
        raise ValueError(f'Unexpected controller target: {info["hardware_target"]}')
    expected = args.tx_count or count
    report.record('tx-count', 'PASS' if count == expected else 'FAIL', expected=expected, reported=count)
    build = client.flash_update(bytes((protocol.FlashCommand.STATUS,)))['running_build']
    if image_metadata and build.hex() != image_metadata['build_id']:
        raise RuntimeError('Running firmware build differs from the image just written')
    report.record('controller', 'INFO', build=build.hex(), **info)
    elf = locate_elf(build, args.binary)
    diagnostic = Diagnostics(elf, openocd, directory)
    if diagnostic.count != count:
        raise RuntimeError('Controller TX count differs from the matched ELF')
    ready = []
    for tx, boot in enumerate(diagnostic.boot_results()):
        report.record('boot', 'PASS' if boot['ready'] and boot['attempts'] == 1 else 'FAIL', tx=tx, **boot)
        if boot['ready'] and status['modulators'][tx]['tx_state'] == 'OFF':
            ready.append(tx)
        else:
            if boot['ready']:
                report.record('availability', 'FAIL', tx=tx, state=status['modulators'][tx]['tx_state'])
            report.record('cid/tx', 'SKIP', tx=tx, reason='QN is not ready with RF OFF')
    if not ready:
        raise RuntimeError('No initialized QN available to test')
    verify_controller(status)
    cid_test(client, diagnostic, ready, report)
    status = client.get_status()
    verify_rf_state(status)
    config = TxConfig(frequency_khz=FREQUENCY, rf_attenuation_db=ATTENUATION,
                      stereo=True, preemphasis_us=50, audio_mode='DIGITAL',
                      rds_enabled=False, gain_mode='MANUAL', analog_gain_db=0.0,
                      digital_trim_db=0, soft_clipping=False)
    with mux_for_test(count):
        for tx in ready:
            if status['modulators'][tx]['tx_state'] != 'OFF':
                report.record('availability', 'FAIL', tx=tx, state=status['modulators'][tx]['tx_state'])
                report.record('tx', 'SKIP', tx=tx, reason='QN reported a fault after CID')
                continue
            try:
                tx_test(client, diagnostic, tx, config, report)
            except RfOffNotConfirmed:
                raise
            except CHECK_ERRORS as exc:
                report.record('tx', 'FAIL', tx=tx, error=str(exc))
                time.sleep(client.retry_delay)
                verify_rf_state(client.get_status())


def flash(image, artifacts, openocd, directory, report):
    data, metadata, partitions = artifacts
    log = directory / 'flash-openocd.log'
    with tempfile.TemporaryDirectory(prefix='factory-') as name:
        work = Path(name)
        factory_file, partition_file, readback = (work / filename for filename in
                                                    ('factory.bin', 'partitions.bin', 'readback.bin'))
        factory_file.write_bytes(data)
        partition_file.write_bytes(partitions)
        with OpenOcd(openocd, log, pi_gpio=True) as ocd:
            program_factory(ocd, partition_file, factory_file, readback, partitions, data)
            report.record('flash-readback', 'PASS', build=metadata['build_id'],
                          sha256=hashlib.sha256(readback.read_bytes()).hexdigest())
            ocd.command('cold_reset')
    cache_symbols(image.with_suffix('.elf'), metadata['build_id'])


def cache_symbols(elf, build_id):
    destination = ROOT / 'symbols' / f'{build_id}.elf'
    if elf.resolve() != destination.resolve() and matching_elf(elf, bytes.fromhex(build_id)):
        destination.parent.mkdir(exist_ok=True)
        shutil.copyfile(elf, destination)


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', required=True, choices=('flash', 'flash+test', 'test', 'ota'))
    parser.add_argument('--firmware', dest='binary', type=Path, help='factory or OTA firmware .bin file')
    parser.add_argument('--transport', choices=('i2c', 'uart'), help='Controller connection for testing')
    parser.add_argument('--tx-num', dest='tx_count', type=int, choices=range(1, 9),
                        help='expected physical transmitter count')
    args = parser.parse_args(argv)
    if args.mode == 'test' and args.binary is not None:
        parser.error('--firmware is only used with flash, flash+test and ota')
    if args.mode != 'test' and args.binary is None:
        parser.error('--firmware is required for flash, flash+test and ota')
    if args.mode == 'flash' and (args.transport is not None or args.tx_count is not None):
        parser.error('--transport and --tx-num are only used with test, flash+test and ota')
    if args.mode != 'flash' and args.transport is None:
        parser.error('--transport is required for test, flash+test and ota')
    return args


def main(argv=None):
    args = arguments(argv)
    if sys.platform != 'linux':
        print('Run the factory tool on the Raspberry Pi fixture.', file=sys.stderr)
        return 2

    import fcntl

    logs = ROOT / 'logs'
    logs.mkdir(exist_ok=True)
    with (logs / '.fixture.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('The factory fixture is busy.', file=sys.stderr)
            return 2
        directory = Path(tempfile.mkdtemp(prefix=datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S-'), dir=logs))
        report = Report(directory / 'report.jsonl')
        client = None
        try:
            if subprocess.run(['systemctl', 'is-active', '--quiet', 'fmheadendd']).returncode == 0:
                raise RuntimeError('FMheadend controller service is active. Use an idle factory fixture.')
            executable = shutil.which('openocd')
            if not executable:
                raise RuntimeError('OpenOCD with RP2350 and Raspberry Pi SWD support is required')
            openocd = Path(executable)
            ota = load_artifact(args.binary) if args.mode == 'ota' else None
            if ota and ota[1].get('transport') != args.transport:
                raise ValueError('OTA image transport mismatch. Update cancelled.')
            artifacts = factory_artifacts(args.binary) if args.binary and not ota else None
            if args.mode == 'flash+test':
                if artifacts[1].get('transport', 'i2c') != args.transport:
                    raise ValueError('Firmware transport mismatch. Flash cancelled.')
                # Check the matching symbols and debugger before erasing the panel.
                build = bytes.fromhex(artifacts[1]['build_id'])
                diagnostic = Diagnostics(locate_elf(build, args.binary), openocd, directory)
                if args.tx_count is not None and args.tx_count != diagnostic.count:
                    raise ValueError(f'Factory image is TX{diagnostic.count}, expected TX{args.tx_count}')
            if args.transport == 'i2c':
                client = Rp2354Client(I2C_DEVICE, I2C_ADDRESS, timeout_ms=1000)
            elif args.transport == 'uart':
                from bench_support.uart_client import UartClient
                client = UartClient()
            if client:
                client.reserve_bus()
            if artifacts is not None:
                flash(args.binary, artifacts, openocd, directory, report)
                if client:
                    # The eight sequential QN boot routines each allow three attempts.
                    time.sleep(8)
            if ota:
                from rp2354_ota import update

                info = client.get_info()
                count = info['modulator_count']
                if args.tx_count is not None and count != args.tx_count:
                    raise ValueError(f'Running firmware is TX{count}, expected TX{args.tx_count}')
                build_id = ota[1]['build_id']
                elf = locate_elf(bytes.fromhex(build_id), args.binary)
                symbols = Diagnostics(elf, openocd, directory)
                if symbols.count != count:
                    raise ValueError(f'OTA image is TX{symbols.count}, expected TX{count}')
                status = client.get_status()
                verify_rf_state(status)
                verify_controller(status)
                update(client, *ota, report, count)
                final_status = client.get_status()
                verify_rf_state(final_status)
                verify_controller(final_status)
                cache_symbols(elf, build_id)
            elif client:
                run_tests(client, args, artifacts[1] if artifacts else None, openocd, directory, report)
        except TestFailed:
            pass  # The failed check already recorded the reason.
        except RUN_ERRORS as exc:
            report.record('run', 'FAIL', error=str(exc) or 'Interrupted')
        finally:
            if client:
                client.close()
        report.record('overall', 'FAIL' if report.failed else 'PASS', report=str(report.path))
        return int(report.failed)


if __name__ == '__main__':
    signal.signal(signal.SIGTERM, lambda *_: signal.raise_signal(signal.SIGINT))
    sys.exit(main())
