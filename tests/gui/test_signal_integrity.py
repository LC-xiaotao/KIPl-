"""Toolbar entry, board import, worker delivery and trace-to-board interaction."""

import os
import time
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
import numpy as np

pytest.importorskip("qtpy")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from qtpy.QtWidgets import QApplication
from qtpy.QtCore import QCoreApplication, QEvent

from kipi.gui.main_window import MainWindow
from kipi.sources.registry import open_board
from kipi.core.model.touchstone import write
from kipi.si.report import prepare_report, write_report


@pytest.fixture(autouse=True)
def dispose_si_windows(monkeypatch):
    """Release canvases/queued Qt callbacks before interpreter shutdown on Windows."""
    app = QApplication.instance() or QApplication([])
    previous = set(app.topLevelWidgets())
    yield
    for widget in app.topLevelWidgets():
        if widget not in previous:
            widget.close()
            widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    app.processEvents()


def test_si_toolbar_and_step_board(monkeypatch, no_3d, tmp_path):
    app = QApplication.instance() or QApplication([])
    demo = Path(__file__).parents[2] / "examples/validation/single_ended_si/stepped_line.kipi.json"
    snap = open_board(demo).load()
    w = MainWindow()
    assert not w.si_panel.run.isEnabled()
    monkeypatch.setattr(w, "sync_nets", lambda: None)
    w._set_snapshot(snap)

    def exercise(dialog):
        assert dialog.net.currentText() == "CLK" and dialog.ref.currentText() == "GND"
        assert dialog.tx.currentData() == "TX.1" and dialog.rx.currentData() == "RX.1"
        dialog.run.click()
        assert w._busy() and not w._mode_button("noise").isEnabled()
        assert w.act_cancel.isEnabled()
        deadline = time.monotonic() + 30
        while dialog.task is not None and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.005)
        assert dialog.result is not None, dialog.status.text()
        assert dialog.result.eye and len(dialog.result.receiver_v) == 3
        held = dialog.result
        w.set_mode("noise")
        w.set_mode("si")
        assert dialog.result is held and w.views.currentWidget() is w.si_panel.results_view
        dialog.show_tx.setChecked(True)
        assert len(dialog.wave.lines) == 7   # threshold, three RX and three TX
        dialog._click(SimpleNamespace(inaxes=dialog.tdr, xdata=.3, button=1))
        assert dialog.marker and "F.Cu" in dialog.location.text()
        dialog._click(SimpleNamespace(inaxes=dialog.tdr, xdata=1000, button=1))
        assert dialog.marker is None
        measurement = dialog.measurement
        data = tmp_path / "through.s2p"
        s = np.zeros((1001, 2, 2), complex)
        s[:, 0, 1] = s[:, 1, 0] = 1
        write(data, np.linspace(0, 10e9, len(s)), s)
        monkeypatch.setattr("qtpy.QtWidgets.QFileDialog.getOpenFileName",
                            lambda *a: (str(data), ""))
        measurement._browse()
        assert dialog.result is None and not measurement.export.isEnabled()
        measurement.plane.setText("TX.1 / RX.1")
        measurement.deembedding.setText("Synthetic fixture")
        measurement.termination.setText("50 ohm")
        dialog.run.click()
        deadline = time.monotonic() + 30
        while dialog.task is not None and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.005)
        assert dialog.result is not None, dialog.status.text()
        assert measurement.result is not None and measurement.export.isEnabled()
        assert len(dialog.tdr.lines) == 2 and "RMSE" in measurement.summary.text()
        old_comparison = measurement.result.simulated_rho.copy()
        w.si_panel.losses.setChecked(True)
        assert dialog.result is None and measurement.result is None
        dialog.run.click()
        deadline = time.monotonic() + 30
        while dialog.task is not None and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.005)
        assert dialog.result is not None and dialog.result.settings.losses.enabled
        assert measurement.result.metadata["losses"]["enabled"]
        assert not np.allclose(old_comparison, measurement.result.simulated_rho)
        output = tmp_path / "comparison.csv"
        monkeypatch.setattr("qtpy.QtWidgets.QFileDialog.getSaveFileName",
                            lambda *a: (str(output), ""))
        measurement.export.click()
        assert "TX.1 / RX.1" in output.read_text(encoding="utf8")
        measurement.delay.setValue(.1)
        assert measurement.result is None and not measurement.export.isEnabled()
        dialog.rx.setCurrentIndex(dialog.tx.currentIndex())
        assert dialog.result is None and not dialog.run.isEnabled()
        return 0

    w._mode_button("si").click()
    assert w.mode == "si" and w.si_panel.window() is w
    exercise(w.si_panel.single)
    w._set_snapshot(snap)
    assert w.si_panel.single.result is None and w.si_panel.single.cached is None
    w.close()


