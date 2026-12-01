"""24 小时 Frontier-Eng 工况。每次选择五个柜，共用源数据的湿球温度。"""

import numpy as np
import pandas as pd
import system_score
from validation_plan import CABINET_GROUPS, PUBLISHED_LOAD_RECIPE, PUBLISHED_STREAM_RECIPE


STAGES = ("development", "cabinet-check", "holdout-day")
DAY_SNAPSHOT = "frontier_day.csv"
WEATHER = "OA Wetbulb Temp"
OBJECTIVES = {
    "temperature_compliance_pct": "maximize",
    "ct_fan_mean_power_kW": "minimize",
    "cdu_pump_energy_kWh": "minimize",
}


def power_columns(group):
    return [f"power[{i}]" for i in range(5 * group - 4, 5 * group + 1)]


def read_day(path):
    frame = pd.read_csv(path, float_precision="round_trip")
    if "time" not in frame or not np.array_equal(frame["time"], np.arange(0, 86401, 15)):
        raise ValueError(f"{path} 需要从 0 到 86400 秒的 5761 个连续采样点，步长 15 秒")
    return frame


def same_load_day(selected, reference):
    """Catch reused cabinet traces even if the columns or weather have been replaced."""
    previous = [reference[c].to_numpy()[:-1] for c in reference if c.startswith("power[") and c.endswith("]")]
    return all(any(np.allclose(series, old, rtol=1e-12, atol=1e-8) for old in previous)
               for series in selected.to_numpy()[:-1].T)


def prepare_day(development_path, stage, group=None, trace_path=None):
    if stage not in STAGES:
        raise ValueError(f"未知的 Frontier-Eng 评价阶段 {stage}")
    if (stage == "holdout-day") != (trace_path is not None):
        raise ValueError("独立日期评价使用 --frontier-stage holdout-day --trace-file CSV")
    if group is None and stage == "cabinet-check":
        group = 5
    if (group is not None and group not in CABINET_GROUPS) or (stage == "cabinet-check" and group != 5):
        raise ValueError("开发和独立日期可使用第 1–5 组机柜，旧版 cabinet-check 工况对应第 5 组")

    dev = read_day(development_path)
    source = read_day(trace_path) if trace_path is not None else dev
    all_power = [col for number in CABINET_GROUPS for col in power_columns(number)]
    columns = all_power if group is None else power_columns(group)
    fields = ["time", *all_power, WEATHER]
    if list(source.columns) != fields:
        raise ValueError("作者 v2 需要按顺序提供 time、power[1] 到 power[25] 和 OA Wetbulb Temp")
    if not np.isfinite(source.to_numpy()).all() or (source[all_power] < 0).any().any():
        raise ValueError("输入日的功率和湿球温度必须有限，功率必须非负")
    day = source[["time", *columns, WEATHER]].astype(float)
    if stage == "holdout-day" and same_load_day(day[columns], dev):
        raise ValueError("所选机柜与开发日期已有功率轨迹相同，不能用于独立日期评价")

    metadata = {
        "stage": stage,
        "cabinet_group": group,
        "source": str(trace_path or development_path),
        "power_columns": columns,
        "snapshot": DAY_SNAPSHOT,
        "load_recipe": PUBLISHED_STREAM_RECIPE if group is None else PUBLISHED_LOAD_RECIPE,
        "objectives": system_score.OBJECTIVES, "score_version": system_score.VERSION,
    }
    return day, metadata


def validate_holdouts(development, plan):
    previous = []
    for scenario in plan:
        if scenario["stage"] == "holdout-day":
            day, meta = prepare_day(development, "holdout-day", scenario["group"], scenario["file"])
            loads = day[meta["power_columns"]]
            if any(scenario["file"] != path and same_load_day(loads, other) for path, other in previous):
                raise ValueError("两个留出日使用了相同的机柜负载轨迹")
            previous.append((scenario["file"], loads))


if __name__ == "__main__":
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description="搜索开始前核验独立日期输入")
    parser.add_argument("protocol", type=Path)
    args = parser.parse_args()
    plan = json.loads(args.protocol.read_text(encoding="utf-8"))["final_validation_plan"]
    validate_holdouts(Path(__file__).with_name("input_04-07-24.csv"), plan)
