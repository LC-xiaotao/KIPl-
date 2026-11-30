"""Shared material controls for single-ended and coupled SI."""

from qtpy.QtCore import Signal
from qtpy.QtWidgets import QDoubleSpinBox, QFormLayout, QGroupBox, QLabel, QVBoxLayout, QWidget

from kipi.si.losses import LossSettings


class LossPanel(QGroupBox):
    changed = Signal()

    def __init__(self, parent=None):
        super().__init__("启用宽带损耗（单端 / 差分共用）", parent)
        self.setCheckable(True)
        self.setChecked(False)
        self.setToolTip("启用铜箔趋肤效应及因果介质色散；关闭恢复原有无损基线。")
        layout = QVBoxLayout(self)
        self.body = QWidget(self)
        form = QFormLayout(self.body)
        form.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.body)

        def spin(label, value, low, high, decimals, tip):
            control = QDoubleSpinBox()
            control.setDecimals(decimals)
            control.setRange(low, high)
            control.setValue(value)
            control.setToolTip(tip)
            control.valueChanged.connect(self.changed)
            form.addRow(label, control)
            return control

        self.rho = spin("电阻率（μΩ·cm）", 1.724, 0, 1000, 4,
                        "工作温度下信号铜箔的电阻率。默认退火铜 20 °C 值；0 表示理想导体。"
                        "线宽/铜厚从 PCB 读取。")
        self.tan_delta = spin("有效 tanδ", .02, 0, .5, 5,
                              "通道等效损耗角，定义在参考频率；默认值为试算假设，未自动按叠层介质填充率换算。")
        self.reference = spin("介质参考频率（GHz）", 1, .000001, 1000, 6,
                              "将提取的电容实部与有效 tanδ 定义在该频率，用于连续 Debye 色散模型。")
        self.low = spin("介质低截止（Hz）", 1e3, 1, 1e9, 1,
                        "连续 Debye 谱的低端截止，必须低于参考频率。")
        self.high = spin("介质高截止（GHz）", 1e3, .001, 1e5, 3,
                         "连续 Debye 谱的高端截止，必须高于参考频率；该值不是仿真精度的保证频率。")
        label = QLabel("参数为试算假设，可按材料数据调整。仅计光滑信号铜箔，"
                       "参考铜电阻、粗糙度和邻近效应未计入。")
        label.setWordWrap(True)
        form.addRow(label)
        self.body.setVisible(False)
        self.toggled.connect(self.body.setVisible)
        self.toggled.connect(self.changed)

    def settings(self):
        result = LossSettings(self.isChecked(), self.rho.value(), self.tan_delta.value(),
                              self.reference.value(), self.low.value(), self.high.value() * 1e9)
        result.validate()
        return result