def test_device_editor_order_invalid_rows_and_context_reset():
    from kipi.si.component_panel import ComponentPanel
    from kipi.si.components import ModelSpec
    app = QApplication.instance() or QApplication([])
    panel = ComponentPanel()
    panel.setChecked(True)
    with pytest.raises(ValueError, match="先添加"):
        panel.specs()
    for name in ("A", "B", "C"):
        panel.add_model(ModelSpec(name + ".s2p", (0, 1), scope="both"))
    panel._move(-1)
    assert [s.path for s in panel.specs()] == ["A.s2p", "C.s2p", "B.s2p"]
    panel.list.setCurrentRow(0)
    panel._remove()
    assert [s.path for s in panel.specs()] == ["C.s2p", "B.s2p"]
    assert panel.path.text() == panel.specs()[panel.list.currentRow()].path
    panel.ports.setText("1, oops")
    with pytest.raises(ValueError, match="整数"):
        panel.specs()
    panel.setChecked(False)
    assert panel.specs() == ()  # unused invalid edits cannot block PCB-only simulation
    panel.setChecked(True)
    panel.scope.setCurrentIndex(panel.scope.findData("pair"))
    assert panel.specs()[panel.list.currentRow()].ports == (0, 1, 2, 3)
    panel.reset_context()
    assert not panel.isChecked() and "重新启用" in panel.message.text()
    panel._remove()
    panel._remove()
    assert panel.list.count() == 0 and not panel.editor.isEnabled()
    app.processEvents()
    panel.close()


def test_device_cascade_solve_export_cache_and_route_change(monkeypatch, no_3d, tmp_path):
    import json
    from tests.accuracy.test_si_coupled import pair_board
    from tests.accuracy.test_si_components import abcd_s, device
    from kipi.core.model.touchstone import read
    from kipi.si.components import ModelSpec
    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    monkeypatch.setattr(w, "sync_nets", lambda: None)
    w._set_snapshot(pair_board())
    w.set_mode("si")
    workspace = w.si_panel
    workspace.analysis.setCurrentIndex(1)
    p = workspace.coupled
    p.nets[0].setCurrentText("CLK")
    p.nets[1].setCurrentText("CLK_N")
    for combo, pad in zip((*p.txs, *p.rxs), ("TX.1", "TX.1N", "RX.1", "RX.1N")):
        combo.setCurrentIndex(combo.findData(pad))
    f = np.linspace(0., 10e9, 1001)
    file = write(tmp_path / "synthetic-device.s2p", f, abcd_s(device(f)))
    p.components.setChecked(True)
    p.components.add_model(ModelSpec(str(file), (0, 1), scope="both",
                                    reference_plane="解析验证器件 / 合成数据"))
    workspace.losses.setChecked(True)

    def solve():
        w._solve_shortcut()
        deadline = time.monotonic() + 30
        while (p.task is not None or w._busy()) and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.005)
        assert p.task is None and p.result is not None, p.status.text()

    solve()
    result = p.result
    assert abs(result["s"] - result["pcb_only"]).max() > .02
    assert len(p.differential.lines) == 6  # two quantities, full/device-loss/PCB-only curves
    assert sum(t.get_text() == "M1" for t in p.board.texts) == 2
    assert result["metadata"]["components"][0]["ports"] == [1, 2]
    output = tmp_path / "composed.s4p"
    monkeypatch.setattr("qtpy.QtWidgets.QFileDialog.getSaveFileName", lambda *a: (str(output), ""))
    p.export_s.click()
    np.testing.assert_allclose(read(output).s, result["s"], atol=2e-11)
    metadata = json.loads(output.read_text(encoding="ascii").splitlines()[0][len("! KiPI metadata "):])
    assert "合成数据" in metadata["components"][0]["reference_plane"]
    assert len(metadata["components"][0]["sha256_utf8"]) == 64
    output = tmp_path / "composed.csv"
    p.export_csv.click()
    assert "pcb_only_Sdd21_real" in output.read_text(encoding="utf-8-sig")
    assert "lossless_Sdd21_real" in output.read_text(encoding="utf-8-sig")
    # The same device now affects matched-port time waveforms and the PRBS7 eye.
    p.stop.setValue(10.)
    p.transient.setChecked(True)
    assert p.start.value() == 0. and p.components.isChecked()
    p.domain.setCurrentIndex(1)
    solve()
    time_result = p.result["time"]
    assert time_result is not None, p.status.text()
    assert time_result.eye_v.shape[0] == 127 and p.export_time.isEnabled() and p.export_eye.isEnabled()
    assert p.result["time_pcb"] is not None and not p.quantity.isEnabled()
    assert len(p.differential.lines) == 5
    assert time_result.metrics["eye_height_at_half_ui_v"] > 0.
    assert "time_domain_check" in p.result["metadata"]["components"][0]
    output = tmp_path / "time.csv"
    p.export_time.click()
    data = output.read_text(encoding="utf-8-sig")
    assert "sim_rx_diff_v" in data and "pcb_only_pulse_diff_v" in data
    record = json.loads(data.splitlines()[0][2:])
    assert record["checks"]["broadband_causality_proven"] is False
    output = tmp_path / "eye.csv"
    p.export_eye.click()
    assert "pcb_only_bit_126_v" in output.read_text(encoding="utf-8-sig")
    p.domain.setCurrentIndex(0)
    assert p.quantity.isEnabled() and p.result["time"] is time_result
    report = write_report(tmp_path/"linear-report.html", prepare_report("coupled", p.result, {}))
    content = report.read_text(encoding="utf8")
    assert "<h3>线性 PRBS7 眼图</h3>" in content and "<h3>纯 PCB 参考 PRBS7 眼图</h3>" in content
    with ZipFile(report.with_suffix(".zip")) as archive:
        with archive.open("linear-eye.csv") as stream:
            eye_samples = np.loadtxt(stream, delimiter=",", skiprows=2, encoding="utf-8-sig")
    baseline = p.result["time_pcb"]
    np.testing.assert_array_equal(eye_samples, np.column_stack((time_result.eye_phase,
                                                               time_result.eye_v.T, baseline.eye_v.T)))
    p.transient.rise.setValue(10.)
    assert p.result is None and not p.export_time.isEnabled()
    p.run.click()
    assert p.task is None and "带宽不足" in p.status.text()
    p.transient.rise.setValue(200.)
    # A passive, noncausal device is allowed in frequency analysis, but no eye is drawn.
    from tests.accuracy.test_si_time_domain import delayed
    advanced = write(tmp_path / "advanced.s4p", f, delayed(f, -.8e-9))
    p.components._remove()
    p.components.add_model(ModelSpec(str(advanced), start=.5, stop=.5))
    solve()
    assert p.result is not None and p.result["time"] is None
    assert "提前响应" in p.result["time_error"] and "频域结果保留" in p.status.text()
    assert p.export_s.isEnabled() and not p.export_eye.isEnabled()
    missing_eye = prepare_report("coupled", p.result, {})
    assert missing_eye.checks["linear_eye"] == "unavailable"
    assert any(p.result["time_error"] in note for note in missing_eye.eye_notes)
    p.transient.setChecked(False)
    p.components._remove()
    p.components.add_model(ModelSpec(str(file), (0, 1), scope="both"))
    p.stop.setValue(2.)
    p.start.setValue(1.)
    cached = p.cached
    p.components.start.setValue(25.)
    p.components.stop.setValue(25.)
    assert p.result is None and p.cached is cached and p.components.isChecked()
    solve()
    assert p.result["channel"] is cached[1]
    w.set_mode("noise")
    w.set_mode("si")
    assert p.components.isChecked() and p.result is not None
    p.components.setChecked(False)
    solve()
    np.testing.assert_allclose(p.result["s"], result["pcb_only"], atol=1e-11)
    assert p.result["pcb_only"] is None and p.result["metadata"]["components"] == []
    p.components.setChecked(True)
    p.rxs[0].setCurrentIndex(1 - p.rxs[0].currentIndex())
    assert not p.components.isChecked() and p.result is None
    p.components.setChecked(True)
    w._set_snapshot(pair_board())
    assert not p.components.isChecked() and p.cached is None
    w.close()


