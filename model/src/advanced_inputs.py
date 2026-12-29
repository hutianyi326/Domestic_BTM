"""Render editable model parameters and validate typed values before submission."""
import json
import math

import pandas as pd
import streamlit as st


def editor(specs, key):
    rows = [
        {"参数": label, "值": json.dumps(default, ensure_ascii=False)}
        for label, default, _, _, _ in specs.values()
    ]
    return st.data_editor(
        pd.DataFrame(rows), key=key, hide_index=True, num_rows="fixed", disabled=["参数"],
        column_config={"值": st.column_config.TextColumn("值", required=True)},
    )


def parse(specs, frame):
    result = {}
    for (name, (label, _, kind, low, high)), raw in zip(specs.items(), frame["值"], strict=True):
        try:
            value = json.loads(raw)
            if kind.startswith("?") and value is None:
                result[name] = None
                continue
            kind = kind.lstrip("?")
            if kind == "list":
                if not isinstance(value, list) or any(type(v) not in (int, float) or not math.isfinite(v) for v in value):
                    raise ValueError
            elif kind == "bool":
                if type(value) is not bool:
                    raise ValueError
            else:
                if type(value) not in (int, float) or not math.isfinite(value):
                    raise ValueError
                if kind == "int" and type(value) is not int:
                    raise ValueError
                if low is not None and value < low or high is not None and value > high:
                    raise ValueError
        except (ValueError, TypeError, OverflowError):
            raise ValueError(f"「{label}」的值无效，请检查格式和取值范围。") from None
        result[name] = value
    return result


def record(specs, values):
    return {
        spec[0]: json.dumps(values.get(name, spec[1]), ensure_ascii=False)
        for name, spec in specs.items()
    }
