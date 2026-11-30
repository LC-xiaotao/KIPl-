"""Manual symmetric terminals and explicit IBIS static estimates inside SI settings."""

from dataclasses import asdict, dataclass, replace

from qtpy.QtCore import QSignalBlocker, Signal
from qtpy.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QVBoxLayout, QWidget,
)

from kipi.si.ibis import ibis_terminals, read_ibis
from kipi.si.panel import SignalPanel
from kipi.si.terminations import Terminations


@dataclass(frozen=True)
class TerminalRequest:
    mode: str
    values: Terminations
    paths: tuple = ()
    models: tuple = ()
    corner: str = "typ"
    receiver_pf: float | None = None

    def resolve(self, settings):
        if self.mode == "ibis":
            terminals, swing, metadata = ibis_terminals(
                self.paths[0], self.models[0], self.paths[1], self.models[1], self.corner,
                series_ohm=self.values.series_ohm, load_ohm=self.values.load_ohm,
                differential_ohm=self.values.differential_ohm, receiver_pf=self.receiver_pf)
            settings = replace(settings, swing_v=swing)
        else:
            terminals, metadata = self.values, dict(kind="manual symmetric linear R/C")
        terminals.validate()
        settings.validate()
        metadata["values"] = asdict(terminals)
        metadata["scope"] = "time-domain voltage only; frequency curves and S export remain channel S"
        metadata["voltage_convention"] = "incremental voltages; no absolute common-mode DC bias solution"
        return terminals, settings, metadata


