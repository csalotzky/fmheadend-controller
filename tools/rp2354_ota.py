"""Run the same OTA transaction over either V1 fixture transport."""
import time

from bench_support import protocol as p

BOOTTIME = 8.0


def update(client, data, image, report, tx_count):
    def command(cmd, payload=b''):
        return client.flash_update(bytes([cmd]) + payload)

    def require(ok, message):
        if not ok:
            raise RuntimeError(message)

    def healthy(status):
        require(status['explicit_ack'] and status['ready'] and not status['error'],
                f'Controller OTA unavailable or faulted: {status}')

    def boot(expected_slot, expected_trial, stage):
        # The explicit ACK is acknowledged before the reboot delay starts.
        # Let the firmware finish all eight QN startup sequences.
        time.sleep(BOOTTIME)
        client.info = None  # The device rebooted. Keep the fixture port lock.
        info = client.get_info()
        require(info['modulator_count'] == tx_count, 'Unexpected TX count after OTA reboot')
        status = command(p.FlashCommand.STATUS)
        healthy(status)
        require(status['boot'] == expected_slot and status['tbyb'] == expected_trial
                and status['running_build'] == build,
                f'{stage} boot did not reach expected slot/build: {status}')
        report.record(stage, 'PASS', slot=status['boot'], build=build.hex())
        return status

    digest = bytes.fromhex(image['sha256'])
    build = bytes.fromhex(image['build_id'])
    before = command(p.FlashCommand.STATUS)
    healthy(before)
    require(before['tbyb'] == 0 and not before['maintenance'],
            'Controller must start from a confirmed, non-maintenance boot')
    slot = before['inactive']
    require(slot in (0, 1) and slot != before['boot'] and len(data) <= before['capacity'],
            'Invalid OTA slot or capacity')
    require(before['chunk'] == p.FLASH_CHUNK, 'Unsupported OTA chunk size')
    begun = command(p.FlashCommand.BEGIN, len(data).to_bytes(4, 'little') + digest)
    require(begun['state'] == 1 and begun['target'] == slot and begun['sha256'] == digest
            and begun['size'] == len(data) and begun['accepted'] == begun['committed'] == 0,
            'BEGIN did not start a fresh upload to the inactive slot')
    report.record('ota-begin', 'PASS', slot=slot, size=len(data))
    committed = 0
    for offset in range(0, len(data), p.FLASH_CHUNK):
        chunk = data[offset:offset+p.FLASH_CHUNK]
        reply = command(p.FlashCommand.WRITE, offset.to_bytes(4, 'little') + chunk)
        end = offset + len(chunk)
        require(reply['accepted'] == end and committed <= reply['committed'] <= end,
                f'Unexpected WRITE offset at {offset}')
        committed = reply['committed']
    require(committed == len(data), 'Image was not fully committed')
    report.record('ota-write', 'PASS', size=committed)
    verified = command(p.FlashCommand.VERIFY)
    require(verified['state'] == 2 and verified['build'] == build and verified['sha256'] == digest,
            'VERIFY did not identify the expected image')
    report.record('ota-verify', 'PASS', build=build.hex())
    for operation, state, trial, stage in (
        (p.FlashCommand.ACTIVATE, 3, 1, 'ota-trial-boot'),
        (p.FlashCommand.CONFIRM, 4, 0, 'ota-confirmed-boot'),
    ):
        prepared = command(operation)
        require(prepared['state'] == state and prepared['target'] == slot and prepared['build'] == build,
                f'Unexpected {operation.name} reply')
        ack = command(p.FlashCommand.ACK, bytes([operation]) + build)
        require(ack['state'] == state and ack['target'] == slot and ack['build'] == build,
                f'Unexpected ACK reply for {operation.name}')
        report.record('ota-ack', 'PASS', operation=operation.name, build=build.hex())
        status = boot(slot, trial, stage)
    require(status['state'] == 4 and not status['maintenance'],
            'Controller has not returned to normal confirmed operation')