def test_ibis_and_manual_terminals_in_main_si(monkeypatch, no_3d, tmp_path):
    import json
    from tests.accuracy.test_si_coupled import pair_board
    from tests.accuracy.test_si_ibis import FIXTURE
    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    monkeypatch.setattr(w, "sync_nets", lambda: None)
    w._set_snapshot(pair_board())
    w.set_mode("si")
    w.si_panel.analysis.setCurrentIndex(1)
    p = w.si_panel.coupled
    p.nets[0].setCurrentText("CLK")
    p.nets[1].setCurrentText("CLK_N")
    for combo, pad in zip((*p.txs, *p.rxs), ("TX.1", "TX.1N", "RX.1", "RX.1N")):
        combo.setCurrentIndex(combo.findData(pad))
    p.stop.setValue(10.)
    p.transient.setChecked(True)
    p.domain.setCurrentIndex(1)
    term = p.transient.terminals

    def solve():
        p.run.click()
        deadline = time.monotonic()+30
        while (p.task is not None or w._busy()) and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.005)
        assert p.task is None and p.result is not None, p.status.text()
        return p.result

    matched = solve()
    assert matched["time"] is not None
    term.setChecked(True)
    assert "源开路" in p.transient.swing_label.text() and p.transient.swing.isEnabled()
    term.source.setValue(50.)
    term.load.setValue(50.)
    term.differential.setValue(0.)
    term.load_c.setValue(0.)
    p.transient.swing.setValue(2.)
    manual = solve()
    assert manual["time"] is not None, p.status.text()
    assert manual["channel"] is matched["channel"]
    np.testing.assert_allclose(manual["s"], matched["s"], atol=1e-12)
    np.testing.assert_allclose(manual["time"].eye_v, matched["time"].eye_v, atol=1e-10)
    assert "TX pin differential" in [line.get_label() for line in p.differential.lines]
    term.mode.setCurrentIndex(1)
    assert not p.transient.swing.isEnabled()
    assert "IBIS" in p.transient.swing_label.text()
    # Browse and explicit path loading both fill model selectors.
    monkeypatch.setattr("qtpy.QtWidgets.QFileDialog.getOpenFileName", lambda *a: (str(FIXTURE), ""))
    term._browse(0)
    term.paths[1].setText(str(FIXTURE))
    term.load_models(1)
    assert term.models[0].currentText() == "SYN_TX" and term.models[1].currentText() == "SYN_RX"
    term.load.setValue(0.)
    term.differential.setValue(100.)
    estimated = solve()
    assert estimated["time"] is not None, p.status.text()
    assert estimated["time"].settings.swing_v == pytest.approx(3.6)
    assert "IBIS 静态线性估算" in p.status.text()
    metadata = estimated["metadata"]["time_domain"]["terminals"]
    assert metadata["values"]["source_ohm"] == pytest.approx(25.)
    assert len(metadata["tx"]["sha256"]) == 64 and metadata["tx"]["model"] == "SYN_TX"
    output = tmp_path/"ibis-time.csv"
    monkeypatch.setattr("qtpy.QtWidgets.QFileDialog.getSaveFileName", lambda *a: (str(output), ""))
    p.export_time.click()
    data = output.read_text(encoding="utf-8-sig")
    assert "sim_source_diff_v" in data and "sim_tx_diff_v" in data and "sim_reflected_diff_v" not in data
    record = json.loads(data.splitlines()[0][2:])
    assert record["channel"]["time_domain"]["terminals"]["kind"].startswith("IBIS static")
    term.corner.setCurrentText("min")
    assert p.result is None and not p.export_eye.isEnabled()
    minimum = solve()
    assert minimum["time"].settings.swing_v == pytest.approx(3.3)
    assert minimum["time"].metrics["terminations"]["source_ohm"] == pytest.approx(35.)
    assert minimum["time"].metrics["eye_height_at_half_ui_v"] < estimated["time"].metrics[
        "eye_height_at_half_ui_v"]
    # Resolve files fresh, and retain valid frequency data on a terminal model error.
    term.paths[0].setText(str(tmp_path/"missing.ibs"))
    assert term.models[0].count() == 0
    failed = solve()
    assert failed["time"] is None and failed["time_error"]
    assert p.export_s.isEnabled() and not p.export_time.isEnabled()
    p.transient.setChecked(False)
    assert solve()["time"] is None  # unused bad file cannot block frequency analysis
    p.rxs[0].setCurrentIndex(1-p.rxs[0].currentIndex())
    assert not term.isChecked() and "重新启用" in term.message.text()
    w.close()


