"""MAX31865-on-MCP2222 driver, tested against a simulated bridge and boards."""

from typing import ClassVar

import pytest

pytest.importorskip("pymcp2222")

from pymcp2222.exceptions import DeviceError
from pymcp2222.spi import SpiCs

from heatpump.sensors.config import ChannelConfig, DeviceConfig
from heatpump.sensors.devices import make_device
from heatpump.sensors.devices import max31865_mcp2222 as driver


class FakeBoard:
    """Enough of a MAX31865 to be driven in one-shot mode."""

    def __init__(self, resistance=110.0, ref_resistor=430.0):
        self.resistance, self.ref_resistor = resistance, ref_resistor
        self.fault = 0  # fault status the next conversion will report
        self.reg = [0, 0, 0, 0xFF, 0xFF, 0, 0, 0]
        self.config_writes = []

    def exchange(self, data):
        address, payload = data[0], data[1:]
        if address & 0x80:
            assert address == 0x80 and len(payload) == 1, "only the config register is written"
            value = payload[0]
            self.config_writes.append(value)
            if value & driver.CONFIG_FAULT_CLEAR:
                assert not value & 0x2C, "1-shot and fault-detection bits must be 0 when clearing"
                self.reg[7] = 0
            if value & driver.CONFIG_1SHOT:
                assert value & driver.CONFIG_BIAS, "conversion started with the bias off"
                self.reg[7] |= self.fault
                rtd = round(self.resistance / self.ref_resistor * 32768) << 1 | bool(self.reg[7])
                self.reg[1], self.reg[2] = rtd >> 8, rtd & 0xFF
            self.reg[0] = value & 0xD1  # the 1-shot and fault-clear bits clear themselves
            return bytes(len(data))
        return bytes([0] + [self.reg[(address + i) % 8] for i in range(len(payload))])


class FakeBridge:
    boards: ClassVar[dict] = {}  # SpiCs -> FakeBoard; a CS with no board reads as 0s
    instances: ClassVar[list] = []

    def __init__(self, serial=None):
        self.serial, self.is_open, self.pins, self.cs = serial, False, {}, None
        self.io = self.spi = self  # the driver uses bridge.io.set_config and bridge.spi.*
        FakeBridge.instances.append(self)

    def open(self):
        self.is_open = True

    def close(self):
        self.is_open = False
        raise DeviceError("Error re-attaching kernel driver")  # as the real library does

    def set_config(self, pin, pin_config):
        self.pins[pin] = pin_config

    def configure(self, params):
        self.cs = params.cs

    def exchange(self, data):
        assert self.is_open
        board = self.boards.get(self.cs)
        return board.exchange(list(data)) if board else bytes(len(data))


@pytest.fixture(autouse=True)
def boards(monkeypatch):
    boards = {SpiCs.CS0: FakeBoard(110.0), SpiCs.CS1: FakeBoard(100.0)}
    monkeypatch.setattr(driver, "MCP2222Device", FakeBridge)
    monkeypatch.setattr(FakeBridge, "boards", boards)
    monkeypatch.setattr(FakeBridge, "instances", [])
    monkeypatch.setattr(driver.time, "sleep", lambda seconds: None)
    return boards


def device(channels, **options):
    config = DeviceConfig("rtd", "max31865_mcp2222", period=1, channels=channels, options=options)
    return make_device(config)


def chan(name, cs=None, transform=None, **options):
    if cs is not None:
        options["cs"] = cs
    return ChannelConfig(name, transform=transform, options=options)


def test_temperature_formula():
    # Standard PT100 table values (IEC 60751)
    assert driver.rtd_degrees_f(100.0, 100.0) == pytest.approx(32.0, abs=0.01)
    assert driver.rtd_degrees_f(138.5055, 100.0) == pytest.approx(212.0, abs=0.01)
    assert driver.rtd_degrees_f(1385.055, 1000.0) == pytest.approx(212.0, abs=0.01)
    assert driver.rtd_degrees_f(92.16, 100.0) == pytest.approx(-4.0, abs=0.1)  # -20 C


def test_reads_both_boards():
    dev = device([chan("supply", 0), chan("return", 1)])
    dev.open()
    bridge = FakeBridge.instances[0]
    assert set(bridge.pins) == {4, 2}  # CS0 is GP4, CS1 is GP2
    assert all(pin.idle_state for pin in bridge.pins.values())
    values = dev.read()
    # The ADC step is about 0.06 F
    assert values["supply"] == pytest.approx(driver.rtd_degrees_f(110.0, 100.0), abs=0.05)
    assert values["return"] == pytest.approx(32.0, abs=0.05)
    # Set-up, clear faults with bias on, start the conversion, bias off
    assert FakeBridge.boards[SpiCs.CS0].config_writes == [0x00, 0x82, 0xA0, 0x00]
    dev.close()  # the library's error on close is swallowed
    assert not bridge.is_open


def test_board_settings(boards):
    boards[SpiCs.CS2] = FakeBoard(1100.0, ref_resistor=4300.0)
    settings = {"rtd_nominal": 1000, "ref_resistor": 4300, "wires": 3, "filter_hz": 50}
    dev = device([chan("pt1000", 2, **settings)], serial_number=12345)
    dev.open()
    assert FakeBridge.instances[0].serial == "12345"
    assert dev.read()["pt1000"] == pytest.approx(driver.rtd_degrees_f(110.0, 100.0), abs=0.05)
    assert boards[SpiCs.CS2].config_writes == [0x11, 0x93, 0xB1, 0x11]


def test_fault_fails_only_that_channel(boards, capsys):
    dev = device([chan("supply", 0), chan("return", 1)])
    dev.open()
    boards[SpiCs.CS1].fault = 0x80
    assert dev.read() == {"supply": pytest.approx(78.0, abs=0.5), "return": None}
    dev.read()
    assert capsys.readouterr().out.count("return: fault: RTD above high threshold") == 1
    boards[SpiCs.CS1].fault = 0  # faults are cleared before each conversion
    assert dev.read()["return"] == pytest.approx(32.0, abs=0.05)
    assert "return: recovered" in capsys.readouterr().out


def test_missing_board_gives_a_failed_reading(capsys):
    dev = device([chan("supply", 0), chan("absent", 3)])
    dev.open()
    values = dev.read()
    assert values["absent"] is None and values["supply"] is not None
    assert "absent: no answer from the board" in capsys.readouterr().out


def test_bridge_errors_reach_the_framework(monkeypatch):
    dev = device([chan("supply", 0)])
    dev.open()
    monkeypatch.setattr(FakeBridge, "exchange", lambda self, data: bytes(1))
    with pytest.raises(OSError, match="returned 1 bytes"):
        dev.read()


def test_computed_channel_needs_no_cs():
    dev = device([chan("supply", 0), chan("return", 1), chan("delta", transform="supply - return")])
    dev.open()
    assert set(dev.read()) == {"supply", "return"}  # the framework computes delta


@pytest.mark.parametrize("channels, message", [
    ([chan("a", 0), chan("b", 0)], "cs 0 is already used by 'a'"),
    ([chan("a", 4)], "cs must be 0, 1, 2 or 3"),
    ([chan("a", "CS0")], "cs must be 0, 1, 2 or 3"),
    ([chan("a")], "needs a 'cs' or a 'transform'"),
    ([chan("a", 0, wires=5)], "wires"),
    ([chan("a", 0, filter_hz=55)], "filter_hz"),
    ([chan("a", 0, ref_resistor=0)], "greater than 0"),
])
def test_config_mistakes_are_rejected(channels, message):
    with pytest.raises(ValueError, match=message):
        device(channels)
