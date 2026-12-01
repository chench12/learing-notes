"""Compare completed LC-Opt development suites: python frontier_compare.py BASELINE [CANDIDATE ...]."""

import argparse
from itertools import combinations
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import xml.etree.ElementTree as ET
from zipfile import ZipFile

import numpy as np
import pandas as pd

from evaluate_cooling import (
    DAY_STEPS, FAN_POWER_COLUMNS, FRONTIER_ENG,
    POLICY_SNAPSHOT, PUMP_COLUMNS, TEMP_COLUMNS, sha256,
)
from frontier_protocol import OBJECTIVES, power_columns
import system_score as v1


BASELINES = ("rl", "g36-paper", "x0")  # Historical four-group suites.
GROUPS = ("1", "2", "3", "4")
PREVIOUS_OBJECTIVES = {**OBJECTIVES, "temperature_peak_C": "minimize"}
SIGN = np.array([1 if direction == "maximize" else -1 for direction in OBJECTIVES.values()])
INPUTS = ["time_start_s", "time_s", "interval_wetbulb_C",
          *(f"cab{i}_bg{j}_interval_heat_W" for i in range(1, 6) for j in range(1, 4))]


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def score_policies(metrics):
    """Use only the three frozen baselines for scaling, also when candidates exceed their range."""
    values = {}
    for name, vector in metrics.items():
        values[name] = np.array([vector[key] for key in OBJECTIVES], dtype=float)
        if not np.isfinite(values[name]).all():
            raise ValueError(f"{name} 的目标含非有限值")
    references = np.stack([values[name] * SIGN for name in BASELINES])
    ideal = references.max(axis=0)
    spans = np.ptp(references, axis=0)
    reports = {name: {"metrics": {k: vector[k] for k in OBJECTIVES}, "dominates": [], "dominated_by": [],
                      "equal_to": [], "tradeoffs_with": [], "feasible": True} for name, vector in metrics.items()}
    for a, b in combinations(values, 2):
        delta = (values[a] - values[b]) * SIGN
        if np.all(delta == 0):
            reports[a]["equal_to"].append(b)
            reports[b]["equal_to"].append(a)
        elif np.all(delta >= 0) or np.all(delta <= 0):
            winner, loser = (a, b) if np.all(delta >= 0) else (b, a)
            reports[winner]["dominates"].append(loser)
            reports[loser]["dominated_by"].append(winner)
        else:
            reports[a]["tradeoffs_with"].append(b)
            reports[b]["tradeoffs_with"].append(a)
    for name, vector in values.items():
        report = reports[name]
        report["improvements_over_baselines"] = {
            ref: dict(zip(OBJECTIVES, ((vector - values[ref]) * SIGN).tolist())) for ref in BASELINES
        }
        # A zero baseline range has no declared physical scale. Retain the Pareto comparison.
        if np.any(spans == 0):
            report.update(score=None, normalized_gaps=None)
            continue
        gaps = (ideal - vector * SIGN) / spans
        report["normalized_gaps"] = dict(zip(OBJECTIVES, gaps.tolist()))
        report["score"] = float(1 - gaps.max())
    front = [name for name, report in reports.items() if not report["dominated_by"]]
    # At equal worst gap compare the next-worst gaps, preserving exact ties.
    balanced = []
    if np.all(spans > 0):
        gaps_by_name = {name: sorted(reports[name]["normalized_gaps"].values(), reverse=True) for name in front}
        best = min(gaps_by_name.values())
        balanced = [name for name in front if gaps_by_name[name] == best]
    return {
        "objectives": OBJECTIVES,
        "reference": {k: {"ideal": float(v), "span": float(s)} for k, v, s in zip(OBJECTIVES, ideal * SIGN, spans)},
        "score_rule": "1 - 最大归一化差距；差距按三条基线的极差缩放，超过基线范围时继续线性外推。"
                      "同分按次大差距依次比较。任一基线极差为零时仅报告帕累托关系。",
        "policies": reports, "pareto_front": front, "balanced_choices": balanced,
    }


