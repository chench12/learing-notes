import argparse
import csv
from itertools import islice
import json
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from time import monotonic

import numpy as np
import torch
from torch.utils.tensorboard import SummaryWriter

from mh_frontier_env import MH_SmallFrontierModel
from multiagent_ca_ppo import multiagent_ppo_dtde
from validation_plan import DEFAULT_TEE_START_K, PUBLISHED_STREAM_RECIPE, PUBLISHED_STREAM_STRIDE, digest, tee_temperature


def batchify_observations(observation_dict):
    """
    This function takes a dictionary of observations and returns a batch of observations.
    """
    # Initialize an empty list to store the batch of observations
    batch_dict = {'CDUCAB': [], 'CT': []}

    # Iterate through the dictionary and append each observation to the batch
    for key, value in observation_dict.items():
        if key!= 'cooling-tower-1':
            batch_dict['CDUCAB'].append(value)
        else:
            batch_dict['CT'].append(value)

    batch_dict['CDUCAB'] = np.array(batch_dict['CDUCAB'])
    batch_dict['CT'] = np.array(batch_dict['CT'])

    # Convert the list to a numpy array
    return batch_dict

def categorize_actions(actions):  # pylint: disable=C0116

    actions_categories_dict = {'CDUCAB': ['cdu-cabinet-1', 'cdu-cabinet-2', 'cdu-cabinet-3',
                                          'cdu-cabinet-4', 'cdu-cabinet-5'],
                                          'CT': ['cooling-tower-1']}
    categorized_actions = {}
    for agent_id, action in actions.items():
        if agent_id == 'CDUCAB':
            for i, action_category in enumerate(actions_categories_dict[agent_id]): 
                categorized_actions[action_category] = {'top-level': action['top-level'][i],
                                                        'valve-level': action['valve-level'][i]}
        else:
            categorized_actions[actions_categories_dict[agent_id][0]] = action

    return categorized_actions

def save_checkpoint(agent, run_dir, step, episode):
    checkpoints = run_dir / "checkpoints"
    checkpoints.mkdir(exist_ok=True)
    destination = checkpoints / f"step_{step:08d}"
    with TemporaryDirectory(dir=checkpoints) as temporary:
        staged = Path(temporary) / destination.name
        staged.mkdir()
        for name in agent.agents:
            agent.save(str(staged / f"{name}.pth"), name)
        generator, keys, position, has_gauss, gaussian = np.random.get_state()
        torch.save({
            "step": step,
            "episode": episode,
            "optimizers": {name: policy.optimizer.state_dict() for name, policy in agent.agents.items()},
            "action_std": agent.agents["CDUCAB"].action_std,
            "numpy_rng": (generator, keys.tolist(), position, has_gauss, gaussian),
            "torch_rng": torch.get_rng_state(),
            "cuda_rng": torch.cuda.get_rng_state_all() if torch.cuda.is_available() else [],
        }, staged / "training_state.pth")
        staged.rename(destination)
    print(f"第 {step:,} 步训练检查点已保存 {destination}", flush=True)


def resolve_checkpoint(output_dir, resume):
    if resume == "latest":
        candidates = (path for path in output_dir.glob("run_*/checkpoints/step_*")
                      if all((path / name).is_file() for name in ("CDUCAB.pth", "CT.pth")))
        checkpoint = max(candidates, key=lambda path: path.stat().st_mtime_ns, default=None)
        if checkpoint is None:
            raise ValueError(f"{output_dir} 下找不到已保存的多头 PPO 检查点")
    else:
        checkpoint = Path(resume).resolve()
    prefix, _, number = checkpoint.name.partition("_")
    if (prefix != "step" or not number.isdecimal() or int(number) <= 0
            or checkpoint.parent.name != "checkpoints"
            or not all((checkpoint / name).is_file() for name in ("CDUCAB.pth", "CT.pth"))):
        raise ValueError(f"请选择含 CDUCAB.pth 和 CT.pth 的 step_* 检查点目录。当前路径 {checkpoint}")
    return checkpoint, int(number)


def restore_checkpoint(agent, checkpoint, step, episode_steps, legacy_action_std):
    for name in agent.agents:
        agent.load(str(checkpoint / f"{name}.pth"), name)
    path = checkpoint / "training_state.pth"
    if not path.is_file():
        agent.agents["CDUCAB"].set_action_std(legacy_action_std)
        return (step + episode_steps - 1) // episode_steps

    state = torch.load(path, map_location="cpu", weights_only=True)
    if state["step"] != step or not 1 <= state["episode"] <= step:
        raise ValueError(f"检查点步数或回合编号无效 {checkpoint}")
    cuda_devices = torch.cuda.device_count()
    if len(state["cuda_rng"]) != cuda_devices:
        raise ValueError("续训需要与保存检查点时相同的 CUDA 设备数量")
    for name, policy in agent.agents.items():
        policy.optimizer.load_state_dict(state["optimizers"][name])
    agent.agents["CDUCAB"].set_action_std(state["action_std"])
    generator, keys, position, has_gauss, gaussian = state["numpy_rng"]
    np.random.set_state((generator, np.array(keys, dtype=np.uint32), position, has_gauss, gaussian))
    torch.set_rng_state(state["torch_rng"])
    if cuda_devices:
        torch.cuda.set_rng_state_all(state["cuda_rng"])
    return state["episode"]