def test_coupled_analysis_switch_solve_measurement_and_export(monkeypatch, no_3d, tmp_path):
    from tests.accuracy.test_si_coupled import pair_board
    from kipi.core.model.touchstone import read
    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    monkeypatch.setattr(w, "sync_nets", lambda: None)
    snap = pair_board()
    w._set_snapshot(snap)
    w.set_mode("si")
    workspace = w.si_panel
    workspace.analysis.setCurrentIndex(1)
    p = workspace.coupled
    assert workspace.active is p and workspace.results_view.currentWidget() is p.results_view
    assert p.run.isEnabled() and not p.export_s.isEnabled()
    p.nets[0].setCurrentText("CLK")
    p.nets[1].setCurrentText("CLK_N")
    for combo, pad in zip((*p.txs, *p.rxs), ("TX.1", "TX.1N", "RX.1", "RX.1N")):
        combo.setCurrentIndex(combo.findData(pad))

    def solve():
        w._solve_shortcut()
        assert w._busy() and not workspace.analysis.isEnabled()
        deadline = time.monotonic() + 30
        while (w._busy() or p.task is not None) and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.005)
        assert p.task is None and p.result is not None, p.status.text()

    solve()
    held = p.result
    assert p.export_s.isEnabled() and len(p.crosstalk.lines) == 2
    workspace.analysis.setCurrentIndex(0)
    assert workspace.active is workspace.single
    workspace.single.driver.setValue(35.)
    w.set_mode("noise")
    w.set_mode("si")
    workspace.analysis.setCurrentIndex(1)
    assert p.result is held and workspace.single.driver.value() == 35.
    output = tmp_path / "coupled.s4p"
    monkeypatch.setattr("qtpy.QtWidgets.QFileDialog.getSaveFileName", lambda *a: (str(output), ""))
    p.export_s.click()
    np.testing.assert_allclose(read(output).s, held["s"], atol=1e-11)
    # A synthetic self-comparison exercises the UI only; analytical backend tests
    # independently validate the physics and reference-impedance transformation.
    monkeypatch.setattr("qtpy.QtWidgets.QFileDialog.getOpenFileName", lambda *a: (str(output), ""))
    workspace.open_measurement()
    assert p.result is None and not p.export_csv.isEnabled()
    p.plane.setText("Synthetic test / terminal pads")
    solve()
    assert len(p.crosstalk.lines) == 4 and "RMSE" in p.status.text()
    assert max(p.result["metadata"]["complex_rmse"].values()) < 1e-10
    output = tmp_path / "comparison.csv"
    p.export_csv.click()
    assert "measured_NEXT_real" in output.read_text(encoding="utf-8-sig")
    assert "Synthetic test" in output.read_text(encoding="utf-8-sig")
    p.path.clear()
    workspace.losses.setChecked(True)
    assert workspace.single.losses is p.losses and workspace.single.result is None
    solve()
    assert p.result["lossless"] is not None and len(p.crosstalk.lines) == 4
    assert p.result["metadata"]["losses"]["tan_delta"] == .02
    held = p.result
    p.quantity.setCurrentIndex(2)
    assert p.result is held and p.differential.get_ylabel() == "Group delay (ps)"
    assert len(p.differential.lines) == 2
    p.export_csv.click()
    data = output.read_text(encoding="utf-8-sig")
    assert "lossless_Sdd21_real" in data and "sim_Sdd21_group_delay_ps" in data
    workspace.analysis.setCurrentIndex(0)
    assert workspace.losses.isChecked()
    workspace.analysis.setCurrentIndex(1)
    workspace.losses.tan_delta.setValue(.5)
    assert p.result is None
    p.run.click()
    assert p.task is None and "输入有误" in p.status.text()
    workspace.losses.setChecked(False)
    solve()
    assert p.result["lossless"] is None  # disabled invalid material entries do not block the baseline
    workspace.losses.tan_delta.setValue(.02)
    w._set_snapshot(snap)
    assert p.result is None and p.cached is None and not p.export_s.isEnabled()
    p.stop.setValue(.00001)
    assert not p.run.isEnabled()
    w.close()


