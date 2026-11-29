"""MAX31865 RTD amplifier boards on the SPI bus of a Microchip MCP2222 USB bridge.

Each channel is one MAX31865 board and returns its RTD temperature in degrees F.
A board that reports a fault, or does not answer, gives a failed reading for
its channel only.

Channel settings:

    cs            which MCP2222 chip-select line the board's CS is wired to:
                    0 = GP4, 1 = GP2, 2 = GP1, 3 = GP0
                  Leave `cs` out for a channel computed only from other channels.
    rtd_nominal   RTD resistance at 0 degrees C: 100 for a PT100 (default), 1000 for a PT1000
    ref_resistor  the board's reference resistor in ohms: 430 on Adafruit's PT100
                  board (default), 4300 on its PT1000 board
    wires         2, 3 or 4 (default 4)
    filter_hz     mains frequency to reject, 50 or 60 (default 60)

Device settings:

    serial_number  which MCP2222 to open, if more than one is attached (default: the first found)

All the boards convert at the same moment, so a supply/return pair is a matched
pair. Each read is a one-shot conversion with the RTD bias current switched on
only for the conversion (about 75 ms), which keeps self-heating of the RTD low.
One read of all boards takes about 0.1 s.

Needs the pymcp2222 package, and permission to open the USB device; see the README.
The register-level logic follows Adafruit's adafruit_max31865 driver.
"""

import math
import time

from pymcp2222.exceptions import DeviceError
from pymcp2222.io import (
    IO0Designation,
    IO1Designation,
    IO2Designation,
    IO4Designation,
    IODirection,
    IOPinConfig,
)
from pymcp2222.mcp2222device import MCP2222Device
from pymcp2222.spi import SpiCs, SpiCsPolarity, SPIMode, SPIParams, SPISpeed

from heatpump.sensors.config import DeviceConfig
from heatpump.sensors.device import Device

# Chip-select number -> (library's name for it, GP pin number, pin function)
CS_PINS = {
    0: (SpiCs.CS0, 4, IO4Designation.CS0),
    1: (SpiCs.CS1, 2, IO2Designation.CS1),
    2: (SpiCs.CS2, 1, IO1Designation.CS2),
    3: (SpiCs.CS3, 0, IO0Designation.CS3),
}

# MAX31865 registers. Add 0x80 to the address to write.
REG_CONFIG = 0x00
REG_COUNT = 8  # config, RTD (2), high threshold (2), low threshold (2), fault status

CONFIG_BIAS = 0x80
CONFIG_1SHOT = 0x20  # clears itself when the conversion is done
CONFIG_3WIRE = 0x10
CONFIG_FAULT_CLEAR = 0x02  # clears itself
CONFIG_FILTER_50HZ = 0x01

BIAS_SETTLE_SECONDS = 0.01
CONVERSION_SECONDS = 0.065  # a one-shot conversion takes up to 62.5 ms (50 Hz filter)

FAULT_BITS = {
    0x80: "RTD above high threshold (open RTD?)",
    0x40: "RTD below low threshold (shorted RTD?)",
    0x20: "REFIN- > 0.85 x Vbias",
    0x10: "REFIN- < 0.85 x Vbias (FORCE- open)",
    0x08: "RTDIN- < 0.85 x Vbias (FORCE- open)",
    0x04: "over- or under-voltage",
}

RTD_A = 3.9083e-3
RTD_B = -5.775e-7


def rtd_degrees_f(resistance: float, rtd_nominal: float) -> float:
    """Temperature of a platinum RTD (Callendar-Van Dusen; a polynomial fit below 0 C)."""
    z1 = -RTD_A
    z2 = RTD_A * RTD_A - 4 * RTD_B
    z3 = 4 * RTD_B / rtd_nominal
    z4 = 2 * RTD_B
    deg_c = (math.sqrt(z2 + z3 * resistance) + z1) / z4
    if deg_c < 0:
        r = resistance / rtd_nominal * 100
        deg_c = (
            -242.02
            + 2.2228 * r
            + 2.5859e-3 * r**2
            - 4.8260e-6 * r**3
            - 2.8183e-8 * r**4
            + 1.5243e-10 * r**5
        )
    return deg_c * 1.8 + 32.0


def describe_fault(status: int) -> str:
    return "; ".join(text for bit, text in FAULT_BITS.items() if status & bit) or f"0x{status:02x}"


class Board:
    """The settings of one MAX31865 board."""

    def __init__(self, name: str, options: dict):
        self.name = name
        cs = options["cs"]
        if isinstance(cs, bool) or cs not in CS_PINS:
            raise ValueError("cs must be 0, 1, 2 or 3")
        self.cs = cs
        self.rtd_nominal = float(options.get("rtd_nominal", 100.0))
        self.ref_resistor = float(options.get("ref_resistor", 430.0))
        if self.rtd_nominal <= 0 or self.ref_resistor <= 0:
            raise ValueError("rtd_nominal and ref_resistor must be greater than 0")
        wires = options.get("wires", 4)
        if wires not in (2, 3, 4):
            raise ValueError("wires must be 2, 3 or 4")
        filter_hz = options.get("filter_hz", 60)
        if filter_hz not in (50, 60):
            raise ValueError("filter_hz must be 50 or 60")
        # Bias off, one-shot mode
        self.config = (CONFIG_3WIRE if wires == 3 else 0) | (
            CONFIG_FILTER_50HZ if filter_hz == 50 else 0
        )
        self.problem: str | None = None  # what is wrong now, so it is printed once


