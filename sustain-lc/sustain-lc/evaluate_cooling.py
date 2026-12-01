"""评估多头 PPO、G36 基线和 Frontier-Eng 候选控制器。

PyCharm 选择 D:\\LC-Opt-runtime\\env\\python.exe，清空脚本参数后直接运行。
默认连续运行 24 小时，对比初始解 x0、多头 PPO 和附录 K 部分重建 G36。
各策略从 FMU 的 0 秒开始，每步 15 秒，逐行读取负载和天气。
--policy-file 可在相同工况中追加一个候选；其他控制器模式仍可用 --steps 或 TEST_HOURS。
--frontier-stage development 在固定评价协议下运行，--cabinet-group 选择开发机柜组。
五策略对照默认使用作者的五组拼接循环输入，只报告功耗和温度指标。
每次运行导出中文复查 CSV。用 --review-only 结果目录可为已有轨迹补导出。
"""

import argparse
import csv
from datetime import datetime
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory, mkdtemp
import time
import traceback
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from g36_controller import CDU_VALVE_SENSORS, G36Controller, SUPPLY_SENSORS, TOWER_SENSORS
from frontier_protocol import DAY_SNAPSHOT, STAGES, prepare_day
from policy_sandbox import require_linux_engine
from system_score import OBJECTIVES, PLANT_METERS, POWER_COLUMNS, RISK, SYSTEM_POWER, VERSION, day_metrics
from trace_review import EPISODE_STEPS, export_chinese_review
from validation_plan import CABINET_GROUPS, DEFAULT_TEE_START_K, PUBLISHED_STREAM_RECIPE, PUBLISHED_STREAM_STRIDE, freeze_copy, tee_temperature


# 在这里改每个方案的正式测试时间（小时）。24 为全天，1 为 1 小时，0.5 为 30 分钟。
TEST_HOURS = 24.0
DAY_STEPS = 5760
DAY_BASELINES = "day-baselines"
PPO_SINGLE = "rl-single"
PPO_WEIGHTS = {
    "rl": ("MH_MA_CA_PPO_preTrained", "MH_SmallFrontierModel", 2),
    PPO_SINGLE: ("MA_CA_PPO_preTrained", "SmallFrontierModel", 3),
}

