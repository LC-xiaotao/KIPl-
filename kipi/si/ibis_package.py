"""Lumped IBIS package selection: pin override, otherwise component/corner.

Reference: IBIS 5.0 [Package]/[Pin]. R and L are series, C is on the pin side.
No mutual package coupling or external .pkg fallback is silently approximated.
"""

from dataclasses import dataclass

import numpy as np

from kipi.si.ibis import _pick


@dataclass(frozen=True)
class PackageSelection:
    component: str = ""
    p_pin: str = ""
    n_pin: str = ""


@dataclass(frozen=True)
class PinRLC:
    resistance: float = 0.
    inductance: float = 0.
    capacitance: float = 0.


ZERO_PACKAGE = (PinRLC(), PinRLC())


def resolve_package(file, selection, model, corner):
    if selection is None:
        return ZERO_PACKAGE, dict(enabled=False)
    component = file.components.get(selection.component)
    if component is None:
        raise ValueError("封装 Component 不存在，请重新选择。")
    if component.get("advanced_package"):
        raise ValueError("该 Component 指定复杂 Package Model，不能用默认 RLC 替代。")
    if not selection.p_pin or selection.p_pin == selection.n_pin:
        raise ValueError("封装必须选择两个不同的 P/N 引脚。")
    result, records = [], []
    for name in (selection.p_pin, selection.n_pin):
        pin = component["pins"].get(name)
        if pin is None:
            raise ValueError(f"封装引脚 {name} 不存在。")
        candidates = file.selectors.get(pin["model"], {pin["model"]: ""})
        if model not in candidates:
            raise ValueError(f"引脚 {name} 的模型/Selector 不包含所选模型 {model}。")
        values, origins = [], []
        for i, key in enumerate(("r pkg", "l pkg", "c pkg")):
            override = pin["rlc"][i] if i < len(pin["rlc"]) else None
            if override is None:
                if key not in component["package"]:
                    raise ValueError(f"引脚 {name} 缺少 {key} 和引脚覆盖值。")
                value = _pick(component["package"][key], corner, name+" "+key)
                origin = "Package/"+corner
            else:
                value, origin = override, "Pin override (corner independent)"
            if not np.isfinite(value) or value < 0:
                raise ValueError("封装 R/L/C 必须有限且非负。")
            values.append(value)
            origins.append(origin)
        result.append(PinRLC(*values))
        records.append(dict(pin=name, signal=pin["signal"], r_ohm=values[0], l_h=values[1],
                            c_f=values[2], origins=origins))
    return tuple(result), dict(enabled=True, component=selection.component, pins=records,
                               topology="die -- series R/L -- pin C to ground; no mutual coupling")
