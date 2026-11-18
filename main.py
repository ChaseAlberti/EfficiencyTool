"""
Efficiency measurement GUI (PySide6 + pyqtgraph).

Controls the eload load range (start/stop/points, linear or log spacing),
reads Vin/Iin/Vout/Iout from the DAQ, and plots efficiency and loss live.
Tick "Simulate" to try it without hardware.

    pip install -r requirements.txt
    python main.py
"""
import sys

from PySide6 import QtCore, QtWidgets
import pyqtgraph as pg

from instruments import Bench, DaqChannel, list_resources
from measure import CSV_HEADERS, Point, SweepAborted, SweepConfig, run_sweep, save_csv


class SweepWorker(QtCore.QThread):
    status = QtCore.Signal(str)
    point = QtCore.Signal(object)
    failed = QtCore.Signal(str)

    def __init__(self, bench_kwargs: dict, cfg: SweepConfig):
        super().__init__()
        self.bench_kwargs, self.cfg = bench_kwargs, cfg
        self._abort = False

    def abort(self):
        self._abort = True

    def run(self):
        try:
            self.status.emit("Connecting...")
            with Bench(**self.bench_kwargs) as bench:
                self.status.emit(f"DAQ: {bench.daq.idn}   |   Eload: {bench.eload.idn}")
                run_sweep(bench.daq, bench.eload, self.cfg,
                          on_point=self.point.emit, should_abort=lambda: self._abort)
            self.status.emit("Sweep complete")
        except SweepAborted as exc:
            self.status.emit(f"Sweep stopped: {exc}")
        except Exception as exc:
            self.status.emit("Error")
            self.failed.emit(f"{type(exc).__name__}: {exc}")


def dspin(value, lo, hi, decimals=3, suffix="", step=0.1):
    s = QtWidgets.QDoubleSpinBox()
    s.setRange(lo, hi)
    s.setDecimals(decimals)
    s.setSingleStep(step)
    s.setSuffix(suffix)
    s.setValue(value)
    return s


def ispin(value, lo, hi):
    s = QtWidgets.QSpinBox()
    s.setRange(lo, hi)
    s.setValue(value)
    return s


