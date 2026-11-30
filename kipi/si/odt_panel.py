"""Manual, explicitly assumed ODT and independent N-leg controls."""

from qtpy.QtCore import Signal
from qtpy.QtWidgets import QCheckBox, QFormLayout, QGroupBox, QLabel, QLineEdit, QVBoxLayout, QWidget

from kipi.si.nonlinear_termination import DynamicODT, LegLoad, parse_events
from kipi.si.panel import SignalPanel


class ODTPanel(QGroupBox):
    changed = Signal()

    def __init__(self, parent=None):
        super().__init__("动态 ODT（手动假设时序，接收 die 端）", parent)
        self.setCheckable(True)
        self.setChecked(False)
        self.setToolTip("时变电导参与每步求解；不自动解释 DDR 命令、寄存器或 IBIS Submodel。")
        layout = QVBoxLayout(self)
        self.body = QWidget(self)
        form = QFormLayout(self.body)
        layout.addWidget(self.body)
        self.body.setVisible(False)
        self.toggled.connect(self.body.setVisible)
        self.toggled.connect(self.changed)
        spin = SignalPanel._spin
        self.p = spin(form, "P ODT 电阻", 60., 0., 1e6, " Ω", "接到 P 偏置的戴维南等效电阻；0 为开路。")
        self.n = spin(form, "N ODT 电阻", 60., 0., 1e6, " Ω", "接到 N 偏置的戴维南等效电阻；0 为开路。")
        self.p_bias = spin(form, "P ODT 偏置", .55, -100., 100., " V", "固定电压参考；未模拟供电波动。")
        self.n_bias = spin(form, "N ODT 偏置", .55, -100., 100., " V", "N 路可使用独立偏置。")
        self.bridge = spin(form, "ODT 跨接 P/N", 0., 0., 1e6, " Ω", "随同一时序切换的 P/N 电阻；0 为开路。")
        self.initial = QCheckBox("t=0 时 ODT 已开启")
        self.initial.setToolTip("决定非线性 DC 初始工作点；不从第一条事件倒推。")
        form.addRow(self.initial)
        self.transition = spin(form, "ODT 转换时间", 100., .2, 1e6, " ps",
                               "电导用三次平滑曲线在 0/1 间切换；至少覆盖 4 个基础时间步。")
        self.events = QLineEdit("1.0:1, 2.0:0")
        self.events.setToolTip("绝对时间 ns:状态，逗号分隔；包含预热时间。状态交替，转换不得重叠或超出记录。")
        form.addRow("时序（ns:0/1）", self.events)
        note = QLabel("叠加在固定 PCB 端接和接收 IBIS Terminator 上；避免重复计入真实 ODT。"
                      "时序不自动循环，不是 DDR 协议模型；有切换事件时暂不支持器件宏模型。")
        note.setWordWrap(True)
        form.addRow(note)
        for widget in (self.p, self.n, self.p_bias, self.n_bias, self.bridge, self.transition):
            widget.valueChanged.connect(self.changed)
        self.initial.toggled.connect(self.changed)
        self.events.textChanged.connect(self.changed)

    def settings(self):
        if not self.isChecked():
            return None
        cfg = DynamicODT(self.p.value(), self.n.value(), self.p_bias.value(), self.n_bias.value(),
                         self.bridge.value(), self.initial.isChecked(), self.transition.value(),
                         parse_events(self.events.text()))
        cfg.validate()
        return cfg


class NLegPanel(QGroupBox):
    changed = Signal()

    def __init__(self, parent=None):
        super().__init__("N 路独立参数（上方参数作为 P 路）", parent)
        self.setCheckable(True)
        self.setChecked(False)
        self.setToolTip("关闭时 P/N 共用上方参数；启用接收 IBIS 后两路 C_comp 仍由模型确定。")
        layout = QVBoxLayout(self)
        self.body = QWidget(self)
        form = QFormLayout(self.body)
        layout.addWidget(self.body)
        self.body.setVisible(False)
        self.toggled.connect(self.body.setVisible)
        self.toggled.connect(self.changed)
        spin = SignalPanel._spin
        self.series = spin(form, "N 附加串阻", 0., 0., 1e6, " Ω", "发送封装与 PCB 近端间的串阻。")
        self.load_c = spin(form, "N 接收电容", 3., 0., 1e6, " pF", "启用接收 IBIS 后由 C_comp 替代。")
        self.load = spin(form, "N 接收并阻", 0., 0., 1e6, " Ω", "PCB 远端到 N 偏置的电阻；0 表示开路。")
        self.bias = spin(form, "N 并阻偏置", .55, -100., 100., " V", "仅在 N 接收并阻非零时生效。")
        for widget in (self.series, self.load_c, self.load, self.bias):
            widget.valueChanged.connect(self.changed)

    def settings(self):
        return (LegLoad(self.series.value(), self.load_c.value(), self.load.value(), self.bias.value())
                if self.isChecked() else None)
