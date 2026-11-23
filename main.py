"""
Efficiency measurement GUI (PySide6 + pyqtgraph).

Controls the eload load range (start/stop/points, linear or log spacing),
reads Vin/Iin/Vout/Iout from the DAQ, and plots efficiency and loss live.
Optionally records DUT temperature from a K-type thermocouple on a DAQ channel.
Every sweep is saved to the run history (runs/ folder), where previous runs
can be viewed again, renamed or deleted.
Tick "Simulate" to try it without hardware.

    pip install -r requirements.txt
    python main.py
"""
import math
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from PySide6 import QtCore, QtGui, QtWidgets
import pyqtgraph as pg

from history import Run, RunStore
from instruments import Bench, DaqChannel, list_resources
from measure import (CSV_HEADERS, Point, SweepAborted, SweepConfig, has_temperature,
                     run_sweep, save_csv)


class SweepWorker(QtCore.QThread):
    status = QtCore.Signal(str)
    point = QtCore.Signal(object)
    failed = QtCore.Signal(str)

    def __init__(self, bench_kwargs: dict, cfg: SweepConfig):
        super().__init__()
        self.bench_kwargs, self.cfg = bench_kwargs, cfg
        self.outcome = ""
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
            self.outcome = "Complete"
            self.status.emit("Sweep complete")
        except SweepAborted as exc:
            self.outcome = "Stopped"
            self.status.emit(f"Sweep stopped: {exc}")
        except Exception as exc:
            msg = f"{type(exc).__name__}: {exc}"
            self.outcome = f"Error: {msg}"
            self.status.emit("Error")
            self.failed.emit(msg)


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
        self.store = RunStore()
        self.worker: SweepWorker | None = None
        self._busy = False                 # True from Start until the sweep has finished
        self.points: list[Point] = []      # points currently on screen
        self.meta: dict[str, str] = {}     # setup details of the live sweep
        self.live_name = ""                # name of the sweep in progress
        self.current_run: Run | None = None
        self._runs: dict[str, Run] = {}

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
        self.png_btn = QtWidgets.QPushButton("Save PNG...")
        self.png_btn.setEnabled(False)
        self.png_btn.clicked.connect(self.save_png)
        self.run_btn.setSizePolicy(QtWidgets.QSizePolicy.Preferred, QtWidgets.QSizePolicy.Expanding)
        btns = QtWidgets.QGridLayout()
        btns.addWidget(self.run_btn, 0, 0, 2, 1)
        btns.addWidget(self.save_btn, 0, 1)
        btns.addWidget(self.png_btn, 1, 1)
        btns.setColumnStretch(0, 2)
        btns.setColumnStretch(1, 1)
        left.addLayout(btns)
        left.addWidget(self._build_history_group(), 1)

        left_w = QtWidgets.QWidget()
        left_w.setLayout(left)
        left_w.setFixedWidth(360)

        splitter = QtWidgets.QSplitter(QtCore.Qt.Vertical)
        self.plots = self._build_plots()
        splitter.addWidget(self.plots)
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

        self._show_temp(False)
        self._load_settings()
        self._update_preview()
        self.refresh_history()
        self.refresh_resources()

    # ----- UI construction ------------------------------------------------
    def _build_instrument_group(self):
        g = QtWidgets.QGroupBox("Instruments")
        self.daq_addr = QtWidgets.QComboBox(editable=True)
        self.eload_addr = QtWidgets.QComboBox(editable=True)
        self.simulate = QtWidgets.QCheckBox("Simulate (no hardware)")
        refresh = QtWidgets.QPushButton("Refresh")
        refresh.clicked.connect(self.refresh_resources)
        f = QtWidgets.QFormLayout(g)
        f.addRow("DAQ", self.daq_addr)
        f.addRow("Eload", self.eload_addr)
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

        self.temp_enable = QtWidgets.QCheckBox("Temp")
        self.temp_enable.setToolTip("Record and plot temperature from a K-type thermocouple on a DAQ channel")
        self.temp_ch = ispin(105, 101, 399)
        self.temp_enable.toggled.connect(self.temp_ch.setEnabled)
        self.temp_ch.setEnabled(False)
        tc_label = QtWidgets.QLabel("K-type thermocouple")
        tc_label.setStyleSheet("color: gray")
        grid.addWidget(self.temp_enable, 4, 0)
        grid.addWidget(self.temp_ch, 4, 1)
        grid.addWidget(tc_label, 4, 2)
        return g

    def _build_range_group(self):
        g = QtWidgets.QGroupBox("Load range")
        self.run_name = QtWidgets.QLineEdit()
        self.run_name.setPlaceholderText("Optional, defaults to date and time")
        self.start = dspin(0.05, 0, 1000, 4, " A", 0.1)
        self.stop = dspin(5.0, 0, 1000, 4, " A", 0.1)
        self.npoints = ispin(21, 1, 10000)
        self.spacing = QtWidgets.QComboBox()
        self.spacing.addItem("Linear", "linear")
        self.spacing.addItem("Log", "log")
        self.settle = dspin(0.5, 0, 600, 2, " s", 0.1)
        self.preview = QtWidgets.QLabel()
        self.preview.setWordWrap(True)
        self.preview.setStyleSheet("color: gray")
        for w in (self.start, self.stop, self.npoints, self.settle):
            w.valueChanged.connect(self._update_preview)
        self.spacing.currentIndexChanged.connect(self._update_preview)

        f = QtWidgets.QFormLayout(g)
        f.addRow("Run name", self.run_name)
        f.addRow("Start", self.start)
        f.addRow("Stop", self.stop)
        f.addRow("Points", self.npoints)
        f.addRow("Spacing", self.spacing)
        f.addRow("Settle time", self.settle)
        f.addRow(self.preview)
        return g

    def _build_history_group(self):
        self.history_group = QtWidgets.QGroupBox("Run history")
        self.history = QtWidgets.QListWidget()
        self.history.setAlternatingRowColors(True)
        self.history.setToolTip("Click a run to view it. Double-click to rename.")
        self.history.currentItemChanged.connect(self._on_history_selected)
        self.history.itemDoubleClicked.connect(lambda _: self.rename_run())
        QtGui.QShortcut(QtGui.QKeySequence.Delete, self.history, self.delete_run,
                        context=QtCore.Qt.WidgetShortcut)
        self.rename_btn = QtWidgets.QPushButton("Rename...")
        self.rename_btn.clicked.connect(self.rename_run)
        self.delete_btn = QtWidgets.QPushButton("Delete")
        self.delete_btn.clicked.connect(self.delete_run)
        self.folder_btn = QtWidgets.QPushButton("Open folder")
        self.folder_btn.setToolTip("Open the run history folder in File Explorer")
        self.folder_btn.clicked.connect(self.open_history_folder)

        v = QtWidgets.QVBoxLayout(self.history_group)
        v.addWidget(self.history)
        row = QtWidgets.QHBoxLayout()
        row.addWidget(self.rename_btn)
        row.addWidget(self.delete_btn)
        row.addWidget(self.folder_btn)
        v.addLayout(row)
        return self.history_group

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
        # Temperature plot: only added to the layout when the data has temperature.
        self.temp_plot = pg.PlotItem()
        self.temp_plot.setLabel("left", "Temperature", "°C")
        self.temp_plot.setLabel("bottom", "Output current", "A")
        self.temp_plot.showGrid(x=True, y=True, alpha=0.3)
        self.temp_plot.setXLink(self.eff_plot)
        self.temp_curve = self.temp_plot.plot(pen=pg.mkPen("#2ca02c", width=2), symbol="o",
                                              symbolSize=6, symbolBrush="#2ca02c")
        self._temp_shown = False
        return w

    def _show_temp(self, visible: bool):
        """Add or remove the temperature plot and table column."""
        self.table.setColumnHidden(len(CSV_HEADERS) - 1, not visible)
        if visible == self._temp_shown:
            return
        if visible:
            self.plots.addItem(self.temp_plot, row=2, col=0)
        else:
            self.plots.removeItem(self.temp_plot)
        # Only the bottom plot carries the "Output current" axis label.
        self.loss_plot.getAxis("bottom").showLabel(not visible)
        self._temp_shown = visible

    # ----- Helpers --------------------------------------------------------
    def _sweep_config(self) -> SweepConfig:
        return SweepConfig(
            start=self.start.value(), stop=self.stop.value(), points=self.npoints.value(),
            spacing=self.spacing.currentData(), settle_s=self.settle.value())

    def _bench_kwargs(self) -> dict:
        channels = {
            "vin": DaqChannel(self.ch["vin"].value()),
            "vout": DaqChannel(self.ch["vout"].value()),
            "iin": DaqChannel(self.ch["iin"].value(), 1000.0 / self.shunt_in.value()),
            "iout": DaqChannel(self.ch["iout"].value(), 1000.0 / self.shunt_out.value()),
        }
        if self.temp_enable.isChecked():
            channels["temp"] = DaqChannel(self.temp_ch.value(), tc_type="K")
        return dict(daq_address=self.daq_addr.currentText().strip(),
                    eload_address=self.eload_addr.currentText().strip(),
                    channels=channels, simulate=self.simulate.isChecked())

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
        est = len(sp) * (self.settle.value() + 0.1)
        self.preview.setText(f"{len(sp)} points, {step}, ~{est:.0f} s")

    def _running(self) -> bool:
        return self._busy

    def _set_running(self, running: bool):
        self._busy = running
        self.run_btn.setText("Stop" if running else "Start sweep")
        for g in self.findChildren(QtWidgets.QGroupBox):
            g.setEnabled(not running)
        self._update_buttons()

    def _update_buttons(self):
        idle = not self._running()
        self.save_btn.setEnabled(idle and bool(self.points))
        self.png_btn.setEnabled(idle and bool(self.points))
        selected = self.history.currentItem() is not None
        self.rename_btn.setEnabled(idle and selected)
        self.delete_btn.setEnabled(idle and selected)

    def _append_row(self, p: Point):
        row = self.table.rowCount()
        self.table.insertRow(row)
        values = (p.iset, p.vin, p.iin, p.vout, p.iout, p.pin, p.pout, p.loss, p.eff, p.temp)
        for col, v in enumerate(values):
            text = "" if math.isnan(v) else f"{v:.5g}"
            self.table.setItem(row, col, QtWidgets.QTableWidgetItem(text))

    def _plot_points(self):
        xs = [q.iout for q in self.points]
        self.eff_curve.setData(xs, [q.eff for q in self.points])
        self.loss_curve.setData(xs, [q.loss for q in self.points])
        # Skip points where the thermocouple read open.
        t = [(q.iout, q.temp) for q in self.points if not math.isnan(q.temp)]
        self.temp_curve.setData([a for a, _ in t], [b for _, b in t])

    def _set_title(self, title: str | None):
        if title:
            self.eff_plot.setTitle(title, color="#333", size="11pt")
        else:
            self.eff_plot.setTitle(None)

    def _clear_display(self):
        self.current_run = None
        self.points = []
        self.table.setRowCount(0)
        self._plot_points()
        self._show_temp(False)
        self._set_title(None)
        self._update_buttons()

    def _show_run(self, run: Run):
        self.current_run = run
        self.points = list(run.points)
        self.table.setRowCount(0)
        for p in self.points:
            self._append_row(p)
        self.table.scrollToTop()
        self._plot_points()
        self._show_temp(has_temperature(self.points))
        for plot in (self.eff_plot, self.loss_plot, self.temp_plot):
            plot.enableAutoRange()
        self._set_title(run.name)
        self._update_buttons()
        self.statusBar().showMessage(
            f"Showing \"{run.name}\" from {run.created_dt:%Y-%m-%d %H:%M} ({run.status})")

    def _display_name(self) -> str:
        return self.current_run.name if self.current_run else self.live_name

    def _export_meta(self) -> dict[str, str]:
        r = self.current_run
        if r is None:
            return {"Run": self.live_name, **self.meta}
        return {"Run": r.name, "Date": r.created.replace("T", " "), "Status": r.status, **r.meta}

    def _suggest_path(self, settings_key: str, ext: str) -> str:
        last = self.settings.value(settings_key, "")
        folder = Path(last).parent if last else Path.cwd()
        stem = re.sub(r'[\\/:*?"<>|]+', "_", self._display_name()).strip() or "efficiency"
        return str(folder / f"{stem}.{ext}")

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

    # ----- Run history ----------------------------------------------------
    def refresh_history(self, select_id: str | None = None):
        """Reload the list from disk. Selecting here does not redraw the plots."""
        self._runs = {r.id: r for r in self.store.list()}
        self.history.blockSignals(True)
        self.history.clear()
        for r in self._runs.values():
            short = r.status.split(":")[0]
            item = QtWidgets.QListWidgetItem(
                f"{r.name}\n    {r.created_dt:%Y-%m-%d %H:%M}  ·  {len(r.points)} pts  ·  {short}")
            item.setData(QtCore.Qt.UserRole, r.id)
            item.setToolTip("\n".join([f"Status: {r.status}"] + [f"{k}: {v}" for k, v in r.meta.items()]))
            self.history.addItem(item)
            if r.id == select_id:
                self.history.setCurrentItem(item)
        self.history.blockSignals(False)
        self.history_group.setTitle(f"Run history ({len(self._runs)})")
        self._update_buttons()

    def _selected_run(self) -> Run | None:
        item = self.history.currentItem()
        return self._runs.get(item.data(QtCore.Qt.UserRole)) if item else None

    def _on_history_selected(self, current, _previous):
        run = self._selected_run()
        if run is not None:
            self._show_run(run)
        self._update_buttons()

    def rename_run(self):
        run = self._selected_run()
        if run is None or self._running():
            return
        name, ok = QtWidgets.QInputDialog.getText(self, "Rename run", "Run name:", text=run.name)
        name = name.strip()
        if not ok or not name or name == run.name:
            return
        try:
            run = self.store.rename(run.id, name)
        except (OSError, ValueError) as exc:
            QtWidgets.QMessageBox.critical(self, "Rename failed", str(exc))
            return
        if self.current_run and self.current_run.id == run.id:
            self.current_run = run
            self._set_title(run.name)
        self.refresh_history(select_id=run.id)
        self.statusBar().showMessage(f"Renamed run to \"{run.name}\"")

    def delete_run(self):
        run = self._selected_run()
        if run is None or self._running():
            return
        answer = QtWidgets.QMessageBox.question(
            self, "Delete run",
            f"Delete \"{run.name}\" ({len(run.points)} points, {run.created_dt:%Y-%m-%d %H:%M})?\n\n"
            "This permanently removes it from the run history.",
            QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No, QtWidgets.QMessageBox.No)
        if answer != QtWidgets.QMessageBox.Yes:
            return
        try:
            self.store.delete(run.id)
        except OSError as exc:
            QtWidgets.QMessageBox.critical(self, "Delete failed", str(exc))
            return
        if self.current_run and self.current_run.id == run.id:
            self._clear_display()
        self.refresh_history()
        self.statusBar().showMessage(f"Deleted \"{run.name}\"")

    def open_history_folder(self):
        """Open the runs folder in File Explorer, highlighting the selected run's file."""
        folder = self.store.folder
        folder.mkdir(parents=True, exist_ok=True)
        run = self._selected_run()
        if sys.platform == "win32" and run is not None and self.store.path(run.id).exists():
            subprocess.Popen(f'explorer /select,"{self.store.path(run.id)}"')
        elif not QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(folder))):
            QtWidgets.QMessageBox.warning(self, "Open folder", f"Could not open {folder}")
            return
        self.statusBar().showMessage(f"Run history folder: {folder}")

    # ----- Actions --------------------------------------------------------
    def toggle_sweep(self):
        if self._running():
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
        used = [c.channel for c in kwargs["channels"].values()]
        if len(set(used)) != len(used):
            QtWidgets.QMessageBox.warning(self, "DAQ channels", "Each DAQ channel number must be different.")
            return
        self._save_settings()

        self.live_name = self.run_name.text().strip() or f"Run {datetime.now():%Y-%m-%d %H:%M:%S}"
        self.history.blockSignals(True)
        self.history.setCurrentItem(None)
        self.history.blockSignals(False)
        self._clear_display()
        self._show_temp("temp" in kwargs["channels"])
        self._set_title(self.live_name)
        for plot in (self.eff_plot, self.loss_plot, self.temp_plot):
            plot.enableAutoRange()
        self.meta = {
            "DAQ": "SIMULATED" if kwargs["simulate"] else kwargs["daq_address"],
            "Eload": "SIMULATED" if kwargs["simulate"] else kwargs["eload_address"],
            "Load range": f"{cfg.start} A to {cfg.stop} A, {cfg.points} pts, {cfg.spacing}",
            "Settle": f"{cfg.settle_s} s",
            "Shunts (mOhm)": f"in {self.shunt_in.value()}, out {self.shunt_out.value()}",
        }
        if "temp" in kwargs["channels"]:
            self.meta["Temperature"] = f"K-type thermocouple, ch {self.temp_ch.value()}"

        self.worker = SweepWorker(kwargs, cfg)
        self.worker.status.connect(self.statusBar().showMessage)
        self.worker.point.connect(self.on_point)
        self.worker.failed.connect(lambda m: QtWidgets.QMessageBox.critical(self, "Instrument error", m))
        self.worker.finished.connect(self.on_finished)
        self._set_running(True)
        self.worker.start()

    def on_point(self, p: Point):
        self.points.append(p)
        self._plot_points()
        self._append_row(p)
        self.table.scrollToBottom()

    def on_finished(self):
        self.run_btn.setEnabled(True)
        if self.points:
            try:
                run = self.store.add(self.live_name, self.worker.outcome, self.meta, self.points)
            except OSError as exc:
                QtWidgets.QMessageBox.warning(self, "Run history", f"Could not save the run: {exc}")
            else:
                self.current_run = run
                self.refresh_history(select_id=run.id)
                self.run_name.clear()
                self.statusBar().showMessage(
                    f"{run.status.split(':')[0]}: {len(run.points)} points saved to history "
                    f"as \"{run.name}\"")
        self._set_running(False)

    def save(self):
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, "Save results", self._suggest_path("last_csv", "csv"), "CSV (*.csv)")
        if not path:
            return
        try:
            save_csv(path, self.points, self._export_meta())
        except OSError as exc:
            QtWidgets.QMessageBox.critical(self, "Save failed", str(exc))
            return
        self.settings.setValue("last_csv", path)
        self.statusBar().showMessage(f"Saved {len(self.points)} points to {path}")

    def save_png(self):
        """Save the efficiency and power-loss plots together as one PNG image."""
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, "Save plots", self._suggest_path("last_png", "png"), "PNG image (*.png)")
        if not path:
            return
        if not path.lower().endswith(".png"):
            path += ".png"
        if not self.plots.grab().save(path, "PNG"):
            QtWidgets.QMessageBox.critical(self, "Save failed", f"Could not write {path}")
            return
        self.settings.setValue("last_png", path)
        self.statusBar().showMessage(f"Saved plots to {path}")

    # ----- Persistence ----------------------------------------------------
    def _persisted(self):
        spins = {"start": self.start, "stop": self.stop, "points": self.npoints,
                 "settle": self.settle,
                 "shunt_in": self.shunt_in, "shunt_out": self.shunt_out,
                 "ch_temp": self.temp_ch,
                 **{f"ch_{n}": w for n, w in self.ch.items()}}
        combos = {"daq_addr": self.daq_addr, "eload_addr": self.eload_addr}
        indexed = {"spacing": self.spacing}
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
        self.settings.setValue("temp_enabled", self.temp_enable.isChecked())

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
        self.temp_enable.setChecked(str(s.value("temp_enabled", "false")).lower() == "true")

    def closeEvent(self, event):
        if self.worker and self.worker.isRunning():
            self.worker.abort()
            self.worker.wait(10000)  # let the worker switch the load off
        self._save_settings()
        super().closeEvent(event)


if __name__ == "__main__":
    app = QtWidgets.QApplication(sys.argv)
    win = MainWindow()
    win.resize(1250, 880)
    win.show()
    sys.exit(app.exec())
