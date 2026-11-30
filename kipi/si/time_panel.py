"""Opt-in differential step/pulse/eye and terminal settings, inside the SI dock."""

from qtpy.QtCore import Signal
from qtpy.QtWidgets import QFormLayout, QGroupBox, QLabel, QVBoxLayout, QWidget

from kipi.si.panel import SignalPanel
from kipi.si.time_domain import TimeSettings
from kipi.si.termination_panel import TerminationPanel


class TimePanel(QGroupBox):
    changed = Signal()

    def __init__(self, parent=None):
        super().__init__("生成差分时域波形 / PRBS7 眼图", parent)
        self.setCheckable(True)
        self.setChecked(False)
        self.setToolTip("计算带限时域响应；默认匹配端口，可启用手动端接或 IBIS 静态线性估算。")
        layout = QVBoxLayout(self)
        self.body = QWidget(self)
        form = QFormLayout(self.body)
        form.setContentsMargins(0, 0, 0, 0)
        spin = SignalPanel._spin
        self.swing = spin(form, "入射差分摆幅", 1., .001, 100., " Vpp",
                          "眼图入射差分电压为 ±Vpp/2；阶跃与单比特脉冲幅度为 Vpp。不是驱动器开路电压。")
        self.swing_label = form.labelForField(self.swing)
        self.rise = spin(form, "10–90% 高斯边沿", 200., 1., 100000., " ps",
                         "边沿用于限制转换带宽；例如 200 ps 需要至少约 7.6 GHz。高频数据不会外推。")
        self.rate = spin(form, "数据率", 2., .01, 100., " Gb/s", "PRBS7 的单位间隔，也用作单比特脉冲的宽度。")
        self.stop = spin(form, "阶跃显示时长", 3., .01, 10000., " ns",
                         "仅控制阶跃/脉冲图显示长度；眼图使用已收敛的完整响应，不在此处截断通道记忆。")
        note = QLabel("默认全部端口匹配当前单端端口阻抗。需从 DC 开始的等间隔扫频，且器件文件包含实数 DC。"
                      "开启会将起始频率设为 0；检查带宽、提前响应及尾部后才生成眼图。"
                      "该检查不证明全频段因果性；眼图仅含确定性码间干扰，不含噪声、抖动或均衡器。")
        note.setWordWrap(True)
        form.addRow(note)
        self.terminals = TerminationPanel(self)
        form.addRow(self.terminals)
        self.terminals.changed.connect(self._terminals_changed)
        layout.addWidget(self.body)
        self.body.setVisible(False)
        self.toggled.connect(self.body.setVisible)
        self.toggled.connect(self.changed)
        for control in (self.swing, self.rise, self.rate, self.stop):
            control.valueChanged.connect(self.changed)

    def _terminals_changed(self):
        active = self.terminals.isChecked()
        ibis = active and self.terminals.mode.currentData() == "ibis"
        self.swing_label.setText("IBIS 自动摆幅" if ibis else "源开路差分摆幅" if active else "入射差分摆幅")
        self.swing.setEnabled(not ibis)
        self.swing.setToolTip("IBIS 摆幅运行时计算，在结果区显示；此数值不参与计算。" if ibis else
                             "理想源开路差分 Vpp；眼图源电平为 ±Vpp/2。" if active else
                             "入射差分 Vpp；眼图电平为 ±Vpp/2，不是源开路电压。")
        self.changed.emit()

    def settings(self):
        if not self.isChecked():
            return None
        settings = TimeSettings(self.rise.value(), self.swing.value(), self.rate.value(), self.stop.value())
        settings.validate()
        return settings
