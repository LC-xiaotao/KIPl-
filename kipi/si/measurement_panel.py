"""Measurement controls embedded in the single-ended SI dialog."""

from pathlib import Path

from qtpy.QtCore import Signal
from qtpy.QtWidgets import (
    QComboBox, QDoubleSpinBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout,
    QLabel, QLineEdit, QMessageBox, QPushButton, QWidget,
)

from kipi.si.measurement import Conditions


class MeasurementPanel(QGroupBox):
    changed = Signal()

    def __init__(self, parent=None):
        super().__init__("实测 TDR 对照", parent)
        self.result = None
        form = QFormLayout(self)
        row = QWidget(self)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        self.path = QLineEdit()
        self.path.setPlaceholderText("可选 .s1p / .s2p / .ts")
        self.path.setToolTip("输入实测 Touchstone 文件路径，留空时只计算 PCB 仿真。")
        browse = QPushButton("选择…")
        browse.setToolTip("浏览并选择一端口或二端口 Touchstone 文件。")
        browse.clicked.connect(self._browse)
        layout.addWidget(self.path, 1)
        layout.addWidget(browse)
        form.addRow("S 参数文件", row)
        self.port = QComboBox()
        self.port.addItems(["端口 1 → PCB TX", "端口 2 → PCB TX"])
        self.port.setToolTip("将文件中的测量端口映射到所选发送焊盘，另一端口映射到接收焊盘。")
        form.addRow("测量端口", self.port)
        self.bandwidth = self._number(form, "比较带宽", 0, 0, 1000, " GHz")
        self.bandwidth.setSpecialValueText("文件最高频率")
        self.bandwidth.setToolTip("两条 TDR 曲线使用的最高频率，0 表示使用文件最高频率。")
        self.rise = self._number(form, "TDR 10–90% 边沿", 200, 1, 100000, " ps")
        self.rise.setToolTip("仿真与实测同时施加该高斯边沿；收发阶跃波形使用上方的线性边沿。")
        self.delay = self._number(form, "移除往返延迟", 0, -10000, 10000, " ns")
        self.delay.setToolTip("正值将实测曲线提前，仅校正延迟。夹具损耗及不连续需在导出 S 参数前去嵌。")
        self.start = self._number(form, "统计起点", .2, 0, 10000, " ns")
        self.stop = self._number(form, "统计终点", 2, .001, 10000, " ns")
        self.start.setToolTip("误差统计区间的开始时间，可移至首次反射或目标回波附近。")
        self.stop.setToolTip("误差统计区间的结束时间，需大于起点且位于扫频支持的时间窗内。")
        self.load = self._number(form, "一端口文件的远端电阻", 50, 0, 1e7, " Ω")
        self.load.setSpecialValueText("开路")
        self.load.setToolTip("一端口文件需填写实测远端端接；二端口文件使用另一端口的参考阻抗。")
        self.dc_mode = QComboBox()
        self.dc_mode.addItems(["采用首点实部", "手动设置 DC"])
        self.dc_mode.setToolTip("选择用于低通时域转换的零频率反射系数来源。")
        form.addRow("DC 补点", self.dc_mode)
        self.dc = self._number(form, "DC 反射系数", 0, -1, 1, "")
        self.dc.setEnabled(False)
        self.dc.setToolTip("指定零频率的实数反射系数，取值范围为 -1 到 1。")
        self.dc_mode.currentIndexChanged.connect(lambda i: self.dc.setEnabled(i == 1))
        self.plane = self._text(form, "参考面", "例 TX / RX 焊盘，板号及版本")
        self.deembedding = self._text(form, "去嵌方式", "例 SOLT 后去除连接器夹具；或未去嵌")
        self.termination = self._text(form, "端接与测量条件", "例 RX 50 Ω，VNA 型号、IFBW、日期")
        self.summary = QLabel("填写文件后运行仿真，可比较阻抗平台与反射时间。")
        self.summary.setWordWrap(True)
        form.addRow(self.summary)
        self.export = QPushButton("导出对照 CSV…")
        self.export.setEnabled(False)
        self.export.setToolTip("保存 TDR 曲线、区间误差、端口映射及测量条件。")
        self.export.clicked.connect(self._export)
        form.addRow(self.export)
        for control in (self.path, self.plane, self.deembedding, self.termination):
            control.textChanged.connect(self.changed)
        for control in (self.port, self.dc_mode):
            control.currentIndexChanged.connect(self.changed)

    def _number(self, form, label, value, lo, hi, suffix):
        widget = QDoubleSpinBox()
        widget.setDecimals(4)
        widget.setRange(lo, hi)
        widget.setValue(value)
        widget.setSuffix(suffix)
        widget.valueChanged.connect(self.changed)
        form.addRow(label, widget)
        return widget

    def _text(self, form, label, placeholder):
        widget = QLineEdit()
        widget.setPlaceholderText(placeholder)
        widget.setToolTip(placeholder)
        form.addRow(label, widget)
        return widget

    def _browse(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "选择实测 S 参数", self.path.text(), "Touchstone (*.s1p *.s2p *.ts);;All files (*)")
        if path:
            self.path.setText(path)

    def conditions(self):
        return Conditions(self.port.currentIndex(), self.rise.value(), self.bandwidth.value(),
                          self.delay.value(), self.start.value(), self.stop.value(), self.load.value(),
                          self.plane.text(), self.deembedding.text(), self.termination.text(),
                          "manual" if self.dc_mode.currentIndex() else "hold", self.dc.value())

    def clear_result(self):
        self.result = None
        self.export.setEnabled(False)
        self.summary.setText("填写文件后运行仿真，可比较阻抗平台与反射时间。")

    def show_result(self, result):
        self.result = result
        self.export.setEnabled(result is not None)
        if result is None:
            return
        m = result.metrics

        def value(key, unit):
            v = m[key]
            return f"{v:.5g} {unit}" if v is not None else "未定义"

        self.summary.setText(
            f"阻抗 RMSE {value('impedance_rmse_ohm', 'Ω')}，"
            f"最大误差 {value('impedance_max_error_ohm', 'Ω')}\n"
            f"区间最大边沿时间差 {value('edge_time_error_ns', 'ns')}\n"
            f"反射系数 RMSE {m['reflection_rmse']:.5g}\n"
            + "\n".join(result.notes))

    def _export(self):
        if self.result is None:
            return
        suggested = str(Path(self.path.text()).with_suffix(".tdr.csv"))
        path, _ = QFileDialog.getSaveFileName(self, "保存 TDR 对照和测量条件", suggested, "CSV (*.csv)")
        if path:
            try:
                self.result.save(path)
            except OSError as error:
                QMessageBox.warning(self, "TDR 导出", str(error))
