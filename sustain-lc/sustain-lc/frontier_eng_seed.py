"""Frontier-Eng initial policy x0 for the published LC-Opt multihead interface.

Cabinet inputs use the five cabinets' start values in modelDescription.xml.
The tower uses the neutral offset in the published discrete action decoder.
LC-Opt reports blade-group temperature compliance and mean tower power as
performance metrics. This policy does not use a trace or its statistics.
"""

import numpy as np

CABINETS = tuple(f"cdu-cabinet-{index}" for index in range(1, 6))
SUPPLY_C = 28.0
PRESSURE = 27.5
VALVE_FRACTIONS = (0.33, 0.33, 0.34)
TOWER_NEUTRAL_ACTION = 4


class Controller:
    def decide(self, observation, *, time_s):
        # Inverse of SmallFrontierModel's affine maps for [20, 40] and [25, 38].
        supply_action = (SUPPLY_C - 30.0) / 10.0
        pressure_action = (PRESSURE - 31.5) / 6.5
        # The upstream wrapper rescales each cabinet's valve array in-place in the action dict.
        actions = {
            name: {
                "top-level": np.array([supply_action, pressure_action], dtype=np.float32),
                "valve-level": np.array(VALVE_FRACTIONS, dtype=np.float32),
            }
            for name in CABINETS
        }
        actions["cooling-tower-1"] = TOWER_NEUTRAL_ACTION
        return actions
