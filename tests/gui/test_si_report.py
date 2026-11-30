"""Report export through the SI workspace and optional local assistant protocol."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
import time
from zipfile import ZipFile

from qtpy.QtWidgets import QApplication

from kipi.core.progress import NULL
from kipi.gui.main_window import MainWindow
from kipi.si.ibis_panel import driver_result
from kipi.si.report import prepare_report, write_report
from tests.accuracy.test_si_coupled import pair_board
from tests.accuracy.test_si_ibis_switching import FIXTURE


def test_si_report_uses_current_result_and_exports_full_data(no_3d, monkeypatch, tmp_path, opened_in_browser):
    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    monkeypatch.setattr(w, "sync_nets", lambda: None)
    w._set_snapshot(pair_board())
    w._setup_path = tmp_path/"board.kipi-setup.yml"
    w.set_mode("si")
    workspace = w.si_panel
    p = workspace.single
    try:
        assert not workspace.report_option.btn.isEnabled()
        p.net.setCurrentText("CLK")
        p.run.click()
        deadline = time.monotonic()+40
        while (p.task is not None or w._busy()) and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.005)
        result = p.result
        assert result is not None, p.status.text()
        assert workspace.report_option.btn.isEnabled()
        workspace.analysis.setCurrentIndex(1)
        assert not workspace.report_option.btn.isEnabled()
        workspace.analysis.setCurrentIndex(0)
        assert workspace.report_option.btn.isEnabled()
        w._run = lambda fn, done, name: done(fn(NULL))
        workspace.report_option.btn.click()
        html, = tmp_path.glob("*_si_single_report_*.html")
        assert [Path(path) for path in opened_in_browser] == [html]
        content = html.read_text(encoding="utf8")
        assert "发送与接收波形" in content
        assert "<h2 id='eyes'>眼图</h2>" in content and "<h3>单端 PRBS7 眼图</h3>" in content
        with ZipFile(html.with_suffix(".zip")) as archive:
            series = archive.read("single-waveforms.csv").decode("utf-8-sig").splitlines()
            eye_csv = archive.read("single-eye.csv").decode("utf-8-sig").splitlines()
            manifest = json.loads(archive.read("settings-and-results.json"))
            assert "case_1_rx_v" in series[0]
            assert len(series) == len(result.time_ns)+1
            phase, eye, _ = result.eye
            assert len(eye_csv) == len(phase)+1
            assert len(eye_csv[0].split(",")) == len(eye)+1
            assert manifest["checks"]["single_eye"] == "available"
            assert manifest["context"]["信号网络"] == "CLK"
            assert manifest["metadata"]["settings"]["load_ohm"] is None
            assert manifest["ai_summary"] is None
        p.volts.setValue(1.5)
        assert not workspace.report_option.btn.isEnabled()
    finally:
        w.close()


def test_report_ai_receives_metrics_only_and_provider_failure_keeps_export(monkeypatch, tmp_path):
    from kipi.si.report_ai import AssistantConfig

    received = []

    class Assistant(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append((self.path, self.headers.get("Authorization"), payload))
            if len(received) > 1:
                self.send_error(503)
                return
            self.send_response(200)
            self.end_headers()
            response = {"choices": [{"message": {"content": "本次夹具重放 <script>fake"}}]}
            self.wfile.write(json.dumps(response).encode())

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Assistant) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            monkeypatch.setenv("KIPI_AI_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
            monkeypatch.setenv("KIPI_AI_MODEL", "local-fixture-test")
            monkeypatch.setenv("KIPI_AI_API_KEY", "marker-key")
            config = AssistantConfig.from_environment()
            result = driver_result(FIXTURE, "SYN_TX", "typ", 50., .55, 0., NULL)
            context = {"board": "secret-netlist-name"}
            first = prepare_report("ibis", result, context, assistant=config)
            first_path = write_report(tmp_path/"assistant.html", first)
            html = first_path.read_text(encoding="utf8")
            assert "本次夹具重放 &lt;script&gt;fake" in html
            url, authorization, payload = received[0]
            assert url == "/v1/chat/completions" and authorization == "Bearer marker-key"
            facts = json.loads(payload["messages"][1]["content"])
            assert "rising_fixture_1_rmse_v" in facts["metrics"]
            assert "secret-netlist-name" not in repr(facts) and str(FIXTURE) not in repr(facts)
            failed = prepare_report("ibis", result, context, assistant=config)
            failed_path = write_report(tmp_path/"provider-failed.html", failed)
            assert "AI 摘要未生成" in failed_path.read_text(encoding="utf8")
            with ZipFile(failed_path.with_suffix(".zip")) as archive:
                assert "ibis-fixture.csv" in archive.namelist()
                manifest = json.loads(archive.read("settings-and-results.json"))
                assert manifest["ai_summary"]["status"] == "unavailable"
                assert "marker-key" not in repr(manifest)
        finally:
            server.shutdown()
            worker.join()
