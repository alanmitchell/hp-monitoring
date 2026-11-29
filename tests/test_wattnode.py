"""WattNode driver and the Modbus frame code, tested against a simulated meter."""

import struct
from typing import ClassVar

import pytest

pytest.importorskip("serial")

from heatpump.sensors import modbus
from heatpump.sensors.config import ChannelConfig, DeviceConfig
from heatpump.sensors.devices import make_device, wattnode


def float_words(value):
    """The two registers of a float as the meter sends them: low word first."""
    high, low = struct.unpack(">HH", struct.pack(">f", value))
    return [low, high]


class FakeMeter:
    """Stands in for serial.Serial: a WattNode at Modbus address 1."""

    floats: ClassVar[dict] = {1001: 12.5, 1009: 1500.0, 1027: 241.5, 1141: 0.875, 1163: 7.25}
    settings: ClassVar[dict] = {1603: 5, 1617: -1000 & 0xFFFF, 1619: 120}
    corrupt = False  # True = damage the CRC of every reply
    cut_short = 0  # send only this many bytes of each reply (0 = all)
    instances: ClassVar[list] = []

    def __init__(self, port, **kwargs):
        self.port, self.kwargs, self.requests, self.pending, self.closed = port, kwargs, [], b"", False
        self.registers = dict(self.settings)
        for number, value in self.floats.items():
            self.registers[number], self.registers[number + 1] = float_words(value)
        FakeMeter.instances.append(self)

    def reset_input_buffer(self):
        self.pending = b""

    def flush(self):
        pass

    def write(self, frame):
        assert modbus.crc_ok(frame)
        address, function, register, value = struct.unpack(">BBHH", frame[:6])
        self.requests.append((function, register + 1, value))  # manual register numbers
        if address != 1:
            return  # not this meter: stay silent
        if function == 3:
            numbers = range(register + 1, register + 1 + value)
            if any(1035 <= n <= 1100 or n > 1800 for n in numbers):
                reply = bytes([1, 0x83, 2])  # illegal data address
            else:
                data = b"".join(struct.pack(">H", self.registers.get(n, 0)) for n in numbers)
                reply = bytes([1, 3, len(data)]) + data
        else:
            self.registers[register + 1] = value
            reply = frame[:-2]
        reply = modbus.add_crc(reply)
        if self.corrupt:
            reply = reply[:-1] + bytes([reply[-1] ^ 0xFF])
        self.pending = reply[: self.cut_short] if self.cut_short else reply

    def read(self, n):
        out, self.pending = self.pending[:n], self.pending[n:]
        return out

    def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def fake_meter(monkeypatch):
    monkeypatch.setattr(modbus, "Serial", FakeMeter)
    monkeypatch.setattr(FakeMeter, "instances", [])


def device(channels, **options):
    options.setdefault("port", "/dev/fake")
    return make_device(DeviceConfig("wn", "wattnode", period=1, channels=channels, options=options))


def chan(name, register=None, transform=None):
    return ChannelConfig(name, transform=transform, options={"register": register} if register else {})


def test_crc_and_request_frames():
    # A well-known example: read 10 registers from address 0 of device 1
    assert modbus.read_request(1, 0, 10) == bytes.fromhex("01030000000AC5CD")
    assert modbus.crc_ok(bytes.fromhex("01030000000AC5CD"))
    assert not modbus.crc_ok(bytes.fromhex("01030000000AC5CC"))
    assert modbus.write_request(1, 1616, -1000)[:6] == bytes.fromhex("01060650FC18")


def test_float_is_low_word_first():
    assert modbus.float32(*float_words(241.5)) == 241.5
    assert modbus.float32(0x0000, 0x3F80) == 1.0
    assert modbus.int16(0xFC18) == -1000


def test_register_numbers_match_the_manual():
    r = wattnode.FLOAT_REGISTERS
    assert (r["EnergySum"], r["PowerSum"], r["VoltAB"], r["Freq"]) == (1001, 1009, 1027, 1033)
    assert (r["EnergyA"], r["PowerFactorAvg"], r["PowerFactorA"]) == (1101, 1139, 1141)
    assert (r["PowerReacSum"], r["CurrentA"], r["Demand"], r["DemandC"]) == (1147, 1163, 1169, 1181)