def group_conditions(config):
    protocol = config["frontier_protocol"]
    hashes = {Path(path).name: digest for path, digest in config["source_sha256"].items()}
    return {
        "snap": protocol["snapshot_sha256"], "calibration": protocol.get("calibration"),
        "columns": protocol["power_columns"], "seed": config["seed"],
        "tee_start_k": config.get("tee_start_k"),
        "settings": {key: config[key] for key in (
            "temp_lower", "temp_upper", "warmup_steps", "step_size", "steps", "load_profile",
            "wetbulb_offset_K", "rl_action_mode", "energy_sampling", "pump_power_basis",
        )},
        "model": {key: hashes[key] for key in (
            "LC_Frontier_5Cabinet_4_17_25.fmu", "frontier_env.py", "mh_frontier_env.py",
        )},
    }


def verify_run(group_dir, name, expected_inputs, expected_initial):
    metric = read_json(group_dir / name / "metrics.json")
    if metric["status"] != "complete" or metric["completed_steps"] != DAY_STEPS or metric["simulated_duration_s"] != 86400:
        raise ValueError(f"{group_dir} 的 {name} 缺少完整的 24 小时结果")
    initial = metric["initial_temperatures_C"], metric["initial_power_W"], metric["model_structure"]
    if expected_initial is not None and initial != expected_initial:
        raise ValueError(f"{group_dir} 的 {name} 初始状态或设备配置与基线不同")
    df = pd.read_csv(group_dir / f"{name}_trace.csv",
                     usecols=[*INPUTS, *TEMP_COLUMNS, *FAN_POWER_COLUMNS, *PUMP_COLUMNS])
    if len(df) != DAY_STEPS or not np.isfinite(df.to_numpy()).all():
        raise ValueError(f"{name} 轨迹长度或数值无效")
    starts = np.arange(DAY_STEPS) * 15
    if not np.array_equal(df["time_start_s"], starts) or not np.array_equal(df["time_s"], starts + 15):
        raise ValueError(f"{name} 的仿真时钟异常")
    inputs = df[INPUTS].to_numpy()
    if expected_inputs is not None and not np.allclose(inputs, expected_inputs, rtol=0, atol=1e-8):
        raise ValueError(f"{name} 的逐步负载或天气与基线不同")
    temperatures = df[TEMP_COLUMNS].to_numpy()
    scores = {
        "temperature_compliance_pct": float(((temperatures > 20) & (temperatures < 40)).mean() * 100),
        "ct_fan_mean_power_kW": float(df[FAN_POWER_COLUMNS].sum(axis=1).mean() / 1000),
        "cdu_pump_energy_kWh": float(df[PUMP_COLUMNS].to_numpy().sum() * 15 / 3_600_000),
    }
    # Use the evaluator's unrounded values after independently checking them against the trace.
    recorded = {key: metric[key] for key in OBJECTIVES}
    if not np.allclose(list(recorded.values()), [scores[k] for k in OBJECTIVES], rtol=1e-10, atol=1e-10):
        raise ValueError(f"{group_dir} 的 {name} 指标与轨迹不符")
    return recorded, inputs, initial


