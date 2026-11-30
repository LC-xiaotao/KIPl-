"""Explicit component and P/N pin binding for lumped IBIS packages."""

from qtpy.QtCore import QSignalBlocker, Signal
from qtpy.QtWidgets import QComboBox, QFormLayout, QGroupBox, QVBoxLayout, QWidget

from kipi.si.ibis_package import PackageSelection


class PackagePanel(QGroupBox):
    changed = Signal()

    def __init__(self, title, parent=None):
        super().__init__(title, parent)
        self.setCheckable(True)
        self.setChecked(False)
        self.file = None
        layout = QVBoxLayout(self)
        self.body = QWidget(self)
        form = QFormLayout(self.body)
        form.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.body)
        self.body.setVisible(False)
        self.toggled.connect(self.body.setVisible)
        self.component, self.p, self.n = QComboBox(), QComboBox(), QComboBox()
        for label, widget in (("Component", self.component), ("P 引脚", self.p), ("N 引脚", self.n)):
            widget.setToolTip("显式绑定 IBIS 封装引脚；引脚覆盖 RLC 优先，NA 使用所选 corner 的 Package 值。")
            form.addRow(label, widget)
        self.component.currentIndexChanged.connect(self._pins)
        self.p.currentIndexChanged.connect(self.changed)
        self.n.currentIndexChanged.connect(self.changed)
        self.toggled.connect(self.changed)

    def set_file(self, file):
        self.file = file
        with QSignalBlocker(self.component):
            self.component.clear()
            if file:
                self.component.addItems(list(file.components))
        self.setChecked(False)
        self._pins()

    def _pins(self):
        pins = self.file.components.get(self.component.currentText(), {}).get("pins", {}) if self.file else {}
        for widget in (self.p, self.n):
            with QSignalBlocker(widget):
                widget.clear()
                widget.addItem("请选择引脚", "")
                for pin, value in pins.items():
                    if value["model"].upper() not in ("POWER", "GND", "NC"):
                        widget.addItem(pin+" · "+value["signal"], pin)
        self.changed.emit()

    def selection(self):
        return (PackageSelection(self.component.currentText(), self.p.currentData(), self.n.currentData())
                if self.isChecked() else None)