def test_reads_one_block_per_register_table():
    dev = device([chan("hp_power", "PowerSum"), chan("hp_volts", "voltab"),
                  chan("hp_pf", "PowerFactorA"), chan("hp_amps", "CurrentA"),
                  chan("hp_kwh", "EnergySum")])
    dev.open()
    assert dev.read() == {"hp_power": 1500.0, "hp_volts": 241.5, "hp_pf": 0.875,
                          "hp_amps": 7.25, "hp_kwh": 12.5}
    port = FakeMeter.instances[0]
    assert port.port == "/dev/fake"
    assert port.kwargs["baudrate"] == 9600 and port.kwargs["parity"] == "N"
    # EnergySum..VoltAB is 1001-1028; PowerFactorA..CurrentA is 1141-1164
    assert port.requests == [(3, 1001, 28), (3, 1141, 24)]
    dev.close()
    assert port.closed


def test_single_register_and_port_settings():
    dev = device([chan("hp_power", "PowerSum")], baud=19200, parity="e", address=1)
    dev.open()
    assert dev.read() == {"hp_power": 1500.0}
    port = FakeMeter.instances[0]
    assert port.requests == [(3, 1009, 2)]
    assert port.kwargs["baudrate"] == 19200 and port.kwargs["parity"] == "E"


def test_configure_writes_only_what_differs():
    dev = device([chan("hp_power", "PowerSum")],
                 configure={"CtAmps": 30, "PhaseOffset": 120, "PhaseAdjustC": -1000})
    dev.open()
    port = FakeMeter.instances[0]
    assert port.requests == [(3, 1603, 1), (6, 1603, 30), (3, 1619, 1), (3, 1617, 1)]
    assert port.registers[1603] == 30


def test_configure_is_not_repeated_when_values_match(monkeypatch):
    monkeypatch.setattr(FakeMeter, "settings", {1603: 30, 1619: 180})
    dev = device([chan("hp_power", "PowerSum")], configure={"CtAmps": 30, "PhaseOffset": 180})
    dev.open()
    assert FakeMeter.instances[0].requests == [(3, 1603, 1), (3, 1619, 1)]


def test_no_reply_is_an_error():
    dev = device([chan("hp_power", "PowerSum")], address=2)
    dev.open()
    with pytest.raises(OSError, match="no reply from Modbus address 2"):
        dev.read()


def test_bad_crc_and_short_reply_are_errors(monkeypatch):
    dev = device([chan("hp_power", "PowerSum")])
    dev.open()
    monkeypatch.setattr(FakeMeter, "corrupt", True)
    with pytest.raises(OSError, match="bad CRC"):
        dev.read()
    monkeypatch.setattr(FakeMeter, "corrupt", False)
    monkeypatch.setattr(FakeMeter, "cut_short", 7)
    with pytest.raises(OSError, match="stopped after 7 of 9"):
        dev.read()


def test_exception_reply_is_an_error():
    bus = modbus.ModbusMaster("/dev/fake")
    with pytest.raises(modbus.ModbusError, match="illegal data address"):
        bus.read_registers(1, 1049, 2)


def test_config_mistakes_are_rejected():
    with pytest.raises(ValueError, match="port"):
        make_device(DeviceConfig("wn", "wattnode", period=1, channels=[chan("p", "PowerSum")]))
    with pytest.raises(ValueError, match="'Watts' is not one of"):
        device([chan("p", "Watts")])
    with pytest.raises(ValueError, match="'register' or a 'transform'"):
        device([chan("p")])
    with pytest.raises(ValueError, match="'CtAmp' is not one of"):
        device([chan("p", "PowerSum")], configure={"CtAmp": 30})
    with pytest.raises(ValueError, match="whole number"):
        device([chan("p", "PowerSum")], configure={"CtAmps": 30.5})
    with pytest.raises(ValueError, match="parity"):
        device([chan("p", "PowerSum")], parity="O")


def test_channel_without_register_is_computed_by_a_transform():
    dev = device([chan("hp_power", "PowerSum"), chan("hp_kw", transform="hp_power / 1000")])
    dev.open()
    assert dev.read() == {"hp_power": 1500.0}