def compare_suites(baseline, candidates, compliance_floor_pct=None):
    if (baseline / "config.json").is_file():
        return compare_days([baseline, *candidates], compliance_floor_pct)
    metrics, sources, excluded, conditions = {}, {}, [], {}
    group_metrics = {}
    reference_setup = None
    for index, path in enumerate([baseline, *candidates]):
        suite = path.resolve()
        summary = read_json(suite / "metrics.json")
        if summary.get("stage") != "development" or summary.get("objectives") not in (OBJECTIVES, PREVIOUS_OBJECTIVES):
            raise ValueError(f"{suite} 需要四组开发协议的实验目录")
        if summary["status"] != "complete":
            if index == 0:
                raise ValueError("参考基线套件尚未完整运行")
            failed_group = summary.get("failed_group")
            reason, feasible = "缺少完整的四组有效评价", None
            if str(failed_group) in summary["groups"]:
                failed_path = suite / summary["groups"][str(failed_group)] / FRONTIER_ENG / "metrics.json"
                if failed_path.is_file():
                    error = read_json(failed_path).get("error")
                    if error:
                        reason = error
                        if "控制器决策失败" in error:
                            feasible = False
            excluded.append({"suite": str(suite), "status": summary["status"], "failed_group": failed_group,
                             "feasible": feasible, "score": None, "reason": reason})
            continue
        if set(summary["groups"]) != set(GROUPS):
            raise ValueError(f"{suite} 开发组不完整")
        names = list(BASELINES) if index == 0 else []
        if FRONTIER_ENG in summary["controllers"]:
            names.append(FRONTIER_ENG)
        if not names or not all(name in summary["controllers"] for name in names):
            raise ValueError(f"{suite} 缺少所需的基线或候选策略")
        grouped = {name: [] for name in names}
        policy_id = None
        for group in GROUPS:
            folder = suite / summary["groups"][group]
            config = read_json(folder / "config.json")
            protocol = config["frontier_protocol"]
            if (protocol["stage"] != "development" or protocol["cabinet_group"] != int(group)
                    or protocol["power_columns"] != power_columns(int(group))
                    or protocol["objectives"] != summary["objectives"] or config["temp_lower"] != 20 or config["temp_upper"] != 40
                    or sha256(folder / protocol["snapshot"]) != protocol["snapshot_sha256"]):
                raise ValueError(f"{folder} 的评价协议或输入快照异常")
            signature = group_conditions(config)
            if index == 0:
                hashes = {Path(k).name: v for k, v in config["source_sha256"].items()}
                controllers = {k: v for k, v in hashes.items() if k.endswith(".pth") or k in (
                    "frontier_eng_seed.py", "g36_controller.py", "frontier_eng_controller.py",
                    "multihead_ca_ppo.py", "multiagent_ca_ppo.py", "ca_ppo.py", "train_mh_ma_ca_ppo.py",
                )}
                seed_file = folder / config["initial_policy"]["snapshot"]
                if hashes[seed_file.name] != sha256(seed_file):
                    raise ValueError(f"{folder} 的 x0 快照与参考记录不一致")
                setup = (signature["calibration"], signature["settings"], signature["model"],
                         signature["seed"], controllers, config["g36"])
                if reference_setup is not None and setup != reference_setup:
                    raise ValueError(f"第 {group} 组参考基线的控制器、标定或仿真设置与其他组不同")
                reference_setup = setup
            if group in conditions and signature != conditions[group][0]:
                raise ValueError(f"开发组 {group} 的工况或评分配置与基线不匹配")
            if FRONTIER_ENG in names:
                digest = sha256(folder / POLICY_SNAPSHOT)
                snapshots = [v for k, v in config["source_sha256"].items() if Path(k).name == POLICY_SNAPSHOT]
                if snapshots != [digest] or (policy_id and policy_id != digest):
                    raise ValueError(f"{folder} 中的候选代码与登记快照或其他组不一致")
                policy_id = digest
            for name in names:
                _, inputs, initial = conditions.get(group, (signature, None, None))
                record, inputs, initial = verify_run(folder, name, inputs, initial)
                conditions.setdefault(group, (signature, inputs, initial))
                grouped[name].append(record)
        for name in names:
            scores = {}
            for key in OBJECTIVES:
                values = [g[key] for g in grouped[name]]
                scores[key] = float(np.mean(values))
            if scores != {key: summary["controllers"][name][key] for key in OBJECTIVES}:
                raise ValueError(f"{suite} 的 {name} 汇总与逐组结果不一致")
            label = f"policy_{policy_id}" if name == FRONTIER_ENG else name
            if label in group_metrics and grouped[name] != group_metrics[label]:
                raise ValueError(f"{label} 在同样的工况和种子下有不同结果")
            metrics[label] = scores
            group_metrics[label] = grouped[name]
            sources.setdefault(label, []).append(str(suite))
    report = score_policies(metrics)
    report["service_energy"] = service_energy_front(group_metrics, compliance_floor_pct)
    report.update(baseline_suite=str(baseline.resolve()), scorer_sha256=sha256(Path(__file__)),
                  sources=sources, excluded=excluded,
                  feasibility_scope="四组均完成 5760 个有效步、符合接口和轨迹检查。20–40°C 合规率按整日计，峰温仅保留作诊断。")
    return report


