"""Modbus RTU: building and checking frames, and a master that talks over a serial port.

The frame functions do no I/O, so the listen-only driver planned for the heat
pump controller can use them too.

A frame is: address (1 byte), function code (1 byte), data, CRC (2 bytes, low
byte first). Register addresses here are the ones sent on the wire, which are
one less than the register numbers most manuals print.
"""

import struct
import time

from serial import Serial

READ_HOLDING = 0x03
WRITE_SINGLE = 0x06

EXCEPTIONS = {
    1: "illegal function",
    2: "illegal data address",
    3: "illegal data value",
    4: "slave device failure",
}


class ModbusError(OSError):
    """No reply, a damaged reply, or an exception reply from the device."""


def crc16(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def add_crc(body: bytes) -> bytes:
    return body + struct.pack("<H", crc16(body))


def crc_ok(frame: bytes) -> bool:
    return len(frame) >= 4 and crc16(frame[:-2]) == struct.unpack("<H", frame[-2:])[0]


def read_request(address: int, start: int, count: int) -> bytes:
    """Frame asking device `address` for `count` registers from wire address `start`."""
    return add_crc(struct.pack(">BBHH", address, READ_HOLDING, start, count))


def write_request(address: int, register: int, value: int) -> bytes:
    """Frame writing one 16-bit register. `value` may be negative (signed 16-bit)."""
    return add_crc(struct.pack(">BBHH", address, WRITE_SINGLE, register, value & 0xFFFF))


def registers_from(data: bytes) -> list[int]:
    """The data bytes of a read reply as a list of unsigned 16-bit register values."""
    return list(struct.unpack(f">{len(data) // 2}H", data))


def float32(low_word: int, high_word: int) -> float:
    """A 32-bit float from its two registers."""
    return struct.unpack(">f", struct.pack(">HH", high_word, low_word))[0]


def int16(word: int) -> int:
    """A register value as a signed number."""
    return word - 0x10000 if word & 0x8000 else word


class ModbusMaster:
    """Sends requests to devices on one serial port and returns their replies."""

    def __init__(self, port: str, baud: int = 9600, parity: str = "N", timeout: float = 0.5):
        self.serial = Serial(port, baudrate=baud, parity=parity, timeout=timeout)
        self.gap = 3.5 * 11 / baud  # the silence that must separate two frames, seconds

    def close(self) -> None:
        self.serial.close()

    def read_registers(self, address: int, start: int, count: int) -> list[int]:
        """Read `count` registers starting at wire address `start`."""
        reply = self._exchange(read_request(address, start, count), 5 + 2 * count)
        if reply[2] != 2 * count:
            raise ModbusError(f"reply holds {reply[2]} data bytes, expected {2 * count}")
        return registers_from(reply[3:-2])

    def write_register(self, address: int, register: int, value: int) -> None:
        """Write one register. The device confirms by sending the request back."""
        request = write_request(address, register, value)
        if self._exchange(request, len(request)) != request:
            raise ModbusError(f"write to register address {register} was not confirmed")

    def _exchange(self, request: bytes, reply_length: int) -> bytes:
        time.sleep(self.gap)
        self.serial.reset_input_buffer()
        self.serial.write(request)
        self.serial.flush()
        # An exception reply is 5 bytes, shorter than any normal one, so read that much first
        reply = self.serial.read(5)
        if len(reply) < 5:
            raise ModbusError(f"no reply from Modbus address {request[0]} ({len(reply)} bytes)")
        if reply[1] == request[1] | 0x80:
            if not crc_ok(reply):
                raise ModbusError("bad CRC in reply")
            raise ModbusError(
                f"device refused the request: {EXCEPTIONS.get(reply[2], f'exception {reply[2]}')}"
            )
        reply += self.serial.read(reply_length - 5)
        if len(reply) < reply_length:
            raise ModbusError(f"reply stopped after {len(reply)} of {reply_length} bytes")
        if not crc_ok(reply):
            raise ModbusError("bad CRC in reply")
        if reply[:2] != request[:2]:
            raise ModbusError(f"reply is from address {reply[0]}, function {reply[1]}")
        return reply
