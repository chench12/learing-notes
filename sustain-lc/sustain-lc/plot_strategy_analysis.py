"""Render action and analysis figures from a completed strategy comparison."""
import argparse
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

# Match the existing plot worker's MKL setup before NumPy is imported on Windows.
if os.name == "nt":
    os.environ["MKL_THREADING_LAYER"] = "SEQUENTIAL"

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.colors import BoundaryNorm, ListedColormap
from matplotlib.lines import Line2D
from matplotlib.patches import Patch
import numpy as np
import pandas as pd

from system_score import CDU_COLUMNS, IT_COLUMNS, PLANT_METERS, SYSTEM_POWER, day_metrics
from validation_plan import CABINET_GROUPS, PUBLISHED_STREAM_RECIPE


STYLES = {
    "rl": ("多头 PPO", "#0072B2", "-"),
    "rl-single": ("单头 PPO", "#7651C9", (0, (3, 2))),
    "g36-paper": ("G36", "#D75D00", (0, (7, 3))),
    "x0": ("初始策略 x0", "#008A51", (3, (3, 2, 1, 2))),
    "frontier-eng": ("Frontier-Eng", "#D22C87", "-"),
}
OVERLAY_WIDTHS = {"rl": 0.8, "rl-single": 0.8, "g36-paper": 2.05, "x0": 1.65, "frontier-eng": 1.65}
STRATEGY_MARKERS = {"rl": "o", "rl-single": "X", "g36-paper": "s", "x0": "^", "frontier-eng": "D"}
POSITIONS = range(1, 6)
BLADES = range(1, 4)
HOURS = 24
STEP_S = 15
ENDPOINTS = np.arange(0, HOURS * 3600 + STEP_S, STEP_S)
EDGES = ENDPOINTS / 3600
TEMP_COLUMNS = [f"cab{i}_bg{j}_temperature_C" for i in POSITIONS for j in BLADES]
HEAT_COLUMNS = [f"cab{i}_bg{j}_interval_heat_W" for i in POSITIONS for j in BLADES]
ACTION_TYPES = [
    ("01_CDU供液温度设定", "供液温度设定（°C）", "supply_setpoint_applied_C", 1),
    ("02_CDU压差设定", "压差设定（FMU 接口单位）", "dp_setpoint_applied_interface_units", 1),
    *((f"0{j+2}_BG{j}阀位设定", "阀位设定（%）", f"valve{j}_applied", 100) for j in BLADES),
]
METRICS = {
    "temperature_peak_C": "最高刀片组温度（°C）",
    "temperature_compliance_pct": "温度合规率（%）",
    SYSTEM_POWER: "平均系统功耗（kW）",
}
COOLING_COMPONENTS = {
    "冷却塔总表": (["ct_total_W"], "#0072B2", ""),
    "CDU 泵": (CDU_COLUMNS, "#B4D9EC", "///"),
    "塔循环泵": (["ct_loop_pumps_W"], "#D7AF64", ".."),
    "热水循环泵": (["hot_loop_pumps_W"], "#9F6589", "xx"),
}
FAN_COLUMNS = ["ct_fan1_W", "ct_fan2_W"]
TOWER_OUTLETS = [f"ct_cell{j}_leaving_water_C" for j in (1, 2)]
EXOGENOUS = ["interval_wetbulb_C", *HEAT_COLUMNS, *IT_COLUMNS]
COLUMNS = [
    "time_start_s", "time_s", *EXOGENOUS, *TEMP_COLUMNS, *CDU_COLUMNS, *PLANT_METERS, *FAN_COLUMNS,
    "ct_setpoint_applied_C", *TOWER_OUTLETS,
    *(f"cab{i}_{suffix}" for i in POSITIONS for suffix in
      [*(column for _, _, column, _ in ACTION_TYPES), "cdu_supply_measured_C"]),
]
BG_STYLES = [("#0072B2", "-"), ("#D75D00", "--"), ("#D22C87", "-.")]


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def load_group(directory, suite_report):
    config = read_json(directory / "config.json")
    report = read_json(directory / "frontier_comparison.json")
    lower, upper = config["temp_lower"], config["temp_upper"]
    selected = "policy_" + suite_report["policy_sha256"]
    group = report["cabinet_group"]
    if group != config["frontier_protocol"]["cabinet_group"] or report["score_comparison"]:
        raise ValueError(f"{directory} 的配置与对照报告不符")

    frames, metrics, hashes = {}, {}, {}
    for method in suite_report["policies"]:
        path = directory / f"{method}_trace.csv"
        recorded = report["policies"][selected if method == "frontier-eng" else method]
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != recorded["trace_sha256"]:
            raise ValueError(f"轨迹摘要不符：{path}")
        frame = pd.read_csv(path, usecols=COLUMNS, float_precision="round_trip")
        if (not np.array_equal(frame.time_start_s, ENDPOINTS[:-1])
                or not np.array_equal(frame.time_s, ENDPOINTS[1:])
                or not np.isfinite(frame.to_numpy()).all()):
            raise ValueError(f"轨迹时间或数值不完整：{path}")
        if frames and not np.array_equal(frame[EXOGENOUS], frames["rl"][EXOGENOUS]):
            raise ValueError(f"策略使用的工况输入不同：{path}")
        temperatures = frame[TEMP_COLUMNS].to_numpy()
        day = day_metrics(frame, temperatures, np.diff(ENDPOINTS), lower, upper)
        metrics[method] = {
            "temperature_peak_C": float(temperatures.max()),
            "temperature_compliance_pct": float(100 * (1 - np.mean(day["bg_violation_fractions"]))),
            SYSTEM_POWER: day[SYSTEM_POWER],
        }
        for field, value in metrics[method].items():
            if not np.isclose(value, recorded[field], rtol=0, atol=1e-9):
                raise ValueError(f"{path} 重算指标不符：{field}")
        frames[method] = frame
        hashes[path.name] = digest
    power_columns = report["power_columns"]
    if group is None:
        power_columns = ["/".join(column.removeprefix("power") for column in power_columns[index::5])
                         for index in range(5)]
        power_columns = [f"power{columns}" for columns in power_columns]
    return frames, metrics, (lower, upper), hashes, power_columns


