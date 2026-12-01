from pathlib import Path
import os
import sys

import numpy as np

repo = Path(__file__).resolve().parent / "sustain-lc"
os.chdir(repo)
sys.path.insert(0, str(repo))
from frontier_env import SmallFrontierModel


def run():
    env = SmallFrontierModel(step_size=15.0)
    try:
        observations = env.reset()
        assert len(observations) == 6
        zero_offset = next(i for i, offset in env.cooling_tower_action_decoding.items() if offset == 0)
        for step in range(1, 5):
            actions = {key: np.zeros(5) for key in observations if key.startswith("cdu-cabinet-")}
            actions["cooling-tower-1"] = zero_offset
            observations, rewards, _, info = env.step(actions)
            assert rewards.keys() == observations.keys() and len(rewards) == 6
            assert all(np.isfinite(x).all() for x in observations.values())
            assert all(np.isfinite(value) for value in rewards.values())
            expected = step * env.step_size
            actual = float(env.fmu.time)
            if not np.isclose(actual, expected):
                raise RuntimeError(f"FMU time {actual}, expected {expected}")
            print(f"t={actual:.0f} s | cabinet 1, blade group 1: "
                  f"{info['cdu-cabinet-1'][0] - 273.15:.2f} degC | "
                  f"cooling tower reward: {rewards['cooling-tower-1']:.4f}")
    finally:
        env.fmu.terminate()
        env.fmu.free_instance()


if __name__ == "__main__":
    run()
