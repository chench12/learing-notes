"""LC-Opt 附录 K 的液冷 G36 规则。温度统一用 °C，时间用仿真秒。"""

import numpy as np


SUPPLY_SENSORS = [
    f"simulator[1].datacenter[1].computeBlock[{i}].cdu[1].CabSup_pT.T"
    for i in range(1, 6)
]
CDU_VALVE_SENSORS = [
    f"simulator[1].datacenter[1].computeBlock[{i}].cdu[1].valveCDU.opening"
    for i in range(1, 6)
]
TOWER_SENSORS = [
    f"simulator[1].centralEnergyPlant[1].coolingTowerLoop[1].coolingTower[1].cell[{i}].CT.TLvg"
    for i in (1, 2)
]


class G36Controller:
    """五柜汇总请求，五个 CDU 共用一个供液温度目标，冷却塔单独调节。"""

    def __init__(self, settings, supply_C, tower_C, start_s):
        self.settings = settings
        self.mode = settings.get("request_mode", "power-proxy")
        self.supply_C = float(np.clip(supply_C, 18, 30))
        self.tower_C = float(tower_C)
        self.next_update_s = start_s + settings["interval_s"]
        self.previous_temp = np.full(5, np.nan)
        self.warning_since = np.full(5, np.nan)
        self.critical_since = np.full(5, np.nan)
        self.saturation_since = np.full(5, np.nan)
        self.cdu_tower_requests = np.zeros(5, dtype=bool)
        self.tower_request = False
        self.initializing = True

    @classmethod
    def from_model(cls, model, settings):
        # 附录使用单个供液目标和单个塔目标。用同类传感器均值初始化。
        def measured_mean(names):
            values = np.asarray(model.fmu.get(names), dtype=float)
            if not np.isfinite(values).all():
                raise ValueError(f"G36 初始化温度无效 {names}")
            return float(values.mean() - 273.15)

        return cls(settings, measured_mean(SUPPLY_SENSORS), measured_mean(TOWER_SENSORS), model.current_time)

    def decide(self, time_s, cabinet_peak_C, cabinet_heat_W, wetbulb_C, *,
               cdu_valve=None, cdu_supply_C=None, active_supply_setpoint_C=None, utilization=None):
        """每个通信点观察温度并累计持续时间，只在控制周期到点时更新目标。"""
        temperature = np.asarray(cabinet_peak_C, dtype=float)
        if temperature.shape != (5,) or not (np.isfinite(temperature).all() and np.isfinite(wetbulb_C)):
            raise ValueError("G36 输入包含非有限数值")
        trace = {}
        requests = np.zeros(5, dtype=int)
        if self.mode == "paper":
            trace["g36_utilization_available"] = int(utilization is not None)
            if utilization is not None:
                utilization = np.asarray(utilization, dtype=float)
                if (utilization.shape != (5,) or not np.isfinite(utilization).all()
                        or (utilization < 0).any() or (utilization > 1).any()):
                    raise ValueError("利用率必须是五个机柜在本时刻的 0–1 比例")
                requests = ((utilization > 0.85) & (temperature > self.previous_temp)).astype(int)
                for i, fraction in enumerate(utilization, 1):
                    trace[f"cab{i}_g36_utilization"] = float(fraction)
        elif self.mode == "power-proxy":
            utilization = np.asarray(cabinet_heat_W, dtype=float) / self.settings["cabinet_reference_W"]
            if not np.isfinite(utilization).all():
                raise ValueError("G36 功率代理包含非有限数值")
            requests = ((utilization > 0.85) & (temperature > self.previous_temp)).astype(int)
            for i, fraction in enumerate(utilization, 1):
                trace[f"cab{i}_g36_utilization_proxy"] = float(fraction)

        if self.mode == "cdu-feedback":
            openings = np.asarray(cdu_valve, dtype=float)
            errors = np.asarray(cdu_supply_C, dtype=float) - np.asarray(active_supply_setpoint_C, dtype=float)
            if openings.shape != (5,) or errors.shape != (5,) or not np.isfinite([openings, errors]).all():
                raise ValueError("G36 需要五路有效的 CDU 阀门开度和供液温差")
            start = (openings > self.settings["valve_on"]) & (errors > self.settings["supply_error_on_C"])
            release = (openings < self.settings["valve_off"]) | (errors < self.settings["supply_error_off_C"])
            self.saturation_since[~start] = np.nan
            self.saturation_since[start & np.isnan(self.saturation_since)] = time_s
            self.cdu_tower_requests[release] = False
            self.cdu_tower_requests[time_s - self.saturation_since >= self.settings["valve_delay_s"] - 1e-8] = True
            for i, (opening, error, request) in enumerate(zip(openings, errors, self.cdu_tower_requests), 1):
                trace[f"cab{i}_g36_cdu_valve_opening"] = float(opening)
                trace[f"cab{i}_g36_cdu_supply_error_C"] = float(error)
                trace[f"cab{i}_g36_tower_request"] = int(request)
        for threshold, since, votes in (
            (self.settings["warning_C"], self.warning_since, 2),
            (self.settings["critical_C"], self.critical_since, 3),
        ):
            above = temperature > threshold
            since[~above] = np.nan
            since[above & np.isnan(since)] = time_s
            requests[time_s - since >= 120 - 1e-8] = votes
        self.previous_temp = temperature.copy()
        total = int(requests.sum())
        update = time_s >= self.next_update_s - 1e-8
        if update:
            if total == 0:
                self.supply_C += 0.1
            elif total >= 2:
                self.supply_C -= 0.3 * total
            self.supply_C = float(np.clip(self.supply_C, 18, 30))
            # At 18.9 and 20.7 °C the strict hysteresis keeps its previous state.
            if self.mode == "cdu-feedback":
                self.tower_request = bool(self.cdu_tower_requests.any())
            elif self.supply_C < 18.9 - 1e-9:
                self.tower_request = True
            elif self.supply_C > 20.7 + 1e-9:
                self.tower_request = False
            self.tower_C += -0.3 if self.tower_request else 0.1
            self.next_update_s += self.settings["interval_s"]
        if self.initializing or update:
            optimal = wetbulb_C + 3.5
            if self.tower_C < optimal - 0.5:
                self.tower_C = optimal
            # 算法 2 第 23 行：约束冲突时，湿球 + 2.8°C 优先。
            self.tower_C = max(wetbulb_C + 2.8, min(29.4, self.tower_C))
            self.initializing = False

        trace.update({
            "g36_updated": int(update),
            "g36_total_requests": total,
            "g36_tower_request": int(self.tower_request),
            "g36_tower_bounds_conflict": int(wetbulb_C + 2.8 > 29.4),
            "ct_setpoint_requested_C": self.tower_C,
        })
        for i, request in enumerate(requests, 1):
            trace[f"cab{i}_g36_requests"] = int(request)
        return self.supply_C, self.tower_C, trace