def save(fig, path, caption):
    try:
        fig.supxlabel(caption, fontsize=9, color="#424F58")
        fig.savefig(path, dpi=160, facecolor="white", metadata={"Description": caption})
    finally:
        plt.close(fig)


def legend(fig, handles=None, *, strategies=STYLES):
    if handles is None:
        styles = ((method, STYLES[method]) for method in strategies)
        handles = [Line2D([], [], color=color, ls=style, lw=OVERLAY_WIDTHS[method], label=label)
                   for method, (label, color, style) in styles]
    height = fig.get_figheight()
    fig.suptitle(fig.get_suptitle(), y=1 - 0.10 / height, va="top")
    fig.get_layout_engine().set(rect=(0, 0, 1, 1 - 0.82 / height))
    fig.legend(handles=handles, loc="upper center", bbox_to_anchor=(0.5, 1 - 0.40 / height),
               ncols=len(handles), frameon=False)


def style_time(axes):
    for ax in np.ravel(axes):
        ax.set(xlim=(0, HOURS), xticks=range(0, HOURS + 1, 4))
        ax.set_axisbelow(True)
        ax.grid(alpha=0.2)


def trace(ax, data, label, color, style="-", *, held=False, width=1.2, zorder=2):
    if held:
        ax.stairs(data, EDGES, baseline=None, label=label, color=color, linestyle=style,
                  linewidth=width, zorder=zorder)
    else:
        ax.plot(EDGES[1:], data, label=label, color=color, linestyle=style,
                linewidth=width, zorder=zorder)


def methods(ax, frames, signal, *, held=False):
    for depth, method in enumerate(frames, start=2):
        label, color, line = STYLES[method]
        trace(ax, signal(frames[method]), label, color, line, held=held,
              width=OVERLAY_WIDTHS[method], zorder=depth)


def temperature_band(ax, limits):
    low, high = limits
    ax.axhspan(low, high, color="#D9EBE2", alpha=0.48, zorder=0)
    for boundary in limits:
        ax.axhline(boundary, color="#527366", linestyle=":", linewidth=0.9, zorder=1)


def scenario_title(group):
    return "作者拼接序列" if group is None else f"第 {group} 组"


