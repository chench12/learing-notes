"""Validate LC-Opt actions from sandboxed cabinet() and tower() functions.

The container receives the current multihead PPO observation. Only its bounded
numeric actions cross back into the simulator. The built-in x0 baseline uses
the checked repository Controller in the host process.
"""

from collections.abc import Mapping
from pathlib import Path

import numpy as np


class FrontierEngController:
    """Adapt a Python policy to MH_SmallFrontierModel.step."""

    def __init__(self, policy_path, action_space, *, trusted_seed=False):
        self.action_space = action_space.spaces
        self.trusted_seed = trusted_seed
        if trusted_seed:
            from frontier_eng_seed import Controller
            if Path(policy_path).read_bytes() != Path(__file__).with_name("frontier_eng_seed.py").read_bytes():
                raise ValueError("x0 快照不匹配")
            self.policy = Controller()
        else:
            from policy_sandbox import SandboxedController
            self.policy = SandboxedController(policy_path)

    def close(self):
        if not self.trusted_seed:
            self.policy.close()

    def decide(self, observation, *, time_s):
        # The FMU environment also uses these arrays when computing rewards.
        snapshot = {name: values.copy() for name, values in observation.items()}
        if any(not np.isfinite(values).all() for values in snapshot.values()):
            raise ValueError("控制器观测包含非有限数值")

        requested = self.policy.decide(snapshot, time_s=time_s)
        if not isinstance(requested, Mapping) or requested.keys() != self.action_space.keys():
            raise ValueError("控制器动作必须恰好包含五个机柜和一个冷却塔")

        tower_name = "cooling-tower-1"
        tower = requested[tower_name]
        if (isinstance(tower, bool) or not isinstance(tower, (int, np.integer))
                or not self.action_space[tower_name].contains(tower)):
            raise ValueError("冷却塔动作必须是现有动作空间内的整数档位")

        actions = {tower_name: int(tower)}
        for name, space in self.action_space.items():
            if name == tower_name:
                continue
            cabinet = requested[name]
            if not isinstance(cabinet, Mapping) or cabinet.keys() != space.spaces.keys():
                raise ValueError(f"{name} 必须包含 top-level 和 valve-level")

            action = {}
            for field, bounds in space.spaces.items():
                values = np.asarray(cabinet[field])
                if (values.shape != bounds.shape or values.dtype.kind not in "iuf"
                        or not np.isfinite(values).all() or (values < bounds.low).any()
                        or (values > bounds.high).any()):
                    raise ValueError(f"{name}.{field} 的形状、数值或范围不符合动作空间")
                action[field] = values.astype(float, copy=True)
            if not np.isclose(action["valve-level"].sum(), 1.0, rtol=0, atol=1e-6):
                raise ValueError(f"{name} 的三个阀位比例之和必须为 1")
            # Match the published float32 policy interface after validation at full precision.
            actions[name] = action if self.trusted_seed else {k: v.astype(np.float32) for k, v in action.items()}
        return actions
