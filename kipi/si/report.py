"""SI reports of completed analyses, with a sibling archive of the original samples."""

from dataclasses import asdict, dataclass, field
import csv
import json
import math
from pathlib import Path
import tempfile
from urllib.parse import quote
from zipfile import ZIP_DEFLATED, ZipFile

import numpy as np

from kipi import __version__
from kipi.core.naming import timestamp
from kipi.core.progress import NULL
from kipi.dc.report.html import CSS, _e, _png, _table, finish, notes_section
from kipi.si.data_export import save_coupled_data, save_driver_csv, save_nonlinear_csv, traces
from kipi.si.report_ai import SummaryError, summarize
from kipi.si.time_domain import save_time_csv


ANALYSES = {"single": "单端波形与 TDR", "coupled": "差分与串扰", "ibis": "IBIS 驱动器夹具校验"}
LABELS = {
    "frequency_measurement_overlay_available": "频域实测对比",
    "tdr_measurement_overlay_available": "TDR 实测对比",
    "linear_time": "线性时域", "nonlinear_time": "非线性时域",
    "numerical_grid_passed": "粗细网格一致性", "scope": "结果范围",
    "single_eye": "单端 PRBS7 眼图", "linear_eye": "线性 PRBS7 眼图",
    "nonlinear_eye": "非线性码型眼图",
    "eye_mixes_odt_states": "眼图包含不同 ODT 状态",
    "start_ghz": "扫频起点 (GHz)", "stop_ghz": "扫频终点 (GHz)", "samples": "采样点数",
    "p_length_mm": "P 路长度 (mm)", "n_length_mm": "N 路长度 (mm)",
    "flight_ns": "参考单程延迟 (ns)", "threshold_v": "门限 (V)",
    "eye_height_at_half_ui_v": "0.5 UI 眼高 (V)",
    "linear_eye_height_at_half_ui_v": "线性 0.5 UI 眼高 (V)",
    "pcb_only_eye_height_at_half_ui_v": "纯 PCB 0.5 UI 眼高 (V)",
    "nonlinear_eye_eye_height_at_half_ui_v": "非线性 0.5 UI 眼高 (V)",
    "nonlinear_rx_differential_initial_v": "接收差分初始电压 (V)",
    "nonlinear_rx_differential_final_v": "接收差分结束电压 (V)",
    "nonlinear_rx_pin_min_v": "接收焊盘最低电压 (V)", "nonlinear_rx_pin_max_v": "接收焊盘最高电压 (V)",
    "grid_max_port_difference_v": "粗细网格最大电压差 (V)", "grid_tolerance_v": "网格电压差限值 (V)",
    "nonlinear_clamps_a_peak_a": "发送钳位峰值电流 (A)",
    "nonlinear_rx_clamps_a_peak_a": "接收钳位峰值电流 (A)",
    "nonlinear_tx_submodel_a_peak_a": "发送子模型峰值电流 (A)",
    "nonlinear_rx_submodel_a_peak_a": "接收子模型峰值电流 (A)",
    "nonlinear_odt_current_a_peak_a": "ODT 峰值电流 (A)",
    "tx_submodel_events": "发送子模型事件数", "rx_submodel_events": "接收子模型事件数",
}


def _json_value(value):
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, np.generic):
        value = value.item()
    return None if isinstance(value, float) and not math.isfinite(value) else value


def _csv(path, axis_name, axis, curves):
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file)
        writer.writerow([axis_name, *curves])
        writer.writerows(zip(axis, *curves.values()))


@dataclass
class Plot:
    title: str
    x: np.ndarray
    axis: str
    unit: str
    lines: dict
    eye: np.ndarray | None = None