def valve_bounds(ax):
    for boundary in (0, 100):
        ax.axhline(boundary, color="#63717A", linewidth=0.8, linestyle=":", zorder=1)


def action_figures(frames, destination, group, power_columns):
    for filename, ylabel, column, factor in ACTION_TYPES:
        fig, axes = plt.subplots(5, 1, figsize=(12, 10), sharex=True, sharey=True, layout="constrained")
        fig.suptitle(f"{scenario_title(group)} · {filename[3:]}")
        legend(fig, strategies=frames)
        for position, ax in zip(POSITIONS, axes, strict=True):
            field = f"cab{position}_{column}"
            methods(ax, frames, lambda frame: frame[field] * factor, held=True)
            ax.set_title(f"机柜位置 {position} · {power_columns[position - 1]}", loc="left", fontsize=10)
            if factor == 100:
                valve_bounds(ax)
        style_time(axes)
        fig.supylabel(ylabel)
        axes[-1].set_xlabel("仿真时间（h）")
        save(fig, destination / f"{filename}.png", "每段阶梯对应一个 15 秒区间，数值取 FMU 实际接收的设定。相同指令的曲线会重合。")

    tower_action_figure(frames, destination, group)


def tower_action_figure(frames, destination, group):
    fig, ax = plt.subplots(figsize=(12, 4.4), layout="constrained")
    fig.suptitle(f"{scenario_title(group)} · 冷却塔出水温度设定")
    trace(ax, frames["rl"].interval_wetbulb_C, "共同仿真湿球", "#727F87", "--", held=True)
    methods(ax, frames, lambda frame: frame.ct_setpoint_applied_C, held=True)
    # The neutral tower setting can coincide with another policy for hours.
    indices = np.arange(0, len(EDGES) - 1, 120)
    label, color, style = STYLES["x0"]
    ax.plot(EDGES[indices], frames["x0"].ct_setpoint_applied_C.iloc[indices], ls="none", marker="o",
            markersize=4, markerfacecolor="none", markeredgewidth=1.2, color=color, zorder=7)
    handles, labels = ax.get_legend_handles_labels()
    handles[labels.index(label)] = Line2D([], [], color=color, ls=style, marker="o", markersize=4,
                                           markerfacecolor="none", markeredgewidth=1.2, label=label)
    legend(fig, handles)
    style_time(ax)
    ax.set(xlabel="仿真时间（h）", ylabel="温度（°C）")
    save(fig, destination / "06_冷却塔出水设定.png",
         "出水曲线为写入 FMU 的目标，灰线为共同仿真湿球温度。空心圆标出 x0 每隔 30 分钟的实际设定。")


def day_overview(frames, destination, group, limits):
    fig, axes = plt.subplots(5, 1, figsize=(12, 11), sharex=True, layout="constrained")
    fig.suptitle(f"{scenario_title(group)} · 全天工况、温度与功耗")
    legend(fig, strategies=frames)
    it, weather, maximum, minimum, power = axes
    common = frames["rl"]
    trace(it, common[IT_COLUMNS].sum(axis=1) / 1000, "IT 等效负载", "#455E69", held=True)
    trace(weather, common.interval_wetbulb_C, "仿真湿球", "#455E69", held=True)
    it.set_ylabel("IT 等效负载（kW）")
    weather.set_ylabel("仿真湿球（°C）")
    for ax, reducer, name in ((maximum, np.max, "最高"), (minimum, np.min, "最低")):
        temperature_band(ax, limits)
        methods(ax, frames, lambda frame: reducer(frame[TEMP_COLUMNS].to_numpy(), axis=1))
        ax.set_ylabel(f"{name} BG 温度（°C）")
        ax.margins(y=0.08)
    methods(power, frames, lambda frame: frame[IT_COLUMNS + CDU_COLUMNS + list(PLANT_METERS)].sum(axis=1) / 1000)
    power.set(xlabel="仿真时间（h）", ylabel="系统功耗（kW）")
    style_time(axes)
    save(fig, destination / "03_全天工况温度与功耗.png", "热负载和湿球按区间显示。每条温度包络取 15 路 BG 的步末极值，功耗为步末采样。")


