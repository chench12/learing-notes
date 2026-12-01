"""实验轨迹的中文复查副本。逐步数值保留原 CSV 的文本精度。"""

import csv
import json
from pathlib import Path
import re
import shutil
from statistics import mean
from tempfile import TemporaryDirectory

import pandas as pd
from system_score import COOLING_POWER, ENERGY, IT_POWER, SYSTEM_POWER


CONTROLLER_LABELS = {
    "x0": "初始解x0",
    "rl": "多头PPO",
    "rl-single": "单头PPO",
    "frontier-eng": "Frontier-Eng 候选",
    "g36-paper": "附录K重建（利用率见配置）",
    "g36-cdu": "CDU阀反馈改编",
    "g36-temp": "G36 仅温度",
    "g36": "G36 功率代理",
    "fixed": "固定设定",
}
EPISODE_STEPS = 200

# 每项给出中文字段名与复查口径。英文字段名在字典表中保留。
COMMON = {
    "ct_total_W": ("冷却塔总表功率（W）", "系统计量使用此总表，两个风机分表供复核。"),
    "ct_loop_pumps_W": ("冷却塔循环泵总功率（W）", "FMU 冷却塔循环泵组总表。"),
    "hot_loop_pumps_W": ("热水循环泵总功率（W）", "FMU 设施热水循环泵组总表。"),
    "step": ("正式计分步号", "从 1 开始。"),
    "time_start_s": ("步前计分时间（秒）", "计分起点为 0 秒，当前实验从 FMU 初始化后直接计分。"),
    "time_s": ("步末计分时间（秒）", "读取步末设备响应的计分时刻。"),
    "interval_wetbulb_C": ("本步湿球输入（°C）", "FMU 本区间使用的室外湿球温度，含配置中的偏移。"),
    "next_wetbulb_C": ("下一步湿球输入（°C）", "推进当前步后写入，供下一步使用。"),
    "ct_observed_fan1_W": ("步前塔单元1风机电功率（W）", "决策前读取。"),
    "ct_observed_fan2_W": ("步前塔单元2风机电功率（W）", "决策前读取。"),
    "ct_observed_water_setpoint_C": ("步前塔出水温度设定（°C）", "决策前读取的现行目标。"),
    "ct_setpoint_requested_C": ("本步请求塔出水温度（°C）", "写入前的请求值。"),
    "ct_setpoint_applied_C": ("本步执行塔出水温度设定（°C）", "实际写入 FMU 的出水温度目标。"),
    "ct_action_index": ("冷却塔离散动作编号", "0–8，对应九档湿球基准修正量。"),
    "ct_offset_K": ("冷却塔离散动作修正量（K）", "叠加在湿球温度加约 5.56 K 的基准上。"),
    "ct_fan1_W": ("步末塔单元1风机电功率（W）", "风机电功率，停风时可以为零。"),
    "ct_fan2_W": ("步末塔单元2风机电功率（W）", "风机电功率，停风时可以为零。"),
    "ct_reward": ("本步冷却塔奖励", "环境按归一化后的两路风机功率给分。"),
    "g36_updated": ("G36本步更新设定标志", "1 表示到达控制更新时刻，0 表示未到。"),
    "g36_utilization_available": ("同步利用率可用", "0 表示缺少利用率输入，单票分支停用。"),
    "g36_total_requests": ("G36五柜供液降温请求合计", "计数为各柜温度请求之和。"),
    "g36_tower_request": ("G36冷却塔降温请求标志", "1 表示当前控制周期有请求，0 表示无请求。"),
    "g36_tower_bounds_conflict": ("G36塔出水上下限冲突标志", "1 表示当步湿球加 2.8°C 高于 29.4°C。"),
    "valve_sum_deviation_peak": ("本步五柜最大阀位总和偏差", "比较各柜三路实际写入的阀位之和与 1，取最大绝对差。"),
    "observation_outside_declared_range_count": ("下一状态超出归一化范围的观测数量", "统计 34 个下一状态分量中绝对值大于 1 的个数。0 表示全部在范围内。BG 温度归一化范围为 0–100°C，合规区间为另设的温度上下限。"),
    "ct_cumulative_kWh": ("塔风机累计电量（kWh）", "两个塔单元的风机电量之和。"),
    "cdu_pumps_cumulative_kWh": ("CDU泵累计所需能量（kWh）", "当前版按五个 CDU 的并联泵组总功率积分。旧结果的功率口径见配置与初值表。"),
}
CABINET = {
    "actor_top1_raw": ("原始供液动作（归一化）", "限幅和物理量映射前的动作。"),
    "actor_top2_raw": ("原始压差动作（归一化）", "限幅和物理量映射前的动作。"),
    "supply_setpoint_requested_C": ("请求供液温度（°C）", "PPO 记录原始动作映射后的值，执行限幅前。"),
    "dp_setpoint_requested_interface_units": ("请求压差设定（FMU接口单位）", "PPO 记录原始动作映射后的值，执行限幅前。"),
    "supply_setpoint_applied_C": ("执行供液温度设定（°C）", "实际写入 FMU 的 CDU 供液目标。"),
    "dp_setpoint_applied_interface_units": ("执行压差设定（FMU接口单位）", "实际写入 FMU 的压差目标。"),
    "cdu_supply_measured_C": ("步末CDU实测供液温度（°C）", "模型机柜侧供液温度测点。"),
    "cdu_valve_opening": ("步末CDU一次侧阀门开度（0–1）", "模型中的 CDU 设施水侧调节阀。"),
    "pump_W": ("步末CDU泵组所需功率（W）", "summary.W_flow_CDUP = CDUP.W × CDUP.nParallel。"),
    "pump_single_W": ("步末CDU单泵所需功率（W）", "FMU CDUP.W，乘并联泵数得到泵组总功率。"),
    "pump_parallel_count": ("CDU并联泵数", "从 FMU CDUP.nParallel 读取。"),
    "pump_power_check_error_W": ("泵组功率复核偏差（W）", "泵组总功率与单泵功率乘并联泵数之差的绝对值。"),
    "cabinet_parallel_count": ("机柜入口等效并联倍率", "从 FMU nFlow_inlet_cabinet.nParallel 读取。"),
    "cabinet_return_parallel_count": ("机柜出口等效并联倍率", "从 FMU nFlow_outlet_cabinet.nParallel 读取，与入口倍率核对。"),
    "equivalent_heat_port_W": ("等效并联机柜实际热输入（W）", "三路 BG 热端口的功率之和乘机柜并联倍率，用于与 CDU 换热量对照。"),
    "equivalent_input_heat_W": ("等效并联机柜请求热输入（W）", "三路本步外部热负载之和乘机柜并联倍率。"),
    "heat_input_tracking_error_W": ("三路热输入最大跟踪偏差（W）", "比较每路热端口实际功率与本步外部热负载，取最大绝对差。"),
    "heat_exchanger_W": ("步末CDU换热热功率（W）", "正值表示机柜侧向设施侧传热。"),
    "tee_temperature_C": ("步末机柜入口三通流体温度（°C）", "读取 cabinet.tee.medium.T。四个三通原始初值为 550 K，实际初值见实验指标 initial_cabinet_tee_K。"),
    "reward": ("本步机柜奖励", "环境 reward_shaping_v2 计算，包含温度与阀门分配。"),
    "g36_requests": ("G36本柜供液降温请求数", "0–3，按该版本的请求逻辑计算。"),
    "g36_cdu_valve_opening": ("步前G36 CDU一次侧阀门开度（0–1）", "G36 冷却塔反馈输入。"),
    "g36_cdu_supply_error_C": ("步前G36供液测量值减目标（°C）", "正值表示实测供液高于现行目标。"),
    "g36_cdu_supply_measured_C": ("步前G36 CDU实测供液温度（°C）", "G36 冷却塔反馈输入，与当时生效的目标比较。"),
    "g36_active_supply_setpoint_C": ("步前G36生效的供液目标（°C）", "上一控制区间仍在生效的设定。"),
    "g36_tower_request": ("G36本柜请求冷却塔降温标志", "1 表示发出请求，0 表示无请求。"),
    "g36_utilization_proxy": ("G36本柜功率负载代理（比例）", "柜热负载除以参考功率，仅旧功率代理方案使用。"),
    "g36_utilization": ("本柜同步利用率（比例）", "对应当前步前时刻的外部遥测输入。"),
}
BG = {
    "observed_temperature_C": ("步前温度（°C）", "用于当前步决策的 BG 温度。"),
    "temperature_C": ("步末温度（°C）", "当前区间模型推进后的 BG 温度，用于温度合规统计。"),
    "interval_heat_W": ("本步热负载输入（W）", "本区间实际写入 FMU 的 BG 发热功率。"),
    "next_heat_W": ("下一步热负载输入（W）", "推进当前步后写入，供下一步使用。"),
    "heat_port_W": ("步末实际注入冷却通道的热功率（W）", "coolingChannels.heatPort.Q_flow，正值表示向流体注热。在下一组外部输入写入前读取。"),
}
TOWER = {
    "leaving_water_C": ("步末实际出水温度（°C）", "风机本地控制器的测量值。"),
    "fan_command": ("步末风机指令（0–1）", "本地控制器输出，FMU 在低指令下允许自然通风。"),
    "water_flow_kg_s": ("步末水质量流量（kg/s）", "正值表示设计方向。"),
    "heat_to_water_W": ("步末进入水侧的热流（W）", "负值表示塔从水侧排热。"),
}


