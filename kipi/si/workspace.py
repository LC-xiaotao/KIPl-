"""The SI mode's analysis selector, parameters and matching central results."""

from qtpy.QtWidgets import QCheckBox, QComboBox, QHBoxLayout, QStackedWidget, QVBoxLayout, QWidget

from kipi.gui.report_option import ReportOption
from kipi.si.coupled_panel import CoupledPanel
from kipi.si.panel import SignalPanel
from kipi.si.loss_panel import LossPanel
from kipi.si.ibis_panel import IbisPanel
from kipi.si.report_ai import AssistantConfig


class SIWorkspace(QWidget):
    def __init__(self, parent=None, *, run_task, on_report=None):
        super().__init__(parent)
        self.default_er = 4.3
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.analysis = QComboBox()
        self.analysis.addItems(["单端波形 / TDR / 眼图", "差分与串扰 / 四端口", "IBIS 非线性驱动器校验"])
        self.analysis.setToolTip("切换 SI 分析类型；各页参数和结果分别保留，均显示在主窗口。")
        layout.addWidget(self.analysis)
        bar = QHBoxLayout()
        self.report_option = ReportOption("SI", on_report or (lambda _fmt: None), lambda _fmt: None, self,
            label="导出 SI 报告", tooltip="为当前分析导出 HTML 或 PDF 报告和完整数据 ZIP，包含已生成的眼图。")
        self.ai_summary = QCheckBox("附 AI 摘要")
        self.ai_summary.setToolTip("选中后向已配置的 AI 接口发送本次指标和计算状态，用于报告摘要。")
        self.assistant = AssistantConfig.from_environment()
        self.ai_summary.setVisible(self.assistant is not None)
        bar.addWidget(self.report_option)
        bar.addWidget(self.ai_summary)
        bar.addStretch()
        layout.addLayout(bar)
        self.losses = LossPanel(self)
        layout.addWidget(self.losses)
        self.parameters = QStackedWidget(self)
        self.results_view = QStackedWidget(self)
        self.single = SignalPanel(self, run_task=run_task, loss_panel=self.losses)
        self.coupled = CoupledPanel(self, run_task=run_task, loss_panel=self.losses)
        self.ibis = IbisPanel(self, run_task=run_task)
        for panel in (self.single, self.coupled, self.ibis):
            self.parameters.addWidget(panel)
            self.results_view.addWidget(panel.results_view)
            panel.result_changed.connect(self._update_report)
        layout.addWidget(self.parameters)
        self.analysis.currentIndexChanged.connect(self.parameters.setCurrentIndex)
        self.analysis.currentIndexChanged.connect(self.results_view.setCurrentIndex)
        self.analysis.currentIndexChanged.connect(lambda index: self.losses.setVisible(index != 2))
        self.analysis.currentIndexChanged.connect(self._update_report)
        self._update_report()

    def _update_report(self):
        available = self.active.result is not None
        self.report_option.set_available(available)
        self.ai_summary.setEnabled(available)

    def report_input(self):
        """Capture references to the completed analysis before the worker starts."""
        panel = self.active
        if panel.result is None:
            return None
        if panel is self.single:
            signal, ref, tx, rx = panel.cached[0]
            context = dict(信号网络=signal, 参考网络=ref, 发送焊盘=tx, 接收焊盘=rx)
            return "single", panel.result, context, panel.measurement.result
        if panel is self.coupled:
            m = panel.result["metadata"]
            return "coupled", panel.result, dict(差分网络=" / ".join(m["nets"]), 参考网络=m["reference_net"],
                发送焊盘=" / ".join(m["tx_pads"]), 接收焊盘=" / ".join(m["rx_pads"])), None
        m = panel.result["metadata"]
        return "ibis", panel.result, dict(模型=m["model"], 数据列=m["corner"], 范围="独立 IBIS 夹具"), None

    @property
    def active(self):
        return self.parameters.currentWidget()

    @property
    def run(self):
        return self.active.run

    @property
    def btn_solve(self):
        return self.run

    @property
    def figure(self):
        return self.active.figure

    def set_board(self, snap, default_er):
        self.default_er = default_er
        for panel in (self.single, self.coupled):
            panel.set_board(snap, default_er)

    def open_measurement(self):
        if self.active is self.single:
            self.single.measurement._browse()
        elif self.active is self.coupled:
            self.coupled.browse_measurement()
        else:
            self.ibis.browse()