def _points(x, y, limit=3000):
    """Plot large records using local minima and maxima, preserving overshoot."""
    y = np.asarray(y, dtype=float)
    if len(y) <= limit:
        return x, y
    blocks = np.array_split(np.arange(len(y)), limit//2-1)
    selected = [0, len(y)-1]
    for block in blocks:
        values = y[block]
        finite = np.isfinite(values)
        if finite.any():
            indices = block[finite]
            selected.extend((indices[np.argmin(values[finite])], indices[np.argmax(values[finite])]))
        if not finite.all():
            selected.append(block[np.flatnonzero(~finite)[0]])
    index = np.unique(selected)
    return x[index], y[index]


def _draw(plot, pdf):
    lines = [(label, *_points(plot.x, values)) for label, values in plot.lines.items()]
    eye = plot.eye
    if pdf:
        from matplotlib.figure import Figure
        fig = Figure(figsize=(7.6, 2.45))
        ax = fig.add_subplot()
        for label, x, y in lines:
            ax.plot(x, y, label=label, lw=.9)
        if eye is not None:
            ax.plot(plot.x, eye.T, alpha=.22, lw=.65, color="#147f9a")
            ax.axvline(.5, color=".5", ls=":", lw=.8)
        ax.set(xlabel=plot.axis, ylabel=plot.unit)
        ax.grid(True, alpha=.22)
        if lines:
            ax.legend(fontsize=7, loc="best", ncol=2 if len(lines) > 4 else 1)
        fig.tight_layout()
        return f"<p><img src='{_png(fig)}' width='670'></p>"
    import plotly.graph_objects as go
    fig = go.Figure()
    if eye is not None:
        # Keep every bit, with a gap so adjacent records never connect.
        x = np.tile(np.r_[plot.x, np.nan], len(eye))
        y = np.pad(eye, ((0, 0), (0, 1)), constant_values=np.nan).ravel()
        fig.add_scatter(x=x, y=y, mode="lines", line=dict(color="rgba(20,127,154,.24)", width=1),
                        connectgaps=False, showlegend=False)
        fig.add_vline(x=.5, line_color="gray", line_dash="dot", line_width=1)
    for label, x, y in lines:
        fig.add_scatter(x=x, y=y, name=label, mode="lines", connectgaps=False)
    fig.update_layout(template="plotly_white", height=330, xaxis_title=plot.axis, yaxis_title=plot.unit,
                      margin=dict(l=70, r=24, t=14, b=62), legend=dict(orientation="h", y=-.24))
    return fig.to_html(full_html=False, include_plotlyjs=False,
                       config={"displaylogo": False, "responsive": True})


@dataclass
class ReportData:
    kind: str
    result: object
    context: dict
    comparison: object = None
    metadata: dict = field(default_factory=dict)
    metrics: dict = field(default_factory=dict)
    checks: dict = field(default_factory=dict)
    notes: list = field(default_factory=list)
    eye_notes: list = field(default_factory=list)
    plots: list = field(default_factory=list)
    ai: dict | None = None

    def plot(self, title, x, axis, unit, lines=None, eye=None):
        self.plots.append(Plot(title, np.asarray(x), axis, unit, lines or {}, eye))

    def numbers(self, prefix, data):
        # This is the only metrics source used by the assistant. Allow numeric
        # solver fields, never values from model comments, paths or net names.
        for name, v in data.items():
            if isinstance(v, (float, int, np.floating, np.integer, np.bool_)):
                self.metrics[prefix+name] = _json_value(v)

    def manifest(self):
        return _json_value(dict(version=1, analysis=self.kind, kipi_version=__version__, context=self.context,
                                metrics=self.metrics, checks=self.checks, metadata=self.metadata,
                                notes=self.notes, eye_notes=self.eye_notes, ai_summary=self.ai))


def _single(d):
    r = d.result
    flight = sum(s.flight_ns for s in r.channel.route())
    d.numbers("", dict(flight_ns=flight, threshold_v=r.settings.threshold_v, samples=len(r.time_ns)))
    lines = {}
    for i, (resistor, tx, rx) in enumerate(zip(r.settings.series_ohm, r.source_v, r.receiver_v), 1):
        lines[f"RX {resistor:g} Ω"], lines[f"TX {resistor:g} Ω"] = rx, tx
        over = rx >= r.settings.threshold_v
        d.numbers(f"case_{i}_", dict(series_ohm=resistor, rx_peak_v=np.max(rx),
                                    threshold_crossings=np.count_nonzero(over[1:] != over[:-1])))
    d.plot("发送与接收波形", r.time_ns, "Time (ns)", "Voltage (V)", lines)
    d.plot("仿真 TDR", r.time_ns, "Time (ns)", "Impedance (Ω)", {"PCB": r.tdr_ohm})
    if r.eye:
        d.checks["single_eye"] = "available"
        phase, traces_v, opening = r.eye
        d.numbers("eye_", dict(height_at_half_ui_v=opening, rate_gbps=r.settings.eye_gbps))
        d.plot("单端 PRBS7 眼图", phase, "Phase (UI)", "Voltage (V)", eye=traces_v)
    else:
        d.checks["single_eye"] = "unavailable" if r.settings.eye_gbps else "not_requested"
        d.eye_notes.append(r.eye_note or "在单端设置中勾选「生成 PRBS7 眼图」，然后重新运行仿真。")
    d.metadata = dict(settings=asdict(r.settings))
    d.notes = [r.settings.losses.description()]
    d.checks["tdr_measurement_overlay_available"] = d.comparison is not None
    if d.comparison is not None:
        c = d.comparison
        d.plot("同带宽 TDR 测量对比", c.time_ns, "Time (ns)", "Impedance (Ω)",
               {"Simulation": c.simulated_ohm, "Measurement": c.measured_ohm})
        d.numbers("tdr_comparison_", c.metrics)
        d.metadata["comparison"] = c.metadata
        d.notes.extend(c.notes)


def _coupled(d):
    r = d.result
    d.metadata = r["metadata"]
    d.notes = r["notes"]
    frequency = r["f"]*1e-9
    s = traces(r["s"])
    db = lambda data: 20*np.log10(np.maximum(abs(data), 1e-8))
    labels = ("Sdd21", "Sdd11", "Scd21", "Sdc21", "NEXT", "FEXT")
    d.numbers("", dict(start_ghz=frequency[0], stop_ghz=frequency[-1], samples=len(frequency),
                        p_length_mm=r["channel"].lengths_mm[0], n_length_mm=r["channel"].lengths_mm[1]))
    d.numbers("", {f"{key}_peak_db": float(db(s[key]).max()) for key in labels})
    d.context["单端参考阻抗 (Ω)"] = d.metadata["reference_ohm"]
    d.checks["frequency_measurement_overlay_available"] = r.get("measured") is not None
    measured = traces(r["measured"]) if r.get("measured") is not None else {}
    if measured:
        d.context["实测参考面"] = d.metadata.get("reference_plane", "")
    for title, keys in (("差分与混合模 S 参数", labels[:4]), ("近端与远端串扰", labels[4:])):
        lines = {k: db(s[k]) for k in keys}
        lines.update({f"Measured {k}": db(measured[k]) for k in keys if k in measured})
        d.plot(title, frequency, "Frequency (GHz)", "Magnitude (dB)", lines)
    d.numbers("measurement_complex_rmse_", d.metadata.get("complex_rmse", {}))
    for key, name, value in (("time_domain", "linear_time", "time"),
                             ("nonlinear_pcb", "nonlinear_time", "nonlinear")):
        d.checks[name] = ("available" if r.get(value) is not None else
                          "unavailable" if key in d.metadata else "not_requested")
    linear = r.get("time")
    nonlinear = r.get("nonlinear")
    d.checks["linear_eye"] = d.checks["linear_time"]
    d.checks["nonlinear_eye"] = d.checks["nonlinear_time"]
    if nonlinear is not None and "eye" not in nonlinear:
        d.checks["nonlinear_eye"] = "not_requested"
    if linear is not None:
        d.numbers("linear_", linear.metrics)
        d.plot("线性时域阶跃与脉冲", linear.time_ns, "Time (ns)", "Voltage (V)",
               {**linear.step_v, "Diff pulse": linear.pulse_v})
        d.plot("线性 PRBS7 眼图", linear.eye_phase, "Phase (UI)", "Voltage (V)", eye=linear.eye_v)
        baseline = r.get("time_pcb")
        if baseline is not None:
            d.numbers("pcb_only_", {"eye_height_at_half_ui_v": baseline.metrics["eye_height_at_half_ui_v"]})
            d.plot("纯 PCB 参考 PRBS7 眼图", baseline.eye_phase, "Phase (UI)", "Voltage (V)",
                   eye=baseline.eye_v)
    elif d.checks["linear_eye"] == "unavailable":
        error = d.metadata["time_domain"].get("error")
        d.eye_notes.append(f"线性眼图未生成。{error or ''}")
    elif d.checks["nonlinear_eye"] != "available":
        d.eye_notes.append("要生成线性眼图，请勾选「生成差分时域波形 / PRBS7 眼图」并重新运行仿真。")
    if nonlinear is not None:
        _nonlinear(d, nonlinear)
        if "eye" not in nonlinear:
            d.eye_notes.append("本次非线性仿真只计算了单次互补翻转。要生成眼图，请选择 PRBS7、"
                               "交替时钟或自定义连续码型后重新运行。")
    elif d.checks["nonlinear_eye"] == "unavailable":
        error = d.metadata["nonlinear_pcb"].get("error")
        d.eye_notes.append(f"非线性眼图未生成。{error or ''}")


def _nonlinear(d, r):
    v, t, m = r["traces"], r["time_ns"], r["metadata"]
    source = m["source"]
    d.context["非线性发送模型"] = f"{source['model']} / {source['corner']}"
    d.context["非线性接收模型"] = m.get("receiver", {}).get("model", "手动端接")
    d.context["器件配置说明"] = m.get("configuration", {}).get("note", "")
    d.numbers("nonlinear_", m["metrics"])
    d.numbers("grid_", m["refinement"])
    d.checks["numerical_grid_passed"] = bool(m["refinement"].get("passed"))
    d.plot("非线性差分与端口波形", t, "Time (ns)", "Voltage (V)",
           {"TX die diff": v[:, 0]-v[:, 1], "TX PCB diff": v[:, 2]-v[:, 3],
            "RX PCB P": v[:, 4], "RX PCB N": v[:, 5], "RX PCB diff": v[:, 4]-v[:, 5],
            "RX die diff": r["rx_die_v"][:, 0]-r["rx_die_v"][:, 1]})
    prefix = "Channel input" if r.get("current_kind") == "full-channel near-port input" else "First PCB cell"
    currents = {f"{prefix} {leg}": v[:, 6+i]*1e3 for i, leg in enumerate("PN")}
    receiver = m.get("receiver_submodels", {})
    transmitter = m.get("transmitter_submodels", {})
    for array, name, enabled in (("clamps_a", "TX clamp", True),
                                 ("rx_clamps_a", "RX clamp", m.get("receiver", {}).get("model")),
                                 ("tx_submodel_a", "TX Fall_back", transmitter.get("enabled")),
                                 ("rx_submodel_a", "RX submodel", receiver.get("enabled")),
                                 ("odt_current_a", "ODT", m.get("odt", {}).get("enabled"))):
        if enabled and array in r:
            currents.update({f"{name} {leg}": r[array][:, i]*1e3 for i, leg in enumerate("PN")})
            d.numbers("nonlinear_", {array+"_peak_a": float(abs(r[array]).max())})
    d.plot("非线性端口与子模型电流", t, "Time (ns)", "Current (mA)", currents)
    d.numbers("", dict(tx_submodel_events=len(transmitter.get("events", [])),
                        rx_submodel_events=len(receiver.get("events", []))))
    if "eye" in r:
        e = r["eye"]
        d.numbers("nonlinear_eye_", e["metadata"])
        d.checks["eye_mixes_odt_states"] = bool(e["metadata"].get("odt", {}).get("mixed_states"))
        d.plot("非线性有限码型眼图", e["phase_ui"], "Phase (UI)", "Voltage (V)", eye=e["voltage_v"])


def _ibis(d):
    r = d.result
    d.metadata = r["metadata"]
    d.numbers("", d.metadata)
    d.checks["scope"] = "isolated_fixture_replay"
    d.notes = ["此结果的范围为独立 IBIS 夹具和指定负载。"]
    for edge, item in r["edges"].items():
        s = item["switching"]
        series = {"User load": item["loaded"]}
        for i, (original, replayed) in enumerate(item["replayed"], 1):
            series[f"Fixture {i} source"], series[f"Fixture {i} replay"] = original, replayed
        label = "上升" if edge == "rising" else "下降"
        d.plot(f"{label}夹具与负载波形", s.time_s*1e9, "Time (ns)", "Voltage (V)", series)
        d.plot(f"{label}开关系数", s.time_s*1e9, "Time (ns)", "Weight",
               {"Pullup": s.weights[:, 0], "Pulldown": s.weights[:, 1]})
        for i, error in enumerate(item["errors"], 1):
            d.numbers(f"{edge}_fixture_{i}_", error)


def prepare_report(kind, result, context, *, comparison=None, assistant=None, progress=NULL):
    progress.stage("整理 SI 波形与测试指标")
    d = ReportData(kind, result, dict(context), comparison)
    {"single": _single, "coupled": _coupled, "ibis": _ibis}[kind](d)
    if assistant is not None:
        progress.check_cancel()
        progress.stage("生成 SI 报告的 AI 摘要")
        try:
            summary = summarize(assistant, {"analysis": kind, "metrics": d.metrics, "checks": d.checks})
            d.ai = dict(model=assistant.model, status="generated", text=summary)
        except SummaryError as error:
            progress.warn(f"AI 摘要不可用：{error}")
            d.ai = dict(model=assistant.model, status="unavailable", text=str(error))
    return d


def _archive(folder, path, d, progress):
    r = d.result
    if d.kind == "single":
        curves = {"tdr_ohm": r.tdr_ohm}
        for i, (tx, rx) in enumerate(zip(r.source_v, r.receiver_v), 1):
            curves.update({f"case_{i}_tx_v": tx, f"case_{i}_rx_v": rx})
        _csv(folder/"single-waveforms.csv", "time_ns", r.time_ns, curves)
        if r.eye:
            phase, voltage, _ = r.eye
            _csv(folder/"single-eye.csv", "phase_ui", phase,
                 {f"bit_{i:03d}_v": row for i, row in enumerate(voltage)})
        if d.comparison is not None:
            d.comparison.save(folder/"tdr-measurement.csv")
    elif d.kind == "ibis":
        save_driver_csv(folder/"ibis-fixture.csv", r)
    else:
        save_coupled_data(folder/"coupled-frequency.csv", r, csv_file=True)
        save_coupled_data(folder/"coupled.s4p", r, csv_file=False)
        if r.get("time") is not None:
            for eye, name in ((False, "linear-waveforms.csv"), (True, "linear-eye.csv")):
                progress.check_cancel()
                save_time_csv(folder/name, r["time"], eye=eye, pcb_only=r.get("time_pcb"),
                              metadata=d.metadata)
        if r.get("nonlinear") is not None:
            nonlinear = r["nonlinear"]
            progress.check_cancel()
            save_nonlinear_csv(folder/"nonlinear-waveforms.csv", nonlinear, d.metadata)
            if "eye" in nonlinear:
                progress.check_cancel()
                save_nonlinear_csv(folder/"nonlinear-eye.csv", nonlinear, d.metadata, eye=True)
    files = sorted(folder.iterdir())
    with ZipFile(path, "w", ZIP_DEFLATED) as bundle:
        manifest = dict(d.manifest(), files=[f.name for f in files])
        bundle.writestr("settings-and-results.json", json.dumps(manifest, ensure_ascii=False, indent=2,
                                                               allow_nan=False).encode("utf8"))
        for file in files:
            progress.check_cancel()
            bundle.write(file, file.name)
    return [f.name for f in files]+["settings-and-results.json"]


def report_name(board_stem, kind, fmt="html"):
    return f"{board_stem}_si_{kind}_report_{timestamp()}.{fmt}"


def write_report(path, data, progress=NULL):
    path = Path(path)
    pdf = path.suffix.lower() == ".pdf"
    zip_path = path.with_suffix(".zip")
    with tempfile.TemporaryDirectory(prefix=".kipi-si-", dir=path.parent) as directory:
        working = Path(directory)
        folder = working/"data"
        folder.mkdir()
        progress.stage("导出 SI 原始数据")
        files = _archive(folder, working/zip_path.name, data, progress)
        title = f"KiPI SI 报告 · {ANALYSES[data.kind]}"
        parts = [f"<h1>{_e(title)}</h1>",
                 f"<p class='meta'>{_e(data.context.get('board', ''))} · KiPI {_e(__version__)}</p>"]
        context_rows = [[_e(key), _e(value)] for key, value in data.context.items()
                        if value and key != "board"]
        parts += ["<h2>计算对象</h2>", _table(["项目", "值"], context_rows), "<h2>测试结果</h2>"]
        checks = {"available": "已生成", "unavailable": "未生成", "not_requested": "未启用",
                  "isolated_fixture_replay": "独立夹具重放", True: "是", False: "否"}
        rows = [[_e(LABELS.get(key, key)), _e(checks.get(value, value))]
                for key, value in data.checks.items()]
        for key, value in data.metrics.items():
            if key in ("grid_passed", "nonlinear_tx_clamp_peak_a"):
                continue  # shown by the named check / current series
            rendered = f"{value:.6g}" if isinstance(value, float) else value
            peak_label = key.removesuffix("_peak_db")+" 峰值 (dB)" if key.endswith("_peak_db") else key
            label = LABELS.get(key, peak_label)
            rows.append([_e(label), "—" if value is None else _e(rendered)])
        parts.append(_table(["指标", "结果"], rows))
        if data.ai:
            ai_title = "AI 摘要" if data.ai["status"] == "generated" else "AI 摘要未生成"
            summary = "<br>".join(_e(line) for line in data.ai["text"].splitlines())
            parts += [f"<h2>{ai_title}</h2>",
                      f"<p class='meta'>模型 {_e(data.ai['model'])} · 依据本次计算指标</p>",
                      f"<p>{summary}</p>"]
        archive = _e(zip_path.name)
        link = archive if pdf else f"<a href='{quote(zip_path.name)}' download>{archive}</a>"
        parts += ["<h2>原始数据</h2>", f"<p>数据包 {link}</p>"]
        if not pdf:
            parts.append("<ul>"+"".join(f"<li>{_e(name)}</li>" for name in files)+"</ul>")
        parts += ["<p class='note'>时域长记录保留分段极值，原始数据包包含完整结果。</p>"]
        progress.stage("生成 SI 报告图表")
        if data.kind != "ibis":
            parts.append("<h2 id='eyes'>眼图</h2>")
            for note in data.eye_notes:
                parts.append(f"<p>{_e(note)}</p>")
            for plot in data.plots:
                if plot.eye is not None:
                    progress.check_cancel()
                    parts.extend((f"<h3>{_e(plot.title)}</h3>", _draw(plot, pdf)))
        for plot in data.plots:
            if plot.eye is not None:
                continue
            progress.check_cancel()
            parts.extend((f"<h2>{_e(plot.title)}</h2>", _draw(plot, pdf)))
        if data.notes:
            notes = "".join(f"<li>{_e(note)}</li>" for note in data.notes if note)
            parts += ["<h2>计算说明</h2>", "<ul>"+notes+"</ul>"]
        parts.append(notes_section(pdf))
        finish(working/path.name, title, parts, CSS, pdf)
        progress.check_cancel()
        (working/zip_path.name).replace(zip_path)
        try:
            (working/path.name).replace(path)
        except OSError:
            zip_path.unlink(missing_ok=True)
            raise
    return path
