"""Differential and crosstalk analysis embedded in the main SI workspace."""

from collections import Counter
from dataclasses import asdict
from pathlib import Path

import numpy as np
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg, NavigationToolbar2QT
from matplotlib.collections import LineCollection
from matplotlib.figure import Figure
from qtpy.QtCore import QSignalBlocker, Signal
from qtpy.QtWidgets import (
    QComboBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QSpinBox, QVBoxLayout, QWidget,
)

from kipi.core.model.nets import is_ground_name
from kipi.si.coupled import extract_pair, measured_scattering, scattering
from kipi.si.panel import SignalPanel
from kipi.si.loss_panel import LossPanel
from kipi.si.losses import group_delay_ps
from kipi.si.component_panel import ComponentPanel
from kipi.si.components import cascade_models, prepare_models
from kipi.si.time_panel import TimePanel
from kipi.si.time_domain import checked_kernel, simulate_time, validate_sweep, save_time_csv
from kipi.si.nonlinear_panel import NonlinearPanel
from kipi.si.data_export import save_coupled_data, save_nonlinear_csv, save_nonlinear_report, traces
from kipi.si.nonlinear_pcb import simulate_nonlinear
from kipi.si.nonlinear_macromodel import fit_scattering


class CoupledPanel(QWidget):
    result_changed = Signal()

    def __init__(self, parent=None, *, run_task, loss_panel=None):
        super().__init__(parent)
        self.snap, self.default_er = None, 4.3
        self.task = self.result = self.cached = None
        self.run_task = run_task
        layout = QVBoxLayout(self)
        self.losses = loss_panel if loss_panel is not None else LossPanel(self)
        if loss_panel is None:
            layout.addWidget(self.losses)
        form = QFormLayout()
        layout.addLayout(form)
        combo, spin = SignalPanel._combo, SignalPanel._spin
        self.nets = [combo(form, name, "选择两条点对点信号走线，P 为激励线，N 为相邻受扰线。")
                     for name in ("P / 激励网络", "N / 相邻网络")]
        self.ref = combo(form, "参考网络", "以该网络的实际铜作为截面回流参考。")
        self.txs, self.rxs = [], []
        for name in ("P", "N"):
            self.txs.append(combo(form, name + " 近端焊盘", "近端在发送侧，两条线路方向应一致。"))
            self.rxs.append(combo(form, name + " 远端焊盘", "远端在接收侧，必须与近端焊盘不同。"))
        self.start = spin(form, "起始频率", 1., 0., 100000., " MHz", "线性扫频的起始频率；时域转换需设为 0。")
        self.stop = spin(form, "终止频率", 2., .00001, 100., " GHz", "线性扫频的终止频率，必须大于起始频率。")
        self.stop.setDecimals(5)
        self.points = QSpinBox()
        self.points.setRange(21, 2001)
        self.points.setValue(401)
        self.points.setToolTip("扫频点数；增加点数可更细致地观察谐振。")
        form.addRow("频率点数", self.points)
        self.zref = spin(form, "单端端口阻抗", 50., 1., 1000., " Ω",
                         "四个端口均匹配此阻抗；差分参考为其 2 倍，共模参考为其 1/2。")
        self.stack = QLabel()
        self.stack.setWordWrap(True)
        layout.addWidget(self.stack)
        self.components = ComponentPanel(self)
        layout.addWidget(self.components)
        self.transient = TimePanel(self)
        layout.addWidget(self.transient)
        terminals = self.transient.terminals
        self.nonlinear = NonlinearPanel(self, copy_from=lambda: (
            terminals.paths[0].text(), terminals.models[0].currentText(), terminals.corner.currentText()),
            loss_settings=self.losses.settings)
        layout.addWidget(self.nonlinear)
        group = QGroupBox("可选：四端口测量对比")
        measurement = QFormLayout(group)
        row = QHBoxLayout()
        self.path = QLineEdit()
        self.path.setPlaceholderText(".s4p / .ts 单端四端口文件")
        self.path.setToolTip("留空不进行测量叠图；文件频段必须覆盖本次扫频，不进行外推。")
        row.addWidget(self.path)
        browse = QPushButton("浏览…")
        browse.setToolTip("选择已经去嵌到所选 PCB 焊盘的单端四端口测量文件。")
        browse.clicked.connect(self.browse_measurement)
        row.addWidget(browse)
        measurement.addRow(row)
        self.ports = QLineEdit("1, 2, 3, 4")
        self.ports.setToolTip("填写文件端口号，顺序为 P近、N近、P远、N远；每个端口只能出现一次。")
        measurement.addRow("文件端口对应", self.ports)
        self.plane = QLineEdit()
        self.plane.setToolTip("记录测量参考面和夹具去嵌方法；软件不会自动移除探头或夹具。")
        measurement.addRow("参考面 / 去嵌", self.plane)
        layout.addWidget(group)
        self.run = QPushButton("运行差分与串扰仿真")
        self.btn_solve = self.run
        self.run.setToolTip("提取双导体 C/L 矩阵，计算四端口及混合模 S 参数。")
        self.run.clicked.connect(self._run)
        layout.addWidget(self.run)
        exports = QHBoxLayout()
        self.export_s = QPushButton("导出 .s4p")
        self.export_csv = QPushButton("导出曲线 CSV")
        self.export_s.setToolTip("导出本次完整通道（含已启用器件模型）的四端口数据：P近、N近、P远、N远。")
        self.export_csv.setToolTip("导出混合模、串扰复数曲线、可选测量曲线和本次参数记录。")
        self.export_s.clicked.connect(lambda: self._export(False))
        self.export_csv.clicked.connect(lambda: self._export(True))
        exports.addWidget(self.export_s)
        exports.addWidget(self.export_csv)
        layout.addLayout(exports)
        time_exports = QHBoxLayout()
        self.export_time = QPushButton("导出时域 CSV")
        self.export_eye = QPushButton("导出眼图 CSV")
        self.export_time.setToolTip("导出差分/共模阶跃、反射与单比特脉冲，以及时域诊断和器件信息。")
        self.export_eye.setToolTip("导出每个 PRBS7 比特的 2 UI 眼图片段、码型、对齐方式与垂直开口。")
        self.export_time.clicked.connect(lambda: self._export_time(False))
        self.export_eye.clicked.connect(lambda: self._export_time(True))
        time_exports.addWidget(self.export_time)
        time_exports.addWidget(self.export_eye)
        layout.addLayout(time_exports)
        self.export_nonlinear = QPushButton("导出非线性 PCB 瞬态 CSV")
        self.export_nonlinear.setToolTip("导出实际 die/PCB/RX 电压、首段线路电流、钳位电流及网格复核记录。")
        self.export_nonlinear.clicked.connect(self._export_nonlinear)
        layout.addWidget(self.export_nonlinear)
        self.export_nonlinear_eye = QPushButton("导出非线性码型眼图 CSV")
        self.export_nonlinear_eye.setToolTip("导出连续积分生成的有限码型眼图、参考延迟与仿真条件。")
        self.export_nonlinear_eye.clicked.connect(lambda: self._export_nonlinear(eye=True))
        layout.addWidget(self.export_nonlinear_eye)
        self.export_nonlinear_report = QPushButton("导出非线性配置与诊断 JSON")
        self.export_nonlinear_report.setToolTip("包含模型/参数及诊断；带宽拒绝时也可导出"
                                                "系数与原始 V-T 的频谱检查。")
        self.export_nonlinear_report.clicked.connect(self._export_nonlinear_report)
        layout.addWidget(self.export_nonlinear_report)
        notes = QLabel("准 TEM 模型：仅支持两条点对点走线，未指定模型的过孔和焊盘为理想连接。"
                       "平行对齐段计算耦合，其他段按独立线近似。NEXT/FEXT 指 P 近端激励时，"
                       "N 近端/远端的匹配端口响应。")
        notes.setWordWrap(True)
        layout.addWidget(notes)
        layout.addStretch()
        self.results_view = QWidget(self)
        results = QVBoxLayout(self.results_view)
        self.figure = Figure(figsize=(9, 6), layout="constrained")
        self.canvas = FigureCanvasQTAgg(self.figure)
        results.addWidget(NavigationToolbar2QT(self.canvas, self.results_view))
        self.domain = QComboBox()
        self.domain.addItems(["频域：差分与串扰", "时域：波形与眼图", "非线性 PCB：波形与电流",
                              "非线性 PCB：码型眼图"])
        self.domain.setToolTip("切换已算结果的视图；时域结果需先启用参数区的差分时域功能并运行。")
        results.addWidget(self.domain)
        self.quantity = QComboBox()
        self.quantity.addItems(["差分图：幅度（dB）", "差分图：传输相位（°）", "差分图：传输群延迟（ps）"])
        self.quantity.setToolTip("切换差分图，保留已算结果。群延迟来自相位斜率，长通道需增加扫频点数避免相位混叠。")
        results.addWidget(self.quantity)
        results.addWidget(self.canvas, 1)
        (self.board, self.differential), (self.conversion, self.crosstalk) = self.figure.subplots(2, 2)
        self.status = QLabel()
        self.status.setWordWrap(True)
        results.addWidget(self.status)
        self.cancel = QPushButton("取消计算")
        self.cancel.setToolTip("取消正在进行的耦合参数提取或扫频。")
        self.cancel.clicked.connect(self._cancel)
        self.cancel.setEnabled(False)
        results.addWidget(self.cancel)
        for i, net in enumerate(self.nets):
            net.currentIndexChanged.connect(lambda _, index=i: self._net_changed(index))
        for control in (self.ref, *self.txs, *self.rxs):
            control.currentIndexChanged.connect(self._route_changed)
        for control in (self.start, self.stop, self.points, self.zref):
            control.valueChanged.connect(self._invalidate)
        for control in (self.path, self.ports, self.plane):
            control.textChanged.connect(self._invalidate)
        self.losses.changed.connect(self._invalidate)
        self.components.changed.connect(self._invalidate)
        self.transient.changed.connect(self._invalidate)
        self.nonlinear.changed.connect(self._invalidate)
        self.transient.toggled.connect(lambda on: self.start.setValue(0.) if on else None)
        self.quantity.currentIndexChanged.connect(self._draw_curves)
        self.domain.currentIndexChanged.connect(self._draw_curves)
        self._invalidate()

    def set_board(self, snap, default_er):
        self.components.reset_context()
        self.transient.terminals.reset_context()
        self.nonlinear.reset_context()
        old = [c.currentText() for c in (*self.nets, self.ref)]
        pads = [c.currentData() for c in (*self.txs, *self.rxs)]
        self.snap, self.default_er, self.cached = snap, default_er, None
        counts = Counter(p.net for p in snap.pads if p.net and p.shapes)
        names = sorted({t.net for t in snap.tracks if counts[t.net] >= 2},
                       key=lambda n: (is_ground_name(n), not n.endswith("_P"), n))
        for control, previous in zip((*self.nets, self.ref), old):
            with QSignalBlocker(control):
                control.clear()
                control.addItems(names if control is not self.ref else
                                 sorted(snap.net_names(), key=lambda n: (not is_ground_name(n), n)))
                if control.findText(previous) >= 0:
                    control.setCurrentText(previous)
        if not old[1] and names:
            pair = names[0][:-2] + "_N" if names[0].endswith("_P") else ""
            self.nets[1].setCurrentIndex(max(0, self.nets[1].findText(pair))
                                         if pair in names else min(1, len(names) - 1))
        for i in range(2):
            self._net_changed(i)
        for control, previous in zip((*self.txs, *self.rxs), pads):
            index = control.findData(previous)
            if index >= 0:
                control.setCurrentIndex(index)
        self.stack.setText(f"{len(snap.stackup.copper)} 个铜层 · 板厚 {snap.stackup.board_thickness_mm:g} mm"
                           f" · 缺省 εr = {default_er:g}")

    def _net_changed(self, index):
        self.components.reset_context()
        self.transient.terminals.reset_context()
        self.nonlinear.reset_context()
        pads = sorted((p for p in self.snap.items_on_net(self.nets[index].currentText())[2] if p.shapes),
                      key=lambda p: (p.label, p.id)) if self.snap else []
        for control in (self.txs[index], self.rxs[index]):
            with QSignalBlocker(control):
                control.clear()
                for pad in pads:
                    control.addItem(f"{pad.label}  ({pad.position[0]:g}, {pad.position[1]:g})", pad.id)
                control.setCurrentIndex(min(1, len(pads) - 1) if control is self.rxs[index] else 0)
        self._invalidate()

    def _route_changed(self):
        self.components.reset_context()
        self.transient.terminals.reset_context()
        self.nonlinear.reset_context()
        self._invalidate()

    def _problem(self):
        nets = [c.currentText() for c in self.nets]
        if self.snap is None:
            return "请先打开 PCB。"
        if not all(nets) or len(set(nets)) != 2 or self.ref.currentText() in nets:
            return "请选择两个不同信号网络及独立的参考网络。"
        if not self.ref.currentText():
            return "请选择参考网络。"
        if any(not tx.currentData() or not rx.currentData() or tx.currentData() == rx.currentData()
               for tx, rx in zip(self.txs, self.rxs)):
            return "每条线路需选择两个不同的近端、远端焊盘。"
        if self.stop.value() * 1e9 <= self.start.value() * 1e6:
            return "终止频率必须大于起始频率。"
        return ""

    def _invalidate(self):
        self.result = None
        self.result_changed.emit()
        self.export_s.setEnabled(False)
        self.export_csv.setEnabled(False)
        self.export_time.setEnabled(False)
        self.export_eye.setEnabled(False)
        self.export_nonlinear.setEnabled(False)
        self.export_nonlinear_eye.setEnabled(False)
        self.export_nonlinear_report.setEnabled(False)
        problem = self._problem()
        self.run.setEnabled(not problem)
        self.status.setText(problem or "选择两条路径的近端和远端后运行；曲线以匹配端口条件计算。")
        self.board.clear()
        self.board.set(title="P / N paths", xlabel="X (mm)", ylabel="Y (mm)")
        self.board.set_aspect("equal", adjustable="datalim")
        for axis, title in ((self.differential, "Differential"),
                            (self.conversion, "Mode conversion"), (self.crosstalk, "Crosstalk")):
            axis.clear()
            axis.set(title=title, xlabel="Frequency (GHz)", ylabel="Magnitude (dB)")
            axis.grid(True, alpha=.2)
        self.canvas.draw_idle()

    def browse_measurement(self):
        path, _ = QFileDialog.getOpenFileName(self, "四端口测量文件", "", "Touchstone (*.s4p *.ts)")
        if path:
            self.path.setText(path)

    def _run(self):
        if self.task is not None or self._problem():
            return
        try:
            losses = self.losses.settings()
            specs = self.components.specs()
            time_settings = self.transient.settings()
            terminal_request = self.transient.terminals.request() if time_settings else None
            nonlinear_settings = self.nonlinear.settings()
            ports = ([int(v.strip()) - 1 for v in self.ports.text().replace("，", ",").split(",")]
                     if self.path.text().strip() else [0, 1, 2, 3])
            if self.path.text().strip() and sorted(ports) != [0, 1, 2, 3]:
                raise ValueError("文件端口对应必须是 1、2、3、4 的排列。")
        except ValueError as error:
            self.status.setText(f"输入有误：{error}")
            return
        key = (tuple(c.currentText() for c in self.nets), self.ref.currentText(),
               tuple(c.currentData() for c in self.txs), tuple(c.currentData() for c in self.rxs))
        f = np.linspace(self.start.value() * 1e6, self.stop.value() * 1e9, self.points.value())
        if time_settings is not None:
            try:
                validate_sweep(f, time_settings)
            except ValueError as error:
                self.status.setText(f"时域输入有误：{error}")
                return
        reference, path, cached = self.zref.value(), self.path.text().strip(), self.cached
        snap, er = self.snap, self.default_er
        metadata = dict(board=snap.board_name, nets=key[0], reference_net=key[1],
                        tx_pads=key[2], rx_pads=key[3], port_order=["P near", "N near", "P far", "N far"],
                        reference_ohm=reference, differential_reference_ohm=2 * reference,
                        common_reference_ohm=reference / 2, default_er=er,
                        measured_file=path, measured_ports=[p + 1 for p in ports],
                        reference_plane=self.plane.text().strip() or "未记录，不能视为已校准对比",
                        losses=losses.metadata())

        def work(progress):
            # Validate measurement data before spending time extracting the PCB.
            measured = measured_scattering(path, ports, f, reference) if path else None
            progress.stage("检查器件文件与端口映射")
            models = prepare_models(specs, f, reference, progress)
            time_error = ""
            terminals, actual_settings, terminal_metadata = None, time_settings, None
            if time_settings is not None:
                try:
                    if terminal_request:
                        terminals, actual_settings, terminal_metadata = terminal_request.resolve(
                            time_settings)
                    for model in models:
                        progress.stage("检查器件带限时域响应：" + model.metadata["id"])
                        kernel = checked_kernel(f, model.s, time_settings, progress,
                            source_spacing_hz=model.metadata["source_spacing_hz"],
                            name=model.metadata["id"] + " " + Path(model.spec.path).name)
                        model.metadata["time_domain_check"] = kernel.diagnostics
                except (ValueError, OSError) as error:
                    time_error = str(error)
            channel = cached[1] if cached and cached[0] == key else extract_pair(snap, *key, er, progress)
            progress.stage("计算四端口频率响应")
            s = cascade_models(channel, f, models, reference, progress, losses=losses)
            pcb_only = scattering(channel, f, reference, progress, losses=losses) if models else None
            baseline = cascade_models(channel, f, models, reference, progress) if losses.active else None
            metadata["components"] = [model.metadata for model in models]
            notes = [losses.description(), *channel.notes]
            if models:
                notes.append(f"级联 {len(models)} 个器件模型，M 标记为手动参考面；仅在所设位置加入模型。"
                             "有限频带检查不证明全频段因果性。")
                notes.append("PCB only 为未加入器件的完整走线参考。")
                if losses.active:
                    notes.append("PCB lossless 基线只关闭 PCB 损耗，保留器件模型本身的损耗。")
            time_result = time_pcb = None
            if time_settings is not None:
                if not time_error:
                    try:
                        spacing = max((m.metadata["source_spacing_hz"] for m in models), default=0.)
                        time_result = simulate_time(f, s, actual_settings, progress,
                            source_spacing_hz=spacing, terminals=terminals, reference=reference)
                        if pcb_only is not None:
                            time_pcb = simulate_time(f, pcb_only, actual_settings, progress, name="PCB only",
                                                     terminals=terminals, reference=reference)
                    except ValueError as error:
                        time_result = time_pcb = None
                        time_error = str(error)
                metadata["time_domain"] = dict(settings=asdict(actual_settings), error=time_error,
                    terminals=terminal_metadata,
                    checks=time_result.diagnostics if time_result else None,
                    metrics=time_result.metrics if time_result else None,
                    pcb_only_metrics=time_pcb.metrics if time_pcb else None)
                if time_error:
                    notes.append("时域未生成，频域结果保留：" + time_error)
                else:
                    if terminals:
                        source = "IBIS 静态线性估算" if terminal_request.mode == "ibis" else "手动线性端接"
                        notes.append(f"{source}：源开路 {actual_settings.swing_v:g} Vpp，"
                                     f"每路 Rs={terminals.source_ohm:g} Ω，串阻={terminals.series_ohm:g} Ω，"
                                     f"Ctx/Crx={terminals.source_pf:g}/{terminals.load_pf:g} pF，"
                                     f"接收并阻={terminals.load_ohm:g} Ω，"
                                     f"跨接={terminals.differential_ohm:g} Ω"
                                     "（负载 0 表示开路）。端接只影响时域，频域和 .s4p 保留通道 S 参数。")
                    else:
                        notes.append("时域使用匹配端口。")
                    notes.append("高斯边沿；PRBS7 眼图仅含确定性码间干扰，"
                                 "不含非线性切换/钳位、封装 RLC、噪声、抖动或均衡器。")
            nonlinear_result, nonlinear_error, nonlinear_diagnostics = None, "", None
            if nonlinear_settings is not None:
                try:
                    macro = None
                    if nonlinear_settings.use_macromodel:
                        if nonlinear_settings.wideband is None or not nonlinear_settings.wideband.enabled:
                            raise ValueError("器件宏模型需要启用非线性宽带选项，以确定完整通道的损耗参数。")
                        macro_s = (s if nonlinear_settings.wideband == losses else
                                   cascade_models(channel, f, models, reference, progress,
                                                  losses=nonlinear_settings.wideband))
                        macro = fit_scattering(f, macro_s, reference, progress)
                    elif models:
                        raise ValueError("非线性器件链需要启用完整通道宏模型并通过认证；或停用器件链后重算。")
                    nonlinear_result = simulate_nonlinear(channel, nonlinear_settings, progress,
                                                          macromodel=macro)
                except (ValueError, OSError) as error:
                    nonlinear_error = str(error)
                    nonlinear_diagnostics = getattr(error, "diagnostics", None)
                metadata["nonlinear_pcb"] = (nonlinear_result["metadata"] if nonlinear_result else
                    dict(error=nonlinear_error, settings=asdict(nonlinear_settings),
                         diagnostics=nonlinear_diagnostics))
                if nonlinear_error:
                    notes.append("非线性 PCB 未生成，频域结果保留："+nonlinear_error)
                else:
                    notes.append("非线性 PCB 保留 V-T 时间基准；封装/接收模型/宽带损耗按本组选择接入。"
                                 "连续码型眼图为有限确定性记录，非晶体管级校准或统计 BER。")
            return dict(channel=channel, f=f, s=s, measured=measured, metadata=metadata, key=key,
                        lossless=baseline, pcb_only=pcb_only, models=models, notes=notes,
                        time=time_result, time_pcb=time_pcb, time_error=time_error,
                        nonlinear=nonlinear_result, nonlinear_error=nonlinear_error)

        self._invalidate()
        self.status.setText("正在提取双导体通道…")
        self.cancel.setEnabled(True)
        self.task = self.run_task(work, self._show_result, "Differential SI")
        if self.task is None:
            self.cancel.setEnabled(False)
            return
        self.task.progress.sig_stage.connect(self.status.setText)
        self.task.failed.connect(lambda message: self.status.setText(message.strip().splitlines()[-1]))
        self.task.canceled.connect(lambda: self.status.setText("已取消。"))
        self.task.finished.connect(self._finished)

    def _finished(self):
        self.task = None
        self.cancel.setEnabled(False)

    def _cancel(self):
        if self.task:
            self.task.progress.cancel()

    def _show_result(self, result):
        self.result = result
        channel = result["channel"]
        self.cached = result["key"], channel
        for route, color, name in zip(channel.routes, ("#207fbb", "#cf6c35"), ("P", "N")):
            self.board.add_collection(LineCollection([(s.a, s.b) for s in route], colors=color, label=name))
            for point, suffix in ((route[0].a, "near"), (route[-1].b, "far")):
                self.board.plot(*point, "o", color=color, ms=4)
                self.board.annotate(name + " " + suffix, point, fontsize=8)
        for model in result.get("models", ()):
            for index, route in enumerate(channel.routes):
                if model.spec.scope == ("n" if index == 0 else "p"):
                    continue
                for fraction in sorted({model.spec.start, model.spec.stop}):
                    target = fraction * sum(s.length_mm for s in route)
                    for segment in route:
                        if target <= segment.length_mm + 1e-12:
                            ratio = min(1., target / segment.length_mm)
                            point = np.array(segment.a) + ratio * np.subtract(segment.b, segment.a)
                            self.board.plot(*point, "D", color="#9237a1", ms=5)
                            self.board.annotate(model.metadata["id"], point,
                                                xytext=((-6, 6) if index == 0 else (6, 6)),
                                                ha="right" if index == 0 else "left",
                                                textcoords="offset points", fontsize=8, color="#9237a1")
                            break
                        target -= segment.length_mm
        self.board.autoscale()
        self.board.invert_yaxis()
        self.board.legend(fontsize=8)
        curves = traces(result["s"])
        measured = traces(result["measured"]) if result["measured"] is not None else None
        self._draw_curves()
        lp, ln = channel.lengths_mm
        z = result["metadata"]["reference_ohm"]
        text = (f"P {lp:.3f} mm · N {ln:.3f} mm · 长差 {abs(lp - ln):.3f} mm · "
                f"耦合截面 {channel.coupled_slices}/{len(channel.lc)}\n"
                f"差分参考 {2*z:g} Ω · 共模参考 {z/2:g} Ω · "
                f"NEXT 峰值 {20*np.log10(max(abs(curves['NEXT']).max(), 1e-8)):.2f} dB · "
                f"FEXT 峰值 {20*np.log10(max(abs(curves['FEXT']).max(), 1e-8)):.2f} dB\n")
        if measured:
            rmse = {name: float(np.sqrt(np.mean(abs(curves[name] - measured[name]) ** 2))) for name in curves}
            result["metadata"]["complex_rmse"] = rmse
            text += "测量复数 RMSE：" + " / ".join(f"{k} {v:.4g}" for k, v in rmse.items()) + "\n"
            text += "测量参考面：" + result["metadata"]["reference_plane"] + "\n"
        if result.get("time") is not None:
            terminal_metadata = result["metadata"]["time_domain"].get("terminals")
            if terminal_metadata and terminal_metadata["kind"].startswith("IBIS"):
                with QSignalBlocker(self.transient.swing):
                    self.transient.swing.setValue(result["time"].settings.swing_v)
            metrics = result["time"].metrics
            alignment_text = (f"冲激峰对齐 {metrics['eye_alignment_ns']:.4g} ns（无 CDR）"
                              if metrics["alignment_valid"] else "无可识别的传输边沿")
            text += (f"PRBS7：0.5 UI 垂直开口 {metrics['eye_height_at_half_ui_v']:.4g} V · "
                     f"{alignment_text}\n")
        if result.get("nonlinear") is not None:
            m = result["nonlinear"]["metadata"]
            grid = (f"宏模型 {m['macromodel']['order']} 阶" if m.get("macromodel") else
                    f"细网格 {m['fine_grid']['cells']} 段")
            text += (f"非线性 PCB：{m['source']['model']} / {m['source']['corner']}，"
                     f"RX 电压 {m['metrics']['rx_pin_min_v']:.4g}–{m['metrics']['rx_pin_max_v']:.4g} V；"
                     f"网格复核差 {m['refinement']['max_port_difference_v']*1e3:.3g} mV，"
                     f"{grid} / {m['fine_grid']['actual_step_ps']:g} ps。\n")
            if m.get("macromodel"):
                text += f"宏模型稳定/无源检查通过；最大 S 误差 {m['macromodel']['max_s_error']:.3g}。\n"
            if "eye" in m:
                text += (f"非线性有限码型：0.5 UI 开口 {m['eye']['eye_height_at_half_ui_v']:.4g} V；"
                         f"固定参考延迟 {m['eye']['offset_ns']:.4g} ns，无 CDR。\n")
                if m["eye"].get("odt", {}).get("mixed_states"):
                    text += "眼图混合了 ODT 开/关及过渡状态，不代表某一档位的稳态眼图。\n"
            if m.get("odt", {}).get("enabled"):
                text += "手动动态 ODT 已参与求解；时序含预热时间，端接电流可导出。\n"
            sub = m.get("receiver_submodels", {})
            if sub.get("enabled"):
                kinds = " / ".join(sub.get("kinds", ["Dynamic_clamp"]))
                text += (f"接收 {kinds}：{len(sub['events'])} 次事件，"
                         f"检测步长 {sub['event_grid_ps']:g} ps，子模型电流可单独导出。\n")
            if sub.get("inactive_fall_back"):
                text += "接收输入态停用 Fall_back："+", ".join(sub["inactive_fall_back"])+"。\n"
            tx_sub = m.get("transmitter_submodels", {})
            if tx_sub.get("enabled"):
                releases = sum(e["action"] == "threshold" for e in tx_sub["events"])
                text += (f"发送 Fall_back：{len(tx_sub['events'])-releases} 次命令切换，"
                         f"{releases} 次越阈切换，"
                         "辅助电流可单独导出。\n")
                active = [b["name"] for b in tx_sub["branches"] if any(b["final_auxiliary_on_p_n"])]
                if active:
                    text += "记录结束时仍有辅助支路目标为开启："+", ".join(active)+"。\n"
            timing_models = sub.get("bus_hold", [])+tx_sub.get("branches", [])
            timing = [edge["source"] for model in timing_models
                      for edge in model.get("edge_timing", {}).values()]
            if timing:
                text += f"子模型时序使用 {timing.count('V-T')} 项 V-T 和 {timing.count('Ramp')} 项 Ramp。\n"
            if m.get("manual_loads", {}).get("independent_n"):
                text += "P/N 使用独立负载参数。\n"
        self.status.setText(text + " ".join(result["notes"]))
        self.export_s.setEnabled(True)
        self.export_csv.setEnabled(True)
        self.export_time.setEnabled(result.get("time") is not None)
        self.export_eye.setEnabled(result.get("time") is not None)
        self.export_nonlinear.setEnabled(result.get("nonlinear") is not None)
        self.export_nonlinear_eye.setEnabled("eye" in (result.get("nonlinear") or {}))
        self.export_nonlinear_report.setEnabled("nonlinear_pcb" in result["metadata"])
        self.canvas.draw_idle()
        self.result_changed.emit()

    def _draw_curves(self):
        self.quantity.setEnabled(self.domain.currentIndex() == 0)
        result = self.result
        if result is None:
            return
        if self.domain.currentIndex() == 1:
            self._draw_time()
            return
        if self.domain.currentIndex() in (2, 3):
            self._draw_nonlinear(eye=self.domain.currentIndex() == 3)
            return
        curves = traces(result["s"])
        comparisons = [(" measured", "--", result["measured"]),
                       (" PCB lossless", ":", result.get("lossless")),
                       (" PCB only", "-.", result.get("pcb_only"))]
        for axis, names, title in ((self.differential, ("Sdd21", "Sdd11"), "Differential"),
                                   (self.conversion, ("Scd21", "Sdc21"), "Mode conversion"),
                                   (self.crosstalk, ("NEXT", "FEXT"), "Crosstalk")):
            quantity = self.quantity.currentIndex() if axis is self.differential else 0
            axis.clear()
            axis.set(title=title, xlabel="Frequency (GHz)",
                     ylabel=("Magnitude (dB)", "Transmission phase (deg)", "Group delay (ps)")[quantity])
            axis.grid(True, alpha=.2)

            def values(wave, quantity=quantity):
                if quantity == 1:
                    return np.rad2deg(np.unwrap(np.angle(wave)))
                if quantity == 2:
                    return group_delay_ps(result["f"], wave)
                return 20 * np.log10(np.maximum(abs(wave), 1e-8))

            for name in names[:1] if quantity else names:
                line, = axis.plot(result["f"] / 1e9, values(curves[name]), label=name)
                for label, style, spectrum in comparisons:
                    if spectrum is not None:
                        axis.plot(result["f"] / 1e9, values(traces(spectrum)[name]), style,
                                  color=line.get_color(), label=name + label, alpha=.7)
            axis.legend(fontsize=8)
        self.canvas.draw_idle()

    def _draw_time(self):
        for axis, title in ((self.differential, "Differential step / one-bit pulse"),
                            (self.conversion, "Receiver P / N / common mode"),
                            (self.crosstalk, "PRBS7 eye (matched ports)")):
            axis.clear()
            axis.set(title=title, xlabel="Phase (UI)" if axis is self.crosstalk else "Time (ns)",
                     ylabel="Voltage (V)")
            axis.grid(True, alpha=.2)
        result = self.result.get("time")
        if result is None:
            self.differential.text(.5, .5, "Time-domain result unavailable", ha="center", va="center",
                                    transform=self.differential.transAxes)
            self.canvas.draw_idle()
            return
        baseline = self.result.get("time_pcb")
        t, v = result.time_ns, result.step_v
        loaded = "source_diff" in v
        self.crosstalk.set_title("PRBS7 eye (linear terminals)" if loaded else "PRBS7 eye (matched ports)")
        self.differential.plot(t, v["source_diff" if loaded else "incident_diff"], "--", color=".5",
                               label="Open source step" if loaded else "Incident step")
        self.differential.plot(t, v["rx_diff"], label="RX differential")
        self.differential.plot(t, v["tx_diff" if loaded else "reflected_diff"],
                               label="TX pin differential" if loaded else "Reflected differential")
        self.differential.plot(t, result.pulse_v, label="RX one-bit pulse")
        if baseline is not None:
            self.differential.plot(baseline.time_ns, baseline.step_v["rx_diff"], "-.",
                                    color=".4", label="RX PCB only")
        for key, label in (("rx_p", "RX P"), ("rx_n", "RX N"), ("rx_common", "RX common")):
            self.conversion.plot(t, v[key], label=label)
        if baseline is not None:
            self.crosstalk.plot(baseline.eye_phase, baseline.eye_v.T, color="#888888", alpha=.12, lw=.7)
        self.crosstalk.plot(result.eye_phase, result.eye_v.T, color="#207fbb", alpha=.3, lw=.8)
        self.crosstalk.plot([], [], color="#207fbb", label="Channel")
        if baseline is not None:
            self.crosstalk.plot([], [], color="#888888", label="PCB only")
        self.crosstalk.axvline(.5, color=".5", ls=":", lw=.8)
        for axis in (self.differential, self.conversion, self.crosstalk):
            axis.legend(fontsize=8)
        self.canvas.draw_idle()

    def _draw_nonlinear(self, *, eye=False):
        for axis, title, unit in ((self.differential, "Nonlinear PCB differential voltages", "Voltage (V)"),
                                 (self.conversion, "Nonlinear receiver pin voltages", "Voltage (V)"),
                                 (self.crosstalk, "First PCB cell / TX clamp currents", "Current (mA)")):
            axis.clear()
            axis.set(title=title, xlabel="Time (ns)", ylabel=unit)
            axis.grid(True, alpha=.2)
        result = self.result.get("nonlinear")
        if result is None:
            self.differential.text(.5, .5, "Nonlinear PCB result unavailable", ha="center", va="center",
                                    transform=self.differential.transAxes)
            self.canvas.draw_idle()
            return
        time, v = result["time_ns"], result["traces"]
        if result.get("current_kind") == "full-channel near-port input":
            self.crosstalk.set_title("Full-channel input / die clamp currents")
        for index, name in ((0, "TX die"), (2, "TX PCB"), (4, "RX PCB")):
            self.differential.plot(time, v[:, index]-v[:, index+1], label=name)
        tx_sub = result["metadata"].get("transmitter_submodels", {})
        if tx_sub.get("enabled"):
            for action, marker in (("command", "o"), ("threshold", "x")):
                events = sorted({e["time_ns"] for e in tx_sub["events"] if e["action"] == action})
                if events:
                    self.differential.scatter(events, np.interp(events, time, v[:, 0]-v[:, 1]),
                                              marker=marker, s=25, label="Fall_back "+action, zorder=4)
        if result["metadata"].get("rx_package", {}).get("enabled"):
            die = result["rx_die_v"]
            self.differential.plot(time, die[:, 0]-die[:, 1], "--", label="RX die")
        self.conversion.plot(time, v[:, 4], label="RX P")
        self.conversion.plot(time, v[:, 5], label="RX N")
        self.conversion.plot(time, .5*(v[:, 4]+v[:, 5]), label="RX common")
        submodels = result["metadata"].get("receiver_submodels", {})
        if submodels.get("enabled"):
            for leg, name in enumerate(("P", "N")):
                events = [e for e in submodels["events"] if e["leg"] == leg]
                trigger_marker = "^" if leg == 0 else "v"
                for timed, marker, label in ((False, trigger_marker, "threshold"), (True, "x", "Off_delay")):
                    event_times = [e["time_ns"] for e in events if (e.get("action") == "off_delay") == timed]
                    if event_times:
                        self.conversion.scatter(event_times,
                            np.interp(event_times, time, result["rx_die_v"][:, leg]), s=22,
                            marker=marker, label=name+" RX "+label, zorder=4)
        for index, name in enumerate(("P", "N")):
            description = " channel input" if result.get("current_kind") == "full-channel near-port input" \
                else " first cell"
            self.crosstalk.plot(time, 1e3*v[:, 6+index], label=name+description)
            self.crosstalk.plot(time, 1e3*result["clamps_a"][:, index], "--", label=name+" die clamps")
            if result["metadata"].get("receiver", {}).get("model"):
                self.crosstalk.plot(time, 1e3*result["rx_clamps_a"][:, index], ":", label=name+" RX clamps")
            if result["metadata"].get("odt", {}).get("enabled"):
                self.crosstalk.plot(time, 1e3*result["odt_current_a"][:, index], "-.", label=name+" ODT")
            if result["metadata"].get("receiver_submodels", {}).get("enabled"):
                self.crosstalk.plot(time, 1e3*result["rx_submodel_a"][:, index], "-.",
                                    label=name+" RX submodel")
            if tx_sub.get("enabled"):
                self.crosstalk.plot(time, 1e3*result["tx_submodel_a"][:, index], "-.",
                                    label=name+" TX Fall_back")
        if result["metadata"].get("odt", {}).get("enabled"):
            # Shade fully-on intervals and the transition fraction without a
            # second axis that would survive redraws/mode changes.
            self.conversion.fill_between(time, 0., result["odt_fraction"],
                transform=self.conversion.get_xaxis_transform(), color="#e9ad35", alpha=.12,
                label="ODT on (shading)")
        if eye:
            axis = self.crosstalk
            axis.clear()
            axis.set(title="Nonlinear finite-pattern eye (RX die, no CDR)", xlabel="Phase (UI)",
                     ylabel="Differential voltage (V)")
            axis.grid(True, alpha=.2)
            if "eye" in result:
                e = result["eye"]
                axis.plot(e["phase_ui"], e["voltage_v"].T, color="#207fbb", alpha=.25, lw=.8)
                axis.plot([], [], color="#207fbb", label="Nonlinear integrated record")
                axis.axvline(.5, ls=":", color=".5")
            else:
                axis.text(.5, .5, "Select a continuous pattern to generate an eye", ha="center",
                          transform=axis.transAxes)
        for axis in (self.differential, self.conversion, self.crosstalk):
            axis.legend(fontsize=8)
        self.canvas.draw_idle()

    def _export_nonlinear_report(self):
        if self.result is None or "nonlinear_pcb" not in self.result["metadata"]:
            return
        path, _ = QFileDialog.getSaveFileName(self, "导出非线性配置与诊断",
                                             "SI-diagnostics.json", "JSON (*.json)")
        if path:
            try:
                destination = Path(path).with_suffix(".json")
                save_nonlinear_report(destination, self.result["metadata"])
                self.status.setText(self.status.text()+f"\n已导出：{destination}")
            except (ValueError, OSError) as error:
                self.status.setText("导出失败："+str(error))

    def _export_nonlinear(self, *, eye=False):
        if self.result is None or self.result.get("nonlinear") is None:
            return
        path, _ = QFileDialog.getSaveFileName(self, "导出非线性 PCB 瞬态",
                                             "SI-nonlinear-PCB.csv", "CSV (*.csv)")
        if path:
            try:
                destination = Path(path).with_suffix(".csv")
                save_nonlinear_csv(destination, self.result["nonlinear"], self.result["metadata"], eye=eye)
                self.status.setText(self.status.text()+f"\n已导出：{destination}")
            except (ValueError, OSError) as error:
                self.status.setText("导出失败："+str(error))

    def _export_time(self, eye):
        if self.result is None or self.result.get("time") is None:
            return
        path, _ = QFileDialog.getSaveFileName(self, "导出眼图" if eye else "导出时域波形",
                                             "SI-eye.csv" if eye else "SI-time.csv", "CSV (*.csv)")
        if not path:
            return
        destination = Path(path).with_suffix(".csv")
        try:
            save_time_csv(destination, self.result["time"], eye=eye, pcb_only=self.result.get("time_pcb"),
                          metadata={**self.result["metadata"], "notes": self.result["notes"]})
            self.status.setText(self.status.text() + f"\n已导出：{destination}")
        except (OSError, ValueError) as error:
            self.status.setText(f"导出失败：{error}")

    def _export(self, csv_file):
        if self.result is None:
            return
        suffix = ".csv" if csv_file else ".s4p"
        path, _ = QFileDialog.getSaveFileName(self, "导出差分与串扰结果", "SI-coupled" + suffix,
                                             "CSV (*.csv)" if csv_file else "Touchstone (*.s4p)")
        if not path:
            return
        destination = Path(path)
        if destination.suffix.lower() != suffix:
            destination = destination.with_suffix(suffix)
        try:
            save_coupled_data(destination, self.result, csv_file=csv_file)
            self.status.setText(self.status.text() + f"\n已导出：{destination}")
        except (OSError, ValueError) as error:
            self.status.setText(f"导出失败：{error}")