def verified_day(folder, name, conditions):
    metric = read_json(folder / name / "metrics.json")
    path = folder / f"{name}_trace.csv"
    if (metric["status"] != "complete" or metric["completed_steps"] != DAY_STEPS or metric["simulated_duration_s"] != 86400
            or sha256(path) != metric["trace_sha256"]):
        raise ValueError(f"{folder}/{name} 缺少完整且匹配的物理轨迹")
    columns = [*INPUTS, *TEMP_COLUMNS, *v1.POWER_COLUMNS, *FAN_POWER_COLUMNS]
    heat_ports = [f"cab{i}_bg{j}_heat_port_W" for i in range(1, 6) for j in range(1, 4)]
    single_pumps = [f"cab{i}_pump_single_W" for i in range(1, 6)]
    pump_counts = [f"cab{i}_pump_parallel_count" for i in range(1, 6)]
    columns += [*heat_ports, *single_pumps, *pump_counts]
    top = [f"cab{i}_actor_top{j}_raw" for i in range(1, 6) for j in (1, 2)]
    valves = [f"cab{i}_actor_valve{j}_raw" for i in range(1, 6) for j in (1, 2, 3)]
    if name == FRONTIER_ENG:
        applied_valves = [f"cab{i}_valve{j}_applied" for i in range(1, 6) for j in (1, 2, 3)]
        applied_top = [f"cab{i}_{field}" for i in range(1, 6) for field in
                       ("supply_setpoint_applied_C", "dp_setpoint_applied_interface_units")]
        columns += [*top, *valves, *applied_valves, *applied_top, "ct_action_index", "ct_setpoint_applied_C"]
    df = pd.read_csv(path, usecols=columns)
    starts = np.arange(DAY_STEPS) * 15
    if (not np.isfinite(df.to_numpy()).all() or not np.array_equal(df.time_start_s, starts)
            or not np.array_equal(df.time_s, starts + 15)):
        raise ValueError("轨迹含缺失或非有限值，或未连续覆盖 24 小时")
    initial = (metric["model_structure"], metric["initial_temperatures_C"], metric["initial_power_W"])
    inputs = df[INPUTS].to_numpy()
    if conditions is not None:
        if conditions[0] != initial or not np.allclose(inputs, conditions[1], rtol=0, atol=1e-8):
            raise ValueError("与 x0 的环境输入或初始化不一致")
    loads = df[INPUTS[3:]].to_numpy().reshape(DAY_STEPS, 5, 3)
    expected_it = loads.sum(axis=2) * metric["model_structure"]["cabinet_parallel_counts"]
    if (not np.allclose(inputs[:, 3:], df[heat_ports], rtol=1e-12, atol=1e-8)
            or not np.allclose(expected_it, df[v1.IT_COLUMNS], rtol=1e-12, atol=1e-8)
            or not np.allclose(df[single_pumps].to_numpy() * df[pump_counts].to_numpy(), df[v1.CDU_COLUMNS],
                               rtol=1e-10, atol=1e-7)
            or not np.allclose(df.ct_total_W, df[FAN_POWER_COLUMNS].sum(axis=1), rtol=1e-10, atol=1e-7)):
        raise ValueError("IT 热端口、CDU 泵或冷却塔分表核对失败")
    if name == FRONTIER_ENG:
        fractions = df[valves].to_numpy().reshape(DAY_STEPS, 5, 3)
        top_raw = df[top].to_numpy().reshape(DAY_STEPS, 5, 2)
        physical = top_raw * [10., 6.5] + [30., 31.5]
        tower = df.interval_wetbulb_C + 10 * 5 / 9 + (df.ct_action_index - 4) * .05
        if ((df[top].abs() > 1).any().any() or np.any((fractions < 0) | (fractions > 1))
                or not np.allclose(fractions.sum(axis=2), 1, rtol=0, atol=1e-6)
                or not df.ct_action_index.isin(range(9)).all()
                or not np.allclose(df[applied_valves], df[valves].to_numpy(), rtol=0, atol=1e-7)
                or not np.allclose(df[applied_top].to_numpy().reshape(physical.shape), physical, rtol=0, atol=.00501)
                or not np.allclose(df.ct_setpoint_applied_C, tower, rtol=0, atol=.00501)):
            raise ValueError("候选动作越界或与 FMU 实际施加的设定不符")
    temperatures = df[TEMP_COLUMNS].to_numpy()
    rec = v1.day_metrics(df, temperatures, (df.time_s - df.time_start_s).to_numpy())
    for key in (*v1.OBJECTIVES, "bg_violation_fractions"):
        if not np.allclose(metric[key], rec[key], rtol=1e-10, atol=1e-10):
            raise ValueError(f"{name} 的 {key} 与轨迹重算值不符")
    rec.update(trace_sha256=metric["trace_sha256"],
               temperature_compliance_pct=float(100 * (1 - np.mean(rec["bg_violation_fractions"]))),
               bg_violation_rms_pct=100 * rec[v1.RISK],
               temperature_peak_C=float(temperatures.max()))
    return rec, (initial, inputs)