# 命令行选项会覆盖相应默认值。
DEFAULTS = {
    "controller": DAY_BASELINES,
    "step_size": 15.0,             # 每次 env.step 推进的模拟秒数
    "subsample_rate": 1,            # 每步读取 CSV 的下一行
    "seed": 123,                   # 固定随机种子；策略仍按分布抽样
    "temp_lower": 20.0,             # 论文表 3 的温度合规下界，°C
    "temp_upper": 40.0,             # 两个温度阈值仅用于评价
    "progress_every": 20,          # 每隔多少步打印一次进度
}
G36_DEFAULTS = {
    "interval_s": 120.0,           # 附录 K 建议 2–5 分钟
    "warning_C": 35.0,             # 以下两个阈值为本实验假设
    "critical_C": 40.0,
    "cabinet_reference_W": 50000., # 既有同工况轨迹的单柜峰值约 47.58 kW，取整作负载代理
    "dp_setpoint": 31.5,           # 与 fixed 相同的压差和三路均分阀位
    "valve_fraction": 1 / 3,
    "valve_on": 0.95,
    "valve_off": 0.85,
    "supply_error_on_C": 1.0,
    "supply_error_off_C": 0.5,
    "valve_delay_s": 120.0,
}
G36_MODES = {"g36-paper": "paper", "g36": "power-proxy", "g36-temp": "temperature", "g36-cdu": "cdu-feedback"}
UTILIZATION_SNAPSHOT = "g36_utilization.csv"
FRONTIER_ENG = "frontier-eng"
POLICY_SNAPSHOT = "frontier_eng_policy.py"
SEED_SNAPSHOT = "frontier_eng_seed.py"
CONTROLLER_GROUPS = {
    DAY_BASELINES: ["rl", PPO_SINGLE, "g36-paper", "x0"],
    "rl-g36-paper": ["rl", "g36-paper"],
    "rl-g36-cdu": ["rl", "g36-cdu"],
    "rl-g36": ["rl", "g36"],
    "rl-g36-study": ["rl", "g36-cdu", "g36-temp", "g36"],
    "both": ["rl", "fixed"],
}
REPO = Path(__file__).resolve().parent
CABINETS = [f"cdu-cabinet-{i}" for i in range(1, 6)]
TEMP_COLUMNS = [f"cab{cab}_bg{bg}_temperature_C" for cab in range(1, 6) for bg in range(1, 4)]
FAN_POWER_COLUMNS = ["ct_fan1_W", "ct_fan2_W"]
PUMP_COLUMNS = [f"cab{i}_pump_W" for i in range(1, 6)]
HEX_COLUMNS = [f"cab{i}_heat_exchanger_W" for i in range(1, 6)]
TEE_COLUMNS = [f"cab{i}_tee_temperature_C" for i in range(1, 6)]
CT_SIGNALS = (
    ("TLvg", "leaving_water_C", 273.15),
    ("y", "fan_command", 0.0),
    ("m_flow", "water_flow_kg_s", 0.0),
    ("Q_flow", "heat_to_water_W", 0.0),
)


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_utilization(path, steps, step_size):
    """Read five cabinet fractions at the pre-action simulation times, without interpolation."""
    fields = ["time_s", *(f"cab{i}" for i in range(1, 6))]
    frame = pd.read_csv(path, usecols=fields)[fields]
    times = frame["time_s"].to_numpy(dtype=float)
    if not np.isfinite(times).all() or (np.diff(times) <= 0).any():
        raise ValueError("利用率 time_s 必须为严格递增的有限仿真秒数")
    expected = np.arange(steps) * step_size
    indices = np.searchsorted(times, expected - 1e-7)
    if (indices >= len(times)).any() or not np.allclose(times[indices], expected, rtol=0, atol=1e-7):
        raise ValueError("利用率必须覆盖每一个步前仿真时刻，从 0 秒开始")
    fractions = frame.iloc[indices, 1:].to_numpy(dtype=float)
    if not np.isfinite(fractions).all() or (fractions < 0).any() or (fractions > 1).any():
        raise ValueError("五柜利用率须为 0–1 的有限比例")
    return fractions


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--controller", choices=(*CONTROLLER_GROUPS, "x0", *PPO_WEIGHTS, "fixed", FRONTIER_ENG, *G36_MODES),
                        default=DEFAULTS["controller"],
                        help="默认 day-baselines 连续 24 小时评估 x0、PPO 和附录 K 重建")
    parser.add_argument("--g36-utilization-file", type=Path,
                        help="可选的同步实测利用率 CSV：time_s,cab1,cab2,cab3,cab4,cab5。行对应步前仿真秒，"
                             "列对应本次仿真的五柜，单位 0–1。缺失文件时附录 K 的利用率投票停用。")
    policy_source = parser.add_mutually_exclusive_group()
    policy_source.add_argument("--policy-file", type=Path, metavar="PY_FILE", help="单个候选控制器；在 day-baselines 中追加评估")
    policy_source.add_argument("--latest-search", action="store_true", help="使用本机最近完成的五组 OpenEvolve 搜索所导出的最优策略")
    parser.add_argument("--g36-interval-s", type=float, default=G36_DEFAULTS["interval_s"])
    parser.add_argument("--g36-warning-c", type=float, default=G36_DEFAULTS["warning_C"])
    parser.add_argument("--g36-critical-c", type=float, default=G36_DEFAULTS["critical_C"])
    parser.add_argument("--g36-reference-w", type=float, default=G36_DEFAULTS["cabinet_reference_W"])
    parser.add_argument("--no-plot", action="store_true", help="只保存轨迹和指标，跳过绘图")
    parser.add_argument("--plot-only", type=Path, metavar="RUN_DIR", help="读取已有实验目录并重新绘图")
    parser.add_argument("--review-only", type=Path, metavar="RUN_DIR", help="仅从已有轨迹生成中文复查表")
    parser.add_argument("--legacy-exogenous", action="store_true", help="首步使用 FMU 输入初值，天气沿用旧版逐行重复")
    parser.add_argument("--full-day", action="store_true", help="同一组五柜连续 24 小时，5760 步，每步取一行输入")
    parser.add_argument("--frontier-stage", choices=STAGES,
                        help="development 开发，cabinet-check 同日换柜检验，holdout-day 独立日期测试")
    parser.add_argument("--reference-suite", type=Path, metavar="RUN_DIR", help="可选：同时比较另一个同工况单日实验")
    parser.add_argument("--compliance-floor", type=float, help="可选：另列达到指定温度合规率的最低能耗策略（%%）")
    parser.add_argument("--cabinet-group", type=int, choices=CABINET_GROUPS,
                        help="单组诊断时选择五路功率；默认采用作者拼接后的全 25 路序列")
    parser.add_argument("--trace-file", type=Path, help="独立日期的 24 小时 CSV，沿用开发日的列名、功率和天气单位")
    parser.add_argument("--load-profile", choices=("published", "variable"),
                        help="保留作者固定柜总量，或用 CSV 同一时刻的功率相对日均值缩放柜总量")
    parser.add_argument("--rl-action-mode", choices=("bounded", "original"), help="对 PPO 顶层执行限幅或保留原始动作")
    parser.add_argument("--steps", type=int)
    parser.add_argument("--step-size", type=float, default=DEFAULTS["step_size"])
    parser.add_argument("--tee-start-k", type=tee_temperature, default=argparse.SUPPRESS, metavar="K|fmu",
                        help="20 个机柜三通的初温；正式单日协议默认 300 K，fmu 使用模型原值")
    parser.add_argument("--subsample-rate", type=int)
    parser.add_argument("--seed", type=int, default=DEFAULTS["seed"])
    parser.add_argument("--temp-lower", type=float, default=DEFAULTS["temp_lower"])
    parser.add_argument("--temp-upper", type=float, default=DEFAULTS["temp_upper"])
    parser.add_argument("--progress-every", type=int, default=DEFAULTS["progress_every"])
    parser.add_argument("--output-dir", type=Path, help="结果根目录，每次运行创建新子目录")
    parser.add_argument("--worker", choices=(*PPO_WEIGHTS, "fixed", "x0", FRONTIER_ENG, "plot", *G36_MODES), help=argparse.SUPPRESS)
    parser.add_argument("--run-dir", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if (args.frontier_stage is None and args.controller == DAY_BASELINES and not args.worker
            and not args.legacy_exogenous and args.load_profile != "variable" and args.rl_action_mode != "original"
            and (args.temp_lower, args.temp_upper) == (20, 40) and args.trace_file is None):
        args.frontier_stage = "development"
    if not hasattr(args, "tee_start_k"):
        args.tee_start_k = DEFAULT_TEE_START_K if args.frontier_stage else None
    if args.frontier_stage:
        args.full_day = True
        if (args.frontier_stage == "holdout-day") != (args.trace_file is not None):
            parser.error("独立日期测试使用 --frontier-stage holdout-day --trace-file CSV")
        if args.load_profile == "variable" or args.rl_action_mode == "original" or (
            args.temp_lower != 20 or args.temp_upper != 40
        ):
            parser.error("Frontier-Eng 协议采用作者 v2 柜负载、bounded 动作和 20–40°C 合规区间")
        args.load_profile = "published"
    elif args.cabinet_group is not None or args.trace_file is not None:
        parser.error("--cabinet-group 和 --trace-file 需配合 --frontier-stage 使用")
    elif args.load_profile is None:
        args.load_profile = "published"
    published_stream = args.frontier_stage in ("development", "holdout-day") and args.cabinet_group is None
    if args.latest_search:
        if args.controller != DAY_BASELINES:
            parser.error("--latest-search 适用于 day-baselines")
        if not published_stream:
            parser.error("--latest-search 使用作者拼接序列；单组诊断可用 --policy-file")
        try:
            args.policy_file = latest_search_policy(REPO.parent / "output" / "cooling_evolution", args.tee_start_k)
        except ValueError as exc:
            parser.error(str(exc))
    args.controllers = list(CONTROLLER_GROUPS.get(args.controller, [args.controller]))
    if args.controller == DAY_BASELINES:
        args.full_day = True
        if args.policy_file is not None:
            args.controllers.append(FRONTIER_ENG)
    if args.reference_suite is not None:
        if not args.frontier_stage:
            parser.error("--reference-suite 需用于固定的单日评价协议")
        args.reference_suite = args.reference_suite.resolve()
        if not (args.reference_suite / "metrics.json").is_file():
            parser.error("--reference-suite 需要含 metrics.json 的开发基线目录")
    if args.compliance_floor is not None:
        if not 0 <= args.compliance_floor <= 100:
            parser.error("--compliance-floor 取 0 到 100 之间的百分数")
        if not args.frontier_stage:
            parser.error("--compliance-floor 需用于固定的单日评价协议")
    if not args.worker and args.plot_only is None and args.review_only is None:
        if args.g36_utilization_file is not None and "g36-paper" not in args.controllers:
            parser.error("--g36-utilization-file 需要选择附录 K 重建基线")
        if FRONTIER_ENG in args.controllers:
            if args.policy_file is None or args.policy_file.suffix.lower() != ".py" or not args.policy_file.is_file():
                parser.error("frontier-eng 需要通过 --policy-file 指定一个存在的 .py 控制器文件")
            args.policy_file = args.policy_file.resolve()
        elif args.policy_file is not None:
            parser.error("--policy-file 适用于 frontier-eng 或 day-baselines")
    if not np.isfinite([args.step_size, args.temp_lower, args.temp_upper]).all() or args.step_size <= 0:
        parser.error("步长和温度阈值必须为有限数，且步长大于 0")
    expected_stride = PUBLISHED_STREAM_STRIDE if published_stream else DEFAULTS["subsample_rate"]
    if args.subsample_rate is None:
        args.subsample_rate = expected_stride
    if args.full_day:
        if (args.steps not in (None, DAY_STEPS) or args.step_size != 15
                or args.subsample_rate != expected_stride or (args.legacy_exogenous and not published_stream)):
            parser.error(f"--full-day 需要 5760 步、15 秒和抽样步幅 {expected_stride}")
        args.steps = DAY_STEPS
    elif args.steps is None:
        steps = TEST_HOURS * 3600 / args.step_size
        if not np.isfinite(steps) or not np.isclose(steps, round(steps), rtol=0, atol=1e-8):
            parser.error("TEST_HOURS 换算成秒后必须是步长的整倍数")
        args.steps = round(steps)
    if published_stream:
        args.legacy_exogenous = True
    args.full_day = published_stream or (args.steps == DAY_STEPS and args.step_size == 15
                                         and args.subsample_rate == 1 and not args.legacy_exogenous)
    if args.rl_action_mode is None:
        args.rl_action_mode = "bounded" if args.full_day or args.controller in ("rl-g36-cdu", "rl-g36-paper") else "original"
    if args.steps < 1 or args.subsample_rate < 1 or args.progress_every < 1:
        parser.error("steps、subsample-rate、progress-every 必须为正整数")
    if args.temp_lower >= args.temp_upper:
        parser.error("温度下界必须小于上界")
    if args.load_profile == "variable" and not args.full_day:
        parser.error("--load-profile variable 需要 --full-day")
    if not args.worker and any(name in G36_MODES for name in args.controllers):
        values = [args.g36_interval_s, args.g36_warning_c, args.g36_critical_c, args.g36_reference_w]
        if not np.isfinite(values).all() or args.g36_interval_s < args.step_size or args.g36_reference_w <= 0:
            parser.error("G36 参数须为有限数，更新周期须至少一个步长，参考热负载须大于零")
        if args.g36_warning_c >= args.g36_critical_c:
            parser.error("G36 告警温度须低于临界温度")
    if not 0 <= args.seed < 2**32:
        parser.error("seed 必须处于 0 到 2**32-1")
    if args.worker and args.run_dir is None:
        parser.error("内部 worker 需要 run-dir")
    return args


def ppo_checkpoint(controller, name):
    directory, model, run = PPO_WEIGHTS[controller]
    return REPO / directory / model / f"PPO_{model}_123_{run}_agent_{name}.pth"


def load_agent(env, controller="rl"):
    """加载作者给定架构的机柜和冷却塔权重。"""
    from multiagent_ca_ppo import multiagent_ppo_dtde

    mdps = {
        "CDUCAB": {
            "state_dim": env.observation_space[CABINETS[0]].shape[0],
            "action_dim": {"top-level": 2, "valve-level": 3},
            "num_centralized_actions": 5,
        },
        "CT": {
            "state_dim": env.observation_space["cooling-tower-1"].shape[0],
            "action_dim": env.action_space["cooling-tower-1"].n,
            "num_centralized_actions": 1,
            "has_continuous_action_space": False,
        },
    }
    if controller == PPO_SINGLE:
        mdps["CDUCAB"].update(action_dim=env.env.action_space[CABINETS[0]].shape[0],
                              has_continuous_action_space=True)
    agent_type = "CA_PPO" if controller == PPO_SINGLE else "MultiHead_CA_PPO"
    agent = multiagent_ppo_dtde(mdps, agent_type=agent_type)
    for name, policy in agent.agents.items():
        agent.load(str(ppo_checkpoint(controller, name)), name)
        policy.policy_old.eval()
    return agent


def select_actions(controller, agent, state):
    """返回作者 PPO 接口使用的动作字典。"""
    if controller == "fixed":
        actions = {
            key: {"top-level": np.zeros(2), "valve-level": np.full(3, 1 / 3)}
            for key in CABINETS
        }
        actions["cooling-tower-1"] = 4
        return actions

    if controller == PPO_SINGLE:
        from train_multiagent_ca_ppo import batchify_observations, categorize_actions

        batch = batchify_observations(state)
        actions = categorize_actions({name: agent.select_action(batch[name], name) for name in ("CDUCAB", "CT")})
    else:
        from train_mh_ma_ca_ppo import batchify_observations, categorize_actions

        batch = batchify_observations(state)
        top, valves = agent.select_action(batch["CDUCAB"], "CDUCAB")
        tower = agent.select_action(batch["CT"], "CT")
        actions = categorize_actions({"CDUCAB": {"top-level": top, "valve-level": valves}, "CT": tower})
    # 原 select_action 为训练保存 buffer。评估只保留 CSV，无需累积训练数据。
    for policy in agent.agents.values():
        for buffer in policy.buffer_dict.values():
            buffer.clear()
    return actions


def interval_meters(model):
    """(CSV 列, FMI Real 变量, 单位换算偏移量)，在写入下一时段输入前整批读取。"""
    meters = [(col, name, 0.0) for col, name in
              zip(FAN_POWER_COLUMNS, model.observation_vars["cooling-tower-1"][:2])]
    meters.extend((col, name, 0.) for col, name in PLANT_METERS.items())
    for i, key in enumerate(CABINETS):
        block = f"simulator[1].datacenter[1].computeBlock[{i+1}]"
        meters.extend([
            (PUMP_COLUMNS[i], f"{block}.cdu[1].summary.W_flow_CDUP", 0.0),
            (f"cab{i+1}_pump_single_W", f"{block}.cdu[1].CDUP.W", 0.0),
            (f"cab{i+1}_pump_parallel_count", f"{block}.cdu[1].CDUP.nParallel", 0.0),
            (f"cab{i+1}_cabinet_parallel_count", f"{block}.nFlow_inlet_cabinet.nParallel", 0.0),
            (f"cab{i+1}_cabinet_return_parallel_count", f"{block}.nFlow_outlet_cabinet.nParallel", 0.0),
            (HEX_COLUMNS[i], f"{block}.cdu[1].HEX.CDU_HEX.Q_flow", 0.0),
            (TEE_COLUMNS[i], f"{block}.cabinet[1].tee.medium.T", 273.15),
            (f"cab{i+1}_cdu_supply_measured_C", SUPPLY_SENSORS[i], 273.15),
            (f"cab{i+1}_cdu_valve_opening", CDU_VALVE_SENSORS[i], 0.0),
        ])
        for j, name in enumerate(model.observation_vars[key][:3]):
            meters.append((TEMP_COLUMNS[3*i+j], name, 273.15))
            meters.append((f"cab{i+1}_bg{j+1}_heat_port_W",
                           f"{block}.cabinet[1].coolingChannels_{j+1}.heatPort.Q_flow", 0.0))
    for cell, sensor in enumerate(TOWER_SENSORS, 1):
        component = sensor.rsplit(".", 1)[0]
        for variable, label, offset in CT_SIGNALS:
            meters.append((f"ct_cell{cell}_{label}", f"{component}.{variable}", offset))
    return meters


def summarize(trace, config, initial_power, status, error, elapsed):
    """同一控制区间的步末功率代表本区间平均功率，旧轨迹保留原积分口径。"""
    if trace.empty:
        return {"status": status, "error": error, "completed_steps": 0, "wall_time_s": elapsed}

    temperatures = trace[TEMP_COLUMNS].to_numpy()
    lower, upper = config["temp_lower"], config["temp_upper"]
    compliant = (temperatures > lower) & (temperatures < upper)
    durations = (trace["time_s"] - trace["time_start_s"]).to_numpy()
    power = trace[FAN_POWER_COLUMNS + PUMP_COLUMNS].to_numpy()
    mean_power = power
    if config.get("energy_sampling") != "interval_end":
        mean_power = (np.vstack([initial_power, power[:-1]]) + power) * 0.5
    interval_kwh = mean_power * durations[:, None] / 3_600_000
    tower_kwh = float(interval_kwh[:, :2].sum())
    pump_kwh = float(interval_kwh[:, 2:].sum())
    cumulative_tower = np.cumsum(interval_kwh[:, :2].sum(axis=1))
    cumulative_pump = np.cumsum(interval_kwh[:, 2:].sum(axis=1))
    trace["ct_cumulative_kWh"] = cumulative_tower
    trace["cdu_pumps_cumulative_kWh"] = cumulative_pump
    top_columns = [f"cab{i}_actor_top{j}_raw" for i in range(1, 6) for j in (1, 2)]
    raw_top = trace.filter(items=top_columns).to_numpy()
    out_of_range = (raw_top < -1) | (raw_top > 1)
    total_time = float(durations.sum())
    after_startup = (trace["time_start_s"] - trace["time_start_s"].iloc[0]).to_numpy() >= 300
    mean_hex_kW = (float(np.average(trace[HEX_COLUMNS].sum(axis=1), weights=durations) / 1000)
                   if all(col in trace for col in HEX_COLUMNS) else None)
    thermal_columns = [f"cab{i}_equivalent_heat_port_W" for i in range(1, 6)]
    mean_equivalent_heat_kW = (float(np.average(trace[thermal_columns].sum(axis=1), weights=durations) / 1000)
                               if all(col in trace for col in thermal_columns) else None)
    reward_columns = [f"cab{i}_reward" for i in range(1, 6)]
    reward_metrics = None
    if all(col in trace for col in [*reward_columns, "ct_reward"]):
        cabinet_rewards = trace[reward_columns].mean(axis=1).to_numpy()
        tower_rewards = trace["ct_reward"].to_numpy()
        windows, remainder = divmod(len(trace), EPISODE_STEPS)
        episode_rewards = [
            float(values[:windows * EPISODE_STEPS].reshape(windows, EPISODE_STEPS).sum(axis=1).mean())
            if windows else None
            for values in (cabinet_rewards, tower_rewards)
        ]
        reward_metrics = {
            "window_steps": EPISODE_STEPS,
            "complete_windows": windows,
            "remaining_steps": remainder,
            "cabinet_mean_episode_reward": episode_rewards[0],
            "tower_mean_episode_reward": episode_rewards[1],
            "cabinet_cumulative_reward": float(cabinet_rewards.sum()),
            "tower_cumulative_reward": float(tower_rewards.sum()),
        }
    utilization = trace.filter(regex=r"^cab\d+_g36_utilization_proxy$").to_numpy()
    g36_updates = None
    if "g36_updated" in trace:
        updates = trace[trace["g36_updated"] == 1]
        requests = updates[[f"cab{i}_g36_requests" for i in range(1, 6)]].to_numpy()
        g36_updates = {
            "updates": len(updates),
            "cdu_response": int((requests.sum(axis=1) >= 2).sum()),
            "cdu_response_from_utilization_only": int(((requests.sum(axis=1) >= 2) & (requests.max(axis=1) <= 1)).sum()),
            "tower_response": int(updates["g36_tower_request"].sum()),
        }
    per_bg = {}
    for i, name in enumerate(TEMP_COLUMNS):
        per_bg[name] = {
            "compliance_pct": float(np.average(compliant[:, i], weights=durations) * 100),
            "peak_C": float(temperatures[:, i].max()),
            "above_upper_sampled_duration_s": float(durations[temperatures[:, i] >= upper].sum()),
            "below_lower_sampled_duration_s": float(durations[temperatures[:, i] <= lower].sum()),
        }
    system = {}
    if config.get("energy_sampling") == "interval_end" and set(POWER_COLUMNS).issubset(trace.columns):
        system = day_metrics(trace, temperatures, durations, lower, upper)
    return {
        **system, "status": status,
        "error": error,
        "completed_steps": len(trace),
        "simulated_duration_s": total_time,
        "wall_time_s": elapsed,
        "temperature_compliance_pct": float(np.average(compliant.mean(axis=1), weights=durations) * 100),
        "temperature_peak_C": float(temperatures.max()),
        "temperature_min_C": float(temperatures.min()),
        "after_first_5min_compliance_pct": (float(np.average(compliant[after_startup].mean(axis=1),
                                            weights=durations[after_startup]) * 100) if after_startup.any() else None),
        "after_first_5min_peak_C": float(temperatures[after_startup].max()) if after_startup.any() else None,
        "any_bg_above_upper_sampled_duration_s": float(durations[(temperatures >= upper).any(axis=1)].sum()),
        "any_bg_below_lower_sampled_duration_s": float(durations[(temperatures <= lower).any(axis=1)].sum()),
        "ct_fan_energy_kWh": tower_kwh,
        "ct_fan_active_samples": int((power[:, :2] > 0).any(axis=1).sum()),
        "ct_fan_mean_power_kW": tower_kwh * 3600 / total_time,
        "cdu_pump_energy_kWh": pump_kwh,
        "cdu_pump_mean_power_kW": pump_kwh * 3600 / total_time,
        "cdu_heat_exchangers_mean_thermal_kW": mean_hex_kW,
        "equivalent_heat_port_mean_thermal_kW": mean_equivalent_heat_kW,
        "cdu_minus_equivalent_heat_mean_kW": (mean_hex_kW - mean_equivalent_heat_kW
                                              if mean_hex_kW is not None and mean_equivalent_heat_kW is not None else None),
        "reward_metrics": reward_metrics,
        "g36_utilization_proxy_above_85_pct": (
            float(np.average((utilization > 0.85).mean(axis=1), weights=durations) * 100)
            if utilization.size else None
        ),
        "g36_control_updates": g36_updates,
        "measured_fan_plus_cdu_pump_energy_kWh": tower_kwh + pump_kwh,
        "top_action_out_of_range_count": int(out_of_range.sum()),
        "top_action_value_count": int(out_of_range.size),
        "top_action_out_of_range_pct": float(out_of_range.mean() * 100) if out_of_range.size else None,
        "observation_outside_declared_range_count": int(trace["observation_outside_declared_range_count"].sum()),
        "rounded_valve_sum_deviation_peak": float(trace["valve_sum_deviation_peak"].max()),
        "per_bg": per_bg,
    }


def run_worker(args):
    """子进程只运行一个方案，创建并最终释放唯一的 FMU 实例。"""
    import torch
    import frontier_env
    from mh_frontier_env import MH_SmallFrontierModel

    run_dir = args.run_dir.resolve()
    config = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
    work_dir = run_dir / args.worker
    work_dir.mkdir()
    os.chdir(work_dir)
    protocol = config.get("frontier_protocol", {})
    if protocol:
        snapshot = run_dir / protocol["snapshot"]
        if sha256(snapshot) != protocol["snapshot_sha256"]:
            raise ValueError("工况快照与本次实验登记的 SHA-256 不符")
        frontier_env.EXOGENOUS_VAR_PATH = str(snapshot)
    else:
        frontier_env.EXOGENOUS_VAR_PATH = str(REPO / "input_04-07-24.csv")
    frontier_env.SmallFrontierModel.Towb_offset_in_K = config["wetbulb_offset_K"]
    np.random.seed(config["seed"])
    torch.manual_seed(config["seed"])
    started = time.perf_counter()
    env = None
    frontier_policy = None
    trace_path = run_dir / f"{args.worker}_trace.csv"
    initial_readings = {}
    initial_tee_k = {}
    initial_power = np.zeros(7)
    legacy_exogenous = config.get("legacy_exogenous", True)
    error = None
    status = "failed"
    try:
        single_head = args.worker == PPO_SINGLE
        env = MH_SmallFrontierModel(
            start_time=0,
            stop_time=config["stop_time_s"],
            step_size=config["step_size"],
            use_reward_shaping=config["reward"],
            exogen_gen_v=config["exogen_gen_v"],
            subsample_rate=config["subsample_rate"],
            align_weather=not legacy_exogenous,
            isolate_group_smoothing=config.get("full_day", False) and not protocol,
            variable_cabinet_load=config.get("load_profile") == "variable",
            cabinet_group=protocol.get("cabinet_group"),
            do_valve_softmax=single_head,
        )
        model = env.env
        agent = load_agent(env, args.worker) if args.worker in PPO_WEIGHTS else None
        bounded_ppo = args.worker in PPO_WEIGHTS and config["rl_action_mode"] == "bounded"
        state = model.reset(start_with_trace=not legacy_exogenous, tee_start_k=config.get("tee_start_k"))
        if "tee_start_k" in config:
            tee_names = frontier_env.CABINET_TEE_TEMPERATURES
            tee_values = np.asarray(model.fmu.get(tee_names)).reshape(-1)
            initial_tee_k = dict(zip(tee_names, tee_values.tolist(), strict=True))
        if args.worker in ("x0", FRONTIER_ENG):
            from frontier_eng_controller import FrontierEngController

            snapshot = SEED_SNAPSHOT if args.worker == "x0" else POLICY_SNAPSHOT
            frontier_policy = FrontierEngController(run_dir / snapshot, env.action_space,
                                                    trusted_seed=args.worker == "x0")
        meters = interval_meters(model)
        model.interval_output_refs = np.array([model.fmu.get_variable_valueref(name) for _, name, _ in meters],
                                              dtype=np.uint32)
        g36 = (G36Controller.from_model(model, {**config["g36"], "request_mode": G36_MODES[args.worker]})
               if args.worker in G36_MODES else None)
        utilization = None
        if g36 is not None:
            settings = config["g36"]
            if g36.mode == "paper":
                # Appendix K does not specify differential pressure or branch valve commands.
                hydraulics = {key: np.asarray(model.fmu.get(model.action_vars[key][1:]), dtype=float).reshape(4)
                              for key in CABINETS}
                if settings.get("utilization_snapshot"):
                    utilization = read_utilization(run_dir / settings["utilization_snapshot"],
                                                   config["steps"], config["step_size"])
                else:
                    print("附录 K 部分重建：缺少利用率遥测，单票分支停用；压差及支路阀位保持 FMU 初值。", flush=True)
            else:
                hydraulics = {key: [settings["dp_setpoint"], *([settings["valve_fraction"]] * 3)] for key in CABINETS}
        initial_readings = {col: float(value - offset) for (col, _, offset), value
                            in zip(meters, model.fmu.get_real(model.interval_output_refs), strict=True)}
        initial_power = np.array([initial_readings[col] for col in FAN_POWER_COLUMNS + PUMP_COLUMNS])
        parallel_counts = [initial_readings[f"cab{i}_cabinet_parallel_count"] for i in range(1, 6)]
        print(f"[{args.worker}] 显式机柜 5 个，等效并联机柜 {sum(parallel_counts):g} 个，"
              "从 0 秒开始记录。", flush=True)
        with trace_path.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = None
            for step in range(1, config["steps"] + 1):
                time_start = float(model.current_time)
                interval_load = np.asarray(model.fmu.get(model.exogenous_var), dtype=float).reshape(-1)
                row = {"step": step, "time_start_s": time_start}
                # 保存本步决策的精确输入。旧环境会在步进后写入下一行负载。
                # observed_* / observation*_scaled 为步前，temperature_C 为步后。
                for cab, key in enumerate(CABINETS, 1):
                    observed = np.asarray(model.fmu.get(model.observation_vars[key]), dtype=float).reshape(-1)
                    for j, value in enumerate(state[key], 1):
                        row[f"cab{cab}_observation{j}_scaled"] = float(value)
                    for j in range(3):
                        row[f"cab{cab}_bg{j+1}_observed_temperature_C"] = float(observed[j] - 273.15)
                tower_observed = np.asarray(
                    model.fmu.get(model.observation_vars["cooling-tower-1"]), dtype=float
                ).reshape(-1)
                for j, value in enumerate(state["cooling-tower-1"], 1):
                    row[f"ct_observation{j}_scaled"] = float(value)
                row["ct_observed_fan1_W"] = float(tower_observed[0])
                row["ct_observed_fan2_W"] = float(tower_observed[1])
                row["ct_observed_water_setpoint_C"] = float(tower_observed[2] - 273.15)
                row["interval_wetbulb_C"] = float(interval_load[-1] - 273.15)
                if g36 is not None:
                    peaks = [max(row[f"cab{i}_bg{j}_observed_temperature_C"] for j in (1, 2, 3))
                             for i in range(1, 6)]
                    feedback = {}
                    if utilization is not None:
                        feedback["utilization"] = utilization[step - 1]
                    if g36.mode == "cdu-feedback":
                        active_setpoints = [model.action_vars[key][0] for key in CABINETS]
                        supply_ct = np.asarray(model.fmu.get(SUPPLY_SENSORS + CDU_VALVE_SENSORS + active_setpoints),
                                               dtype=float).reshape(3, 5)
                        feedback = {"cdu_supply_C": supply_ct[0] - 273.15, "cdu_valve": supply_ct[1],
                                    "active_supply_setpoint_C": supply_ct[2]}
                        for i in range(5):
                            row[f"cab{i+1}_g36_cdu_supply_measured_C"] = float(feedback["cdu_supply_C"][i])
                            row[f"cab{i+1}_g36_active_supply_setpoint_C"] = float(supply_ct[2, i])
                    supply_C, tower_C, decision = g36.decide(
                        time_start, peaks, interval_load[:-1].reshape(5, 3).sum(axis=1),
                        row["interval_wetbulb_C"], **feedback)
                    row.update(decision)
                    setpoints = {key: [supply_C, *hydraulics[key]] for key in CABINETS}
                else:
                    if frontier_policy is None:
                        actions = select_actions(args.worker, agent, state)
                    else:
                        try:
                            actions = frontier_policy.decide(state, time_s=time_start)
                        except Exception as exc:
                            raise RuntimeError(f"第 {step} 步（{time_start:g} s）控制器决策失败：{exc}") from exc
                    tower_index = int(actions["cooling-tower-1"])
                    row["ct_action_index"] = tower_index
                    row["ct_offset_K"] = float(model.cooling_tower_action_decoding[tower_index])
                for cab, key in enumerate(CABINETS, 1):
                    if g36 is None:
                        top, valves = (actions[key][:2], actions[key][2:]) if single_head else (
                            actions[key]["top-level"], actions[key]["valve-level"])
                        for j, value in enumerate(top, 1):
                            row[f"cab{cab}_actor_top{j}_raw"] = float(value)
                        for j, value in enumerate(valves, 1):
                            row[f"cab{cab}_actor_valve{j}_raw"] = float(value)
                        lower = model.raw_action_space_min[key][:2]
                        upper = model.raw_action_space_max[key][:2]
                        requested = lower + 0.5 * (top + 1) * (upper - lower)
                        if bounded_ppo:
                            if single_head:
                                actions[key] = np.concatenate([np.clip(top, -1.0, 1.0), valves])
                            else:
                                actions[key]["top-level"] = np.clip(top, -1.0, 1.0)
                    else:
                        requested = setpoints[key]
                    row[f"cab{cab}_supply_setpoint_requested_C"] = float(requested[0])
                    row[f"cab{cab}_dp_setpoint_requested_interface_units"] = float(requested[1])
                    for j, value in enumerate(interval_load[(cab - 1) * 3:cab * 3], 1):
                        row[f"cab{cab}_bg{j}_interval_heat_W"] = float(value)
                if g36 is None:
                    state, rewards, _, info = model.step(actions) if single_head else env.step(actions)
                    row["ct_setpoint_requested_C"] = float(info["actions_newsetpoint"] - 273.15)
                else:
                    state, rewards, _, info = model.step_physical(setpoints, tower_C)
                expected_time = step * config["step_size"]
                if not np.isclose(model.current_time, expected_time, rtol=0, atol=1e-6):
                    raise RuntimeError(f"FMU 时间 {model.current_time} 与预期 {expected_time} 不符")
                row["time_s"] = float(model.current_time)
                for (column, _, offset), value in zip(meters, info["interval_outputs"], strict=True):
                    row[column] = float(value - offset)
                for cab in range(1, 6):
                    copies = row[f"cab{cab}_cabinet_parallel_count"]
                    if copies <= 0 or copies != row[f"cab{cab}_cabinet_return_parallel_count"]:
                        raise RuntimeError(f"机柜 {cab} 的入口和出口并联倍率不一致")
                    heat_ports = [row[f"cab{cab}_bg{j}_heat_port_W"] for j in range(1, 4)]
                    row[f"cab{cab}_equivalent_heat_port_W"] = sum(heat_ports) * copies
                    row[f"cab{cab}_equivalent_input_heat_W"] = sum(
                        row[f"cab{cab}_bg{j}_interval_heat_W"] for j in range(1, 4)
                    ) * copies
                    row[f"cab{cab}_heat_input_tracking_error_W"] = max(
                        abs(heat_ports[j-1] - row[f"cab{cab}_bg{j}_interval_heat_W"]) for j in range(1, 4)
                    )
                    row[f"cab{cab}_pump_power_check_error_W"] = abs(
                        row[f"cab{cab}_pump_W"]
                        - row[f"cab{cab}_pump_single_W"] * row[f"cab{cab}_pump_parallel_count"]
                    )
                valve_deviations = []
                for cab, key in enumerate(CABINETS, 1):
                    raw = np.asarray(info[key], dtype=float)
                    applied = np.asarray(model.fmu.get(model.action_vars[key]), dtype=float).reshape(-1)
                    for j in range(3):
                        row[f"cab{cab}_bg{j+1}_next_heat_W"] = float(raw[j + 3])
                        row[f"cab{cab}_valve{j+1}_applied"] = float(applied[j + 2])
                    row[f"cab{cab}_supply_setpoint_applied_C"] = float(applied[0])
                    row[f"cab{cab}_dp_setpoint_applied_interface_units"] = float(applied[1])
                    if bounded_ppo:
                        if np.any(applied[:2] < model.raw_action_space_min[key][:2]) or np.any(
                            applied[:2] > model.raw_action_space_max[key][:2]
                        ):
                            raise RuntimeError(f"第 {step} 步 {key} 的执行值超出限定范围：{applied[:2]}")
                    row[f"cab{cab}_reward"] = float(rewards[key])
                    valve_deviations.append(abs(float(applied[2:].sum()) - 1))
                row["ct_setpoint_applied_C"] = float(model.fmu.get(model.action_vars["cooling-tower-1"][0])[0] - 273.15)
                row["next_wetbulb_C"] = float(info["cooling-tower-1"][3] - 273.15)
                row["ct_reward"] = float(rewards["cooling-tower-1"])
                row["valve_sum_deviation_peak"] = max(valve_deviations)
                for cab, key in enumerate(CABINETS, 1):
                    for j, value in enumerate(state[key], 1):
                        row[f"cab{cab}_next_observation{j}_scaled"] = float(value)
                for j, value in enumerate(state["cooling-tower-1"], 1):
                    row[f"ct_next_observation{j}_scaled"] = float(value)
                observations = np.concatenate(list(state.values()))
                row["observation_outside_declared_range_count"] = int((np.abs(observations) > 1).sum())
                if not np.isfinite(list(row.values())).all():
                    raise RuntimeError(f"第 {step} 步包含非有限数值")
                if writer is None:
                    writer = csv.DictWriter(stream, fieldnames=list(row))
                    writer.writeheader()
                writer.writerow(row)
                stream.flush()
                if step == 1 or step % config["progress_every"] == 0 or step == config["steps"]:
                    peak = max(row[name] for name in TEMP_COLUMNS)
                    print(
                        f"[{args.worker}] {step}/{config['steps']} 步 | "
                        f"模拟 {row['time_s'] / 60:.1f} min | "
                        f"当前最高 BG 温度 {peak:.2f} °C | "
                        f"CT 风机 {(row['ct_fan1_W'] + row['ct_fan2_W'])/1000:.2f} kW",
                        flush=True,
                    )
        status = "complete"
    except (Exception, KeyboardInterrupt) as exc:
        status = "interrupted" if isinstance(exc, KeyboardInterrupt) else "failed"
        error = f"{type(exc).__name__}: {exc}"
        (work_dir / "error.log").write_text(traceback.format_exc(), encoding="utf-8")
        traceback.print_exc()
    finally:
        if frontier_policy is not None:
            frontier_policy.close()
        if env is not None:
            try:
                try:
                    env.env.fmu.terminate()
                finally:
                    env.env.fmu.free_instance()
            except Exception as exc:
                status = "failed"
                error = f"{error or ''} FMU cleanup: {type(exc).__name__}: {exc}".strip()
                traceback.print_exc()
        trace = pd.read_csv(trace_path) if trace_path.exists() and trace_path.stat().st_size > 3 else pd.DataFrame()
        metrics = summarize(trace, config, initial_power, status, error, time.perf_counter() - started)
        metrics["initial_power_W"] = initial_power.tolist()
        if initial_tee_k:
            metrics["initial_cabinet_tee_K"] = initial_tee_k
        metrics["model_structure"] = {
            "explicit_cabinets": 5,
            "cabinet_parallel_counts": [initial_readings.get(f"cab{i}_cabinet_parallel_count") for i in range(1, 6)],
            "pump_parallel_counts": [initial_readings.get(f"cab{i}_pump_parallel_count") for i in range(1, 6)],
        }
        metrics["initial_temperatures_C"] = {col: initial_readings[col] for col in TEMP_COLUMNS + TEE_COLUMNS
                                              if col in initial_readings}
        metrics["device"] = torch.cuda.get_device_name(0) if torch.cuda.is_available() else "CPU"
        write_json(work_dir / "metrics.json", metrics)
        if not trace.empty:
            # 临时文件写完后替换，失败时已逐行落盘的原始轨迹仍可保留。
            temporary = run_dir / f"{args.worker}_trace.complete.csv"
            trace.to_csv(temporary, index=False, encoding="utf-8-sig")
            temporary.replace(run_dir / f"{args.worker}_trace.csv")
            if protocol:
                metrics["trace_sha256"] = sha256(trace_path)
                write_json(work_dir / "metrics.json", metrics)
    return 0 if status == "complete" else 1


def plot_comparison(run_dir):
    """从结果轨迹生成能耗、热表现和冷却塔控制对比图。"""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    config = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
    controllers = config["controllers"]
    frames = {name: pd.read_csv(run_dir / f"{name}_trace.csv") for name in controllers}
    lower, upper = config["temp_lower"], config["temp_upper"]
    start_s = float(frames[controllers[0]]["time_start_s"].iloc[0])
    end_min = max(float(frame["time_s"].iloc[-1] - start_s) / 60 for frame in frames.values())
    startup_end_min = 5.0
    initial_columns = [name.replace("_temperature_C", "_observed_temperature_C") for name in TEMP_COLUMNS]
    styles = {
        "rl": ("#006BA0", "-", "多头 PPO"),
        PPO_SINGLE: ("#7651C9", "--", "单头 PPO"),
        "x0": ("#B45A12", "-.", "初始解 x0"),
        FRONTIER_ENG: ("#AA3377", "-", "Frontier-Eng 候选"),
        "fixed": ("#635287", ":", "固定设定"),
        "g36": ("#A7421E", "--", "G36 功率代理"),
        "g36-temp": ("#35824A", "-.", "G36 仅温度"),
        "g36-cdu": ("#635287", ":", "CDU 阀反馈改编"),
        "g36-paper": ("#377542", "--", "附录 K 重建（含利用率）" if config.get("g36", {}).get("utilization_snapshot")
                      else "附录 K 部分重建（缺利用率）"),
    }
    if config.get("rl_action_mode") == "bounded":
        styles["rl"] = ("#006BA0", "-", "多头 PPO（顶层限幅）")
    long_run = end_min >= 180
    time_scale = 60 if long_run else 1
    time_label = "模拟时间（h）" if long_run else "模拟时间（min）"
    measured_hours = [(frame["time_s"] - frame["time_start_s"]).sum() / 3600 for frame in frames.values()]
    fan_power = [float(frame["ct_cumulative_kWh"].iloc[-1] / hours)
                 for frame, hours in zip(frames.values(), measured_hours, strict=True)]
    pump_power = [float(frame["cdu_pumps_cumulative_kWh"].iloc[-1] / hours)
                  for frame, hours in zip(frames.values(), measured_hours, strict=True)]
    totals = [fan + pump for fan, pump in zip(fan_power, pump_power, strict=True)]
    power_scale = max(1.0, max(totals))
    summary = []

    with plt.rc_context({
        "font.family": ["Microsoft YaHei", "DejaVu Sans"],
        "axes.unicode_minus": False,
        "font.size": 11,
        "axes.titleweight": "bold",
        "axes.spines.right": False,
        "axes.spines.top": False,
    }):
        fig, axes = plt.subplots(3, 2, figsize=(14, 10.5), layout="constrained",
                                 height_ratios=(0.9, 1, 1))
        component_ax, table_ax = axes[0]
        startup_ax, later_ax = axes[1]
        power_ax, tower_ax = axes[2]
        names = [styles[name][2] for name in controllers]
        component_ax.barh(names, fan_power, color="#267BA3", label="冷却塔风机")
        component_ax.barh(names, pump_power, left=fan_power, color="#C5CDD4", label="CDU 泵")
        component_ax.invert_yaxis()
        component_ax.set(xlim=(0, power_scale * 1.25), xlabel="全程平均功率（kW）")
        component_ax.set_title("风机与 CDU 泵的平均功率", loc="left")
        for index, (fan, pump, total) in enumerate(zip(fan_power, pump_power, totals, strict=True)):
            if fan > 0.12 * power_scale:
                component_ax.text(fan / 2, index, f"{fan:.2f}", va="center", ha="center", color="white")
            if pump > 0.12 * power_scale:
                component_ax.text(fan + pump / 2, index, f"{pump:.2f}", va="center", ha="center")
            component_ax.text(total + 0.025 * power_scale, index, f"{total:.2f}", va="center", weight="bold")
        component_ax.legend(loc="upper center", bbox_to_anchor=(0.53, 1.0), ncols=2, fontsize=9, frameon=False)
        component_ax.margins(y=0.3)

        for controller, frame in frames.items():
            temperatures = frame[TEMP_COLUMNS].to_numpy()
            elapsed_min = (frame["time_s"].to_numpy() - start_s) / 60
            max_temp = temperatures.max(axis=1)
            compliant = ((temperatures > lower) & (temperatures < upper)).mean(axis=1)
            durations = (frame["time_s"] - frame["time_start_s"]).to_numpy()
            after_startup = (frame["time_start_s"].to_numpy() - start_s) >= startup_end_min * 60
            power = frame[FAN_POWER_COLUMNS].to_numpy()
            fan_samples = int((power > 0).any(axis=1).sum())
            later_peak = "—"
            if after_startup.any():
                later_peak = f"{max_temp[after_startup].max():.2f} °C"
            equivalent_heat_columns = [f"cab{i}_equivalent_heat_port_W" for i in range(1, 6)]
            equivalent_heat = "未采集"
            if all(column in frame for column in equivalent_heat_columns):
                mean_heat_kW = np.average(frame[equivalent_heat_columns].sum(axis=1), weights=durations) / 1000
                equivalent_heat = f"{mean_heat_kW:.2f} kW"
            system_power = "未采集"
            if config.get("energy_sampling") == "interval_end" and set(POWER_COLUMNS).issubset(frame.columns):
                system_power = f"{np.average(frame[POWER_COLUMNS].sum(axis=1), weights=durations) / 1000:.2f} kW"
            summary.append([
                f"{np.average(compliant, weights=durations) * 100:.2f}%",
                system_power,
                f"{float(frame['ct_cumulative_kWh'].iloc[-1]) * 3600 / durations.sum():.2f} kW",
                equivalent_heat,
                (f"{np.average(frame[HEX_COLUMNS].sum(axis=1), weights=durations)/1000:.2f} kW"
                 if all(col in frame for col in HEX_COLUMNS) else "未采集"),
                f"{durations[max_temp >= upper].sum() / 60:.2f} min",
                f"{max_temp.max():.2f} °C",
                later_peak,
                f"{fan_samples} / {len(frame)}",
            ])

            plot_times = elapsed_min
            plot_max = max_temp
            if all(name in frame for name in initial_columns):
                plot_times = np.r_[0, elapsed_min]
                plot_max = np.r_[frame[initial_columns].iloc[0].max(), max_temp]
            color, line, label = styles[controller]
            early = plot_times <= startup_end_min
            startup_ax.plot(plot_times[early], plot_max[early], color=color, linestyle=line, linewidth=1.9, label=label)
            if after_startup.any():
                later_ax.plot(elapsed_min[after_startup] / time_scale, max_temp[after_startup], color=color,
                              linestyle=line, linewidth=1.7, label=label)
            fan_label = f"{label}（采样均为 0 W）" if not np.any(power) else label
            power_ax.plot(elapsed_min / time_scale, power.sum(axis=1) / 1000, color=color, linestyle=line, linewidth=1.5, label=fan_label)
            interval_edges = np.r_[(frame["time_start_s"].iloc[0] - start_s) / 60, elapsed_min] / time_scale
            tower_ax.stairs(frame["ct_setpoint_applied_C"], interval_edges, baseline=None,
                            color=color, linestyle=line, linewidth=1.7, label=f"{label} 出水设定")
            leaving_cols = ["ct_cell1_leaving_water_C", "ct_cell2_leaving_water_C"]
            if controller == config.get("comparison_reference") and controller in G36_MODES and all(
                name in frame for name in leaving_cols
            ):
                leaving = frame[leaving_cols].to_numpy()
                tower_ax.plot(elapsed_min / time_scale, leaving.max(axis=1), color=color, linestyle=":",
                              linewidth=1.7, label="G36 两路实际出水最高值")

        table_ax.set_title("温度、平均功率与换热量", loc="left")
        table_ax.axis("off")
        table = table_ax.table(
            cellText=[[label, *values] for label, values in zip(
                ["全程温度合规率", "模型系统平均功耗", "两台风机总平均电功率", "等效并联机柜总热输入（热）", "五个 CDU 平均总换热功率（热）",
                 f"任意 BG ≥ {upper:g}°C 的采样时长", "全程最高 BG 温度",
                 "5 分钟后最高 BG 温度", "风机功率大于零的采样点"],
                zip(*summary),
            )],
            colLabels=["指标", *[name.replace("（", "\n（").replace("附录 K 部分重建", "G36 部分重建")
                               for name in names]],
            colWidths=[0.42, *([0.58 / len(names)] * len(names))],
            cellLoc="center", bbox=[0, 0.02, 1, 0.93],
        )
        table.auto_set_font_size(False)
        table.set_fontsize(9)
        for (r, c), cell in table.get_celld().items():
            cell.set_edgecolor("white")
            cell.set_facecolor("#DCE6EE" if r == 0 else ("#F1F5F8" if r % 2 else "#FFFFFF"))
            if r == 0:
                cell.set_text_props(weight="bold", color=styles[controllers[c - 1]][0] if c else "#172D3F")
            if c == 0:
                cell.set_text_props(ha="left")

        segment_label = "计分开始" if config.get("warmup_steps") else "启动阶段"
        startup_ax.set_title(f"{segment_label} · 前 {min(startup_end_min, end_min):g} 分钟", loc="left")
        startup_ax.set_xlim(0, min(startup_end_min, end_min))
        startup_ax.legend(loc="upper right", fontsize=9, frameon=False)
        later_ax.set_title("计分第 5 分钟起" if config.get("warmup_steps") else "启动后 · 第 5 分钟起", loc="left")
        if end_min > startup_end_min:
            later_ax.set_xlim(startup_end_min / time_scale, end_min / time_scale)
        else:
            later_ax.text(0.5, 0.5, "本次轨迹未超过 5 分钟", ha="center", transform=later_ax.transAxes)
            later_ax.set_xticks([])
        for axis in (startup_ax, later_ax):
            axis.set(ylabel="15 个 BG 中的最高温度（°C）", xlabel="模拟时间（min）")
            axis.axhspan(lower, upper, color="#D6E9E2", alpha=0.55, zorder=0)
            axis.axhline(upper, color="#607C72", linewidth=0.9, linestyle=":", zorder=1)
        later_ax.set_xlabel(time_label)

        reference_frame = frames[controllers[0]]
        wetbulb_edges = np.r_[(reference_frame["time_start_s"].iloc[0] - start_s) / 60,
                             (reference_frame["time_s"].to_numpy() - start_s) / 60]
        tower_ax.stairs(reference_frame["interval_wetbulb_C"], wetbulb_edges / time_scale, baseline=None,
                        color="#5E6B73", linestyle=":", linewidth=1.6, label="室外湿球温度")
        tower_ax.set_title("冷却塔出水设定与湿球温度", loc="left")
        tower_ax.set(xlim=(0, end_min / time_scale), ylabel="温度（°C）", xlabel=time_label)
        tower_ax.margins(y=0.19)
        tower_ax.legend(loc="upper right", ncols=2, fontsize=9, frameon=False)
        power_ax.set_title("冷却塔两台风机的总功率", loc="left")
        power_ax.set(xlim=(0, end_min / time_scale), ylabel="风机电功率（kW）", xlabel=time_label)
        power_ax.set_ylim(bottom=-0.035 * max(1.0, power_ax.get_ylim()[1]))
        power_ax.axhline(0, color="#AAB5BF", linewidth=0.7, zorder=0)
        power_ax.legend(loc="upper right", fontsize=9, frameon=False)
        for axis in (component_ax, startup_ax, later_ax, power_ax, tower_ax):
            axis.set_axisbelow(True)
            axis.grid(axis="x" if axis is component_ax else "y", color="#E4E9ED", linewidth=0.8)

        profile_label = {"published": "固定柜总负载", "variable": "变柜总负载"}.get(config.get("load_profile"))
        fig.suptitle(f"液冷控制对比 · {profile_label}" if profile_label else "液冷控制对比", fontsize=20, weight="bold")
        sampling = "区间步末值" if config.get("energy_sampling") == "interval_end" else "相邻端点均值"
        warmup_text = f"计分前公共预热 {config['warmup_steps'] * config['step_size'] / 60:g} 分钟。 " if config.get("warmup_steps") else ""
        fig.supxlabel(
            f"单次轨迹 · 模拟 {end_min:g} 分钟 · 采样步长 {config['step_size']:g} 秒 · 绿带为合规区间 {lower:g}–{upper:g} °C（不含边界）\n"
            f"{warmup_text}风机和 CDU 泵的平均功率按{sampling}做时长加权。换热功率为热侧指标。",
            fontsize=9, color="#52616B",
        )
        with TemporaryDirectory(dir=run_dir) as temporary_dir:
            image = Path(temporary_dir) / "comparison.png"
            fig.savefig(image, dpi=160, facecolor="white")
            image.replace(run_dir / image.name)
        plt.close(fig)


def render_comparison(run_dir, *, strategy_figures=False):
    """用独立进程绘图，Windows 的 MKL 线程设置仅作用于该进程。"""
    env = os.environ.copy()
    if sys.platform == "win32":
        # 本机 NumPy 的 MKL 默认线程后端会在 Matplotlib 绘制温区时崩溃。
        # MKL 在线程后端第一次加载时读取该变量，故在导入 NumPy 前设置。
        env["MKL_THREADING_LAYER"] = "SEQUENTIAL"
    env["MPLCONFIGDIR"] = str(run_dir / "matplotlib")
    plot_args = ([str(REPO / "plot_strategy_analysis.py"), str(run_dir)] if strategy_figures
                 else [str(Path(__file__).resolve()), "--worker", "plot", "--run-dir", str(run_dir)])
    if strategy_figures:
        print("仿真已完成，正在生成动作图和分析图。", flush=True)
    process = subprocess.run(
        [sys.executable, "-u", "-X", "faulthandler", *plot_args],
        cwd=REPO, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    if process.returncode != 0:
        log = run_dir / "plot_error.log"
        log.write_bytes(f"Plot process exit code: {process.returncode}\n".encode("ascii") + process.stdout)
        print(f"绘图失败。轨迹和指标已保存，绘图日志 {log}", flush=True)
        return 1
    if strategy_figures:
        print(f"动作图已保存到 {run_dir / '动作图'}", flush=True)
        print(f"分析图已保存到 {run_dir / '分析图'}", flush=True)
    else:
        print(f"对比图已保存到 {run_dir / 'comparison.png'}", flush=True)
    return 0


def new_run_directory(output_dir):
    stamp = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d_%H%M%S_%f")
    root = (output_dir or REPO.parent / "output" / "experiments").resolve()
    root.mkdir(parents=True, exist_ok=True)
    run_dir = root / stamp
    try:
        run_dir.mkdir()
    except FileExistsError:
        run_dir = Path(mkdtemp(prefix=f"{stamp}_", dir=root))
    return run_dir


def latest_search_policy(root, tee_start_k):
    reports = sorted(root.glob("run_*/final_validation/report.json"),
                     key=lambda path: path.stat().st_mtime_ns, reverse=True)
    development_plan = [{"stage": "development", "group": None}]
    for path in reports:
        report = json.loads(path.read_text(encoding="utf-8"))
        if report["status"] != "complete" or report["tee_start_k"] != tee_start_k:
            continue
        protocol_path = path.parent.parent / "protocol.json"
        protocol = json.loads(protocol_path.read_text(encoding="utf-8"))
        if (protocol.get("development_plan") != development_plan or protocol.get("search_iterations", 0) < 1
                or protocol.get("load_recipe") != PUBLISHED_STREAM_RECIPE):
            continue
        policy = path.with_name("selected.py")
        if sha256(protocol_path) != report["protocol_sha256"] or sha256(policy) != report["policy_sha256"]:
            raise ValueError(f"五组搜索的协议或策略摘要不符，见 {path}")
        return policy.resolve()
    raise ValueError("没有在作者拼接序列下完成且初温匹配的搜索。先运行「GPT 策略搜索」，也可用 --policy-file 指定策略。")


def write_day_comparison(suite, reference=None, compliance_floor=None):
    suites = [reference, suite] if reference is not None else [suite]
    command = [sys.executable, str(REPO / "frontier_compare.py"), *map(str, suites),
               "--output", str(suite / "frontier_comparison.json")]
    if compliance_floor is not None:
        command.extend(["--compliance-floor", str(compliance_floor)])
    return subprocess.run(command).returncode


def main():
    """主进程管理配置、方案执行和比较；子进程执行实际模型交互。"""
    args = parse_args()
    if args.review_only is not None:
        output = export_chinese_review(args.review_only.resolve())
        print(f"中文复查已保存到 {output}", flush=True)
        return 0
    if args.worker == "plot":
        plot_comparison(args.run_dir.resolve())
        return 0
    if args.plot_only is not None:
        run_dir = args.plot_only.resolve()
        if (run_dir / "config.json").is_file():
            config = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
            protocol = config.get("frontier_protocol", {})
            if protocol.get("load_recipe") == PUBLISHED_STREAM_RECIPE and not config.get("score_comparison", True):
                return render_comparison(run_dir, strategy_figures=True)
            return render_comparison(run_dir)
        if (run_dir / "frontier_comparison.json").is_file():
            return render_comparison(run_dir, strategy_figures=True)
        raise FileNotFoundError(f"实验目录缺少 config.json 或 frontier_comparison.json：{run_dir}")
    if args.worker:
        return run_worker(args)

    if FRONTIER_ENG in args.controllers:
        try:
            require_linux_engine()
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr, flush=True)
            return 1

    return run_experiment(args)


def run_experiment(args, group_dir=None):
    controllers = args.controllers
    sources = [REPO / "input_04-07-24.csv", REPO / "LC_Frontier_5Cabinet_4_17_25.fmu"]
    protocol = None
    if args.frontier_stage:
        trace_path = args.trace_file.resolve() if args.trace_file else None
        _, protocol = prepare_day(sources[0], args.frontier_stage, args.cabinet_group, trace_path)
        if trace_path:
            sources.append(trace_path)
    sources.extend(REPO / name for name in ("frontier_protocol.py", "validation_plan.py"))
    sources.extend(REPO / filename for filename in ("system_score.py", "numeric_policy.py", "policy_sandbox.py", "frontier_compare.py"))
    sources += [REPO / name for name in ("frontier_env.py", "mh_frontier_env.py", "ca_ppo.py", "multihead_ca_ppo.py", "multiagent_ca_ppo.py", "train_mh_ma_ca_ppo.py", "evaluate_cooling.py", "trace_review.py")]
    if any(name in G36_MODES for name in controllers):
        sources.append(REPO / "g36_controller.py")
    for controller in controllers:
        if controller in PPO_WEIGHTS:
            sources.extend(ppo_checkpoint(controller, name) for name in ("CDUCAB", "CT"))
    if PPO_SINGLE in controllers:
        sources.append(REPO / "train_multiagent_ca_ppo.py")
    if FRONTIER_ENG in controllers or "x0" in controllers:
        sources.append(REPO / "frontier_eng_controller.py")
    for path in sources:
        if not path.is_file():
            raise FileNotFoundError(f"缺少实验文件 {path}")
    if args.full_day:
        source_times = pd.read_csv(sources[0], usecols=["time"])["time"].to_numpy()
        if not np.array_equal(source_times, np.arange(0, 86401, 15)):
            raise ValueError("全天模式要求原始 CSV 从 0 到 86400 秒、间隔 15 秒、含末端点")
    run_dir = group_dir or new_run_directory(args.output_dir)
    if group_dir is not None:
        group_dir.mkdir()
    if protocol:
        snapshot = run_dir / DAY_SNAPSHOT
        protocol["snapshot_sha256"] = freeze_copy(Path(protocol["source"]), snapshot)
    if "x0" in controllers:
        shutil.copyfile(REPO / SEED_SNAPSHOT, run_dir / SEED_SNAPSHOT)
        sources.append(run_dir / SEED_SNAPSHOT)
    if args.policy_file is not None:
        policy_snapshot = run_dir / POLICY_SNAPSHOT
        shutil.copyfile(args.policy_file, policy_snapshot)
        sources.append(policy_snapshot)
    if args.g36_utilization_file is not None:
        snapshot = run_dir / UTILIZATION_SNAPSHOT
        shutil.copyfile(args.g36_utilization_file, snapshot)
        read_utilization(snapshot, args.steps, args.step_size)
        sources.append(snapshot)
    # FMILibrary 在 Windows 使用 LoadLibraryExA 加载解压后的 DLL。
    # 原生库路径需避开中文；结果文件仍保存在用户指定的输出目录。
    temporary_root = Path(sys.prefix).parent / "tmp"
    temporary_root.mkdir(parents=True, exist_ok=True)
    temporary_dir = Path(mkdtemp(prefix=f"cooling_{run_dir.name}_", dir=temporary_root))
    os.environ["TEMP"] = str(temporary_dir)
    os.environ["TMP"] = str(temporary_dir)
    config = {
        **{name: getattr(args, name) for name in DEFAULTS},
        "steps": args.steps,
        "tee_start_k": args.tee_start_k,
        "controllers": controllers,
        "score_comparison": not (args.controller == DAY_BASELINES and FRONTIER_ENG in controllers),
        "created_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(),
        "stop_time_s": max(86400.0, args.steps * args.step_size),
        "warmup_steps": 0,
        "warmup_note": "FMU 初始化后从 0 秒直接计分，首步使用待评估方案的动作",
        "wetbulb_offset_K": 15.0,
        "exogen_gen_v": 2,
        "legacy_exogenous": args.legacy_exogenous,
        "full_day": args.full_day,
        "load_profile": args.load_profile,
        "load_profile_note": ("作者 v2 的组内 BG 分配乘各柜同一时刻原始功率 / 该柜原始日均功率，"
                              "保持全天平均总负载，保留柜总量升降"
                              if args.load_profile == "variable" else "作者 v2 的固定柜总量与时变 BG 分配"),
        "source_seconds_per_step": (
            None if protocol and protocol.get("load_recipe") == PUBLISHED_STREAM_RECIPE
            else 15 * args.subsample_rate
        ),
        "group_smoothing": "逐组平滑，窗口越过边界时保持组内端值"
        if args.full_day and not protocol else "作者 v2 的展平组序列卷积",
        "rl_action_mode": args.rl_action_mode,
        "reward": "reward_shaping_v2",
        "actor_sampling": "单头 PPO 以高斯采样五个连续动作，三路阀位经作者 Softmax；多头 PPO 用高斯与 Dirichlet 分别采样；塔动作均为分类采样。bounded 限制供液与压差的归一化样本在 [-1,1]；CSV 保留原始请求。",
        "action_precision": "供液、压差和塔目标保留两位小数；三路 BG 阀位按原始精度写入",
        "fixed_controller": "供液 30°C，压差输入 31.5，阀门各 1/3，CT 动作 4",
        "temperature_compliance": "严格处于下界和上界之间，逐 BG、逐通信端点按步长加权，覆盖全部计分区间",
        "trace_schema": "observed_* 和 observation*_scaled 为决策前状态；next_observation*_scaled 为环境返回的下一状态；interval_heat 为本步热负载；temperature_C 和 next_heat 为步后温度及下一步热负载；raw 为控制器原始动作，requested 为映射设定，applied 为 FMU 实际输入",
        "observation_bounds": "越界数统计下一状态的 34 个分量有多少超出 [-1,1]；BG 温度归一化范围为 0–100°C，合规区间另按 temp_lower、temp_upper 判断",
        "tower_diagnostics": "ct_cell1/2_* 为步末塔单元数据。leaving_water_C 是风机控制器的出水测量值，fan_command 是 0–1 的控制信号，water_flow_kg_s 为水流量，heat_to_water_W 为进入水侧的热功率，负值表示模型从水侧移出热量。",
        "duration_estimator": "端点温度代表对应采样区间，持续时间为采样估计",
        "energy_sampling": "interval_end",
        "power_estimator": "每步 do_step 完成、写下一组外生输入前采样；按区间时长加权并换算为平均功率（kW）。",
        "energy_estimator": "每步 do_step 完成、写下一组外生输入前采样；步末功率 W × 本步秒数 / 3600000，逐步累加估算 kWh",
        "thermal_meter": "五个 CDU 的 HEX.CDU_HEX.Q_flow（W），正值表示从机柜侧向设施侧传热；逐步按时长加权，报告平均热功率 kW。与泵所需功率分列。",
        "thermal_scope": "显式机柜热端口功率乘 FMU 的 nFlow_inlet_cabinet.nParallel 得到 CDU 侧等效机柜热输入；五组倍率从 FMU 读取。换热量与输入的差值还含储热及泵做功，不能直接作为能量守恒误差",
        "pump_power_basis": "parallel_total",
        "power_scope": "系统 = 等效机柜 IT 输入（耗电等量转热假设）+ 五组 CDU 泵 + 热水循环泵 + 塔循环泵 + 冷却塔总表。换热量和风机分表不重复计入。设施外部配电及额外电机损耗未建模。",
        "load_timing": (
            "首步使用 FMU 输入初值，步进后写入 CSV 首行；天气沿用作者加载器逐行重复"
            if args.legacy_exogenous else
            "首步决策前写入 CSV 首行处理后的热负载和湿球；天气按整条时间序列复制到各机柜组，组内与热负载共用行索引"
        ),
        "comparison_reference": controllers[1] if len(controllers) >= 2 else None,
        "plot_requested": not args.no_plot,
        "fmu_temporary_directory": str(temporary_dir),
        "python_executable": sys.executable,
        "python_version": platform.python_version(),
        "packages": {p: importlib.metadata.version(p) for p in ("numpy", "pandas", "torch", "pyfmi", "gymnasium", "matplotlib")},
        "source_sha256": {str(path): sha256(path) for path in sources},
    }
    if args.policy_file is not None:
        config["frontier_eng_policy"] = {"source": str(args.policy_file), "snapshot": POLICY_SNAPSHOT}
    if "x0" in controllers:
        config["initial_policy"] = {"source": str(REPO / SEED_SNAPSHOT), "snapshot": SEED_SNAPSHOT}
    if "g36-paper" in controllers:
        config["g36"] = {
            "request_mode": "paper", "interval_s": args.g36_interval_s,
            "warning_C": args.g36_warning_c, "critical_C": args.g36_critical_c,
            "utilization_snapshot": UTILIZATION_SNAPSHOT if args.g36_utilization_file else None,
            "utilization_source": str(args.g36_utilization_file.resolve()) if args.g36_utilization_file else None,
            "single_vote": "同步五柜利用率高于 85% 且柜温较上一个通信点上升"
                           if args.g36_utilization_file else "缺少利用率遥测，单票分支停用",
            "method": "LC-Opt 附录 K 算法 1、2 重建。柜温取本柜三路 BG 测点最高值，两级温度阈值为实验假设。"
                      "供液、塔温分别用五路供液与两路塔出水的实测均值初始化。塔请求采用算法 2 注释的滞回。"
                      "正文提及阀动作但未给支路控制律；压差和各支路阀位保持该 FMU 的初始化输入。",
        }
    elif any(name in G36_MODES for name in controllers):
        config["g36"] = {
            **G36_DEFAULTS, "interval_s": args.g36_interval_s, "warning_C": args.g36_warning_c,
            "critical_C": args.g36_critical_c, "cabinet_reference_W": args.g36_reference_w,
            "modes": {name: G36_MODES[name] for name in controllers if name in G36_MODES},
            "method": "LC-Opt Appendix K trim/respond，五柜汇总温度请求，共用供液目标",
            "cdu_feedback_basis": ("按 G36 的水阀滞回思路改编；CDU 一次侧控制阀开度 >95% 且实测供液高于"
                                  "当前设定 1°C，持续 120 秒向塔请求；开度 <85% 或温差 <0.5°C 时退出。"
                                  "温差和持续时间是本实验参数。"),
            "reference_basis": "默认 50 kW 基于已有 20261123_183806_223750/fixed_trace.csv 的单柜三路区间热负载峰值 47.58 kW 向上取整；为工作负载代理标尺，缺少硬件额定值和利用率遥测，可用 --g36-reference-w 覆盖。",
            "assumptions": "三路 BG 最高温度代表柜温。g36-cdu 使用 CDU 阀位与供液温差反馈；g36-temp 使用温度请求；g36 才使用显式机柜热负载除以参考功率的利用率代理。初始化取五路实测 CDU 供液和两路实测塔出水各自均值，并执行限幅。压差及阀位沿用 fixed。控制周期到期在首个通信点更新，周期之间保持设定；湿球下限冲突时按算法 2 优先满足下限。",
        }
    if protocol:
        config["frontier_protocol"] = protocol
        load_source = ("作者五组拼接循环序列" if protocol["load_recipe"] == PUBLISHED_STREAM_RECIPE
                       else f"机柜组 {protocol['cabinet_group']}")
        print(f"评价阶段 {protocol['stage']}，{load_source}，"
              f"功率列 {', '.join(protocol['power_columns'])}", flush=True)
    write_json(run_dir / "config.json", config)
    print(f"结果目录 {run_dir}", flush=True)
    print(f"测试方案 {' / '.join(controllers)}", flush=True)
    print(f"每个方案正式测试 {args.steps * args.step_size / 3600:g} 小时（{args.steps} 步），"
          "从 FMU 初始状态开始记录。", flush=True)
    source_sampling = (
        f"拼接序列每隔 {args.subsample_rate} 行取样"
        if config["source_seconds_per_step"] is None
        else f"源数据每步前进 {config['source_seconds_per_step']} 秒"
    )
    print(f"每个仿真步长 {args.step_size:g} 秒，{source_sampling}。"
          f" PPO 顶层动作模式 {args.rl_action_mode}。", flush=True)
    metrics = {}
    for controller in controllers:
        print(f"\n开始 {controller}，独立进程创建 FMU。", flush=True)
        # 使用当前解释器启动同一文件；--worker 进入上面的 run_worker 分支。
        try:
            process = subprocess.run(
                [sys.executable, "-u", str(Path(__file__).resolve()), "--worker", controller, "--run-dir", str(run_dir)],
                cwd=REPO,
            )
        except KeyboardInterrupt:
            metrics["run_status"] = "interrupted"
            write_json(run_dir / "metrics.json", metrics)
            print(f"已请求中断。逐步轨迹及子进程记录位于 {run_dir}", flush=True)
            return 130
        metrics_path = run_dir / controller / "metrics.json"
        metrics[controller] = json.loads(metrics_path.read_text(encoding="utf-8")) if metrics_path.exists() else {
            "status": "failed", "error": f"worker exited with {process.returncode}",
        }
        write_json(run_dir / "metrics.json", metrics)
        if process.returncode != 0 or metrics[controller]["status"] != "complete":
            print(f"实验中断。原因 {metrics[controller].get('error')}", flush=True)
            print(f"详细错误日志 {run_dir / controller / 'error.log'}", flush=True)
            print(f"已保存的实验记录位于 {run_dir}", flush=True)
            return 1

    if len(controllers) >= 2:
        trace_headers = pd.read_csv(run_dir / "rl_trace.csv", nrows=0)
        load_columns = [name for name in trace_headers if name.endswith(("_interval_heat_W", "_next_heat_W"))]
        load_columns += ["interval_wetbulb_C", "next_wetbulb_C", "time_s", "time_start_s"]
        rl_inputs = pd.read_csv(run_dir / "rl_trace.csv", usecols=load_columns)
        rl = metrics["rl"]
        comparisons = {}
        for baseline_name in controllers[1:]:
            baseline_inputs = pd.read_csv(run_dir / f"{baseline_name}_trace.csv", usecols=load_columns)
            if len(baseline_inputs) != len(rl_inputs) or not np.allclose(
                baseline_inputs[load_columns], rl_inputs[load_columns], rtol=0, atol=1e-8
            ):
                raise RuntimeError(f"{baseline_name} 与 PPO 的外生输入或时钟不一致")
            baseline = metrics[baseline_name]
            comparisons[baseline_name] = compare_metrics(rl, baseline, baseline_name)
        metrics["comparison"] = comparisons[config["comparison_reference"]]
        if len(comparisons) > 1:
            metrics["comparisons"] = comparisons
        if args.controller == DAY_BASELINES and config["score_comparison"]:
            # Candidates never change the targets or ranges used for future comparisons.
            reference = {}
            objectives = OBJECTIVES if protocol else {"temperature_compliance_pct": "maximize", "ct_fan_mean_power_kW": "minimize"}
            for field, direction in objectives.items():
                values = {name: metrics[name][field] for name in CONTROLLER_GROUPS[DAY_BASELINES]}
                best = max if direction == "maximize" else min
                reference[field] = {"baseline_values": values, "ideal": best(values.values()),
                                    "range": max(values.values()) - min(values.values())}
            metrics["baseline_reference"] = reference
        write_json(run_dir / "metrics.json", metrics)

    if protocol:
        if write_day_comparison(run_dir, args.reference_suite, args.compliance_floor):
            return 1
        report_path = run_dir / "frontier_comparison.json"
        report = json.loads(report_path.read_text(encoding="utf-8"))
        print(f"frontier_comparison_sha256={sha256(report_path)}", flush=True)
        if report["score_comparison"]:
            for name, policy in report["policies"].items():
                print(f"{name} 单日综合评分 {policy['combined_score']:.6f}")
    review_dir = export_chinese_review(run_dir)
    print(f"中文复查已保存到 {review_dir}", flush=True)
    print("\n评估完成", flush=True)
    if protocol and not config["score_comparison"]:
        print("方案              最高温度 (°C)    温度合规率 (%)    平均系统功耗 (kW)", flush=True)
        for controller in controllers:
            m = metrics[controller]
            print(f"{controller:<16} {m['temperature_peak_C']:12.2f} {m['temperature_compliance_pct']:17.4f} "
                  f"{m[SYSTEM_POWER]:19.2f}", flush=True)
        print(f"实验结果已保存到 {run_dir}", flush=True)
        strategy_figures = protocol["load_recipe"] == PUBLISHED_STREAM_RECIPE
        return 0 if args.no_plot else render_comparison(run_dir, strategy_figures=strategy_figures)
    print("方案      温度合规率     最高BG温度     CT风机平均功率    CDU泵平均功率    CDU总平均换热功率    顶层原始动作越界率", flush=True)
    for controller in controllers:
        m = metrics[controller]
        if SYSTEM_POWER in m:
            print(f"{controller} 模型系统平均功耗 {m[SYSTEM_POWER]:.2f} kW，BG 越界占比 RMS {100*m[RISK]:.4f}%")
        action_pct = m["top_action_out_of_range_pct"]
        action_display = f"{action_pct:.2f}%" if action_pct is not None else "不适用"
        print(
            f"{controller:<8} {m['temperature_compliance_pct']:9.2f}%"
            f" {m['temperature_peak_C']:11.2f}°C"
            f" {m['ct_fan_mean_power_kW']:10.2f} kW"
            f" {m['cdu_pump_mean_power_kW']:12.2f} kW"
            f" {m['cdu_heat_exchangers_mean_thermal_kW']:12.2f} kW热"
            f" {action_display:>9}",
            flush=True,
        )
    print(f"实验结果已保存到 {run_dir}", flush=True)
    return 0 if args.no_plot else render_comparison(run_dir)


def compare_metrics(rl, baseline, baseline_name):
    baseline_ct = baseline["ct_fan_energy_kWh"]
    baseline_measured = baseline["measured_fan_plus_cdu_pump_energy_kWh"]
    for col, initial in rl["initial_temperatures_C"].items():
        if not np.isclose(initial, baseline["initial_temperatures_C"][col], rtol=0, atol=1e-8):
            raise RuntimeError(f"两组初始测点温度不一致：{col}")
    return {
        "reference_controller": baseline_name,
        "identical_exogenous_inputs_verified": True,
        "identical_initial_bg_and_tee_temperatures_verified": True,
        "temperature_compliance_change_percentage_points": rl["temperature_compliance_pct"] - baseline["temperature_compliance_pct"],
        "ct_fan_mean_power_change_kW": rl["ct_fan_mean_power_kW"] - baseline["ct_fan_mean_power_kW"],
        "cdu_heat_exchangers_mean_thermal_change_kW": (
            rl["cdu_heat_exchangers_mean_thermal_kW"] - baseline["cdu_heat_exchangers_mean_thermal_kW"]
        ),
        "ct_fan_energy_reduction_pct": (baseline_ct - rl["ct_fan_energy_kWh"]) / baseline_ct * 100 if baseline_ct > 1e-12 else None,
        "measured_fan_plus_cdu_pump_energy_reduction_pct": (
            (baseline_measured - rl["measured_fan_plus_cdu_pump_energy_kWh"]) / baseline_measured * 100
            if baseline_measured > 1e-12 else None
        ),
    }


if __name__ == "__main__":
    raise SystemExit(main())
