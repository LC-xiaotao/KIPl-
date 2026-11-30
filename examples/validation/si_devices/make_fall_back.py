"""Create a synthetic Fall_back test file from the synthetic switching fixture."""

from pathlib import Path
import re
import sys


def add_synthetic_branches(text, model, *, rise_v=.95, fall_v=.85):
    """Attach invented auxiliary branches to a parent-only V-T record for testing."""
    chunk = re.search(rf"(?m)^\[Model\][ \t]+{re.escape(model)}[ \t]*$", text)
    if not chunk:
        raise ValueError(f"No exact [Model] declaration for {model}")
    # Insert a sibling keyword after the model subparameters, not into a table.
    next_keyword = re.search(r"(?m)^\[", text[chunk.end():])
    if next_keyword is None:
        raise ValueError("Missing model data")
    position = chunk.end()+next_keyword.start()
    refs = "[Add Submodel]\nKIPI_TEST_AUX_UP Driving\nKIPI_TEST_AUX_DN All\n"
    text = text[:position]+refs+text[position:]
    branches = f"""[Submodel] KIPI_TEST_AUX_UP
Submodel_type Fall_back
[Submodel Spec]
V_trigger_r {rise_v} NA NA
V_trigger_f -9 NA NA
[Pullup]
-4 16m 16m 16m
0 0 0 0
4 -16m -16m -16m
[Ramp]
dV/dt_r 0.2/48p 0.2/48p 0.2/48p
dV/dt_f 0.2/60p 0.2/60p 0.2/60p
[Submodel] KIPI_TEST_AUX_DN
Submodel_type Fall_back
[Submodel Spec]
V_trigger_r 9 NA NA
V_trigger_f {fall_v} NA NA
[Pulldown]
-4 -20m -20m -20m
0 0 0 0
4 20m 20m 20m
[Ramp]
dV/dt_r 0.2/48p 0.2/48p 0.2/48p
dV/dt_f 0.2/60p 0.2/60p 0.2/60p
"""
    text, count = re.subn(r"(?im)^\[End\][ \t]*$", lambda m: branches+m[0], text, count=1)
    if not count:
        raise ValueError("Missing [End]")
    return "| KIPI TEST VARIANT: auxiliary branches are synthetic.\n"+text


def make(path):
    source = Path(__file__).with_name("synthetic-switching.ibs")
    text = add_synthetic_branches(source.read_text(encoding="utf8"), "SYN_TX")
    Path(path).write_text(text.replace("[File Name] synthetic-switching.ibs", "[File Name] "+Path(path).name),
                          encoding="utf8")
    return Path(path)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python -m examples.validation.si_devices.make_fall_back OUTPUT.ibs")
    print(make(sys.argv[1]))