def compare_days(folders, floor=None):
    """Verify physical metrics on a fixed day and apply scoring when requested by the run."""
    from frontier_env import CABINET_TEE_TEMPERATURES, EXOGENOUS_INPUTS, exogenous_variable_generator_2
    from frontier_protocol import DAY_SNAPSHOT, prepare_day
    from validation_plan import PUBLISHED_LOAD_RECIPE, PUBLISHED_STREAM_RECIPE, PUBLISHED_STREAM_STRIDE

    repo = Path(__file__).resolve().parent
    reports = {}
    score_comparison = True
    first_signature = None
    initial_inputs = None
    for folder in folders:
        config = read_json(folder / "config.json")
        score_comparison = score_comparison and config.get("score_comparison", True)
        protocol = config["frontier_protocol"]
        group = protocol["cabinet_group"]
        stream = group is None
        stride = PUBLISHED_STREAM_STRIDE if stream else 1
        load_recipe = PUBLISHED_STREAM_RECIPE if stream else PUBLISHED_LOAD_RECIPE
        if (protocol.get("score_version") != v1.VERSION or protocol.get("objectives") != v1.OBJECTIVES
                or protocol.get("load_recipe") != load_recipe
                or (config["temp_lower"], config["temp_upper"], config["step_size"], config["steps"],
                    config["warmup_steps"], config["subsample_rate"], config["legacy_exogenous"],
                    config["energy_sampling"], config["load_profile"], config["wetbulb_offset_K"],
                    config["exogen_gen_v"], config["rl_action_mode"]) !=
                   (20, 40, 15, DAY_STEPS, 0, stride, stream, "interval_end", "published", 15, 2, "bounded")):
            raise ValueError("评分协议、温区、外部输入或仿真时长不匹配")
        # All run artifacts are written by the trusted simulator. Also verify source identities.
        hashes = {Path(k).name: h for k, h in config["source_sha256"].items()}
        for filename in ("evaluate_cooling.py", "frontier_env.py", "mh_frontier_env.py", "frontier_protocol.py",
                         "numeric_policy.py", "policy_sandbox.py", "frontier_compare.py", "system_score.py", "input_04-07-24.csv",
                         "LC_Frontier_5Cabinet_4_17_25.fmu"):
            if hashes.get(filename) != sha256(repo / filename):
                raise ValueError(f"工况或评估代码摘要不一致：{filename}")
        snapshot = folder / DAY_SNAPSHOT
        heldout = Path(protocol["source"]) if protocol["stage"] == "holdout-day" else None
        _, expected = prepare_day(repo / "input_04-07-24.csv", protocol["stage"], group, heldout)
        if (protocol["power_columns"] != expected["power_columns"]
                or sha256(snapshot) != protocol["snapshot_sha256"]
                or protocol["snapshot_sha256"] != sha256(Path(expected["source"]))):
            raise ValueError("当日输入快照或机柜列不匹配")
        forcing = exogenous_variable_generator_2(str(snapshot), Towb_offset_in_K=15, subsample_rate=stride,
                                                  align_weather=not stream, cabinet_group=group).exogenous_var_final
        if stream:
            with ZipFile(repo / "LC_Frontier_5Cabinet_4_17_25.fmu") as fmu, fmu.open("modelDescription.xml") as xml:
                variables = {var.attrib["name"]: var.find("Real").get("start")
                             for var in ET.parse(xml).findall("./ModelVariables/ScalarVariable")
                             if var.attrib["name"] in EXOGENOUS_INPUTS}
            initial = [float(variables[name]) for name in EXOGENOUS_INPUTS]
            cycle_rows = len(forcing)
            forcing = np.vstack([initial, forcing[np.arange(DAY_STEPS - 1) % cycle_rows]])
        else:
            cycle_rows = None
            forcing = forcing[:DAY_STEPS]
        signature = group_conditions(config)
        if first_signature is not None and signature != first_signature:
            raise ValueError("待比较的轨迹使用了不同的输入、种子或环境")
        first_signature = signature
        for name in config["controllers"]:
            if "tee_start_k" in config:
                target = 550.0 if config["tee_start_k"] is None else config["tee_start_k"]
                actual = read_json(folder / name / "metrics.json")["initial_cabinet_tee_K"]
                if (set(actual) != set(CABINET_TEE_TEMPERATURES)
                        or not np.allclose(list(actual.values()), target, rtol=0, atol=1e-8)):
                    raise ValueError("20 个机柜三通的实测初温与实验协议不一致")
            label = name
            if name in (FRONTIER_ENG, "x0"):
                filename = POLICY_SNAPSHOT if name == FRONTIER_ENG else "frontier_eng_seed.py"
                code_hash = sha256(folder / filename)
                if (hashes.get(filename) != code_hash or hashes.get("frontier_eng_controller.py") != sha256(repo / "frontier_eng_controller.py")
                        or (name == "x0" and code_hash != sha256(repo / filename))):
                    raise ValueError("控制器快照或适配器摘要不匹配")
                if name == FRONTIER_ENG:
                    label = "policy_" + code_hash
            measured, initial_inputs = verified_day(folder, name, initial_inputs)
            inputs = initial_inputs[1]
            if (not np.allclose(inputs[:, 2], forcing[:, -1] - 273.15, rtol=0, atol=1e-8)
                    or not np.allclose(inputs[:, 3:], forcing[:, :-1], rtol=0, atol=1e-8)):
                raise ValueError("实际施加的逐步热负载或天气与冻结输入不同")
            policy = {key: value for key, value in measured.items() if not key.endswith("_kWh")}
            if label in reports and policy != reports[label]:
                raise ValueError("同一策略重复运行的轨迹不一致")
            reports[label] = policy
    result = {"status": "complete", "score_comparison": score_comparison, "stage": protocol["stage"], "cabinet_group": group,
              "tee_start_k": config.get("tee_start_k"), "load_recipe": load_recipe,
              "power_columns": protocol["power_columns"], "day_sha256": protocol["snapshot_sha256"],
              "steps": DAY_STEPS, "simulated_hours": 24, "seed": config["seed"], "policies": reports}
    if stream:
        result.update(cabinet_input_cycle_rows=cycle_rows, subsample_rate=stride)
    if score_comparison:
        result.update(v1.score_settings())
        for policy in reports.values():
            policy.update(v1.policy_score(policy))
    if floor is not None:
        if not 0 <= floor <= 100:
            raise ValueError("温度合规率门槛应为 0–100%")
        eligible = {name: p[v1.SYSTEM_POWER] for name, p in reports.items() if p["temperature_compliance_pct"] >= floor}
        result["service_power"] = {"requested_floor_pct": floor,
            "selected_policies": [name for name, power in eligible.items() if power == min(eligible.values())]}
    return result