def violation_figure(frames, destination, group, limits):
    columns = (len(frames) + 1) // 2
    fig, axes = plt.subplots(2, columns, figsize=(6.5 * columns, 8), sharex=True, sharey=True, layout="constrained")
    fig.suptitle(f"{scenario_title(group)} · 十五路刀片组温度合规")
    low, high = limits
    colors = ["#2463A0", "#ECEFF0", "#B84019"]
    labels = [f"温度 ≤ {low:g}°C", f"{low:g}°C < 温度 < {high:g}°C", f"温度 ≥ {high:g}°C"]
    legend(fig, [Patch(facecolor=c, label=l) for c, l in zip(colors, labels, strict=True)])
    ticks = [f"{i}柜 BG{j}" for i in POSITIONS for j in BLADES]
    for ax, (method, frame) in zip(axes.flat, frames.items()):
        temperatures = frame[TEMP_COLUMNS].to_numpy()
        status = np.where(temperatures <= low, -1, np.where(temperatures >= high, 1, 0))
        ax.pcolormesh(EDGES, np.arange(len(ticks) + 1), status.T, cmap=ListedColormap(colors),
                      norm=BoundaryNorm([-1.5, -0.5, 0.5, 1.5], 3))
        for line in range(3, len(ticks), 3):
            ax.axhline(line, color="#8A9398", linewidth=0.6)
        ax.set_title(f"{STYLES[method][0]} · {np.count_nonzero(status):,} 个越界采样", loc="left")
        ax.set_yticks(np.arange(len(ticks)) + 0.5, ticks, fontsize=8)
    axes[0, 0].invert_yaxis()
    axes[0, 0].set(xlim=(0, HOURS), xticks=range(0, HOURS + 1, 4))
    for ax in axes.flat[len(frames):]:
        ax.set_visible(False)
    for index, ax in enumerate(axes.flat[:len(frames)]):
        if index + columns >= len(frames):
            ax.tick_params(labelbottom=True)
            ax.set_xlabel("仿真时间（h）")
    save(fig, destination / "04_十五路温度越界.png", "每个色块对应一个刀片组的 15 秒区间。越界数按刀片组和步末采样点计。")


def annotate_event(axes, step):
    style_time(axes)
    for ax in np.ravel(axes):
        ax.axvline(EDGES[step + 1], color="#63717A", lw=0.9, ls=(0, (2, 3)), alpha=0.75)
    for ax in axes[-1]:
        ax.set_xlabel("仿真时间（h）")


def cabinet_event(frames):
    hottest_method = max(frames, key=lambda m: frames[m][TEMP_COLUMNS].to_numpy().max())
    temperatures = frames[hottest_method][TEMP_COLUMNS].to_numpy()
    step, branch = np.unravel_index(temperatures.argmax(), temperatures.shape)
    cabinet, blade = divmod(int(branch), 3)
    return hottest_method, int(step), cabinet + 1, blade + 1, float(temperatures[step, branch])


def hotspot_figure(frames, destination, group, limits, event, power_columns):
    method, step, cabinet, blade, peak = event
    fig, axes = plt.subplots(3, len(frames), figsize=(4.25 * len(frames), 8.5),
                             sharex=True, sharey="row", layout="constrained")
    fig.suptitle(f"{scenario_title(group)} · 刀片组热点　机柜位置 {cabinet} · {power_columns[cabinet - 1]}")
    legend(fig, [Line2D([], [], color=c, ls=ls, label=f"BG{j}")
                 for j, (c, ls) in zip(BLADES, BG_STYLES, strict=True)])
    for index, (name, frame) in enumerate(frames.items()):
        heat, valves, temp = axes[:, index]
        heat.set_title(STYLES[name][0])
        temperature_band(temp, limits)
        valve_bounds(valves)
        for j, (color, ls) in zip(BLADES, BG_STYLES, strict=True):
            prefix = f"cab{cabinet}_bg{j}"
            trace(heat, frame[f"{prefix}_interval_heat_W"] / 1000, f"BG{j}", color, ls, held=True)
            trace(valves, frame[f"cab{cabinet}_valve{j}_applied"] * 100, f"BG{j}", color, ls, held=True)
            trace(temp, frame[f"{prefix}_temperature_C"], f"BG{j}", color, ls)
    for ax, unit in zip(axes[:, 0], ("热负载（kW）", "阀位设定（%）", "刀片组温度（°C）"), strict=True):
        ax.set_ylabel(unit)
    annotate_event(axes, step)
    save(fig, destination / "05_刀片组热点联动.png",
         f"显示所选机柜全天轨迹。虚线定位本组最高采样温度。{STYLES[method][0]} · BG{blade} · {EDGES[step+1]:.3f} h · {peak:.2f}°C。")


