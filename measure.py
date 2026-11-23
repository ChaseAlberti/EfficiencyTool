"""
Efficiency sweep engine (no GUI code).

For every load setpoint: set the eload current, wait for the DUT to settle,
average N DAQ scans, then compute Pin, Pout, loss and efficiency.
Vin, Iin and Vout always come from the DAQ; Iout comes from a DAQ shunt
channel or from the eload's own current readback. If the DAQ also scans a
"temp" channel (thermocouple), its reading is stored with each point.
"""
from __future__ import annotations

import csv
import math
import time
from dataclasses import dataclass, asdict, fields
from datetime import datetime
from typing import Callable

import numpy as np


class SweepAborted(Exception):
    pass


@dataclass
class SweepConfig:
    start: float               # A
    stop: float                # A
    points: int
    spacing: str = "linear"    # "linear" or "log"
    settle_s: float = 0.5
    averages: int = 1
    vout_min: float = 0.0      # abort if Vout falls below this (0 disables)
    iout_source: str = "daq"   # "daq" or "eload"

    def setpoints(self) -> list[float]:
        if self.points < 1:
            raise ValueError("Points must be at least 1")
        if self.start < 0 or self.stop < 0:
            raise ValueError("Load currents must be positive")
        if self.points == 1:
            return [self.start]
        if self.spacing == "log":
            if self.start <= 0:
                raise ValueError("Log spacing needs a start current above 0 A")
            return list(np.geomspace(self.start, self.stop, self.points))
        return list(np.linspace(self.start, self.stop, self.points))


@dataclass
class Point:
    iset: float
    vin: float
    iin: float
    vout: float
    iout: float
    pin: float
    pout: float
    loss: float
    eff: float               # %
    temp: float = math.nan   # deg C; NaN when no thermocouple (or it was open)


CSV_HEADERS = ["Iset (A)", "Vin (V)", "Iin (A)", "Vout (V)", "Iout (A)",
               "Pin (W)", "Pout (W)", "Loss (W)", "Efficiency (%)", "Temp (°C)"]


def has_temperature(points: list[Point]) -> bool:
    return any(not math.isnan(p.temp) for p in points)


def measure_point(daq, eload, iset: float, cfg: SweepConfig) -> Point:
    acc = {"vin": 0.0, "iin": 0.0, "vout": 0.0, "iout": 0.0}
    temps = []
    for _ in range(cfg.averages):
        scan = daq.read()
        acc["vin"] += scan["vin"]
        acc["iin"] += scan["iin"]
        acc["vout"] += scan["vout"]
        acc["iout"] += scan["iout"] if cfg.iout_source == "daq" else eload.measure_current()
        if "temp" in scan and not math.isnan(scan["temp"]):
            temps.append(scan["temp"])
    vin, iin, vout, iout = (acc[k] / cfg.averages for k in ("vin", "iin", "vout", "iout"))
    pin, pout = vin * iin, vout * iout
    eff = 100.0 * pout / pin if pin > 0 else 0.0
    temp = sum(temps) / len(temps) if temps else math.nan
    return Point(iset, vin, iin, vout, iout, pin, pout, pin - pout, eff, temp)


def _sleep(seconds: float, should_abort: Callable[[], bool]):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if should_abort():
            raise SweepAborted("Stopped by user")
        time.sleep(min(0.05, max(0.0, end - time.monotonic())))


def run_sweep(daq, eload, cfg: SweepConfig,
              on_point: Callable[[Point], None] = lambda p: None,
              should_abort: Callable[[], bool] = lambda: False) -> list[Point]:
    """Step the load through cfg.setpoints(); the load is always left off."""
    setpoints = cfg.setpoints()
    results: list[Point] = []
    try:
        eload.set_current(setpoints[0])
        eload.on()
        for iset in setpoints:
            if should_abort():
                raise SweepAborted("Stopped by user")
            eload.set_current(iset)
            _sleep(cfg.settle_s, should_abort)
            p = measure_point(daq, eload, iset, cfg)
            results.append(p)
            on_point(p)
            if cfg.vout_min > 0 and p.vout < cfg.vout_min:
                raise SweepAborted(f"Vout {p.vout:.3f} V fell below {cfg.vout_min:.3f} V "
                                   f"at {iset:.3f} A")
    finally:
        eload.set_current(0.0)
        eload.off()
    return results


def save_csv(path: str, points: list[Point], meta: dict[str, str] | None = None):
    names = [fld.name for fld in fields(Point)]
    headers = list(CSV_HEADERS)
    if not has_temperature(points):
        names, headers = names[:-1], headers[:-1]
    # utf-8-sig so Excel shows the degree sign correctly.
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["# Efficiency measurement", datetime.now().isoformat(timespec="seconds")])
        for k, v in (meta or {}).items():
            w.writerow([f"# {k}", v])
        w.writerow(headers)
        for p in points:
            d = asdict(p)
            w.writerow(["" if math.isnan(d[n]) else f"{d[n]:.6g}" for n in names])
