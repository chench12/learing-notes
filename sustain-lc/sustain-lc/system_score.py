"""Absolute score for one continuous 24 h LC-Opt trajectory."""

import numpy as np

VERSION = "daily-weighted-power-temperature-v2"
# The previous 24,000 kWh scale over 24 hours corresponds to 1 MW.
POWER_SCALE_KW = 1000.0
POWER_WEIGHT = 0.5
RISK_WEIGHT = 0.5
ENERGY = "modeled_system_energy_kWh"
SYSTEM_POWER = "modeled_system_mean_power_kW"
IT_POWER = "modeled_it_mean_power_kW"
COOLING_POWER = "modeled_cooling_mean_power_kW"
RISK = "bg_violation_rms"
OBJECTIVES = {SYSTEM_POWER: "minimize", RISK: "minimize"}
PLANT = "simulator[1].centralEnergyPlant[1]"
PLANT_METERS = {
    "ct_total_W": f"{PLANT}.coolingTowerLoop[1].summary.W_flow_CT",
    "ct_loop_pumps_W": f"{PLANT}.coolingTowerLoop[1].summary.W_flow_CTWP",
    "hot_loop_pumps_W": f"{PLANT}.hotWaterLoop[1].summary.W_flow_HTWP",
}
IT_COLUMNS = [f"cab{i}_equivalent_input_heat_W" for i in range(1, 6)]
CDU_COLUMNS = [f"cab{i}_pump_W" for i in range(1, 6)]
POWER_COLUMNS = [*IT_COLUMNS, *CDU_COLUMNS, *PLANT_METERS]


def day_metrics(frame, temperatures, durations, lower=20., upper=40.):
    watts = frame[POWER_COLUMNS].to_numpy()
    if not (np.isfinite(watts).all() and np.isfinite(temperatures).all() and np.isfinite(durations).all()):
        raise ValueError("温度、功耗和步长必须为有限数值")
    if np.any(watts < 0) or np.any(durations <= 0):
        raise ValueError("功耗或步长越界")
    energies = (watts * durations[:, None]).sum(axis=0) / 3_600_000
    hours = durations.sum() / 3600
    it_energy, cooling_energy = float(energies[:5].sum()), float(energies[5:].sum())
    total_energy = float(energies.sum())
    fractions = np.average((temperatures <= lower) | (temperatures >= upper), weights=durations, axis=0)
    return {SYSTEM_POWER: float(total_energy / hours), IT_POWER: float(it_energy / hours),
            COOLING_POWER: float(cooling_energy / hours),
            RISK: float(np.sqrt(np.mean(fractions**2))), "bg_violation_fractions": fractions.tolist(),
            "component_mean_power_kW": dict(zip(POWER_COLUMNS, (energies / hours).tolist(), strict=True)),
            ENERGY: total_energy, "modeled_it_energy_kWh": it_energy, "modeled_cooling_energy_kWh": cooling_energy,
            "component_kWh": dict(zip(POWER_COLUMNS, energies.tolist(), strict=True))}


def policy_score(day):
    # Older evaluation records supplied only the integral of a complete 24-hour run.
    power = float(day[SYSTEM_POWER]) if SYSTEM_POWER in day else float(day[ENERGY]) / 24
    fractions = np.asarray(day["bg_violation_fractions"], dtype=float)
    if (not np.isfinite(power) or power < 0 or fractions.shape != (15,)
            or not np.isfinite(fractions).all() or np.any((fractions < 0) | (fractions > 1))):
        raise ValueError("系统平均功耗或 15 路 BG 越界时间占比无效")
    risk = float(np.sqrt(np.mean(fractions**2)))
    power_penalty = 100 * POWER_WEIGHT * (power / POWER_SCALE_KW)
    temperature_penalty = 100 * RISK_WEIGHT * risk
    return {"combined_score": 100 - power_penalty - temperature_penalty,
            "power_penalty_points": power_penalty, "temperature_penalty_points": temperature_penalty,
            "bg_violation_rms_pct": 100 * risk, "temperature_compliance_pct": float(100 * (1 - fractions.mean()))}


def score_settings():
    return {"score_version": VERSION, "power_scale_kW": POWER_SCALE_KW,
            "power_weight": POWER_WEIGHT, "temperature_weight": RISK_WEIGHT}