def test_ibis_driver_testbench_embedded_solve_export_and_invalid_model(monkeypatch, no_3d, tmp_path):
    import json
    from tests.accuracy.test_si_coupled import pair_board
    from tests.accuracy.test_si_ibis_switching import FIXTURE
    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    monkeypatch.setattr(w, "sync_nets", lambda: None)
    w._set_snapshot(pair_board())
    w.set_mode("si")
    workspace = w.si_panel
    workspace.analysis.setCurrentIndex(2)
    p = workspace.ibis
    assert workspace.active is p and workspace.results_view.currentWidget() is p.results_view
    assert workspace.losses.isHidden() and p.window() is w
    p.path.setText(str(FIXTURE))
    p.load_models()
    p.selector.setCurrentText("SYNTHETIC_TX")
    assert p.model.currentText() == "SYN_TX"
    p.bias.setValue(.9)
    w._solve_shortcut()
    deadline = time.monotonic()+40
    while (p.task is not None or w._busy()) and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.005)
    assert p.result is not None, p.status.text()
    assert p.export.isEnabled() and len(p.axes[0, 0].lines) == 5
    assert len(p.axes[1, 1].lines) == 2
    assert p.result["metadata"]["sha256"] and "NOT a PCB" in p.result["metadata"]["kind"]
    assert max(e["max_error_v"] for e in p.result["edges"]["rising"]["errors"]) < 1e-4
    output = tmp_path/"driver.csv"
    monkeypatch.setattr("qtpy.QtWidgets.QFileDialog.getSaveFileName", lambda *a: (str(output), ""))
    p.export.click()
    data = output.read_text(encoding="utf-8-sig")
    assert "fixture_2_replayed_v" in data and "k_pullup" in data
    assert json.loads(data.splitlines()[0][2:])["model"] == "SYN_TX"
    held = p.result
    workspace.analysis.setCurrentIndex(1)
    assert not workspace.losses.isHidden()
    workspace.analysis.setCurrentIndex(2)
    assert p.result is held
    p.capacitance.setValue(4.)
    assert p.result is None and not p.export.isEnabled()
    p.corner.setCurrentText("min")
    p.run.click()
    deadline = time.monotonic()+20
    while (p.task is not None or w._busy()) and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.005)
    assert p.result is None and "NA" in p.status.text()
    p.path.setText(str(tmp_path/"missing.ibs"))
    assert not p.run.isEnabled()
    p.load_models()
    assert "加载失败" in p.status.text()
    w.close()


