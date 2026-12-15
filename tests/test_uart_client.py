"""Exercise the Linux UART client without a board or daemon."""
import os
from pathlib import Path
import pty
import select
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from bench_support import protocol as p
from bench_support.uart_client import UartClient


class SerialTest(unittest.TestCase):
    def test_timeout_does_not_repeat_write(self):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        client = UartClient(os.ttyname(slave))
        self.addCleanup(client.close)
        client.reserve_bus()
        client.info = {}
        client.timeout_ms = 25
        with self.assertRaises(p.HardwareUnavailable) as failure:
            client.set_tx_enabled(0, False)
        self.assertEqual(failure.exception.outcome, p.Outcome.AMBIGUOUS)
        self.assertIsNone(client.info)
        expected = p.request(p.Command.SET_TX_ENABLED, 0, bytes([0]))
        self.assertEqual(os.read(master, 100), expected)
        self.assertFalse(select.select([master], [], [], 0.05)[0])

    def test_fragmentation_crc_and_recovery(self):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        client = UartClient(os.ttyname(slave))
        self.addCleanup(client.close)
        client.reserve_bus()
        with self.assertRaises(p.HardwareUnavailable):
            UartClient(client.device).reserve_bus()
        with self.assertRaises(ValueError):
            client._exchange(p.Command.FLASH_UPDATE, 255, b'\x05')

        def respond(bad=False):
            request = b''
            while len(request)<5:
                request += os.read(master, 5-len(request))
            self.assertEqual(request, p.request(p.Command.GET_INFO, 255))
            body = bytes([0,47]) + p.INFO.pack(1,b'1.0.0',b'rp2354-qn8x-v1',8,76000,108000,50)
            frame = body + (p.crc16(body)^bad).to_bytes(2,'little')
            for piece in (frame[:1],frame[1:12],frame[12:-1],frame[-1:]):
                os.write(master, piece)
                time.sleep(0.002)

        with ThreadPoolExecutor(1) as pool:
            os.write(master, bytes([0]))  # reset transient before first request
            future = pool.submit(respond, True)
            with self.assertRaises(p.HardwareUnavailable):
                client.get_info()
            future.result()
            self.assertIsNone(client.info)
            os.write(master, b'late')
            future = pool.submit(respond)
            self.assertEqual(client.get_info()['modulator_count'], 8)
            future.result()
            self.assertEqual(client.uart_errors, 1)


if __name__ == '__main__':
    unittest.main()