def cdu_figure(frames, destination, group, event, power_columns):
    _, step, cabinet, _, _ = event
    fig, axes = plt.subplots(3, len(frames), figsize=(4.25 * len(frames), 8.1),
                             sharex=True, sharey="row", layout="constrained")
    fig.suptitle(f"{scenario_title(group)} · CDU 调节与泵功耗　机柜位置 {cabinet} · {power_columns[cabinet - 1]}")
    prefix = f"cab{cabinet}_"
    for index, (method, frame) in enumerate(frames.items()):
        label, color, _ = STYLES[method]
        ax, pressure, pump = axes[:, index]
        ax.set_title(label)
        trace(ax, frame[prefix + "supply_setpoint_applied_C"], "供液目标", color, "--", held=True)
        trace(ax, frame[prefix + "cdu_supply_measured_C"], "供液实测", color)
        trace(pressure, frame[prefix + "dp_setpoint_applied_interface_units"], "压差设定", color, held=True)
        trace(pump, frame[prefix + "pump_W"] / 1000, "CDU 泵功耗", color)
    legend(fig, [Line2D([], [], color="#38434B", ls="--", label="供液设定"),
                 Line2D([], [], color="#38434B", label="供液测点")])
    for ax, unit in zip(axes[:, 0], ("供液温度（°C）", "压差设定（接口单位）", "CDU 泵功耗（kW）"), strict=True):
        ax.set_ylabel(unit)
    annotate_event(axes, step)
    save(fig, destination / "06_CDU调节与泵功耗.png", "显示热点机柜全天轨迹，虚线标出热点时刻。泵功耗为该柜 CDU 并联泵总功耗。")


def tower_event(frames):
    peaks = {name: frame[FAN_COLUMNS].sum(axis=1).to_numpy() for name, frame in frames.items()}
    method = max(peaks, key=lambda name: peaks[name].max())
    return method, int(peaks[method].argmax())


def tower_figure(frames, destination, group, event):
    method_at_peak, step = event
    fig, axes = plt.subplots(3, len(frames), figsize=(4.25 * len(frames), 8.1),
                             sharex=True, sharey="row", layout="constrained")
    fig.suptitle(f"{scenario_title(group)} · 冷却塔调节与风机功耗")
    for index, (method, frame) in enumerate(frames.items()):
        label, color, _ = STYLES[method]
        setpoint, outlets, fans = axes[:, index]
        setpoint.set_title(label)
        trace(setpoint, frame.interval_wetbulb_C, "共同湿球温度", "#677681", "--", held=True)
        trace(setpoint, frame.ct_setpoint_applied_C, "塔出水目标", color, held=True)
        for column, (cell_color, ls) in zip(TOWER_OUTLETS, BG_STYLES[:2], strict=True):
            trace(outlets, frame[column], column, cell_color, ls)
        trace(fans, frame[FAN_COLUMNS].sum(axis=1) / 1000, "风机总功耗", color)
    handles = [Line2D([], [], color="#677681", ls="--", label="仿真湿球"),
               Line2D([], [], color="#38434B", label="塔出水设定")]
    handles.extend(Line2D([], [], color=c, ls=ls, label=f"塔单元 {j} 出水测点")
                   for j, (c, ls) in enumerate(BG_STYLES[:2], start=1))
    legend(fig, handles)
    for ax, unit in zip(axes[:, 0], ("设定与湿球（°C）", "实际出水（°C）", "风机功耗（kW）"), strict=True):
        ax.set_ylabel(unit)
    annotate_event(axes, step)
    save(fig, destination / "07_冷却塔调节与风机功耗.png",
         f"显示全天轨迹。虚线定位本组最高风机总功耗。{STYLES[method_at_peak][0]} · {EDGES[step+1]:.3f} h。")