def service_energy_front(group_metrics, compliance_floor_pct=None):
    """For any minimum per-group compliance, show the least measured energy an observed policy can use."""
    policies = {}
    for name, groups in group_metrics.items():
        # Each group has exactly 24 h. Convert both component measurements to the same energy unit.
        energies = [24 * g["ct_fan_mean_power_kW"] + g["cdu_pump_energy_kWh"] for g in groups]
        compliance = [g["temperature_compliance_pct"] for g in groups]
        policies[name] = {"min_group_compliance_pct": min(compliance), "mean_daily_component_kWh": float(np.mean(energies)),
                          "group_compliance_pct": dict(zip(GROUPS, compliance, strict=True)),
                          "group_component_kWh": dict(zip(GROUPS, energies, strict=True))}
    # At each distinct compliance level the set of eligible policies can change. Exact energy ties share a choice.
    options = []
    for floor in sorted({p["min_group_compliance_pct"] for p in policies.values()}):
        eligible = {name: p["mean_daily_component_kWh"] for name, p in policies.items()
                    if p["min_group_compliance_pct"] >= floor}
        lowest = min(eligible.values())
        choices = [name for name, energy in eligible.items() if energy == lowest]
        if options and options[-1]["choices"] == choices:
            options[-1]["up_to_compliance_pct"] = floor
        else:
            options.append({"up_to_compliance_pct": floor, "choices": choices, "mean_daily_component_kWh": lowest})
    result = {"policies": policies, "minimum_energy_choices": options,
              "selection_rule": "门槛需由每个开发组满足。按门槛从低到高读取首个覆盖它的上界，超出最后上界时没有达标策略。",
              "energy_scope": "塔风机与 CDU 并联泵的模型计量之和（kWh/日），泵电机损耗口径待核。"}
    if compliance_floor_pct is not None:
        if not 0 <= compliance_floor_pct <= 100:
            raise ValueError("温度合规率门槛须在 0 到 100 之间")
        choices = next((r["choices"] for r in options if r["up_to_compliance_pct"] >= compliance_floor_pct), [])
        result["requested_floor_pct"] = compliance_floor_pct
        result["selected_policies"] = choices
        for policy in policies.values():
            policy["shortfall_percentage_points"] = max(0., compliance_floor_pct - policy["min_group_compliance_pct"])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path, help="一个完整的 24 小时实验，或历史开发套件")
    parser.add_argument("candidates", nargs="*", type=Path, help="可选的同工况对照实验")
    parser.add_argument("--output", type=Path, help="保存 JSON 比较报告；默认输出到终端")
    parser.add_argument("--compliance-floor", type=float, help="逐组最低温度合规率（%%），达标策略中按日均组件能量选优")
    args = parser.parse_args()
    report = compare_suites(args.baseline, args.candidates, args.compliance_floor)
    content = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
    if args.output:
        with TemporaryDirectory(dir=args.output.parent) as temporary:
            completed = Path(temporary) / "comparison.json"
            completed.write_text(content + "\n", encoding="utf-8")
            completed.replace(args.output)
        print(args.output.resolve())
    else:
        print(content)


if __name__ == "__main__":
    main()