def describe_field(field):
    if field in COMMON:
        return COMMON[field]
    match = re.fullmatch(r"ct_cell([12])_(.+)", field)
    if match and match[2] in TOWER:
        label, note = TOWER[match[2]]
        return f"塔单元{match[1]} {label}", note
    match = re.fullmatch(r"ct_(next_)?observation([1-4])_scaled", field)
    if match:
        source = ("单元1风机功率", "单元2风机功率", "塔出水温度设定", "室外湿球温度")[int(match[2]) - 1]
        phase = "下一状态" if match[1] else "步前"
        note = ("下一状态在写入下一步热负载和天气后读取，并作为下一步决策输入。"
                if match[1] else "作者模型冷却塔观测向量的对应分量。")
        return f"冷却塔{phase}观测{match[2]} {source}（归一化）", note
    match = re.fullmatch(r"cab(\d+)_(.+)", field)
    if match:
        prefix, suffix = f"机柜{match[1]}", match[2]
        if suffix in CABINET:
            label, note = CABINET[suffix]
            return f"{prefix} {label}", note
        branch = re.fullmatch(r"bg([1-3])_(.+)", suffix)
        if branch and branch[2] in BG:
            label, note = BG[branch[2]]
            return f"{prefix} BG{branch[1]} {label}", note
        observation = re.fullmatch(r"(next_)?observation([1-6])_scaled", suffix)
        if observation:
            slot = int(observation[2])
            source = f"BG{slot}温度" if slot <= 3 else f"BG{slot - 3}热负载"
            phase = "下一状态" if observation[1] else "步前"
            note = ("下一状态在写入下一步热负载后读取，并作为下一步决策输入。"
                    if observation[1] else "作者模型机柜观测向量的对应分量。")
            return f"{prefix} {phase}观测{slot} {source}（归一化）", note
        valve = re.fullmatch(r"(?:actor_valve([1-3])_raw|valve([1-3])_applied)", suffix)
        if valve:
            if valve[1]:
                return f"{prefix} BG{valve[1]}原始阀位动作（0–1）", "写入 FMU 前的支路阀位动作。"
            return f"{prefix} BG{valve[2]}执行阀位（0–1）", "写入 FMU 的支路阀位设定。"
    return field, "新增字段，暂无中文释义。"