def cooling_figure(frames, destination, group):
    fig, ax = plt.subplots(figsize=(10, 5), layout="constrained")
    fig.suptitle(f"{scenario_title(group)} · 冷却功耗分解")
    names = [STYLES[method][0] for method in frames]
    bottom = np.zeros(len(names))
    for label, (columns, color, hatch) in COOLING_COMPONENTS.items():
        watts = [np.average(f[columns].sum(axis=1), weights=np.diff(ENDPOINTS)) / 1000 for f in frames.values()]
        ax.bar(names, watts, bottom=bottom, label=label, color=color, hatch=hatch, edgecolor="#2B414D", linewidth=0.65)
        bottom += watts
    for pos, total in enumerate(bottom):
        ax.annotate(f"{total:.2f}", (pos, total), xytext=(0, 4), textcoords="offset points", ha="center")
    legend(fig, ax.get_legend_handles_labels()[0])
    ax.set(ylabel="平均冷却功耗（kW）", ylim=(0, bottom.max() * 1.15))
    ax.grid(axis="y", alpha=0.2)
    ax.set_axisbelow(True)
    save(fig, destination / "08_冷却功耗分解.png", "各设备取 24 小时平均值。冷却塔使用塔总表，系统功耗还包含共同的 IT 等效负载。")


def summary_figures(groups, suite_report, destination):
    strategies = suite_report["policies"]
    comparison = "五组五策略" if len(strategies) == 5 else "五组四策略"
    fig, axes = plt.subplots(1, 3, figsize=(14, 5.2), sharey=True, layout="constrained")
    fig.suptitle(f"{comparison} · 功耗与温度总览")
    markers = ("o", "s", "^", "v", "P")
    for (field, label), ax in zip(METRICS.items(), axes, strict=True):
        ax.set_xlabel(label)
        for row, method in enumerate(strategies):
            color = STYLES[method][1]
            values = [metrics[method][field] for metrics in groups.values()]
            for value, marker, offset in zip(values, markers, np.linspace(-0.24, 0.24, 5), strict=True):
                ax.scatter(value, row + offset, color=color, marker=marker, s=38)
            total = suite_report["policies"][method][field]
            calculated = max(values) if field == "temperature_peak_C" else np.mean(values)
            if not np.isclose(total, calculated, rtol=0, atol=1e-9):
                raise ValueError(f"五组汇总重算不符：{method} {field}")
            ax.scatter(total, row, marker="D", color="white", edgecolor="#212930", linewidth=1.05, s=74, zorder=5)
        ax.set_yticks(range(len(strategies)), [STYLES[method][0] for method in strategies])
        ax.grid(alpha=0.22)
    axes[0].invert_yaxis()
    handles = [Line2D([], [], marker=marker, color="#45535C", ls="none", label=f"第 {group} 组")
               for group, marker in zip(groups, markers, strict=True)]
    handles.append(Line2D([], [], marker="D", markerfacecolor="white", color="#212930", ls="none", label="五组汇总"))
    legend(fig, handles)
    save(fig, destination / f"01_{comparison[2:]}三指标总览.png",
         "每种策略各显示五个同日工况。空心菱形是正式汇总，最高温度取最大值，合规率和功耗取等权平均。")

    fig, axes = plt.subplots(2, 3, figsize=(13, 8), sharex=True, sharey=True, layout="constrained")
    fig.suptitle(f"{comparison} · 平均系统功耗与温度合规率")
    legend(fig, [Line2D([], [], marker=STRATEGY_MARKERS[method], color=STYLES[method][1],
                       ls="none", label=STYLES[method][0]) for method in strategies])
    for ax, (group, metrics) in zip(axes.flat, groups.items()):
        for method, row in metrics.items():
            ax.scatter(row[SYSTEM_POWER], row["temperature_compliance_pct"], marker=STRATEGY_MARKERS[method],
                       color=STYLES[method][1], s=62, edgecolor="#282F34", linewidth=0.55)
        ax.set_title(f"第 {group} 组", loc="left")
        ax.grid(alpha=0.22)
    axes.flat[-1].set_visible(False)
    fig.supylabel("温度合规率（%）")
    for ax in (axes[1, 0], axes[1, 1], axes[0, 2]):
        ax.tick_params(labelbottom=True)
        ax.set_xlabel("平均系统功耗（kW）")
    save(fig, destination / "02_功耗与合规率权衡.png", "各组使用相同坐标范围。每点为一种策略的一次全天仿真，左上方表示功耗更低、合规率更高。")


