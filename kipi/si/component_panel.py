"""Explicit device placement and reference-plane controls for coupled frequency analysis."""

from pathlib import Path

from qtpy.QtCore import Signal
from qtpy.QtWidgets import (
    QComboBox, QDoubleSpinBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout,
    QLabel, QLineEdit, QListWidget, QPushButton, QVBoxLayout, QWidget,
)

from kipi.si.components import MAX_MODELS, ModelSpec, ordered_specs

SCOPES = (("pair", "差分四端口"), ("p", "P 路两端口"), ("n", "N 路两端口"),
          ("both", "P/N 各用同型两端口（独立）"))


class ComponentPanel(QGroupBox):
    changed = Signal()

    def __init__(self, parent=None):
        super().__init__("启用过孔 / 连接器模型级联", parent)
        self.setCheckable(True)
        self.setChecked(False)
        self.setToolTip("在所选差分通道的指定位置插入或替换器件模型，可参与差分时域分析；不应用于单端波形页。")
        self._items, self._loading = [], False
        layout = QVBoxLayout(self)
        self.body = QWidget(self)
        body = QVBoxLayout(self.body)
        body.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.body)
        self.list = QListWidget()
        self.list.setMaximumHeight(88)
        self.list.setToolTip("按起点位置级联；同位置按列表先后顺序连接，可用上移/下移调整。")
        body.addWidget(self.list)
        buttons = QHBoxLayout()
        for text, tip, action in (
                ("添加…", "添加单端两端口或四端口 Touchstone 器件文件。", self._add),
                ("移除", "移除选中的级联配置，不删除模型文件。", self._remove),
                ("上移", "调整同位置器件的级联顺序。", lambda: self._move(-1)),
                ("下移", "调整同位置器件的级联顺序。", lambda: self._move(1))):
            button = QPushButton(text)
            button.setToolTip(tip)
            button.clicked.connect(action)
            buttons.addWidget(button)
        body.addLayout(buttons)
        self.editor = QWidget(self)
        form = QFormLayout(self.editor)
        form.setContentsMargins(0, 0, 0, 0)
        self.path = QLineEdit()
        self.path.setToolTip("模型文件路径；运行时重新读取文件并记录内容摘要。")
        form.addRow("模型文件", self.path)
        self.scope = QComboBox()
        for key, label in SCOPES:
            self.scope.addItem(label, key)
        self.scope.setToolTip("四端口可包含器件内部耦合；同型两端口是 P、N 两个独立副本。")
        form.addRow("接法", self.scope)
        self.ports = QLineEdit("1, 2, 3, 4")
        self.ports.setToolTip("四端口按 P近、N近、P远、N远填写；两端口按近、远填写文件端口号。")
        form.addRow("文件端口顺序", self.ports)
        self.start, self.stop = QDoubleSpinBox(), QDoubleSpinBox()
        for name, control in (("路径起点", self.start), ("路径终点", self.stop)):
            control.setRange(0., 100.)
            control.setDecimals(4)
            control.setValue(50.)
            control.setSuffix(" %")
            control.setToolTip("沿 P/N 各自近端到远端的归一化距离。起终点相同为插入，不同为替换整个区间。")
            form.addRow(name, control)
        self.plane = QLineEdit()
        self.plane.setToolTip("记录器件名及模型参考面，说明文件是否包含焊盘/扇出，选择替换区间以避免重复计算。")
        form.addRow("器件 / 参考面", self.plane)
        body.addWidget(self.editor)
        note = QLabel("模型位置需手动核对，不自动绑定 PCB 过孔。两端口单路只支持插入；"
                      "替换会移除两路在该区间的 PCB 参数。文件须覆盖扫频，且通过采样点无源检查。")
        note.setWordWrap(True)
        body.addWidget(note)
        self.message = QLabel()
        self.message.setWordWrap(True)
        layout.addWidget(self.message)
        self.editor.setEnabled(False)
        self.body.setVisible(False)
        self.toggled.connect(self.body.setVisible)
        self.toggled.connect(self._enabled)
        self.list.currentRowChanged.connect(self._select)
        self.scope.currentIndexChanged.connect(self._scope_changed)
        for control in (self.path, self.ports, self.plane):
            control.textChanged.connect(self._save)
        for control in (self.start, self.stop):
            control.valueChanged.connect(self._save)

    def _enabled(self):
        self.message.clear()
        self.changed.emit()

    def _add(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择器件模型", "", "Touchstone (*.s2p *.s4p *.ts)")
        if path:
            two = Path(path).suffix.lower() == ".s2p"
            self.add_model(ModelSpec(path, (0, 1) if two else (0, 1, 2, 3),
                                     scope="both" if two else "pair"))

    def add_model(self, spec):
        if len(self._items) >= MAX_MODELS:
            self.message.setText(f"最多添加 {MAX_MODELS} 个模型。")
            return
        # Keep text edits even while a row is incomplete; validate only when running.
        self._items.append(dict(path=spec.path, ports=", ".join(str(p+1) for p in spec.ports),
                                scope=spec.scope, start=spec.start, stop=spec.stop,
                                reference_plane=spec.reference_plane, label=spec.label))
        self.list.addItem("")
        self._update_label(len(self._items) - 1)
        self.list.setCurrentRow(len(self._items) - 1)
        self.changed.emit()

    def _update_label(self, index):
        data = self._items[index]
        self.list.item(index).setText(f"{index+1}. {Path(data['path']).name} · "
                                      f"{data['start']*100:g}–{data['stop']*100:g}%")

    def _select(self, index):
        self.editor.setEnabled(index >= 0)
        if index < 0:
            return
        data = self._items[index]
        self._loading = True
        try:
            self.path.setText(data["path"])
            self.scope.setCurrentIndex(self.scope.findData(data["scope"]))
            self.ports.setText(data["ports"])
            self.start.setValue(data["start"] * 100)
            self.stop.setValue(data["stop"] * 100)
            self.plane.setText(data["reference_plane"])
        finally:
            self._loading = False

    def _scope_changed(self):
        if not self._loading:
            self.ports.setText("1, 2, 3, 4" if self.scope.currentData() == "pair" else "1, 2")
            self._save()

    def _save(self):
        index = self.list.currentRow()
        if self._loading or index < 0:
            return
        self._items[index].update(path=self.path.text().strip(), ports=self.ports.text(),
                                  scope=self.scope.currentData(), start=self.start.value()/100,
                                  stop=self.stop.value()/100, reference_plane=self.plane.text().strip())
        self._update_label(index)
        self.message.clear()
        self.changed.emit()

    def _remove(self):
        index = self.list.currentRow()
        if index >= 0:
            self._items.pop(index)
            self.list.takeItem(index)
            for row in range(len(self._items)):
                self._update_label(row)
            self._select(self.list.currentRow())
            self.changed.emit()

    def _move(self, delta):
        index = self.list.currentRow()
        target = index + delta
        if 0 <= index < len(self._items) and 0 <= target < len(self._items):
            self._items[index], self._items[target] = self._items[target], self._items[index]
            self._update_label(index)
            self._update_label(target)
            self.list.setCurrentRow(target)
            self.changed.emit()

    def reset_context(self):
        if self.isChecked():
            self.setChecked(False)
            self.message.setText("PCB、网络或端口已变化，请核对器件参考面与位置后重新启用。")

    def specs(self):
        if not self.isChecked():
            return ()
        if not self._items:
            raise ValueError("已启用器件级联，请先添加模型或关闭该选项。")
        result = []
        for data in self._items:
            try:
                ports = tuple(int(v.strip()) - 1 for v in data["ports"].replace("，", ",").split(","))
            except ValueError as error:
                raise ValueError("器件端口顺序需填写逗号分隔的整数。") from error
            result.append(ModelSpec(**{**data, "ports": ports}))
        return tuple(ordered_specs(result))