class MAX31865MCP2222(Device):
    def __init__(self, config: DeviceConfig):
        super().__init__(config)
        serial = config.options.get("serial_number")
        self.serial_number = None if serial is None else str(serial)
        self.bridge: MCP2222Device | None = None
        self.active_cs: int | None = None
        self.boards: list[Board] = []
        used: dict[int, str] = {}  # cs -> channel name
        for ch in config.channels:
            where = f"Device '{config.name}', channel '{ch.name}'"
            if "cs" not in ch.options:
                if ch.transform is None:
                    raise ValueError(f"{where}: needs a 'cs' or a 'transform'")
                continue
            try:
                board = Board(ch.name, ch.options)
            except ValueError as e:
                raise ValueError(f"{where}: {e}") from None
            if board.cs in used:
                raise ValueError(f"{where}: cs {board.cs} is already used by '{used[board.cs]}'")
            used[board.cs] = ch.name
            self.boards.append(board)

    def open(self) -> None:
        self.bridge = MCP2222Device(serial=self.serial_number)
        self.bridge.open()
        self.active_cs = None
        # Set up every chip-select pin, idling high, before talking to any
        # board, so no board sees a floating or low CS during another's transfer.
        for board in self.boards:
            _, pin, function = CS_PINS[board.cs]
            self.bridge.io.set_config(
                pin,
                IOPinConfig(
                    function, IODirection.OUTPUT, open_drain=False, pull_up=False, idle_state=True
                ),
            )
        for board in self.boards:
            self._write_config(board, board.config)

    def close(self) -> None:
        if self.bridge is not None:
            bridge, self.bridge = self.bridge, None
            try:
                bridge.close()
            except DeviceError:
                # pymcp2222 1.0.1.7 always fails here on Linux: it tries to hand
                # the USB interface back to a kernel driver that never had it.
                # It has released the device by then, so opening again works.
                pass

    def read(self) -> dict[str, float | None]:
        # The whole config byte is written at every step, so a board that lost
        # power gets its settings back on the next read.
        for board in self.boards:
            self._write_config(board, board.config | CONFIG_BIAS | CONFIG_FAULT_CLEAR)
        time.sleep(BIAS_SETTLE_SECONDS)
        for board in self.boards:
            self._write_config(board, board.config | CONFIG_BIAS | CONFIG_1SHOT)
        time.sleep(CONVERSION_SECONDS)
        values = {}
        for board in self.boards:
            registers = self._exchange(board, [REG_CONFIG] + [0x00] * REG_COUNT)[1:]
            self._write_config(board, board.config)  # bias off
            values[board.name] = self._temperature(board, registers)
        return values

    def _temperature(self, board: Board, registers: bytes) -> float | None:
        """Degrees F from a board's 8 registers, or None if the reading is no good."""
        config, rtd, fault_status = registers[0], (registers[1] << 8) | registers[2], registers[7]
        problem = None
        if config != board.config | CONFIG_BIAS:
            # A missing or unpowered board reads as all 0s or all 1s
            problem = (
                f"no answer from the board (config register reads 0x{config:02x}, "
                f"expected 0x{board.config | CONFIG_BIAS:02x})"
            )
        elif rtd & 0x01:  # the lowest bit of the RTD value is the fault flag
            problem = f"fault: {describe_fault(fault_status)}"
        if problem != board.problem:
            print(f"{self.config.name}: {board.name}: {problem or 'recovered'}")
            board.problem = problem
        if problem:
            return None
        resistance = (rtd >> 1) / 32768 * board.ref_resistor
        return rtd_degrees_f(resistance, board.rtd_nominal)

    def _write_config(self, board: Board, value: int) -> None:
        self._exchange(board, [REG_CONFIG | 0x80, value])

    def _exchange(self, board: Board, data: list[int]) -> bytes:
        """One SPI transfer with the board's CS held low; returns the bytes clocked in."""
        if board.cs != self.active_cs:
            # The MCP2222 drives one CS at a time, chosen when SPI is configured.
            # The MAX31865 works in SPI modes 1 and 3, at up to 5 MHz.
            self.bridge.spi.configure(
                SPIParams(
                    speed=SPISpeed.FREQ_1_5MHZ,
                    mode=SPIMode.MODE1,
                    cs=CS_PINS[board.cs][0],
                    polarity=SpiCsPolarity.ACTIVE_LOW,
                    delay_us=0,
                )
            )
            self.active_cs = board.cs
        reply = self.bridge.spi.exchange(data)
        if len(reply) != len(data):
            raise OSError(f"MCP2222 returned {len(reply)} bytes for a {len(data)}-byte transfer")
        return reply
