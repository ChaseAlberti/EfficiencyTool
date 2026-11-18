"""
Instrument drivers for the efficiency bench, controlled through pyvisa.

Daq    Keysight 34970A / 34972A / DAQ970A / DAQ973A style data-acquisition unit.
       Scans voltage channels; currents are measured as the voltage across a
       shunt resistor (channel scale = 1 / R_shunt).
Eload  SCPI electronic load in constant-current mode. The SCPI strings live in
       Eload.COMMANDS so they can be adapted to other brands (Chroma, BK, ...).

SimDaq / SimEload are drop-in stand-ins that model a 12 V -> 3.3 V buck
converter, so the GUI can be exercised without hardware.
"""
from __future__ import annotations

import random
from dataclasses import dataclass

# The 34970A family returns +9.9E+37 for an overloaded channel.
OVERLOAD = 9.0e37


class InstrumentError(RuntimeError):
    pass


@dataclass
class DaqChannel:
    """One DAQ scan channel.

    channel  DAQ channel number, e.g. 101 = slot 1, channel 01.
    scale    Multiplier applied to the measured DC volts.
             1.0 for a direct voltage sense, 1 / R_shunt (ohms) for a current shunt.
    range    DCV range: "AUTO" or a fixed value such as "0.1", "1", "10", "100".
             Use a fixed 0.1 V range on shunt channels for best resolution and speed.
    """
    channel: int
    scale: float = 1.0
    range: str = "AUTO"


# ---------------------------------------------------------------------------
# Real hardware
# ---------------------------------------------------------------------------
class Daq:
    def __init__(self, rm, address: str, channels: dict[str, DaqChannel],
                 nplc: float = 1.0, timeout_ms: int = 10000):
        if len({c.channel for c in channels.values()}) != len(channels):
            raise InstrumentError("Each DAQ quantity needs its own channel number")
        self.channels = channels
        self.inst = rm.open_resource(address)
        self.inst.timeout = timeout_ms
        self.inst.read_termination = "\n"
        self.inst.write_termination = "\n"
        self.idn = self.inst.query("*IDN?").strip()
        self.inst.write("*CLS")
        self.inst.write("*RST")
        self.inst.query("*OPC?")
        self._configure(nplc)

    def _configure(self, nplc: float):
        for ch in self.channels.values():
            # CONF also redefines the scan list, so ROUT:SCAN is sent last.
            self.inst.write(f"CONF:VOLT:DC {ch.range},DEF,(@{ch.channel})")
            self.inst.write(f"VOLT:DC:NPLC {nplc},(@{ch.channel})")
        # The DAQ returns scan readings in ascending channel order.
        self._order = sorted(self.channels, key=lambda n: self.channels[n].channel)
        scan = ",".join(str(self.channels[n].channel) for n in self._order)
        self.inst.write(f"ROUT:SCAN (@{scan})")
        self._check_error()

    def _check_error(self):
        err = self.inst.query("SYST:ERR?").strip()
        if not err.startswith(("+0", "0")):
            raise InstrumentError(f"DAQ error: {err}")

    def read(self) -> dict[str, float]:
        """Run one scan; return scaled values keyed by quantity name."""
        raw = [float(v) for v in self.inst.query("READ?").strip().split(",")]
        if len(raw) != len(self._order):
            raise InstrumentError(f"DAQ returned {len(raw)} readings, expected {len(self._order)}")
        out = {}
        for name, value in zip(self._order, raw):
            if abs(value) > OVERLOAD:
                raise InstrumentError(f"DAQ channel {self.channels[name].channel} ({name}) overloaded")
            out[name] = value * self.channels[name].scale
        return out

    def close(self):
        self.inst.close()