def write_table(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        csv.writer(stream).writerows(rows)


def recorded_mean_power(metric, power_field, energy_field):
    if power_field in metric:
        return metric[power_field]
    energy = metric.get(energy_field)
    duration = metric.get("simulated_duration_s")
    if energy is not None and duration is not None and duration > 0:
        return energy * 3600 / duration
    return None


def export_chinese_review(run_dir):
    """为当前配置中的每条已有轨迹生成同序中文副本、字典及奖励汇总。"""
    config = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
    metrics_path = run_dir / "metrics.json"
    metrics = json.loads(metrics_path.read_text(encoding="utf-8")) if metrics_path.exists() else {}
    pump_scope = ("五个 CDU 的并联泵组总功率"
                  if config.get("pump_power_basis") == "parallel_total" else "旧版 CDUP.W 单泵功率，未乘并联泵数")
    output_dir = run_dir / "中文复查"
    dictionary = [("方案", "列号", "中文字段", "英文字段", "含义和采样时点")]
    summary = [("方案", "已记录步数", "计分时长（秒）", "BG合规率（%）", "最高BG温度（°C）",
                "任一BG达到温度上限的采样时长（秒）", "塔风机平均功率（kW）",
                "CDU泵平均功率（kW）", "CDU平均总换热热功率（kW）", "等效并联机柜平均热输入（kW）", "200步完整奖励窗口数",
                "末尾不足200步的步数", "平均机柜回合奖励", "平均冷却塔回合奖励", "全程机柜累计奖励",
                "全程冷却塔累计奖励", "预热时长（秒）", "预热最高BG温度（°C）", "计分前最高BG温度（°C）",
                "模型系统平均功耗（kW）", "模型IT等效平均功耗（kW）", "模型冷却平均功耗（kW）", "逐BG越界占比均方根（%）")]
    reward_columns = [f"cab{i}_reward" for i in range(1, 6)] + ["ct_reward"]
    with TemporaryDirectory(dir=run_dir) as temporary:
        staged = Path(temporary)
        for controller in config["controllers"]:
            source = run_dir / f"{controller}_trace.csv"
            if not source.is_file():
                continue
            label = CONTROLLER_LABELS.get(controller, controller)
            with source.open("r", encoding="utf-8-sig", newline="") as stream:
                first_line = stream.readline()
                if not first_line:
                    continue
                fields = next(csv.reader([first_line]))
                definitions = [describe_field(field) for field in fields]
                if config.get("pump_power_basis") != "parallel_total":
                    definitions = [
                        (name.replace("泵组", "单泵"), "旧版采样 CDUP.W，未乘并联泵数。")
                        if re.fullmatch(r"cab\d+_pump_W", field) else (name, note)
                        for field, (name, note) in zip(fields, definitions, strict=True)
                    ]
                headers = [name for name, _ in definitions]
                if len(set(headers)) != len(headers):
                    raise ValueError(f"{controller} 的中文轨迹字段有重名")
                with (staged / f"{label} 逐步轨迹.csv").open("w", encoding="utf-8-sig", newline="") as target:
                    csv.writer(target).writerow(headers)
                    shutil.copyfileobj(stream, target)
            dictionary.extend((label, i, name, field, note)
                              for i, (field, (name, note)) in enumerate(zip(fields, definitions, strict=True), 1))
            if not all(field in fields for field in reward_columns):
                continue
            rewards = pd.read_csv(source, usecols=reward_columns)
            cabinet_reward = rewards[reward_columns[:-1]].mean(axis=1).to_numpy()
            tower_reward = rewards["ct_reward"].to_numpy()
            windows, remainder = divmod(len(rewards), EPISODE_STEPS)
            averages = [float(mean(values[:windows * EPISODE_STEPS].reshape(windows, EPISODE_STEPS).sum(axis=1)))
                        if windows else None for values in (cabinet_reward, tower_reward)]
            metric = metrics.get(controller, {})
            warmup = metric.get("warmup") or {}
            summary.append((label, len(rewards), metric.get("simulated_duration_s"), metric.get("temperature_compliance_pct"),
                            metric.get("temperature_peak_C"), metric.get("any_bg_above_upper_sampled_duration_s"),
                            recorded_mean_power(metric, "ct_fan_mean_power_kW", "ct_fan_energy_kWh"),
                            recorded_mean_power(metric, "cdu_pump_mean_power_kW", "cdu_pump_energy_kWh"),
                            metric.get("cdu_heat_exchangers_mean_thermal_kW"), metric.get("equivalent_heat_port_mean_thermal_kW"),
                            windows, remainder, *averages,
                            float(cabinet_reward.sum()), float(tower_reward.sum()), warmup.get("duration_s", 0),
                            warmup.get("max_bg_C"), warmup.get("last_bg_max_C"),
                            recorded_mean_power(metric, SYSTEM_POWER, ENERGY),
                            recorded_mean_power(metric, IT_POWER, "modeled_it_energy_kWh"),
                            recorded_mean_power(metric, COOLING_POWER, "modeled_cooling_energy_kWh"),
                            100 * metric["bg_violation_rms"] if "bg_violation_rms" in metric else None))
        if len(dictionary) == 1:
            raise ValueError(f"{run_dir} 没有可复查的轨迹")
        write_table(staged / "字段说明.csv", dictionary)
        write_table(staged / "指标与奖励.csv", summary)
        settings = [
            ("结果目录", run_dir.name),
            ("计分步长（秒）", config.get("step_size")),
            ("公共预热步数", config.get("warmup_steps", 0)),
            ("CSV数据推进间隔（秒）", config.get("source_seconds_per_step")),
            ("湿球输入偏移（K）", config.get("wetbulb_offset_K")),
            ("泵功率与能量范围", pump_scope),
            ("动作写入精度", config.get("action_precision", "旧版所有动作逐项保留两位小数")),
            ("热量比较范围", config.get("thermal_scope", "旧轨迹未记录机柜等效并联倍率，显式机柜热负载与 CDU 总换热量的范围不同")),
            ("归一化越界数", "0 表示下一状态所有分量都在 [-1,1] 内。温度合规率使用独立的 temp_lower、temp_upper。"),
            ("负载处理方式", config.get("load_profile_note", config.get("load_profile"))),
            ("奖励窗口口径", "先按步平均五柜奖励，再连续累加200步。冷却塔独立累加。完整窗口取平均，尾段仅计入全程累计奖励。"),
            ("行与字段", "中文轨迹与原轨迹的记录顺序和数据行完全一致。字段说明中的列号从1开始。"),
        ]
        if protocol := config.get("frontier_protocol"):
            settings.extend([
                ("Frontier-Eng 评价阶段", protocol["stage"]),
                ("当日输入来源", protocol["source"]),
                ("五柜功率列", ", ".join(protocol["power_columns"])),
                ("负载生成版本", protocol.get("load_recipe", "旧版时变柜负载")),
                ("当日输入快照 SHA-256", protocol["snapshot_sha256"]),
            ])
            if "calibration_source" in protocol:
                settings.extend([
                    ("标定来源", protocol["calibration_source"]),
                    ("标定功率列", ", ".join(protocol["calibration_columns"])),
                ])
        for controller in config["controllers"]:
            metric = metrics.get(controller, {})
            label = CONTROLLER_LABELS.get(controller, controller)
            structure = metric.get("model_structure", {})
            settings.extend([
                (f"{label} 机柜等效并联倍率", json.dumps(structure.get("cabinet_parallel_counts", []))),
                (f"{label} CDU并联泵数", json.dumps(structure.get("pump_parallel_counts", []))),
            ])
            for phase, temperatures in (
                ("预热前", (metric.get("warmup") or {}).get("cold_initial_temperatures_C", {})),
                ("计分前", metric.get("initial_temperatures_C", {})),
            ):
                settings.extend((f"{label} {phase}{describe_field(key)[0].replace('步末', '')}", value)
                                for key, value in temperatures.items())
        write_table(staged / "配置与初值.csv", [("项目", "值或说明"), *settings])
        output_dir.mkdir(exist_ok=True)
        for path in staged.iterdir():
            path.replace(output_dir / path.name)
    return output_dir