def test_nonlinear_pcb_solve_switch_export_and_rejected_chain(monkeypatch, no_3d, tmp_path):
    import json
    from tests.accuracy.test_si_coupled import pair_board
    from tests.accuracy.test_si_ibis_switching import FIXTURE
    from kipi.si.components import ModelSpec
    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    monkeypatch.setattr(w, "sync_nets", lambda: None)
    w._set_snapshot(pair_board())
    w.set_mode("si")
    w.si_panel.analysis.setCurrentIndex(1)
    p = w.si_panel.coupled
    p.nets[0].setCurrentText("CLK")
    p.nets[1].setCurrentText("CLK_N")
    for combo, pad in zip((*p.txs, *p.rxs), ("TX.1", "TX.1N", "RX.1", "RX.1N")):
        combo.setCurrentIndex(combo.findData(pad))
    nl = p.nonlinear
    assert not nl.isChecked()
    p.transient.terminals.paths[0].setText(str(FIXTURE))
    p.transient.terminals.load_models(0)
    nl._copy()
    assert nl.model.currentText() == "SYN_TX"
    nl.stop.setValue(2.5)
    nl.setChecked(True)
    p.domain.setCurrentIndex(2)
    assert not p.transient.isChecked()  # no fabricated nonlinear eye from the linear path

    def solve():
        w._solve_shortcut()
        deadline = time.monotonic()+40
        while (p.task is not None or w._busy()) and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.005)
        assert p.task is None and p.result is not None, p.status.text()
        return p.result

    result = solve()
    assert result["nonlinear"] is not None, p.status.text()
    assert result["time"] is None and not p.export_eye.isEnabled()
    assert p.export_nonlinear.isEnabled() and len(p.differential.lines) == 3
    assert len(p.crosstalk.lines) == 4 and not p.quantity.isEnabled()
    assert result["nonlinear"]["metadata"]["refinement"]["passed"]
    edge_only = prepare_report("coupled", result, {})
    assert edge_only.checks["nonlinear_eye"] == "not_requested"
    assert any("单次互补翻转" in note for note in edge_only.eye_notes)
    assert all(plot.eye is None for plot in edge_only.plots)
    output = tmp_path/"pcb-transient.csv"
    monkeypatch.setattr("qtpy.QtWidgets.QFileDialog.getSaveFileName", lambda *a: (str(output), ""))
    p.export_nonlinear.click()
    data = output.read_text(encoding="utf-8-sig")
    assert "first_cell_p_a" in data and "tx_die_p_v" in data and "p_k_pullup" in data
    record = json.loads(data.splitlines()[0][2:])
    assert record["nonlinear"]["source"]["model"] == "SYN_TX"
    p.domain.setCurrentIndex(0)
    assert p.quantity.isEnabled() and p.result is result
    p.domain.setCurrentIndex(2)
    nl.differential.setValue(50.)
    assert p.result is None and not p.export_nonlinear.isEnabled()
    other = solve()
    assert other["channel"] is result["channel"]
    assert (other["nonlinear"]["metadata"]["metrics"]["rx_differential_final_v"]
            < result["nonlinear"]["metadata"]["metrics"]["rx_differential_final_v"])
    # Package, receiver and wideband states all participate in a continuous solve.
    packaged = tmp_path/"packaged.ibs"
    content = FIXTURE.read_text().replace("1 TX SYN_TX 0 0 0",
        "1 TX SYN_TX .5 1n .5p\n3 TX_N SYN_TX .6 1.1n .6p")
    content = content.replace("2 RX SYN_RX 0 0 0",
        "2 RX SYN_RX .4 1n .5p\n4 RX_N SYN_RX .4 1n .5p")
    packaged.write_text(content)
    nl.path.setText(str(packaged))
    nl.load_models()
    nl.rx_path.setText(str(packaged))
    nl.load_receiver()
    nl.rx_enabled.setChecked(True)
    for package, pins in ((nl.tx_package, ("1", "3")), (nl.rx_package, ("2", "4"))):
        package.p.setCurrentIndex(package.p.findData(pins[0]))
        package.n.setCurrentIndex(package.n.findData(pins[1]))
        package.setChecked(True)
    nl.pattern.setCurrentIndex(nl.pattern.findData("bits"))
    nl.bits.setText("0101")
    nl.warmup.setValue(2)
    nl.rate.setValue(1.)
    nl.step.setValue(4.)
    w.si_panel.losses.setChecked(True)
    nl.wideband.setChecked(True)
    p.domain.setCurrentIndex(3)
    advanced = solve()
    nl_result = advanced["nonlinear"]
    assert nl_result is not None, p.status.text()
    assert nl_result["metadata"]["tx_package"]["enabled"]
    assert nl_result["metadata"]["receiver"]["model"] == "SYN_RX"
    assert nl_result["metadata"]["wideband"]["enabled"]
    assert len(p.differential.lines) == 4 and len(p.crosstalk.lines) == 6
    assert p.export_nonlinear_eye.isEnabled() and not p.export_eye.isEnabled()
    p.export_nonlinear_eye.click()
    eye_csv = output.read_text(encoding="utf-8-sig")
    assert "phase_ui,bit_000_0_v" in eye_csv
    assert json.loads(eye_csv.splitlines()[0][2:])["nonlinear"]["eye"]["eye_height_at_half_ui_v"] > 0
    report = write_report(tmp_path/"nonlinear-report.html", prepare_report("coupled", advanced, {}))
    assert "<h3>非线性有限码型眼图</h3>" in report.read_text(encoding="utf8")
    with ZipFile(report.with_suffix(".zip")) as archive:
        assert archive.read("nonlinear-eye.csv").decode("utf-8-sig").splitlines() == eye_csv.splitlines()
    # Do not silently leave a user-enabled device out of the nonlinear circuit.
    f = np.linspace(0., 10e9, 101)
    s = np.zeros((len(f), 4, 4), complex)
    s[:, 2, 0] = s[:, 0, 2] = s[:, 3, 1] = s[:, 1, 3] = 1.
    model = write(tmp_path/"through.s4p", f, s)
    p.components.add_model(ModelSpec(str(model)))
    p.components.setChecked(True)
    failed = solve()
    assert failed["nonlinear"] is None and "器件链" in failed["nonlinear_error"]
    assert p.export_s.isEnabled() and not p.export_nonlinear.isEnabled()
    nl.macromodel.setChecked(True)
    p.start.setValue(0.)
    p.stop.setValue(10.)
    p.points.setValue(201)
    with_macro = solve()
    assert with_macro["nonlinear"] is not None, p.status.text()
    macro_info = with_macro["nonlinear"]["metadata"]["macromodel"]
    assert macro_info["stable"] and macro_info["passive"] and macro_info["max_s_error"] <= .005
    assert with_macro["nonlinear"]["current_kind"] == "full-channel near-port input"
    p.components.setChecked(False)
    nl.macromodel.setChecked(False)
    nl.corner.setCurrentText("min")
    failed = solve()
    assert failed["nonlinear"] is None and "NA" in failed["nonlinear_error"]
    p.rxs[0].setCurrentIndex(1-p.rxs[0].currentIndex())
    assert not nl.isChecked() and "重新启用" in nl.message.text()
    w.close()