class MainWindow(QtWidgets.QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Efficiency Measurement")
        self.settings = QtCore.QSettings("EfficiencyBench", "Efficiency")
        self.worker: SweepWorker | None = None
        self.points: list[Point] = []
        self.meta: dict[str, str] = {}

        left = QtWidgets.QVBoxLayout()
        left.addWidget(self._build_instrument_group())
        left.addWidget(self._build_channel_group())
        left.addWidget(self._build_range_group())

        self.run_btn = QtWidgets.QPushButton("Start sweep")
        self.run_btn.setMinimumHeight(36)
        self.run_btn.clicked.connect(self.toggle_sweep)
        self.save_btn = QtWidgets.QPushButton("Save CSV...")
        self.save_btn.setEnabled(False)
        self.save_btn.clicked.connect(self.save)
        btns = QtWidgets.QHBoxLayout()
        btns.addWidget(self.run_btn, 2)
        btns.addWidget(self.save_btn, 1)
        left.addLayout(btns)
        left.addStretch()

        left_w = QtWidgets.QWidget()
        left_w.setLayout(left)
        left_w.setFixedWidth(360)

        splitter = QtWidgets.QSplitter(QtCore.Qt.Vertical)
        splitter.addWidget(self._build_plots())
        self.table = QtWidgets.QTableWidget(0, len(CSV_HEADERS))
        self.table.setHorizontalHeaderLabels(CSV_HEADERS)
        self.table.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.Stretch)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        splitter.addWidget(self.table)
        splitter.setSizes([500, 220])

        root = QtWidgets.QHBoxLayout()
        root.addWidget(left_w)
        root.addWidget(splitter, 1)
        central = QtWidgets.QWidget()
        central.setLayout(root)
        self.setCentralWidget(central)
        self.statusBar().showMessage("Ready")

        self._load_settings()
        self._update_preview()
        self._update_iout_source()
        self.refresh_resources()

    # ----- UI construction ------------------------------------------------
    def _build_instrument_group(self):
        g = QtWidgets.QGroupBox("Instruments")
        self.daq_addr = QtWidgets.QComboBox(editable=True)
        self.eload_addr = QtWidgets.QComboBox(editable=True)
        self.eload_chan = ispin(0, 0, 16)
        self.eload_chan.setSpecialValueText("none")
        self.eload_chan.setToolTip("Eload channel for multi-channel mainframes (none = single channel)")
        self.simulate = QtWidgets.QCheckBox("Simulate (no hardware)")
        refresh = QtWidgets.QPushButton("Refresh")
        refresh.clicked.connect(self.refresh_resources)
        f = QtWidgets.QFormLayout(g)
        f.addRow("DAQ", self.daq_addr)
        f.addRow("Eload", self.eload_addr)
        f.addRow("Eload channel", self.eload_chan)
        row = QtWidgets.QHBoxLayout()
        row.addWidget(self.simulate)
        row.addStretch()
        row.addWidget(refresh)
        f.addRow(row)
        return g

    def _build_channel_group(self):
        g = QtWidgets.QGroupBox("DAQ channels")
        self.ch = {n: ispin(v, 101, 399) for n, v in
                   (("vin", 101), ("vout", 102), ("iin", 103), ("iout", 104))}
        self.shunt_in = dspin(10.0, 0.001, 100000, 3, " mΩ", 1.0)
        self.shunt_out = dspin(10.0, 0.001, 100000, 3, " mΩ", 1.0)
        self.shunt_range = QtWidgets.QComboBox()
        self.shunt_range.addItems(["0.1", "1", "AUTO"])
        self.shunt_range.setToolTip("DCV range on the shunt channels (V)")
        self.iout_src = QtWidgets.QComboBox()
        self.iout_src.addItem("DAQ shunt", "daq")
        self.iout_src.addItem("Eload readback", "eload")
        self.iout_src.currentIndexChanged.connect(self._update_iout_source)
        self.nplc = QtWidgets.QComboBox()
        self.nplc.addItems(["0.2", "1", "2", "10", "20", "100"])
        self.nplc.setCurrentText("1")

        grid = QtWidgets.QGridLayout(g)
        grid.addWidget(QtWidgets.QLabel("Vin"), 0, 0)
        grid.addWidget(self.ch["vin"], 0, 1)
        grid.addWidget(QtWidgets.QLabel("Vout"), 1, 0)
        grid.addWidget(self.ch["vout"], 1, 1)
        grid.addWidget(QtWidgets.QLabel("Iin"), 2, 0)
        grid.addWidget(self.ch["iin"], 2, 1)
        grid.addWidget(self.shunt_in, 2, 2)
        grid.addWidget(QtWidgets.QLabel("Iout"), 3, 0)
        grid.addWidget(self.ch["iout"], 3, 1)
        grid.addWidget(self.shunt_out, 3, 2)
        grid.addWidget(QtWidgets.QLabel("Iout from"), 4, 0)
        grid.addWidget(self.iout_src, 4, 1, 1, 2)
        grid.addWidget(QtWidgets.QLabel("Shunt range"), 5, 0)
        grid.addWidget(self.shunt_range, 5, 1)
        grid.addWidget(QtWidgets.QLabel("NPLC"), 6, 0)
        grid.addWidget(self.nplc, 6, 1)
        return g

    def _build_range_group(self):
        g = QtWidgets.QGroupBox("Load range")
        self.start = dspin(0.05, 0, 1000, 4, " A", 0.1)
        self.stop = dspin(5.0, 0, 1000, 4, " A", 0.1)
        self.npoints = ispin(21, 1, 10000)
        self.spacing = QtWidgets.QComboBox()
        self.spacing.addItem("Linear", "linear")
        self.spacing.addItem("Log", "log")
        self.settle = dspin(0.5, 0, 600, 2, " s", 0.1)
        self.averages = ispin(3, 1, 1000)
        self.vout_min = dspin(0.0, 0, 1000, 3, " V", 0.1)
        self.vout_min.setSpecialValueText("off")
        self.vout_min.setToolTip("Abort the sweep if Vout drops below this (DUT in current limit / UVLO)")
        self.preview = QtWidgets.QLabel()
        self.preview.setWordWrap(True)
        self.preview.setStyleSheet("color: gray")
        for w in (self.start, self.stop, self.npoints, self.settle, self.averages):
            w.valueChanged.connect(self._update_preview)
        self.spacing.currentIndexChanged.connect(self._update_preview)

        f = QtWidgets.QFormLayout(g)
        f.addRow("Start", self.start)
        f.addRow("Stop", self.stop)
        f.addRow("Points", self.npoints)
        f.addRow("Spacing", self.spacing)
        f.addRow("Settle time", self.settle)
        f.addRow("Averages", self.averages)
        f.addRow("Vout min", self.vout_min)
        f.addRow(self.preview)
        return g

    def _build_plots(self):
        pg.setConfigOptions(antialias=True)
        w = pg.GraphicsLayoutWidget()
        w.setBackground("w")
        self.eff_plot = w.addPlot(row=0, col=0)
        self.eff_plot.setLabel("left", "Efficiency", "%")
        self.eff_plot.showGrid(x=True, y=True, alpha=0.3)
        self.eff_curve = self.eff_plot.plot(pen=pg.mkPen("#1f77b4", width=2), symbol="o",
                                            symbolSize=6, symbolBrush="#1f77b4")
        self.loss_plot = w.addPlot(row=1, col=0)
        self.loss_plot.setLabel("left", "Power loss", "W")
        self.loss_plot.setLabel("bottom", "Output current", "A")
        self.loss_plot.showGrid(x=True, y=True, alpha=0.3)
        self.loss_plot.setXLink(self.eff_plot)
        self.loss_curve = self.loss_plot.plot(pen=pg.mkPen("#d62728", width=2), symbol="o",
                                              symbolSize=6, symbolBrush="#d62728")
        return w

    # ----- Helpers --------------------------------------------------------
    def _sweep_config(self) -> SweepConfig:
        return SweepConfig(
            start=self.start.value(), stop=self.stop.value(), points=self.npoints.value(),
            spacing=self.spacing.currentData(), settle_s=self.settle.value(),
            averages=self.averages.value(), vout_min=self.vout_min.value(),
            iout_source=self.iout_src.currentData())

    def _bench_kwargs(self) -> dict:
        rng = self.shunt_range.currentText()
        channels = {
            "vin": DaqChannel(self.ch["vin"].value()),
            "vout": DaqChannel(self.ch["vout"].value()),
            "iin": DaqChannel(self.ch["iin"].value(), 1000.0 / self.shunt_in.value(), rng),
        }
        if self.iout_src.currentData() == "daq":
            channels["iout"] = DaqChannel(self.ch["iout"].value(), 1000.0 / self.shunt_out.value(), rng)
        return dict(daq_address=self.daq_addr.currentText().strip(),
                    eload_address=self.eload_addr.currentText().strip(),
                    channels=channels, eload_channel=self.eload_chan.value() or None,
                    nplc=float(self.nplc.currentText()), simulate=self.simulate.isChecked())

    def _update_preview(self):
        try:
            sp = self._sweep_config().setpoints()
        except ValueError as exc:
            self.preview.setText(str(exc))
            return
        if self.spacing.currentData() == "linear" and len(sp) > 1:
            step = f"step {sp[1] - sp[0]:.4g} A"
        elif len(sp) > 1:
            step = f"ratio {sp[1] / sp[0]:.4g}x"
        else:
            step = "single point"
        est = len(sp) * (self.settle.value() + 0.1 * self.averages.value())
        self.preview.setText(f"{len(sp)} points, {step}, ~{est:.0f} s")

    def _update_iout_source(self):
        daq = self.iout_src.currentData() == "daq"
        self.ch["iout"].setEnabled(daq)
        self.shunt_out.setEnabled(daq)

    def _set_running(self, running: bool):
        self.run_btn.setText("Stop" if running else "Start sweep")
        for g in self.findChildren(QtWidgets.QGroupBox):
            g.setEnabled(not running)
        self.save_btn.setEnabled(not running and bool(self.points))

    def refresh_resources(self):
        if self.simulate.isChecked():
            return
        try:
            resources = list_resources()
        except Exception as exc:
            self.statusBar().showMessage(f"VISA not available: {exc}")
            return
        for combo in (self.daq_addr, self.eload_addr):
            current = combo.currentText()
            combo.clear()
            combo.addItems(resources)
            combo.setCurrentText(current)
        self.statusBar().showMessage(f"Found {len(resources)} VISA resource(s)")

    # ----- Actions --------------------------------------------------------
    def toggle_sweep(self):
        if self.worker and self.worker.isRunning():
            self.worker.abort()
            self.run_btn.setEnabled(False)
            self.statusBar().showMessage("Stopping...")
            return
        cfg = self._sweep_config()
        try:
            cfg.setpoints()
        except ValueError as exc:
            QtWidgets.QMessageBox.warning(self, "Load range", str(exc))
            return
        kwargs = self._bench_kwargs()
        if not kwargs["simulate"] and not (kwargs["daq_address"] and kwargs["eload_address"]):
            QtWidgets.QMessageBox.warning(self, "Instruments", "Enter DAQ and eload VISA addresses.")
            return
        self._save_settings()

        self.points.clear()
        self.table.setRowCount(0)
        self.eff_curve.setData([], [])
        self.loss_curve.setData([], [])
        self.meta = {
            "DAQ": "SIMULATED" if kwargs["simulate"] else kwargs["daq_address"],
            "Eload": "SIMULATED" if kwargs["simulate"] else kwargs["eload_address"],
            "Load range": f"{cfg.start} A to {cfg.stop} A, {cfg.points} pts, {cfg.spacing}",
            "Settle / averages": f"{cfg.settle_s} s / {cfg.averages}",
            "Iout source": cfg.iout_source,
            "Shunts (mOhm)": f"in {self.shunt_in.value()}, out {self.shunt_out.value()}",
        }

        self.worker = SweepWorker(kwargs, cfg)
        self.worker.status.connect(self.statusBar().showMessage)
        self.worker.point.connect(self.on_point)
        self.worker.failed.connect(lambda m: QtWidgets.QMessageBox.critical(self, "Instrument error", m))
        self.worker.finished.connect(self.on_finished)
        self._set_running(True)
        self.worker.start()

    def on_point(self, p: Point):
        self.points.append(p)
        xs = [q.iout for q in self.points]
        self.eff_curve.setData(xs, [q.eff for q in self.points])
        self.loss_curve.setData(xs, [q.loss for q in self.points])
        row = self.table.rowCount()
        self.table.insertRow(row)
        for col, v in enumerate((p.iset, p.vin, p.iin, p.vout, p.iout, p.pin, p.pout, p.loss, p.eff)):
            self.table.setItem(row, col, QtWidgets.QTableWidgetItem(f"{v:.5g}"))
        self.table.scrollToBottom()

    def on_finished(self):
        self.run_btn.setEnabled(True)
        self._set_running(False)

    def save(self):
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, "Save results", self.settings.value("last_csv", "efficiency.csv"), "CSV (*.csv)")
        if not path:
            return
        try:
            save_csv(path, self.points, self.meta)
        except OSError as exc:
            QtWidgets.QMessageBox.critical(self, "Save failed", str(exc))
            return
        self.settings.setValue("last_csv", path)
        self.statusBar().showMessage(f"Saved {len(self.points)} points to {path}")

    # ----- Persistence ----------------------------------------------------
    def _persisted(self):
        spins = {"start": self.start, "stop": self.stop, "points": self.npoints,
                 "settle": self.settle, "averages": self.averages, "vout_min": self.vout_min,
                 "shunt_in": self.shunt_in, "shunt_out": self.shunt_out,
                 "eload_chan": self.eload_chan,
                 **{f"ch_{n}": w for n, w in self.ch.items()}}
        combos = {"daq_addr": self.daq_addr, "eload_addr": self.eload_addr,
                  "nplc": self.nplc, "shunt_range": self.shunt_range}
        indexed = {"spacing": self.spacing, "iout_src": self.iout_src}
        return spins, combos, indexed

    def _save_settings(self):
        spins, combos, indexed = self._persisted()
        for k, w in spins.items():
            self.settings.setValue(k, w.value())
        for k, w in combos.items():
            self.settings.setValue(k, w.currentText())
        for k, w in indexed.items():
            self.settings.setValue(k, w.currentIndex())
        self.settings.setValue("simulate", self.simulate.isChecked())

    def _load_settings(self):
        spins, combos, indexed = self._persisted()
        s = self.settings
        for k, w in spins.items():
            if s.contains(k):
                cast = int if isinstance(w, QtWidgets.QSpinBox) else float
                w.setValue(cast(s.value(k)))
        for k, w in combos.items():
            if s.contains(k):
                w.setCurrentText(str(s.value(k)))
        for k, w in indexed.items():
            if s.contains(k):
                w.setCurrentIndex(int(s.value(k)))
        self.simulate.setChecked(str(s.value("simulate", "false")).lower() == "true")

    def closeEvent(self, event):
        if self.worker and self.worker.isRunning():
            self.worker.abort()
            self.worker.wait(10000)  # let the worker switch the load off
        self._save_settings()
        super().closeEvent(event)


if __name__ == "__main__":
    app = QtWidgets.QApplication(sys.argv)
    win = MainWindow()
    win.resize(1250, 780)
    win.show()
    sys.exit(app.exec())
