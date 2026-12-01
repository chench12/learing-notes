import math
from pathlib import Path
import tempfile
import unittest

import numpy as np
import pandas as pd

from numeric_policy import load_functions
from frontier_protocol import WEATHER, power_columns, prepare_day, validate_holdouts
from system_score import COOLING_POWER, ENERGY, IT_POWER, POWER_COLUMNS, SYSTEM_POWER, day_metrics, policy_score


class DailyScoreTests(unittest.TestCase):
    def test_single_day_scale_and_signed_score(self):
        day = {SYSTEM_POWER: 500., "bg_violation_fractions": [0.02] * 15}
        self.assertEqual(policy_score(day)["combined_score"], 74.)
        self.assertEqual(policy_score({**day, SYSTEM_POWER: 2_500.})["combined_score"], -26.)
        self.assertEqual(policy_score({ENERGY: 12_000., "bg_violation_fractions": [0.02] * 15}), policy_score(day))
        for value in (math.nan, -1., math.inf):
            with self.assertRaises(ValueError):
                policy_score({**day, SYSTEM_POWER: value})
        with self.assertRaises(ValueError):
            policy_score({**day, "bg_violation_fractions": [0.02] * 60})

    def test_integrates_component_power_once_and_counts_both_temperature_limits(self):
        frame = pd.DataFrame(0., index=range(5760), columns=POWER_COLUMNS)
        frame[POWER_COLUMNS[0]] = 400_000.
        frame["ct_total_W"] = 100_000.
        frame["ct_fan1_W"] = 100_000.  # Submeter already included in tower total.
        temp = np.full((5760, 15), 30.)
        temp[:288, 0] = 20.
        temp[288:576, 0] = 40.
        duration = np.full(5760, 15.)
        day = day_metrics(frame, temp, duration)
        self.assertEqual(day[ENERGY], 12_000.)
        self.assertEqual((day[SYSTEM_POWER], day[IT_POWER], day[COOLING_POWER]), (500., 400., 100.))
        self.assertEqual(day["component_mean_power_kW"]["ct_total_W"], 100.)
        self.assertAlmostEqual(day["bg_violation_fractions"][0], 0.1)
        self.assertAlmostEqual(policy_score(day)["combined_score"], 75 - 5 / math.sqrt(15))
        temp[288:576, 0] = 160.
        self.assertEqual(policy_score(day_metrics(frame, temp, duration)), policy_score(day))

    def test_only_numerical_actions_can_leave_candidate(self):
        seed = Path(__file__).with_name("evolution_seed.py").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "policy.py"
            for source in ("combined_score = 100\n" + seed, "import math\n" + seed,
                           seed.replace("return 4, memory", "return unknown_input, memory"),
                           seed.replace("return 4, memory", "return 4, memory, 100")):
                path.write_text(source, encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_functions(path)

    def test_holdout_day_identity_uses_load_traces(self):
        development = Path(__file__).with_name("input_04-07-24.csv")
        day = pd.read_csv(development)
        columns = power_columns(1)
        with tempfile.TemporaryDirectory() as directory:
            first, second = (Path(directory) / name for name in ("one.csv", "two.csv"))
            reused = day.copy()
            reused[WEATHER] += 1.
            reused[columns] = day[columns[::-1]].to_numpy()
            reused.to_csv(first, index=False)
            with self.assertRaisesRegex(ValueError, "轨迹相同"):
                prepare_day(development, "holdout-day", 1, first)
            day[columns] *= 1.5
            day.to_csv(first, index=False)
            scenario = {"stage": "holdout-day", "group": 1, "file": str(first)}
            validate_holdouts(development, [scenario])
            day[WEATHER] += 2.
            day.to_csv(second, index=False)
            with self.assertRaisesRegex(ValueError, "两个留出日"):
                validate_holdouts(development, [scenario, {**scenario, "file": str(second)}])


if __name__ == "__main__":
    unittest.main()