def test_dynamic_odt_asymmetry_and_bandwidth_diagnostic_export(monkeypatch, no_3d, tmp_path):
    import json
    from tests.accuracy.test_si_coupled import pair_board
    from tests.accuracy.test_si_ibis_switching import FIXTURE

    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    monkeypatch.setattr(w, "sync_nets", lambda: None)
    w._set_snapshot(pair_board())
    w.set_mode("si")
    w.si_panel.analysis.setCurrentIndex(1)
    p = w.si_panel.coupled
    p.nets[0].setCurrentText("CLK")
    p.nets[1].setCurrentText("CLK_N")
    for combo, pad in zip((*p.txs, *p.rxs), ("TX.1", "TX.1N", "RX.1", "RX.1N")):
        combo.setCurrentIndex(combo.findData(pad))
    nl = p.nonlinear
    nl.path.setText(str(FIXTURE))
    nl.load_models()
    nl.setChecked(True)
    nl.stop.setValue(2.5)
    nl.n_leg.setChecked(True)
    nl.n_leg.series.setValue(25.)
    nl.odt.setChecked(True)
    nl.odt.events.setText(".4:1, 1.8:0")
    nl.configuration_note.setText("Synthetic ODT validation only")
    p.domain.setCurrentIndex(2)

    def solve():
        p.run.click()
        deadline = time.monotonic()+40
        while (p.task is not None or w._busy()) and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.005)
        assert p.task is None and p.result is not None, p.status.text()
        return p.result

    result = solve()
    r = result["nonlinear"]
    assert r is not None, p.status.text()
    assert r["metadata"]["manual_loads"]["n"]["series_ohm"] == 25.
    assert len(p.crosstalk.lines) == 6 and len(p.conversion.collections) == 1
    assert r["metadata"]["odt"]["enabled"]
    output = tmp_path/"odt.csv"
    monkeypatch.setattr("qtpy.QtWidgets.QFileDialog.getSaveFileName", lambda *a: (str(output), ""))
    p.export_nonlinear.click()
    assert "odt_fraction,odt_p_a,odt_n_a" in output.read_text(encoding="utf-8-sig")
    p.export_nonlinear_report.click()
    record = json.loads(output.with_suffix(".json").read_text(encoding="utf-8"))
    assert record["nonlinear_pcb"]["configuration"]["note"] == "Synthetic ODT validation only"
    nl.odt.events.setText("2:1, 1:0")
    assert p.result is None and not p.export_nonlinear_report.isEnabled()
    with pytest.raises(ValueError, match="事件"):
        nl.settings()
    # A rejected actual bandwidth check must still be exportable, with the
    # source's raw V-T diagnostics and frequency results preserved.
    nl.odt.setChecked(False)
    nl.macromodel.setChecked(True)
    w.si_panel.losses.setChecked(True)
    nl.wideband.setChecked(True)
    p.start.setValue(0.)
    p.stop.setValue(.02)
    p.points.setValue(101)
    rejected = solve()
    assert rejected["nonlinear"] is None and "频带" in rejected["nonlinear_error"]
    assert p.export_s.isEnabled() and p.export_nonlinear_report.isEnabled()
    assert not p.export_nonlinear.isEnabled()
    p.export_nonlinear_report.click()
    report = json.loads(output.with_suffix(".json").read_text(encoding="utf-8"))["nonlinear_pcb"]
    assert len(report["diagnostics"]["coefficient_traces"]) == 4
    assert len(report["diagnostics"]["fixture_voltage_traces"]) == 4
    assert report["diagnostics"]["source"]["sha256"]
    w.close()


