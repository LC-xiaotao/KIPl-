"""Raw SI exports shared by the UI and the report archive."""

import csv
import json
from pathlib import Path
import tempfile

import numpy as np

from kipi.core.model.touchstone import write
from kipi.si.coupled import mixed_mode
from kipi.si.losses import group_delay_ps


def traces(s):
    mm = mixed_mode(s)
    return {"Sdd21": mm[:, 1, 0], "Sdd11": mm[:, 0, 0],
            "Scd21": mm[:, 3, 0], "Sdc21": mm[:, 1, 2],
            "NEXT": s[:, 1, 0], "FEXT": s[:, 3, 0]}


def save_nonlinear_report(path, record):
    path, temporary = Path(path), None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(record, stream, ensure_ascii=False, allow_nan=False, indent=2)
            stream.write("\n")
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def save_nonlinear_csv(path, result, channel_metadata=None, *, eye=False):
    path = Path(path)
    temporary = None
    names = ("tx_die_p_v", "tx_die_n_v", "tx_pcb_p_v", "tx_pcb_n_v", "rx_p_v", "rx_n_v",
             "first_cell_p_a", "first_cell_n_a", "tx_clamp_p_a", "tx_clamp_n_a",
             "p_k_pullup", "p_k_pulldown", "n_k_pullup", "n_k_pulldown")
    if result.get("current_kind") == "full-channel near-port input":
        names = tuple(name.replace("first_cell", "channel_input") for name in names)
    data = np.column_stack((result["traces"], result["clamps_a"], result["weights"].reshape(-1, 4)))
    for key, columns in (("tx_pin_v", ("tx_package_pin_p_v", "tx_package_pin_n_v")),
                         ("tx_submodel_a", ("tx_fall_back_p_a", "tx_fall_back_n_a")),
                         ("rx_die_v", ("rx_die_p_v", "rx_die_n_v")),
                         ("rx_clamps_a", ("rx_clamp_p_a", "rx_clamp_n_a")),
                         ("rx_submodel_a", ("rx_submodel_p_a", "rx_submodel_n_a"))):
        if key in result:
            names += columns
            data = np.column_stack((data, result[key]))
    if "odt_fraction" in result:
        names += ("odt_fraction", "odt_p_a", "odt_n_a")
        data = np.column_stack((data, result["odt_fraction"], result["odt_current_a"]))
    axis_name, axis_values = "time_ns", result["time_ns"]
    if eye:
        if "eye" not in result:
            raise ValueError("当前结果没有非线性码型眼图。")
        data = result["eye"]["voltage_v"].T
        axis_name, axis_values = "phase_ui", result["eye"]["phase_ui"]
        names = tuple(f"bit_{i:03d}_{bit}_v" for i, bit in enumerate(result["eye"]["bits"]))
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8-sig", newline="",
                                         dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            record = dict(channel=channel_metadata or {}, nonlinear=result["metadata"])
            stream.write("# "+json.dumps(record, ensure_ascii=False, allow_nan=False)+"\n")
            writer = csv.writer(stream)
            writer.writerow([axis_name, *names])
            writer.writerows(zip(axis_values, *data.T))
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def save_driver_csv(path, result):
    path = Path(path)
    temporary = None
    count = max(len(v["replayed"]) for v in result["edges"].values())
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8-sig", newline="",
                                         dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write("# "+json.dumps(result["metadata"], ensure_ascii=False, allow_nan=False)+"\n")
            writer = csv.writer(stream)
            writer.writerow(["edge", "time_ns", "k_pullup", "k_pulldown", "test_load_v",
                             *[name for i in range(count) for name in
                               (f"fixture_{i+1}_original_v", f"fixture_{i+1}_replayed_v")]])
            for edge, data in result["edges"].items():
                switching = data["switching"]
                for i, t in enumerate(switching.time_s):
                    columns = [v[i] for pair in data["replayed"] for v in pair]
                    columns += [""]*(2*count-len(columns))
                    writer.writerow([edge, t*1e9, *switching.weights[i], data["loaded"][i], *columns])
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def save_coupled_data(path, result, *, csv_file):
    destination = Path(path)
    temporary = destination.with_name(destination.name + ".tmp")
    try:
        if csv_file:
            data = {"sim_" + k: v for k, v in traces(result["s"]).items()}
            if result["measured"] is not None:
                data.update({"measured_" + k: v for k, v in traces(result["measured"]).items()})
            if result.get("lossless") is not None:
                data.update({"lossless_" + k: v for k, v in traces(result["lossless"]).items()})
            if result.get("pcb_only") is not None:
                data.update({"pcb_only_" + k: v for k, v in traces(result["pcb_only"]).items()})
            with temporary.open("w", encoding="utf-8-sig", newline="") as stream:
                stream.write("# " + json.dumps({**result["metadata"], "notes": result["notes"]},
                                               ensure_ascii=False) + "\n")
                writer = csv.writer(stream)
                writer.writerow(["frequency_hz", *(s for name in data
                                                   for s in (name + "_real", name + "_imag")),
                                 "sim_Sdd21_group_delay_ps"])
                delay = group_delay_ps(result["f"], data["sim_Sdd21"])
                for i, f in enumerate(result["f"]):
                    writer.writerow([f, *(v for array in data.values()
                                          for v in (array[i].real, array[i].imag)), delay[i]])
        else:
            write(temporary, result["f"], result["s"], result["metadata"]["reference_ohm"],
                  tuple(result["metadata"]["port_order"]))
            # JSON escapes keep Touchstone ASCII while retaining reference planes
            # and file fingerprints for a standalone export's provenance.
            text = temporary.read_text(encoding="ascii")
            temporary.write_text("! KiPI metadata " + json.dumps(
                {**result["metadata"], "notes": result["notes"]}, ensure_ascii=True)
                                 + "\n" + text, encoding="ascii")
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)
