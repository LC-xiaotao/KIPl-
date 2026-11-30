"""IBIS nonlinear driver testbench embedded in the main SI workspace."""

from pathlib import Path

from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg, NavigationToolbar2QT
from matplotlib.figure import Figure
from qtpy.QtCore import QSignalBlocker, Signal
from qtpy.QtWidgets import (
    QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget,
)

from kipi.si.ibis import read_ibis
from kipi.si.data_export import save_driver_csv
from kipi.si.ibis_switching import DieCurrents, validate_driver
from kipi.si.panel import SignalPanel


def driver_result(path, name, corner, resistance, bias, capacitance, progress, selector=""):
    file = read_ibis(path)
    if name not in file.models:
        raise ValueError("所选模型不在当前文件内，请重新加载。")
    if selector and name not in file.selectors.get(selector, {}):
        raise ValueError("所选模型已不属于该 Model Selector，请重新加载。")
    model = file.models[name]
    edges = validate_driver(model, corner, resistance, bias, capacitance, progress)
    currents = DieCurrents(model, corner)
    metadata = dict(kind="nonlinear IBIS driver fixture replay; NOT a PCB channel transient",
        path=file.path, sha256=file.sha256, version=file.version, model=name, selector=selector,
        corner=corner, supply_v=model.supply(corner), c_comp_pf=model.capacitance_pf(corner),
        capacitance_origin=model.capacitance_origin,
        test_load=dict(resistance_ohm=resistance, bias_v=bias, extra_capacitance_pf=capacitance),
        solver="Radau adaptive integration; piecewise-linear I-V, recovered ku/kd and static diode I-V",
        file_keywords=model.keywords,
        omissions=["PCB channel convolution", "package/pin RLC", "power-aware ISSO/Composite Current",
                   "diode transit-time charge", "PRBS pulse-overlap handling", "AMI"],
        edges={edge: dict(extraction=data["switching"].diagnostics, replay=data["errors"],
                         test_load_min_v=float(data["loaded"].min()),
                         test_load_max_v=float(data["loaded"].max()),
                         test_load_clamp_peak_a=float(abs(currents.clamps(data["loaded"])).max()))
               for edge, data in edges.items()})
    return dict(edges=edges, metadata=metadata)