def test_receiver_dynamic_clamp_in_main_si_and_export(monkeypatch, no_3d, tmp_path):
    import json
    from tests.accuracy.test_si_bus_hold import KEEPER
    from tests.accuracy.test_si_coupled import pair_board
    from tests.accuracy.test_si_ibis_submodels import RX
    from tests.accuracy.test_si_ibis_switching import FIXTURE

    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    monkeypatch.setattr(w, "sync_nets", lambda: None)
    w._set_snapshot(pair_board())
    w.set_mode("si")
    w.si_panel.analysis.setCurrentIndex(1)
    p = w.si_panel.coupled
    p.nets[0].setCurrentText("CLK")
    p.nets[1].setCurrentText("CLK_N")
    for combo, pad in zip((*p.txs, *p.rxs), ("TX.1", "TX.1N", "RX.1", "RX.1N")):
        combo.setCurrentIndex(combo.findData(pad))
    nl = p.nonlinear
    nl.path.setText(str(FIXTURE))
    nl.load_models()
    nl.rx_path.setText(str(RX))
    nl.load_receiver()
    nl.rx_model.setCurrentText("SYN_DYN_1V1")
    nl.rx_enabled.setChecked(True)
    nl.setChecked(True)
    nl.stop.setValue(2.5)
    nl.step.setValue(.5)
    p.domain.setCurrentIndex(2)

    def solve():
        p.run.click()
        deadline = time.monotonic()+40
        while (p.task is not None or w._busy()) and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.005)
        assert p.task is None and p.result is not None, p.status.text()
        return p.result

    result = solve()
    assert result["nonlinear"] is not None, p.status.text()
    sub = result["nonlinear"]["metadata"]["receiver_submodels"]
    assert sub["enabled"] and len(sub["events"]) >= 2
    assert len(p.crosstalk.lines) == 8 and "Dynamic_clamp" in p.status.text()
    output = tmp_path/"clamp.csv"
    monkeypatch.setattr("qtpy.QtWidgets.QFileDialog.getSaveFileName", lambda *a: (str(output), ""))
    p.export_nonlinear.click()
    csv = output.read_text(encoding="utf-8-sig")
    assert "rx_submodel_p_a,rx_submodel_n_a" in csv
    metadata = json.loads(csv.splitlines()[0][2:])["nonlinear"]
    assert metadata["submodel_refinement"]["passed"]
    nl.rx_path.setText(str(KEEPER))
    nl.load_receiver()
    nl.rx_model.setCurrentText("SYN_KEEPER")
    nl.differential.setValue(0.)  # Allow the synthetic falling leg to cross the latch threshold.
    keeper = solve()["nonlinear"]
    assert keeper is not None, p.status.text()
    sub = keeper["metadata"]["receiver_submodels"]
    assert sub["inactive_fall_back"] == ["Drive_boost"]
    assert {e["action"] for e in sub["events"]} == {"threshold", "off_delay"}
    assert "Bus_hold" in p.status.text() and "Fall_back" in p.status.text()
    assert any("Off_delay" in item.get_label() for item in p.conversion.collections)
    unsupported = tmp_path/"unsupported.ibs"
    unsupported.write_text(RX.read_text().replace("Submodel_type Dynamic_clamp", "Submodel_type Bus_hold"))
    nl.rx_path.setText(str(unsupported))
    nl.load_receiver()
    nl.rx_model.setCurrentText("SYN_DYN_1V1")
    rejected = solve()
    assert rejected["nonlinear"] is None and "Bus_hold" in rejected["nonlinear_error"]
    assert p.export_s.isEnabled() and p.export_nonlinear_report.isEnabled()
    w.close()


def test_transmitter_fall_back_fixture_control_and_csv(monkeypatch, no_3d, tmp_path):
    import json
    from examples.validation.si_devices.make_submodel_vt import make_tx
    from tests.accuracy.test_si_coupled import pair_board

    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    monkeypatch.setattr(w, "sync_nets", lambda: None)
    w._set_snapshot(pair_board())
    w.set_mode("si")
    w.si_panel.analysis.setCurrentIndex(1)
    p = w.si_panel.coupled
    p.nets[0].setCurrentText("CLK")
    p.nets[1].setCurrentText("CLK_N")
    for combo, pad in zip((*p.txs, *p.rxs), ("TX.1", "TX.1N", "RX.1", "RX.1N")):
        combo.setCurrentIndex(combo.findData(pad))
    nl = p.nonlinear
    nl.path.setText(str(make_tx(tmp_path/"fallback.ibs")))
    nl.load_models()
    assert not nl.fallback_fixture.isHidden() and nl.fallback_fixture.currentData() == ""
    nl.fallback_fixture.setCurrentIndex(nl.fallback_fixture.findData("parent_only"))
    nl.setChecked(True)
    nl.stop.setValue(2.)
    nl.step.setValue(1.)
    nl.differential.setValue(0.)
    p.domain.setCurrentIndex(2)
    p.run.click()
    deadline = time.monotonic()+40
    while (p.task is not None or w._busy()) and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.005)
    assert p.task is None and p.result is not None, p.status.text()
    assert p.result["nonlinear"] is not None, p.status.text()
    assert "发送 Fall_back" in p.status.text()
    assert "4 项 V-T" in p.status.text()
    assert len(p.differential.collections) == 2
    assert any("TX Fall_back" in line.get_label() for line in p.crosstalk.lines)
    output = tmp_path/"fallback.csv"
    monkeypatch.setattr("qtpy.QtWidgets.QFileDialog.getSaveFileName", lambda *a: (str(output), ""))
    p.export_nonlinear.click()
    rows = output.read_text(encoding="utf-8-sig").splitlines()
    assert "tx_fall_back_p_a,tx_fall_back_n_a" in rows[1]
    metadata = json.loads(rows[0][2:])["nonlinear"]
    assert metadata["transmitter_submodels"]["fixture_mode"] == "parent_only"
    assert metadata["transmitter_submodels"]["branches"][0]["edge_timing"]["rising"]["source"] == "V-T"
    assert metadata["tx_submodel_refinement"]["passed"]
    w.close()