def train(output_dir, steps, seed, tee_start_k, resume=None):
    episode_steps = 200
    update_steps = 2 * episode_steps
    log_steps = 1000
    checkpoint_steps = 2000
    minibatch_size = 32  # Both PPO implementations update in complete minibatches of 32.
    initial_action_std = 0.6
    action_std_decay_steps = 250_000
    action_std_decay = 0.05
    minimum_action_std = 0.1
    reward_shaping = "reward_shaping_v2"
    ppo_settings = {
        "lr_actor": 0.0003,
        "lr_critic": 0.001,
        "gamma": 0.80,
        "K_epochs": 50,
        "eps_clip": 0.2,
        "action_std_init": initial_action_std,
    }

    output_dir = output_dir.resolve()
    checkpoint, start_step = resolve_checkpoint(output_dir, resume) if resume else (None, 0)
    if steps - start_step < minibatch_size:
        raise ValueError(f"目标总步数至少为 {start_step + minibatch_size:,}，以完成一个 PPO 小批次")
    metadata = {
        "steps": steps,
        "seed": seed,
        "tee_start_k": tee_start_k,
        "reward_shaping": reward_shaping,
        "load_recipe": PUBLISHED_STREAM_RECIPE,
        "subsample_rate": PUBLISHED_STREAM_STRIDE,
        "step_size_s": 15,
        "episode_steps": episode_steps,
        "update_steps": update_steps,
        "checkpoint_steps": checkpoint_steps,
        "input_sha256": digest("input_04-07-24.csv"),
        "fmu_sha256": digest(Path(__file__).with_name("LC_Frontier_5Cabinet_4_17_25.fmu")),
        "ppo": ppo_settings,
        "action_std_decay_steps": action_std_decay_steps,
        "action_std_decay": action_std_decay,
        "minimum_action_std": minimum_action_std,
        "action_mode": "bounded",
    }
    has_training_state = checkpoint is not None and (checkpoint / "training_state.pth").is_file()
    if checkpoint is not None:
        previous = json.loads((checkpoint.parents[1] / "training.json").read_text(encoding="utf-8"))
        differences = [key for key, value in metadata.items() if key != "steps" and previous.get(key) != value]
        if differences:
            raise ValueError("检查点与当前训练设置不同 " + ", ".join(differences))
        if start_step > previous["steps"]:
            raise ValueError(f"检查点超出原训练目标 {checkpoint}")
    metadata.update(start_step=start_step, resume_from=str(checkpoint) if checkpoint else None,
                    resume_mode=("state" if has_training_state else "weights") if checkpoint else None)
    output_dir.mkdir(parents=True, exist_ok=True)
    run_dir = Path(mkdtemp(prefix="run_", dir=output_dir))
    (run_dir / "training.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    if checkpoint:
        mode = "恢复训练状态" if has_training_state else "恢复模型权重，重新初始化 Adam 和随机状态"
        print(f"{mode}。从 {start_step:,} 步继续至 {steps:,} 步，读取 {checkpoint}", flush=True)
    else:
        print(f"多头 PPO 从零训练 {steps:,} 步", flush=True)
    print(f"输出目录 {run_dir}", flush=True)

    torch.manual_seed(seed)
    np.random.seed(seed)
    env = MH_SmallFrontierModel(use_reward_shaping=reward_shaping, exogen_gen_v=2,
                                subsample_rate=PUBLISHED_STREAM_STRIDE, step_size=15)
    try:
        env.seed(seed)
        cabinet = "cdu-cabinet-1"
        tower = "cooling-tower-1"
        agents = {
            "CDUCAB": {
                **ppo_settings,
                "state_dim": env.observation_space[cabinet].shape[0],
                "action_dim": {head: env.action_space[cabinet][head].shape[0]
                               for head in ("top-level", "valve-level")},
                "num_centralized_actions": 5,
            },
            "CT": {
                **ppo_settings,
                "state_dim": env.observation_space[tower].shape[0],
                "action_dim": env.action_space[tower].n,
                "num_centralized_actions": 1,
                "has_continuous_action_space": False,
            },
        }
        agent = multiagent_ppo_dtde(agents, agent_type="MultiHead_CA_PPO")
        episode = 0
        if checkpoint is not None:
            legacy_std = max(minimum_action_std, round(
                initial_action_std - (start_step // action_std_decay_steps) * action_std_decay, 4))
            episode = restore_checkpoint(agent, checkpoint, start_step, episode_steps, legacy_std)
            model = env.env
            cycle_rows = len(model.exogenous_generator.exogenous_var_final)
            model.iter_exogenous_var = islice(model.iter_exogenous_var, start_step % cycle_rows, None)
        start = monotonic()
        last_update = start_step
        step = start_step
        window_rewards = []
        with (run_dir / "training.csv").open("w", encoding="utf-8", newline="") as log, \
                SummaryWriter(str(run_dir / "tensorboard")) as writer:
            csv_writer = csv.writer(log)
            csv_writer.writerow(["episode", "timestep", "reward_CDUCAB", "reward_CT"])
            log.flush()
            while step < steps:
                episode += 1
                batch = batchify_observations(env.reset(reset_trace=False, tee_start_k=tee_start_k))
                episode_rewards = dict.fromkeys(env.observation_space.spaces, 0.0)
                for _ in range(min(episode_steps - step % episode_steps, steps - step)):
                    top, valves = agent.select_action(batch["CDUCAB"], "CDUCAB")
                    actions = categorize_actions({
                        "CDUCAB": {"top-level": np.clip(top, -1.0, 1.0), "valve-level": valves},
                        "CT": agent.select_action(batch["CT"], "CT"),
                    })
                    state, rewards, done, _ = env.step(actions)
                    batch = batchify_observations(state)
                    for name in agents:
                        agent.agents[name].next_state = batch[name]
                    agent.collect_rewards_and_terminals(rewards, done)
                    for name, reward in rewards.items():
                        episode_rewards[name] += reward
                    step += 1

                    update = step == steps or (step % update_steps == 0
                                               and step - last_update >= minibatch_size
                                               and steps - step >= minibatch_size)
                    if update:
                        for name in agents:
                            loss = agent.update(name)
                            if not np.isfinite(loss):
                                raise ValueError(f"第 {step} 步 {name} 的 PPO 损失不是有限值")
                            writer.add_scalar(f"Loss_{name}", loss, step)
                        last_update = step
                    if step % action_std_decay_steps == 0:
                        agent.decay_action_std(action_std_decay, minimum_action_std, "CDUCAB")
                cabinet_reward = np.mean([episode_rewards[name] for name in episode_rewards if name != tower])
                tower_reward = episode_rewards[tower]
                csv_writer.writerow([episode, step, cabinet_reward, tower_reward])
                log.flush()
                window_rewards.append((cabinet_reward, tower_reward))
                writer.add_scalar("Episode Reward CDUCAB", cabinet_reward, episode)
                writer.add_scalar("Episode Reward CT", tower_reward, episode)
                for name, reward in episode_rewards.items():
                    if name != tower:
                        writer.add_scalar(f"Episode Reward {name}", reward, episode)
                if last_update == step and (step % checkpoint_steps == 0 or step == steps):
                    save_checkpoint(agent, run_dir, step, episode)
                    writer.flush()
                if step % log_steps == 0 or step == steps:
                    mean_cabinet, mean_tower = np.mean(window_rewards, axis=0)
                    print(f"{step:,}/{steps:,} 步 | 最近回合平均奖励 CDU {mean_cabinet:.2f} · "
                          f"冷却塔 {mean_tower:.2f} | 耗时 {monotonic() - start:.0f} 秒", flush=True)
                    window_rewards.clear()
    finally:
        env.close()

    print(f"多头 PPO 训练完成 {run_dir}", flush=True)
    return run_dir


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="用 LC-Opt v2 输入训练多头 PPO")
    parser.add_argument("--steps", type=int, default=5_000_000, help="目标总步数，包含已保存的训练步数")
    parser.add_argument("--resume", metavar="latest|CHECKPOINT", help="从最近保存或指定的多头 PPO 检查点继续训练")
    parser.add_argument("--seed", type=int, default=123)
    parser.add_argument("--tee-start-k", type=tee_temperature, default=DEFAULT_TEE_START_K, metavar="K|fmu")
    parser.add_argument("--output-dir", type=Path, default=Path(__file__).resolve().parents[1] / "output" / "ppo_training")
    args = parser.parse_args()
    if not 0 <= args.seed < 2**32:
        parser.error("--seed 必须在 0 到 2**32-1 之间")
    try:
        train(args.output_dir, args.steps, args.seed, args.tee_start_k, args.resume)
    except ValueError as exc:
        parser.error(str(exc))