class IbisPanel(QWidget):
    result_changed = Signal()

    def __init__(self, parent=None, *, run_task):
        super().__init__(parent)
        self.run_task, self.task, self.result, self.file = run_task, None, None, None
        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)
        row = QHBoxLayout()
        self.path = QLineEdit()
        self.path.setPlaceholderText("IBIS .ibs 文件")
        self.path.setToolTip("仅作为模型数据读取；每次运行重新读取并保存 SHA-256。")
        row.addWidget(self.path, 1)
        browse = QPushButton("浏览…")
        browse.setToolTip("选择发送器 IBIS 文件。")
        browse.clicked.connect(self.browse)
        row.addWidget(browse)
        load = QPushButton("加载")
        load.setToolTip("读取路径中的文件，刷新模型及 Model Selector 列表。")
        load.clicked.connect(self.load_models)
        row.addWidget(load)
        form.addRow("模型文件", row)
        combo = SignalPanel._combo
        self.selector = combo(form, "Model Selector", "按文件给出的驱动强度/工作模式分组筛选。")
        self.model = combo(form, "发送模型", "选择含两组上升和两组下降 V-T 数据的推挽模型。")
        self.corner = combo(form, "IBIS 数据列", "原样使用 typ/min/max，对 C Comp Corner 应用覆盖规则。")
        self.corner.addItems(["typ", "min", "max"])
        spin = SignalPanel._spin
        self.resistance = spin(form, "测试负载电阻", 100., .01, 1e6, " Ω", "从输出节点接到测试偏置电压。")
        self.bias = spin(form, "测试负载偏置", .55, -100., 100., " V", "仅为测试夹具的理想固定电压。")
        self.capacitance = spin(form, "额外负载电容", 3., 0., 1e6, " pF",
                                "输出节点对参考地，另加模型 C_comp。")
        note = QLabel("非线性驱动器台架：由两组 V-T 与夹具 R/V 求解拉高、拉低开关系数，"
                      "重放原始夹具，再求解自定义 R/C 负载。包括随输出电压变化的钳位 I-V。"
                      "这是独立驱动器校验，尚未连接 PCB 通道或封装 RLC；"
                      "电源固定，不含 ISSO/Composite Current 电源动态或二极管电荷存储。")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.run = QPushButton("提取开关系数并运行非线性校验")
        self.run.setToolTip("原文件的上升/下降夹具波形会与求解结果叠图，显示真实重放误差。")
        self.run.clicked.connect(self._run)
        layout.addWidget(self.run)
        self.export = QPushButton("导出 IBIS 校验 CSV")
        self.export.setToolTip("保存原始/重放波形、开关系数、自定义负载及文件摘要和误差。")
        self.export.clicked.connect(self._export)
        layout.addWidget(self.export)
        layout.addStretch()
        self.results_view = QWidget(self)
        results = QVBoxLayout(self.results_view)
        self.figure = Figure(figsize=(9, 6), layout="constrained")
        self.canvas = FigureCanvasQTAgg(self.figure)
        results.addWidget(NavigationToolbar2QT(self.canvas, self.results_view))
        results.addWidget(self.canvas, 1)
        self.axes = self.figure.subplots(2, 2)
        self.status = QLabel()
        self.status.setWordWrap(True)
        results.addWidget(self.status)
        self.cancel = QPushButton("取消计算")
        self.cancel.setToolTip("取消正在进行的开关提取或非线性积分。")
        self.cancel.clicked.connect(self._cancel)
        self.cancel.setEnabled(False)
        results.addWidget(self.cancel)
        self.path.textChanged.connect(self._path_changed)
        self.selector.currentIndexChanged.connect(self._selector_changed)
        self.model.currentIndexChanged.connect(self._invalidate)
        self.corner.currentIndexChanged.connect(self._invalidate)
        for control in (self.resistance, self.bias, self.capacitance):
            control.valueChanged.connect(self._invalidate)
        self._invalidate()

    def _path_changed(self):
        self.file = None
        self.model.clear()
        self.selector.clear()
        self._invalidate()

    def browse(self):
        path, _ = QFileDialog.getOpenFileName(self, "IBIS 驱动器模型", "", "IBIS (*.ibs *.IBS)")
        if path:
            self.path.setText(path)
            self.load_models()

    def load_models(self):
        try:
            self.file = read_ibis(self.path.text().strip())
            with QSignalBlocker(self.selector):
                self.selector.clear()
                self.selector.addItem("全部模型", "")
                for name in self.file.selectors:
                    self.selector.addItem(name, name)
            self._selector_changed()
            self.status.setText(f"IBIS {self.file.version} · {len(self.file.models)} 个模型 · "
                                f"{len(self.file.components)} 个 Component；选择工作模式与驱动强度后运行。")
        except (OSError, ValueError) as error:
            self.file = None
            self.model.clear()
            self.status.setText("加载失败："+str(error))

    def _selector_changed(self):
        previous = self.model.currentText()
        with QSignalBlocker(self.model):
            self.model.clear()
            if self.file:
                selection = self.selector.currentData()
                names = self.file.selectors.get(selection, {}) if selection else self.file.models
                self.model.addItems([name for name in names if name in self.file.models and
                    self.file.models[name].model_type.lower() in ("output", "i/o", "3-state")])
                if self.model.findText(previous) >= 0:
                    self.model.setCurrentText(previous)
        self._invalidate()

    def _invalidate(self):
        self.result = None
        self.result_changed.emit()
        self.run.setEnabled(bool(self.model.currentText() and self.path.text().strip()))
        self.export.setEnabled(False)
        self.status.setText("加载模型后运行；此页是驱动器台架，不是 PCB 瞬态结果。")
        for col, edge in enumerate(("Rising", "Falling")):
            for row, subject in enumerate(("fixture replay / test load", "switching coefficients")):
                axis = self.axes[row, col]
                axis.clear()
                axis.set(title=edge+" "+subject, xlabel="Time (ns)",
                         ylabel="Voltage (V)" if row == 0 else "k")
                axis.grid(True, alpha=.2)
        self.canvas.draw_idle()

    def _run(self):
        if self.task is not None or not self.model.currentText():
            return
        args = (self.path.text().strip(), self.model.currentText(), self.corner.currentText(),
                self.resistance.value(), self.bias.value(), self.capacitance.value())
        selector = self.selector.currentData() or ""

        def work(progress):
            try:
                return driver_result(*args, progress, selector)
            except (ValueError, OSError) as error:
                return dict(error=str(error))

        self._invalidate()
        self.cancel.setEnabled(True)
        self.task = self.run_task(work, self._show_result, "IBIS nonlinear fixture")
        if self.task is None:
            self.cancel.setEnabled(False)
            return
        self.task.progress.sig_stage.connect(self.status.setText)
        self.task.failed.connect(lambda text: self.status.setText(text.strip().splitlines()[-1]))
        self.task.canceled.connect(lambda: self.status.setText("已取消。"))
        self.task.finished.connect(self._finished)

    def _finished(self):
        self.task = None
        self.cancel.setEnabled(False)

    def _cancel(self):
        if self.task:
            self.task.progress.cancel()

    def _show_result(self, result):
        if "error" in result:
            self.status.setText("IBIS 校验未生成："+result["error"])
            return
        self.result = result
        lines = []
        for col, edge in enumerate(("rising", "falling")):
            data = result["edges"][edge]
            switching = data["switching"]
            time = switching.time_s*1e9
            wave, coefficients = self.axes[:, col]
            for i, (original, replayed) in enumerate(data["replayed"]):
                line, = wave.plot(time, original, alpha=.7, label=f"Fixture {i+1} original")
                wave.plot(time, replayed, "--", color=line.get_color(), label=f"Fixture {i+1} replay")
            wave.plot(time, data["loaded"], color="#b32d9b", label="User R/C test load")
            coefficients.plot(time, switching.weights[:, 0], label="k_pullup")
            coefficients.plot(time, switching.weights[:, 1], label="k_pulldown")
            for axis in (wave, coefficients):
                axis.legend(fontsize=8)
            worst = max(v["max_error_v"] for v in data["errors"])
            rmse = max(v["rmse_v"] for v in data["errors"])
            lines.append(f"{edge} 重放最大误差 {worst*1e3:.3g} mV，最大 RMSE {rmse*1e3:.3g} mV")
        m = result["metadata"]
        self.status.setText(f"{m['model']} / {m['corner']} · VDD={m['supply_v']:g} V · "
            f"C_comp={m['c_comp_pf']:g} pF（{m['capacitance_origin']}）\n"+"；".join(lines)+
            "。开关系数未裁剪；此结果不含 PCB 通道、封装 RLC 或电源动态。")
        self.export.setEnabled(True)
        self.canvas.draw_idle()
        self.result_changed.emit()

    def _export(self):
        if self.result is None:
            return
        path, _ = QFileDialog.getSaveFileName(self, "导出 IBIS 校验", "IBIS-driver.csv", "CSV (*.csv)")
        if path:
            try:
                destination = Path(path).with_suffix(".csv")
                save_driver_csv(destination, self.result)
                self.status.setText(self.status.text()+f"\n已导出：{destination}")
            except (OSError, ValueError) as error:
                self.status.setText("导出失败："+str(error))
