# All inputs are scalars. Each cabinet has three temperatures (degC), three PPO-scaled
# heat loads, the fleet's highest temperature, and its own previous scalar memory.
# Supply is in degC [20,40], pressure in interface units [25,38]; valve fractions sum to 1.
# EVOLVE-BLOCK-START
def cabinet(t1, t2, t3, q1, q2, q3, fleet_max, memory):
    return 28.0, 27.5, 0.33, 0.33, 0.34, memory


def tower(fan1, fan2, setpoint, wetbulb, fleet_max, fleet_mean, memory):
    # First four inputs are PPO-scaled. Return an integer-valued index 0..8 and memory.
    return 4, memory
# EVOLVE-BLOCK-END
