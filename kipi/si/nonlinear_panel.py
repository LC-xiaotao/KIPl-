"""Settings and export for nonlinear PCB, package, receiver and pattern analysis."""

from qtpy.QtCore import QSignalBlocker, Signal
from qtpy.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QVBoxLayout, QWidget,
)

from kipi.si.ibis import read_ibis
from kipi.si.data_export import save_nonlinear_csv as save_nonlinear_csv
from kipi.si.data_export import save_nonlinear_report as save_nonlinear_report
from kipi.si.ibis_fallback import has_fall_back
from kipi.si.nonlinear_pcb import NonlinearSettings
from kipi.si.panel import SignalPanel
from kipi.si.package_panel import PackagePanel
from kipi.si.odt_panel import NLegPanel, ODTPanel


class NonlinearPanel(QGroupBox):
    changed = Signal()

    def __init__(self, parent=None, *, copy_from=None, loss_settings=None):
        super().__init__("非线性 IBIS + PCB 瞬态", parent)
        self.setCheckable(True)
        self.setChecked(False)
        self.setToolTip("联立求解 IBIS 非线性电流、PCB 耦合线路、连续码型及可选动态 ODT。")
        self.copy_from = copy_from
        self.loss_settings = loss_settings
        layout = QVBoxLayout(self)
        self.body = QWidget(self)
        form = QFormLayout(self.body)
        form.setContentsMargins(0, 0, 0, 0)
        self.configuration_note = QLineEdit()
        self.configuration_note.setPlaceholderText("例如：K230 LPDDR4 试算；驱动/ODT 档位尚未核实")
        self.configuration_note.setToolTip("记录器件、接口模式、固件驱动/ODT 档位及依据；"
                                           "内容随 CSV 导出，不代表自动验证。")
        self.configuration_note.textChanged.connect(self.changed)
        form.addRow("器件配置说明", self.configuration_note)
        self.path = QLineEdit()
        self.path.setPlaceholderText("发送器 .ibs")
        self.path.setToolTip("每次运行重读模型；使用同一型号互补驱动 P/N 两路。")
        row = QHBoxLayout()
        row.addWidget(self.path, 1)
        browse = QPushButton("浏览…")
        browse.setToolTip("选择发送器 IBIS 文件并读取模型列表。")
        browse.clicked.connect(self.browse)
        row.addWidget(browse)
        load = QPushButton("加载")
        load.setToolTip("读取手动输入路径中的模型。")
        load.clicked.connect(self.load_models)
        row.addWidget(load)
        form.addRow("模型文件", row)
        self.model = QComboBox()
        self.model.setToolTip("需要两组上升和两组下降 V-T 的 Output/I/O/3-state 模型。")
        form.addRow("发送模型", self.model)
        self.fallback_fixture = QComboBox()
        self.fallback_fixture.addItem("按 IBIS 模型说明选择", "")
        self.fallback_fixture.addItem("V-T 只含父驱动器", "parent_only")
        self.fallback_fixture.addItem("V-T 已含 Fall_back", "includes_fall_back")
        self.fallback_fixture.setToolTip("若夹具波形已含 Fall_back，提取父模型时先扣除"
                                         "按夹具电压重建的辅助电流。")
        form.addRow("Fall_back 夹具 V-T", self.fallback_fixture)

        def update_fallback_fixture():
            self.fallback_fixture.setCurrentIndex(0)
            form.setRowVisible(self.fallback_fixture, bool(self.model.currentData()))

        self._update_fallback_fixture = update_fallback_fixture
        self.model.currentIndexChanged.connect(update_fallback_fixture)
        self.fallback_fixture.currentIndexChanged.connect(self.changed)
        update_fallback_fixture()
        self.corner = QComboBox()
        self.corner.addItems(["typ", "min", "max"])
        self.corner.setToolTip("直接使用对应 corner；C Comp Corner 优先。")
        form.addRow("IBIS 数据列", self.corner)
        copy = QPushButton("复制上方时域发送模型")
        copy.setToolTip("复制上方线性时域的发送文件、模型名和 corner；负载仍使用本组参数。")
        copy.clicked.connect(self._copy)
        form.addRow(copy)
        self.tx_package = PackagePanel("发送封装 RLC（显式绑定引脚）")
        form.addRow(self.tx_package)
        self.tx_package.changed.connect(self.changed)
        self.rx_enabled = QGroupBox("接收 IBIS（钳位 / 端接 / Bus_hold）")
        self.rx_enabled.setToolTip("使用独立接收模型的输入态，不启用 I/O 输出晶体管。")
        self.rx_enabled.setCheckable(True)
        self.rx_enabled.setChecked(False)
        rx_layout = QVBoxLayout(self.rx_enabled)
        rx_body = QWidget(self.rx_enabled)
        rx_form = QFormLayout(rx_body)
        rx_form.setContentsMargins(0, 0, 0, 0)
        rx_layout.addWidget(rx_body)
        rx_body.setVisible(False)
        self.rx_enabled.toggled.connect(rx_body.setVisible)
        self.rx_path, self.rx_model, self.rx_corner = QLineEdit(), QComboBox(), QComboBox()
        self.rx_path.setPlaceholderText("接收器 .ibs；缺少真实模型时请保留手动负载")
        self.rx_path.setToolTip("接收 IBIS 文件路径；每次仿真重新读取并记录 SHA-256。")
        self.rx_model.setToolTip("选择输入态模型，自动接入 Non-Driving/All 的 Dynamic_clamp 与 Bus_hold。")
        self.rx_corner.setToolTip("接收器使用的 typ/min/max 数据列；NA 不回退到 typ。")
        rx_form.addRow("接收文件", self.rx_path)
        rx_load = QPushButton("加载接收模型")
        rx_load.setToolTip("读取接收文件并更新模型与封装列表。")
        rx_load.clicked.connect(self.load_receiver)
        rx_form.addRow(rx_load)
        rx_form.addRow("接收模型", self.rx_model)
        self.rx_corner.addItems(["typ", "min", "max"])
        rx_form.addRow("接收 corner", self.rx_corner)
        self.rx_package = PackagePanel("接收封装 RLC（显式绑定引脚）")
        rx_form.addRow(self.rx_package)
        self.rx_message = QLabel("启用后 C_comp 替代手动接收电容；外部 R 仍接 PCB，模型端接位于 die。")
        self.rx_message.setWordWrap(True)
        rx_form.addRow(self.rx_message)
        form.addRow(self.rx_enabled)
        self.rx_enabled.toggled.connect(self.changed)
        self.rx_path.textChanged.connect(self._receiver_path_changed)
        self.rx_model.currentIndexChanged.connect(self.changed)
        self.rx_corner.currentIndexChanged.connect(self.changed)
        self.rx_package.changed.connect(self.changed)
        spin = SignalPanel._spin
        self.pattern = QComboBox()
        self.pattern.setToolTip("选择单边沿或连续 NRZ 激励；连续码型直接积分并生成有限眼图。")
        for name, value in (("单次互补翻转", "edge"), ("PRBS7（完整 127 位）", "prbs7"),
                            ("交替时钟（32 位）", "clock"), ("自定义二进制码型", "bits")):
            self.pattern.addItem(name, value)
        form.addRow("非线性激励", self.pattern)
        self.bits = QLineEdit("01011010")
        self.bits.setToolTip("包含 0 和 1 的 4–512 位字符串；选择自定义码型时使用。")
        form.addRow("自定义码型", self.bits)
        self.rate = spin(form, "非线性码率", .5, .01, 100., " Gb/s",
                         "连续积分码型；时间自动覆盖预热与测量码元。")
        self.warmup = spin(form, "丢弃开头码元", 16., 1., 512., " bit",
                           "有限码型预热，不声称周期稳态或统计 BER。")
        self.eye_shift = spin(form, "眼图参考延迟微调", 0., -1000., 1000., " ns",
                              "基础参考为 V-T 系数中点加 LC 飞行时间，无时钟恢复。")
        self.overlap = QCheckBox("允许重叠边沿的开关系数叠加近似")
        self.overlap.setToolTip("默认拒绝本征边沿重叠；启用后记录近似，不代表晶体管级过时钟校准。")
        form.addRow(self.overlap)
        self.pattern.currentIndexChanged.connect(self.changed)
        self.bits.textChanged.connect(self.changed)
        self.overlap.toggled.connect(self.changed)
        self.stop = spin(form, "结束时间", 4., .01, 1000., " ns", "保留 V-T 原始延迟，时间应覆盖翻转及反射。")
        self.step = spin(form, "基础时间步", 2., .05, 100., " ps", "自动再以一半时间步复核，导出细网格结果。")
        self.cell = spin(form, "单元延迟上限", 5., .1, 1000., " ps", "长截面分成 LC π 单元，自动减半复核。")
        self.rho = spin(form, "直流铜电阻率", 1.724, 0., 100., " μΩ·cm", "仅信号走线直流电阻；0 表示无铜阻。")
        self.wideband = QCheckBox("非线性计算也使用上方宽带损耗参数")
        self.wideband.setToolTip("启用后采用上方铜电阻率、趋肤和 Debye 介质；不重复添加本组直流铜阻。")
        self.wideband.toggled.connect(lambda enabled: self.rho.setEnabled(not enabled))
        self.wideband.toggled.connect(self.changed)
        form.addRow(self.wideband)
        self.macromodel = QCheckBox("使用完整 PCB＋器件通道的稳定无源宏模型")
        self.macromodel.setToolTip("需要 DC 扫频、足够 IBIS 边沿带宽及上方宽带参数；"
                                   "检查拟合误差与全频无源性。")
        self.macromodel.toggled.connect(self.changed)
        form.addRow(self.macromodel)
        self.series = spin(form, "每路附加串阻", 0., 0., 1e6, " Ω", "位于 die C_comp 后、PCB 近端前。")
        self.load_c = spin(form, "每路接收电容", 3., 0., 1e6, " pF", "手动假设负载，不是接收器 IBIS。")
        self.rx_enabled.toggled.connect(lambda enabled: self.load_c.setEnabled(not enabled))
        self.load = spin(form, "每路接收并阻", 0., 0., 1e6, " Ω", "接至下方偏置电压；0 表示不接。")
        self.bias = spin(form, "接收并阻偏置", .55, -100., 100., " V", "仅在每路接收并阻非零时生效。")
        self.differential = spin(form, "接收跨接电阻", 100., 0., 1e6, " Ω",
                                 "接在 P/N 接收端之间；0 表示不接。")
        self.n_leg, self.odt = NLegPanel(self), ODTPanel(self)
        for panel in (self.n_leg, self.odt):
            form.addRow(panel)
            panel.changed.connect(self.changed)
        self.rx_enabled.toggled.connect(lambda enabled: self.n_leg.load_c.setEnabled(not enabled))
        self.reverse = QCheckBox("反向翻转：P 下降 / N 上升")
        self.reverse.setToolTip("默认 P 上升 / N 下降；每路保留模型各自的 V-T 延迟与波形。")
        form.addRow(self.reverse)
        note = QLabel("默认 PCB LC + 本组直流铜阻；勾选宽带后使用上方趋肤/介质参数并检验正实模型。"
                              "启用器件链时须选择经检查的完整通道宏模型；未经认证不生成非线性结果。"
                              "输出绝对电压；可选独立封装、接收输入态、非对称负载和手动动态 ODT；"
                              "Fall_back 和 Bus_hold 优先使用子模型自身的 V-T，其次使用 Ramp。"
                              "码型直接连续积分；眼图为有限确定性记录，无统计抖动/BER。"
                              "时间步/网格减半的端口电压差须 ≤ max(2 mV, 0.5% VDD)。")
        note.setWordWrap(True)
        form.addRow(note)
        self.message = QLabel()
        self.message.setWordWrap(True)
        form.addRow(self.message)
        layout.addWidget(self.body)
        self.body.setVisible(False)
        self.toggled.connect(self.body.setVisible)
        self.toggled.connect(self.changed)
        self.path.textChanged.connect(self._path_changed)
        for combo in (self.model, self.corner):
            combo.currentIndexChanged.connect(self.changed)
        for control in (self.stop, self.step, self.cell, self.rho, self.series, self.load_c,
                        self.load, self.bias, self.differential, self.rate, self.warmup, self.eye_shift):
            control.valueChanged.connect(self.changed)
        self.reverse.toggled.connect(self.changed)

        def show_pattern_controls():
            continuous = self.pattern.currentData() != "edge"
            for widget in (self.rate, self.warmup, self.eye_shift, self.overlap):
                form.setRowVisible(widget, continuous)
            form.setRowVisible(self.bits, self.pattern.currentData() == "bits")
            form.setRowVisible(self.stop, not continuous)

        self.pattern.currentIndexChanged.connect(show_pattern_controls)
        show_pattern_controls()

    def _path_changed(self):
        self.model.clear()
        self.tx_package.set_file(None)
        self.changed.emit()

    def _receiver_path_changed(self):
        self.rx_model.clear()
        self.rx_package.set_file(None)
        self.changed.emit()

    def load_receiver(self):
        try:
            file = read_ibis(self.rx_path.text().strip())
            self.rx_model.clear()
            self.rx_model.addItems([name for name, model in file.models.items()
                                   if model.model_type.lower() in ("input", "i/o", "3-state", "terminator")])
            self.rx_package.set_file(file)
            self.rx_message.setText("输入态：禁用输出 Pullup/Pulldown，C_comp 替代手动电容；"
                                    "Dynamic_clamp 和 Bus_hold 由接收 die 电压触发，"
                                    "Bus_hold 使用子模型 V-T 或 Ramp，Fall_back 在输入态停用。")
        except (ValueError, OSError) as error:
            self.rx_model.clear()
            self.rx_package.set_file(None)
            self.rx_message.setText("加载失败："+str(error))
        self.changed.emit()

    def browse(self):
        path, _ = QFileDialog.getOpenFileName(self, "IBIS 非线性 PCB 模型", "", "IBIS (*.ibs *.IBS)")
        if path:
            self.path.setText(path)
            self.load_models()

    def load_models(self):
        previous = self.model.currentText()
        try:
            file = read_ibis(self.path.text().strip())
            self.tx_package.set_file(file)
            with QSignalBlocker(self.model):
                self.model.clear()
                for name, model in file.models.items():
                    if model.model_type.lower() in ("output", "i/o", "3-state"):
                        self.model.addItem(name, has_fall_back(model))
                if self.model.findText(previous) >= 0:
                    self.model.setCurrentText(previous)
            self._update_fallback_fixture()
            self.message.setText(f"已读取 {len(file.models)} 个模型；请核对实际接口模式与驱动强度。")
        except (ValueError, OSError) as error:
            self.model.clear()
            self.tx_package.set_file(None)
            self.message.setText("加载失败："+str(error))
        self.changed.emit()

    def _copy(self):
        if self.copy_from:
            path, model, corner = self.copy_from()
            self.path.setText(path)
            self.load_models()
            self.model.setCurrentText(model)
            self.corner.setCurrentText(corner)

    def settings(self):
        if not self.isChecked():
            return None
        result = NonlinearSettings(
            self.path.text().strip(), self.model.currentText(), self.corner.currentText(),
            self.stop.value(), self.step.value(), self.cell.value(), self.load_c.value(), self.load.value(),
            self.differential.value(), self.bias.value(), self.series.value(), self.rho.value(),
            self.reverse.isChecked(), tx_package=self.tx_package.selection(),
            rx_path=self.rx_path.text().strip() if self.rx_enabled.isChecked() else "",
            rx_model=self.rx_model.currentText() if self.rx_enabled.isChecked() else "",
            rx_corner=self.rx_corner.currentText(),
            rx_package=self.rx_package.selection() if self.rx_enabled.isChecked() else None,
            pattern=self.pattern.currentData(), rate_gbps=self.rate.value(), bits=self.bits.text().strip(),
            warmup_bits=int(self.warmup.value()), allow_overlap=self.overlap.isChecked(),
            eye_shift_ns=self.eye_shift.value(),
            wideband=self.loss_settings() if self.wideband.isChecked() and self.loss_settings else None,
            use_macromodel=self.macromodel.isChecked(), n_leg=self.n_leg.settings(), odt=self.odt.settings(),
            configuration_note=self.configuration_note.text().strip(),
            fall_back_fixture_mode=self.fallback_fixture.currentData() if self.model.currentData() else "")
        if self.wideband.isChecked() and (result.wideband is None or not result.wideband.enabled):
            raise ValueError("请先启用上方宽带损耗，或取消非线性宽带选项。")
        if self.rx_enabled.isChecked() and not result.rx_path:
            raise ValueError("请选择接收 IBIS 文件。")
        result.validate()
        return result

    def reset_context(self):
        if self.isChecked():
            self.setChecked(False)
            self.message.setText("PCB 或端口已改变，请核对模型与负载后重新启用。")