def render(run_dir, *, output_dir=None):
    suite = read_json(run_dir / "frontier_comparison.json")
    stream = suite.get("load_recipe") == PUBLISHED_STREAM_RECIPE and suite.get("cabinet_group") is None
    if suite.get("status") != "complete":
        raise ValueError("请选择完整的策略对照目录")
    if stream:
        controllers = read_json(run_dir / "config.json")["controllers"]
        suite["policy_sha256"] = hashlib.sha256((run_dir / "frontier_eng_policy.py").read_bytes()).hexdigest()
        suite["policies"] = dict.fromkeys(controllers)
        sources = {None: run_dir / "frontier_comparison.json"}
    else:
        if suite.get("cabinet_groups") != list(CABINET_GROUPS):
            raise ValueError("请选择完整的五组策略对照目录")
        sources = {group: run_dir / suite["group_reports"][str(group)] for group in CABINET_GROUPS}
    output_dir = output_dir or run_dir
    names = ("动作图", "分析图")
    if any((output_dir / name).exists() for name in names):
        raise FileExistsError("输出目录已包含图册。请用 --output-dir 指定新的保存位置。")
    output_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output_dir, prefix=".figures_") as temp, plt.rc_context({
        "font.family": ["Microsoft YaHei", "DejaVu Sans"], "axes.unicode_minus": False,
        "axes.spines.top": False, "axes.spines.right": False, "axes.titleweight": "bold",
        "figure.titlesize": 16, "image.interpolation": "none",
    }):
        actions, analysis = (Path(temp) / name for name in names)
        manifest = {"source": str(run_dir), "time_step_s": STEP_S, "matplotlib": matplotlib.__version__,
                    "strategy_colors": {method: STYLES[method][1] for method in suite["policies"]},
                    "time_range_hours": [0, HOURS], "groups": {}}
        if stream:
            manifest.update(load_recipe=suite["load_recipe"], subsample_rate=suite["subsample_rate"],
                            cabinet_input_cycle_rows=suite["cabinet_input_cycle_rows"])
        groups = {}
        for index, source in sources.items():
            frames, metrics, limits, hashes, power_columns = load_group(source.parent, suite)
            groups[index] = metrics
            cabinet = cabinet_event(frames)
            tower = tower_event(frames)
            action_path, analysis_path = ((actions, analysis) if stream else
                                          tuple(root / f"第{index}组" for root in (actions, analysis)))
            for path in (action_path, analysis_path):
                path.mkdir(parents=True)
            action_figures(frames, action_path, index, power_columns)
            day_overview(frames, analysis_path, index, limits)
            violation_figure(frames, analysis_path, index, limits)
            hotspot_figure(frames, analysis_path, index, limits, cabinet, power_columns)
            cdu_figure(frames, analysis_path, index, cabinet, power_columns)
            tower_figure(frames, analysis_path, index, tower)
            cooling_figure(frames, analysis_path, index)
            manifest["groups"]["stream" if stream else str(index)] = {
                "source_group": source.parent.relative_to(run_dir).as_posix(), "trace_sha256": hashes,
                "temperature_limits_C": limits, "power_columns": power_columns,
                "hotspot": {"method": cabinet[0], "end_s": int(ENDPOINTS[cabinet[1] + 1]),
                            "cabinet": cabinet[2], "blade": cabinet[3], "peak_C": cabinet[4]},
                "tower_peak": {"method": tower[0], "end_s": int(ENDPOINTS[tower[1] + 1])},
            }
            print(f"{scenario_title(index)}已生成动作图和分析图", flush=True)
        if not stream:
            summary = analysis / "五组汇总"
            summary.mkdir()
            summary_figures(groups, suite, summary)
        (analysis / "图表来源.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        for folder in (actions, analysis):
            folder.rename(output_dir / folder.name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path, help="已完成的策略对照结果目录")
    parser.add_argument("--output-dir", type=Path, help="图册保存目录，默认保存到实验结果目录")
    args = parser.parse_args()
    render(args.run_dir.resolve(), output_dir=args.output_dir.resolve() if args.output_dir else None)