class Eload:
    # Defaults suit Keysight/Agilent N3300 and similar SCPI loads.
    # Chroma 63600 example: mode_cc="MODE CCH", set_current="CURR:STAT:L1 {:.4f}",
    #                       input_on="LOAD ON", input_off="LOAD OFF"
    COMMANDS = {
        "select_channel": "CHAN {}",
        "mode_cc": "FUNC CURR",
        "set_current": "CURR {:.4f}",
        "input_on": "INP ON",
        "input_off": "INP OFF",
        "meas_volt": "MEAS:VOLT?",
        "meas_curr": "MEAS:CURR?",
    }

    def __init__(self, rm, address: str, channel: int | None = None,
                 commands: dict[str, str] | None = None, timeout_ms: int = 5000):
        self.cmd = {**self.COMMANDS, **(commands or {})}
        self.inst = rm.open_resource(address)
        self.inst.timeout = timeout_ms
        self.inst.read_termination = "\n"
        self.inst.write_termination = "\n"
        self.idn = self.inst.query("*IDN?").strip()
        self.inst.write("*CLS")
        if channel:
            self.inst.write(self.cmd["select_channel"].format(channel))
        self.off()
        self.inst.write(self.cmd["mode_cc"])
        self.set_current(0.0)

    def set_current(self, amps: float):
        self.inst.write(self.cmd["set_current"].format(amps))

    def on(self):
        self.inst.write(self.cmd["input_on"])

    def off(self):
        self.inst.write(self.cmd["input_off"])

    def measure_voltage(self) -> float:
        return float(self.inst.query(self.cmd["meas_volt"]))

    def measure_current(self) -> float:
        return float(self.inst.query(self.cmd["meas_curr"]))

    def close(self):
        try:
            self.set_current(0.0)
            self.off()
        finally:
            self.inst.close()


# ---------------------------------------------------------------------------
# Simulation
# ---------------------------------------------------------------------------
class SimConverter:
    """12 V -> 3.3 V buck: fixed + switching + conduction losses, ~94 % peak."""

    def __init__(self, vin: float = 12.0, vout: float = 3.3):
        self.vin_nom, self.vout_nom = vin, vout
        self.iload = 0.0

    def state(self):
        i = self.iload
        vout = self.vout_nom - 0.004 * i
        pout = vout * i
        loss = 0.08 + 0.04 * pout + 0.012 * i * i
        vin = self.vin_nom - 0.01 * (pout + loss) / self.vin_nom
        return vin, (pout + loss) / vin, vout, i


class SimDaq:
    def __init__(self, converter: SimConverter, channels: dict[str, DaqChannel], **_):
        self.conv, self.channels = converter, channels
        self.idn = "SIMULATED,DAQ970A,0,0"

    def read(self) -> dict[str, float]:
        vin, iin, vout, iout = self.conv.state()
        values = {"vin": vin, "iin": iin, "vout": vout, "iout": iout}
        return {n: values[n] * (1 + random.gauss(0, 1e-4)) for n in self.channels}

    def close(self):
        pass


class SimEload:
    def __init__(self, converter: SimConverter, **_):
        self.conv = converter
        self.idn = "SIMULATED,ELOAD,0,0"
        self._iset, self._on = 0.0, False

    def set_current(self, amps: float):
        self._iset = amps
        self.conv.iload = amps if self._on else 0.0

    def on(self):
        self._on = True
        self.set_current(self._iset)

    def off(self):
        self._on = False
        self.set_current(self._iset)

    def measure_voltage(self) -> float:
        return self.conv.state()[2]

    def measure_current(self) -> float:
        return self.conv.iload * (1 + random.gauss(0, 5e-4))

    def close(self):
        self.off()


# ---------------------------------------------------------------------------
# Bench factory
# ---------------------------------------------------------------------------
def list_resources() -> list[str]:
    import pyvisa
    rm = pyvisa.ResourceManager()
    try:
        return list(rm.list_resources())
    finally:
        rm.close()


class Bench:
    """Opens the DAQ and eload together; use as a context manager."""

    def __init__(self, daq_address: str, eload_address: str,
                 channels: dict[str, DaqChannel], eload_channel: int | None = None,
                 nplc: float = 1.0, simulate: bool = False):
        self.rm = None
        self.daq = self.eload = None
        try:
            if simulate:
                conv = SimConverter()
                self.daq = SimDaq(conv, channels)
                self.eload = SimEload(conv)
            else:
                import pyvisa
                self.rm = pyvisa.ResourceManager()
                self.daq = Daq(self.rm, daq_address, channels, nplc=nplc)
                self.eload = Eload(self.rm, eload_address, channel=eload_channel)
        except Exception:
            self.close()
            raise

    def close(self):
        # Eload first so the DUT is unloaded even if the DAQ close fails.
        for inst in (self.eload, self.daq):
            if inst is not None:
                try:
                    inst.close()
                except Exception:
                    pass
        if self.rm is not None:
            self.rm.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