class TerminationPanel(QGroupBox):
    changed = Signal()

    def __init__(self, parent=None):
        super().__init__("驱动器与接收端接（时域）", parent)
        self.setCheckable(True)
        self.setChecked(False)
        self.setToolTip("关闭时全部端口匹配；开启后对 P/N 使用相同的源端和接收端参数。")
        layout = QVBoxLayout(self)
        self.body = QWidget(self)
        form = QFormLayout(self.body)
        form.setContentsMargins(0, 0, 0, 0)
        self.mode = QComboBox()
        self.mode.addItem("手动线性 R/C", "manual")
        self.mode.addItem("IBIS 静态线性估算", "ibis")
        self.mode.setToolTip("IBIS 提取静态摆幅、等效源阻抗和 C_comp；不求解非线性开关或动态钳位。")
        form.addRow("模型来源", self.mode)
        self.manual = QWidget(self)
        manual_form = QFormLayout(self.manual)
        manual_form.setContentsMargins(0, 0, 0, 0)
        spin = SignalPanel._spin
        self.source = spin(manual_form, "每路源内阻", 25., .01, 1e6, " Ω", "理想电压源到输出节点的电阻。")
        self.source_c = spin(manual_form, "每路发送电容", 0., 0., 1e6, " pF", "发送电容位于附加串阻之前。")
        form.addRow(self.manual)
        self.ibis = QWidget(self)
        ibis_form = QFormLayout(self.ibis)
        ibis_form.setContentsMargins(0, 0, 0, 0)
        self.paths, self.models = [], []
        for i, label in enumerate(("发送", "接收")):
            row = QHBoxLayout()
            path = QLineEdit()
            path.setPlaceholderText(label+" .ibs 文件")
            path.setToolTip("加载后选择模型；每次仿真会重新读取文件并保存 SHA-256。")
            browse = QPushButton("浏览…")
            browse.setToolTip("选择 IBIS 文件并读取模型列表。")
            browse.clicked.connect(lambda _, index=i: self._browse(index))
            load = QPushButton("加载")
            load.setToolTip("读取手工填写的文件路径，刷新模型列表。")
            load.clicked.connect(lambda _, index=i: self.load_models(index))
            row.addWidget(path, 1)
            row.addWidget(browse)
            row.addWidget(load)
            ibis_form.addRow(label+"文件", row)
            model = QComboBox()
            model.setToolTip("手动指定用于 P/N 两路的同一模型，不自动绑定器件引脚。")
            ibis_form.addRow(label+"模型", model)
            self.paths.append(path)
            self.models.append(model)
            path.textChanged.connect(lambda _, index=i: self._path_changed(index))
            model.currentIndexChanged.connect(self.changed)
        self.corner = QComboBox()
        self.corner.addItems(["typ", "min", "max"])
        self.corner.setToolTip("直接使用文件对应列；NA 会报错，不自动回退到 typ。")
        self.corner.currentIndexChanged.connect(self.changed)
        ibis_form.addRow("IBIS 数据列", self.corner)
        self.manual_rx = QCheckBox("接收端使用手动电容（未提供接收器 IBIS）")
        self.manual_rx.setToolTip("只读取发送器 IBIS；接收电容是手动假设，不把发送器冒充接收器。")
        ibis_form.addRow(self.manual_rx)
        note = QLabel("IBIS 线性估算：取拉高/拉低半摆幅割线电阻的平均值；两路互补驱动。"
                      "摆幅由静态电平计算，边沿仍由上方手动设置。未含封装 RLC、"
                      "动态钳位、V-T 切换、引脚自动绑定或 AMI；Ramp 仅记录。")
        note.setWordWrap(True)
        ibis_form.addRow(note)
        form.addRow(self.ibis)
        self.series = spin(form, "每路附加串阻", 0., 0., 1e6, " Ω", "发送 C_comp 之后、PCB 之前的串联电阻。")
        self.load_c = spin(form, "每路接收电容", 3., 0., 1e6, " pF",
                           "手动接收电容；使用接收器 IBIS 时改由其 C_comp 计算。")
        self.load = spin(form, "每路接收并阻", 0., 0., 1e6, " Ω", "接收端对交流参考地的并阻；0 表示开路。")
        self.differential = spin(form, "接收 P–N 跨接电阻", 100., 0., 1e6, " Ω",
                                 "跨接两路接收端；0 表示不接。")
        self.message = QLabel("端接仅影响时域电压；频域曲线和 .s4p 保留通道自身 S 参数。")
        self.message.setWordWrap(True)
        form.addRow(self.message)
        layout.addWidget(self.body)
        self.body.setVisible(False)
        self.toggled.connect(self.body.setVisible)
        self.toggled.connect(self.changed)
        self.mode.currentIndexChanged.connect(self._mode_changed)
        self.manual_rx.toggled.connect(self._mode_changed)
        for control in (self.source, self.source_c, self.load_c, self.series, self.load, self.differential):
            control.valueChanged.connect(self.changed)
        self._mode_changed()

    def _mode_changed(self):
        ibis = self.mode.currentData() == "ibis"
        self.ibis.setVisible(ibis)
        self.manual.setVisible(not ibis)
        self.load_c.setEnabled(not ibis or self.manual_rx.isChecked())
        for control in (self.paths[1], self.models[1]):
            control.setEnabled(not self.manual_rx.isChecked())
        self.changed.emit()

    def _path_changed(self, index):
        self.models[index].clear()
        self.changed.emit()

    def _browse(self, index):
        path, _ = QFileDialog.getOpenFileName(self, "选择 IBIS 模型", "", "IBIS (*.ibs *.IBS);;All files (*)")
        if path:
            self.paths[index].setText(path)
            self.load_models(index)

    def load_models(self, index):
        combo = self.models[index]
        previous = combo.currentText()
        try:
            file = read_ibis(self.paths[index].text().strip())
            with QSignalBlocker(combo):
                combo.clear()
                allowed = ("output", "i/o", "3-state") if index == 0 else ("input", "i/o", "3-state")
                combo.addItems([name for name, model in file.models.items()
                                if model.model_type.lower() in allowed])
                if combo.findText(previous) >= 0:
                    combo.setCurrentText(previous)
            self.message.setText(f"IBIS {file.version}：{len(file.models)} 个模型；"
                                 "请核对型号和电压，合成模型仅供验证。")
        except (OSError, ValueError) as error:
            combo.clear()
            self.message.setText("加载失败："+str(error))
        self.changed.emit()

    def request(self):
        if not self.isChecked():
            return None
        return TerminalRequest(self.mode.currentData(), Terminations(
            self.source.value(), self.source_c.value(), self.load.value(), self.load_c.value(),
            self.differential.value(), self.series.value()),
            tuple(p.text().strip() for p in self.paths), tuple(m.currentText() for m in self.models),
            self.corner.currentText(), self.load_c.value() if self.manual_rx.isChecked() else None)

    def reset_context(self):
        if self.isChecked():
            self.setChecked(False)
            self.message.setText("板或端口已改变，请核对模型与端接后重新启用。")
