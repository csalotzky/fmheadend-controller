"""Linux fixture client for the binary V1 UART link."""
import fcntl
import logging
import os
from pathlib import Path
import select
import termios
import time
import tty

from . import protocol as p
from .linux_client import Rp2354Client


class UartClient(Rp2354Client):
    def __init__(self, device='/dev/serial0'):
        super().__init__(device, None, timeout_ms=1000)
        self.uart_errors = 0

    def _open(self):
        if self._fd is not None:
            return
        name = Path(self.device).resolve().name
        if any(line.split()[0] == name for line in Path('/proc/consoles').read_text().splitlines()):
            raise p.HardwareUnavailable(f'{name} is the Linux console')
        fd = os.open(self.device, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            tty.setraw(fd, termios.TCSANOW)
            attrs = termios.tcgetattr(fd)
            attrs[2] &= ~(termios.CSTOPB | termios.CRTSCTS)
            attrs[2] |= termios.CLOCAL | termios.CREAD
            attrs[4] = attrs[5] = termios.B115200
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
        except BlockingIOError as exc:
            os.close(fd)
            raise p.HardwareUnavailable(f'{name} is locked') from exc
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd

    def get_status(self):
        result = self._call(p.Command.GET_STATUS, p.GLOBAL, decode=p.parse_status)
        result['uart_errors'] = self.uart_errors
        return result

    def _transfer(self, deadline, *, packet=None, count=0):
        writing = packet is not None
        data = bytearray()
        remaining = len(packet) if writing else count
        while remaining:
            left = deadline - time.monotonic()
            ports = [self._fd]
            if left <= 0 or not any(select.select([] if writing else ports,
                                                  ports if writing else [], [], left)):
                raise TimeoutError('UART deadline exceeded')
            try:
                if writing:
                    n = os.write(self._fd, packet[-remaining:])
                else:
                    chunk = os.read(self._fd, remaining)
                    data.extend(chunk)
                    n = len(chunk)
            except BlockingIOError:
                continue
            if not n:
                raise OSError('UART disconnected')
            remaining -= n
        return bytes(data)

    def _exchange(self, command, target, payload=b'', *, decode=None):
        if command == p.Command.FLASH_UPDATE and payload != bytes([p.FlashCommand.STATUS]):
            raise ValueError('UART only supports FLASH_UPDATE STATUS')
        packet = p.request(command, target, payload)
        stage = 'open'
        try:
            self._open()
            if self.info is None:
                # A failed exchange may leave a partial request or a late reply.
                time.sleep(self.retry_delay)
                # A reset can leave a NUL in the Pi UART. Read through to
                # idle before the first write. Never strip bytes in a reply.
                until = time.monotonic() + 0.25
                while select.select([self._fd], [], [], 0.025)[0]:
                    stale = os.read(self._fd, 256)
                    if not stale or time.monotonic() >= until:
                        raise OSError('UART did not become idle')
                    logging.getLogger(__name__).warning(
                        'Discarded pre-request UART input: %s', stale.hex())
            deadline = time.monotonic() + (self.timeout_ms + p.RESPONSE_WAIT_MS[command]) / 1000
            stage = 'write'
            self._transfer(deadline, packet=packet)
            stage = 'header'
            header = self._transfer(deadline, count=2)
            stage = 'payload'
            result = p.response(command, header + self._transfer(deadline, count=header[1]+2))
            stage = 'decode'
            self.last_error = None
            return decode(result) if decode else result
        except p.RpResponseError as exc:
            exc.target, exc.stage = target, 'response'
            raise
        except (OSError, p.ProtocolError, termios.error) as exc:
            self.uart_errors += 1
            self.last_error = f'UART {command.name} {stage}: {exc}'
            self._close()
            self._retry_at = time.monotonic() + 1.1
            error = p.HardwareUnavailable(self.last_error)
            error.command, error.target, error.stage = command, target, stage
            error.outcome = (p.Outcome.NOT_SENT if stage == 'open' else
                             p.Outcome.OBSERVATION if command in p.READ_ONLY else p.Outcome.AMBIGUOUS)
            raise error from exc
