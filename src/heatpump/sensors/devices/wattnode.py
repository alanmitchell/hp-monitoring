"""Continental Control Systems WattNode Modbus power meter (WNC-...-MB), over RS-485.

Each channel names one of the meter's floating-point registers and gets its
value in the meter's units (W, V, kWh, A ...). Register names are those in the
manual, for example PowerSum, PowerA, VoltAB, PowerFactorA, CurrentA,
EnergySum, Freq; the full list is FLOAT_REGISTERS below. The meter makes a new
measurement once a second.

Channel settings:

    register   name of the register to read. Leave it out for a channel
               computed only from other channels.

Device settings:

    port       serial port of the RS-485 adapter, /dev/serial/by-id/...
    address    the meter's Modbus address, set by DIP switches 1-7 (default 1)
    baud       9600 (default; DIP switch 8 off) or 19200 (switch 8 on)
    parity     "N" (default) or "E" for a meter ordered with Option EP
    configure  table of meter settings, e.g. { CtAmps = 30, PhaseOffset = 180 }.
               Each is read when the port is opened and written only if the
               meter holds a different value (the meter keeps them in flash
               memory). Names are in CONFIG_REGISTERS below.

The meter's defaults are CtAmps = 5 and PhaseOffset = 120, so most
installations need `configure`. See the README for the 240 V, no neutral,
one CT arrangement.

From the manual, revision 1.18c (firmware 18 to 24): floats are two registers
with the low word first, and one read command always returns a consistent set
of values.
"""

from heatpump.sensors.config import DeviceConfig
from heatpump.sensors.device import Device
from heatpump.sensors.modbus import ModbusMaster, float32, int16

# The meter's two blocks of float registers, by the number of each one's first
# register as printed in the manual. A read must stay inside one block.
BASIC = [
    "EnergySum", "EnergyPosSum", "EnergySumNR", "EnergyPosSumNR",
    "PowerSum", "PowerA", "PowerB", "PowerC",
    "VoltAvgLN", "VoltA", "VoltB", "VoltC", "VoltAvgLL", "VoltAB", "VoltBC", "VoltAC",
    "Freq",
]  # fmt: skip
ADVANCED = [
    "EnergyA", "EnergyB", "EnergyC", "EnergyPosA", "EnergyPosB", "EnergyPosC",
    "EnergyNegSum", "EnergyNegSumNR", "EnergyNegA", "EnergyNegB", "EnergyNegC",
    "EnergyReacSum", "EnergyReacA", "EnergyReacB", "EnergyReacC",
    "EnergyAppSum", "EnergyAppA", "EnergyAppB", "EnergyAppC",
    "PowerFactorAvg", "PowerFactorA", "PowerFactorB", "PowerFactorC",
    "PowerReacSum", "PowerReacA", "PowerReacB", "PowerReacC",
    "PowerAppSum", "PowerAppA", "PowerAppB", "PowerAppC",
    "CurrentA", "CurrentB", "CurrentC",
    "Demand", "DemandMin", "DemandMax", "DemandApp", "DemandA", "DemandB", "DemandC",
]  # fmt: skip
FLOAT_REGISTERS = {name: 1001 + 2 * i for i, name in enumerate(BASIC)} | {
    name: 1101 + 2 * i for i, name in enumerate(ADVANCED)
}

# Settings the `configure` table may change: 16-bit integers, by manual register number
CONFIG_REGISTERS = {
    "CtAmps": 1603, "CtAmpsA": 1604, "CtAmpsB": 1605, "CtAmpsC": 1606,
    "CtDirections": 1607, "Averaging": 1608,
    "GainAdjustA": 1612, "GainAdjustB": 1613, "GainAdjustC": 1614,
    "PhaseAdjustA": 1615, "PhaseAdjustB": 1616, "PhaseAdjustC": 1617,
    "CreepLimit": 1618, "PhaseOffset": 1619,
}  # fmt: skip


def lookup(table: dict[str, int], name: str) -> int:
    """Find a register by name, ignoring upper and lower case."""
    for known, number in table.items():
        if known.lower() == str(name).lower():
            return number
    raise ValueError(f"'{name}' is not one of: {', '.join(table)}")


class WattNode(Device):
    def __init__(self, config: DeviceConfig):
        super().__init__(config)
        opts = config.options
        if "port" not in opts:
            raise ValueError(f"Device '{config.name}': the wattnode driver needs a 'port' setting")
        self.port = opts["port"]
        self.address = int(opts.get("address", 1))
        self.baud = int(opts.get("baud", 9600))
        self.parity = str(opts.get("parity", "N")).upper()
        if not 1 <= self.address <= 247:
            raise ValueError(f"Device '{config.name}': address must be 1 to 247")
        if self.parity not in ("N", "E"):
            raise ValueError(f"Device '{config.name}': parity must be 'N' or 'E'")

        self.registers: dict[str, int] = {}  # channel name -> manual register number
        for ch in config.channels:
            where = f"Device '{config.name}', channel '{ch.name}'"
            if "register" not in ch.options:
                if ch.transform is None:
                    raise ValueError(f"{where}: needs a 'register' or a 'transform'")
                continue
            try:
                self.registers[ch.name] = lookup(FLOAT_REGISTERS, ch.options["register"])
            except ValueError as e:
                raise ValueError(f"{where}: register {e}") from None

        self.settings: dict[str, tuple[int, int]] = {}  # name -> (register number, value)
        for name, value in opts.get("configure", {}).items():
            where = f"Device '{config.name}', configure"
            try:
                number = lookup(CONFIG_REGISTERS, name)
            except ValueError as e:
                raise ValueError(f"{where}: {e}") from None
            if isinstance(value, bool) or not isinstance(value, int) or not -32768 <= value <= 32767:
                raise ValueError(f"{where}: {name} must be a whole number")
            self.settings[name] = (number, value)

        # One read per block in use, covering its lowest to highest wanted register
        self.blocks: list[tuple[int, int]] = []  # (first register number, count)
        for in_block in (lambda n: n < 1101, lambda n: n >= 1101):
            wanted = [n for n in self.registers.values() if in_block(n)]
            if wanted:
                self.blocks.append((min(wanted), max(wanted) + 2 - min(wanted)))

        self.bus: ModbusMaster | None = None

    def open(self) -> None:
        self.bus = ModbusMaster(self.port, baud=self.baud, parity=self.parity)
        for name, (number, value) in self.settings.items():
            current = int16(self.bus.read_registers(self.address, number - 1, 1)[0])
            if current != value:
                print(f"{self.config.name}: changing {name} from {current} to {value}")
                self.bus.write_register(self.address, number - 1, value)

    def close(self) -> None:
        if self.bus is not None:
            self.bus.close()
            self.bus = None

    def read(self) -> dict[str, float | None]:
        words: dict[int, int] = {}  # manual register number -> 16-bit value
        for first, count in self.blocks:
            data = self.bus.read_registers(self.address, first - 1, count)
            words.update(zip(range(first, first + count), data, strict=True))
        return {ch: float32(words[n], words[n + 1]) for ch, n in self.registers.items()}
