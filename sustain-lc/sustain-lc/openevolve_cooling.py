"""Run with OpenEvolve 0.4.1. Use --verify-only POLICY for a key-free framework evaluation."""

import argparse
import asyncio
import getpass
from importlib.metadata import version
import json
import math
import os
from pathlib import Path
import signal
from statistics import mean
import subprocess
import sys
import tempfile

from openai import APIConnectionError, APIStatusError, AsyncOpenAI
from openevolve import OpenEvolve
from openevolve.config import load_config
from openevolve.evaluation_result import EvaluationResult
from openevolve.evaluator import Evaluator
from openevolve.population import PopulationStrategy

from system_score import SYSTEM_POWER, policy_score, score_settings
from policy_sandbox import IMAGE
from validation_plan import DEFAULT_TEE_START_K, PUBLISHED_STREAM_RECIPE, commit_days, digest, freeze_copy, tee_temperature


ROOT = Path(__file__).resolve().parent
SEED = ROOT / "evolution_seed.py"
CONFIG = ROOT / "openevolve_cooling.yaml"
OPENAI_CREDENTIAL = "Sustain-LC/OpenAI"
FROZEN_FILES = ("evaluate_cooling.py", "system_score.py", "frontier_compare.py", "frontier_protocol.py",
                "numeric_policy.py", "frontier_eng_controller.py", "frontier_env.py", "mh_frontier_env.py",
                "input_04-07-24.csv", "LC_Frontier_5Cabinet_4_17_25.fmu", "openevolve_cooling.yaml",
                "openevolve_cooling.py", "evolution_seed.py", "policy_sandbox.py", "validation_plan.py",
                "g36_controller.py", "trace_review.py", "ca_ppo.py", "multihead_ca_ppo.py",
                "multiagent_ca_ppo.py", "train_mh_ma_ca_ppo.py", "frontier_eng_seed.py")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def stored_openai_key():
    if sys.platform != "win32":
        return ""
    import pywintypes
    import win32cred
    try:
        record = win32cred.CredRead(OPENAI_CREDENTIAL, win32cred.CRED_TYPE_GENERIC)
    except pywintypes.error as exc:
        if exc.winerror == 1168:  # ERROR_NOT_FOUND
            return ""
        raise
    return record["CredentialBlob"].decode("utf-16-le")


def configure_openai_key():
    import tkinter as tk
    from tkinter import messagebox, simpledialog
    import win32cred

    root = tk.Tk()
    root.withdraw()
    try:
        while True:
            value = simpledialog.askstring(
                "Sustain-LC · 配置 OpenAI API key",
                "请输入 OpenAI API key。确认后将保存到当前 Windows 用户的凭据管理器，\n"
                "并向配置的 GPT 模型发送一次简短的连接测试请求。",
                show="*", parent=root,
            )
            if value is None:
                return False
            key = value.strip()
            if key and key.isascii() and key.isprintable() and not any(c.isspace() for c in key):
                break
            messagebox.showerror("密钥格式", "请输入有效的 API key。", parent=root)
        win32cred.CredWrite({"Type": win32cred.CRED_TYPE_GENERIC, "TargetName": OPENAI_CREDENTIAL,
                             "UserName": "OpenAI", "CredentialBlob": key,
                             "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE}, 0)
        if stored_openai_key() != key:
            raise RuntimeError("Windows 凭据保存后读取校验失败")
        os.environ["OPENAI_API_KEY"] = key
        print(f"已保存并读回 Windows 凭据 {OPENAI_CREDENTIAL}。", flush=True)
        return True
    finally:
        root.destroy()


def ensure_openai_key(parser, prompt):
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key and prompt and sys.stdin.isatty():
        key = getpass.getpass("OpenAI API key（仅本次进程有效，输入隐藏）: ").strip()
    if not key:
        key = stored_openai_key()
    if not key:
        parser.error("请设置 OPENAI_API_KEY，或使用 --prompt-key 临时输入；Windows 可用 --configure-key 保存")
    os.environ["OPENAI_API_KEY"] = key


async def check_gpt(model):
    try:
        async with AsyncOpenAI(base_url=model.api_base, api_key=model.api_key,
                               timeout=15.0, max_retries=0) as client:
            reply = await client.chat.completions.create(
                model=model.name, messages=[{"role": "user", "content": "Reply only with OK."}],
                max_tokens=8,
            )
    except APIStatusError as exc:
        reasons = {401: "请检查密钥", 403: "请检查访问权限或地区限制",
                   404: "请检查当前项目的模型访问权限", 429: "请检查配额或速率限制"}
        print(f"OpenAI 返回 HTTP {exc.status_code}，{reasons.get(exc.status_code, '模型请求失败')}。", file=sys.stderr)
        return 1
    except APIConnectionError:
        print(f"无法连接 {model.api_base}，请检查本机网络及 HTTPS_PROXY。", file=sys.stderr)
        return 1
    if not reply.choices or not (reply.choices[0].message.content or "").strip():
        print("模型返回了空回复。", file=sys.stderr)
        return 1
    print(json.dumps({"model": reply.model, "request_id": reply._request_id,
                      "total_tokens": reply.usage.total_tokens if reply.usage else None}, ensure_ascii=False))
    return 0


def frozen_files(root):
    return {name: digest(root / name) for name in FROZEN_FILES}


def verified_report(report_path, log):
    expected = "frontier_comparison_sha256=" + digest(report_path)
    with log.open(encoding="utf-8") as stream:
        seals = [line.strip() for line in stream if line.startswith("frontier_comparison_sha256=")]
    if seals != [expected]:
        raise ValueError("汇总报告与受信验证器输出的摘要不符")
    return read(report_path)


def simulate(command, log, runtime):
    env = {k: v for k, v in os.environ.items() if not any(s in k.upper() for s in ("KEY", "TOKEN", "SECRET", "PASSWORD"))}
    env.pop("PYTHONPATH", None)
    env.update(PYTHONIOENCODING="utf-8", PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1")
    with log.open("wb") as output:
        process = subprocess.Popen(command, cwd=runtime, env=env, stdout=output, stderr=subprocess.STDOUT,
                                   start_new_session=os.name != "nt")
        try:
            return process.wait(timeout=3600)
        finally:
            if process.poll() is None:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True)
                else:
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()


def evaluate(program_path, *, development_plan, frozen, physics_python, trials, runtime, tee_start_k=DEFAULT_TEE_START_K):
    batch = Path(tempfile.mkdtemp(prefix="batch_", dir=trials))
    snapshot = batch / "policy.py"
    policy_hash = freeze_copy(program_path, snapshot)
    cases = []
    result = None
    for scenario in development_plan:
        print(f"[开发评价] {batch.name} · 24 小时", flush=True)
        ev = run_policy(snapshot, scenario, frozen, physics_python, batch, Path(runtime), tee_start_k)
        cases.append({"scenario": scenario, "metrics": ev.metrics, "artifacts": ev.artifacts})
        if not valid(ev.metrics) or ev.artifacts.get("policy_sha256") != policy_hash:
            result = EvaluationResult(metrics={"feasible": 0., "error": 1.},
                                      artifacts={"reason": ev.artifacts.get("reason", "评价未通过或策略摘要不符")})
            break
    if result is None:
        metrics = {field: mean(case["metrics"][field] for case in cases) for field in cases[0]["metrics"]}
        artifacts = {"policy_sha256": policy_hash}
        result = EvaluationResult(metrics=metrics, artifacts=artifacts)
    record = batch / "evaluation.json"
    result.artifacts["report"] = str(record)
    record.write_text(json.dumps({"metrics": result.metrics, "artifacts": result.artifacts, "cases": cases},
                                 ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    return result


def run_policy(program_path, scenario, frozen, physics_python, trials, runtime, tee_start_k=DEFAULT_TEE_START_K):
    trial = Path(tempfile.mkdtemp(prefix="trial_", dir=trials))
    snapshot = trial / "candidate.py"
    try:
        policy_hash = freeze_copy(program_path, snapshot)
        if frozen_files(runtime) != frozen:
            raise ValueError("评分代码、环境或输入文件摘要已变化")
        if scenario.get("file") and digest(scenario["file"]) != scenario["sha256"]:
            raise ValueError("留出输入与预登记摘要不符")
        log = trial / "simulation.log"
        extra = ["--trace-file", scenario["file"]] if scenario.get("file") else []
        if scenario["group"] is not None:
            extra.extend(["--cabinet-group", str(scenario["group"])])
        extra.extend(["--tee-start-k", "fmu" if tee_start_k is None else str(tee_start_k)])
        status = simulate([physics_python, "-B", "-u", str(runtime / "evaluate_cooling.py"),
                           "--controller", "frontier-eng", "--policy-file", str(snapshot),
                           "--frontier-stage", scenario["stage"], "--no-plot",
                           "--seed", "123", "--progress-every", "5760", "--output-dir", str(trial), *extra], log, runtime)
        if status:
            raise ValueError(f"物理仿真或复核失败 (exit {status})，见 {log}")
        (report_path,) = trial.glob("*/frontier_comparison.json")
        report = verified_report(report_path, log)
        if (frozen_files(runtime) != frozen or any(report.get(k) != v for k, v in score_settings().items())
                or report["load_recipe"] != PUBLISHED_STREAM_RECIPE
                or report["cabinet_group"] != scenario["group"] or report["stage"] != scenario["stage"]
                or report["tee_start_k"] != tee_start_k
                or report["seed"] != 123 or (scenario.get("file") and digest(scenario["file"]) != scenario["sha256"])
                or report["steps"] != 5760 or report["simulated_hours"] != 24):
            raise ValueError("评分版本、固定工况或可行性检查未通过")
        policy = report["policies"]["policy_" + policy_hash]
        if (digest(snapshot) != policy_hash
                or digest(report_path.parent / "frontier-eng_trace.csv") != policy["trace_sha256"]):
            raise ValueError("策略或逐步轨迹与验证器输出不符")
        scores = policy_score(policy)
        if not all(math.isclose(policy[k], v, rel_tol=1e-12, abs_tol=1e-12) for k, v in scores.items()):
            raise ValueError("报告分数与物理指标不符")
        result = EvaluationResult(metrics={"feasible": 1., SYSTEM_POWER: policy[SYSTEM_POWER], **scores},
                                  artifacts={"report": str(report_path), "trace_sha256": policy["trace_sha256"],
                                             "policy_sha256": policy_hash})
    except (OSError, SyntaxError, ValueError, OverflowError, KeyError, subprocess.TimeoutExpired) as exc:
        result = EvaluationResult(metrics={"feasible": 0., "error": 1.}, artifacts={"reason": str(exc)})
    (trial / "evaluation.json").write_text(json.dumps({"metrics": result.metrics, "artifacts": result.artifacts},
                                                      ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    return result


def finalize(run, code, development_metrics, settings, protocol_hash):
    directory = run / "final_validation"
    directory.mkdir()
    path = directory / "selected.py"
    path.write_bytes(code.encode("utf-8"))
    path.chmod(0o444)
    selected = digest(path)
    report = {"status": "running", "policy_sha256": selected, "protocol_sha256": protocol_hash,
              "seed": 123, "tee_start_k": settings.get("tee_start_k"), **score_settings(), "cases": []}
    dest = directory / "report.json"
    protocol_path = run / "protocol.json"

    def check_protocol():
        if digest(protocol_path) != protocol_hash or digest(path) != selected:
            raise ValueError("预登记的协议或已选策略发生变化")

    def save():
        staged = directory / "report.tmp"
        staged.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
        staged.replace(dest)

    save()
    try:
        check_protocol()
        protocol = read(protocol_path)
        plan = protocol["final_validation_plan"]
        has_dates = any(s["stage"] == "holdout-day" for s in plan)
        report["independent_date_status"] = "registered" if has_dates else "pending_data"
        if has_dates and digest(run / "private_inputs" / "manifest.json") != protocol["manifest_sha256"]:
            raise ValueError("留出清单与预登记摘要不符")
        records = [read(p) for p in Path(settings["trials"]).glob("batch_*/evaluation.json")]
        accepted = [r for r in records if r["artifacts"].get("policy_sha256") == selected and valid(r["metrics"])]
        if not accepted or any(r["metrics"] != development_metrics for r in accepted):
            raise ValueError("已选策略与登记的开发评价不一致")
        reference = accepted[0]["cases"]
        development_plan = protocol["development_plan"]
        if [case["scenario"] for case in reference] != development_plan:
            raise ValueError("已选策略的开发评价与登记工况不符")
        trace_hashes = [case["artifacts"]["trace_sha256"] for case in reference]
        if any([case["artifacts"]["trace_sha256"] for case in r["cases"]] != trace_hashes for r in accepted):
            raise ValueError("同一策略在相同开发条件下产生了不同轨迹")
        report["development"] = accepted[0]
        for index, scenario in enumerate([*development_plan, *plan]):
            check_protocol()
            print(f"[策略复评] {scenario['stage']} · 24 小时", flush=True)
            ev = run_policy(path, scenario, settings["frozen"], settings["physics_python"], directory,
                            Path(settings["runtime"]), settings.get("tee_start_k"))
            report["cases"].append({"scenario": scenario, "metrics": ev.metrics, "artifacts": ev.artifacts})
            if not valid(ev.metrics) or ev.artifacts["policy_sha256"] != selected:
                raise ValueError(f"{scenario['stage']} 复评未通过：{ev.artifacts}")
            if index < len(reference) and (ev.metrics != reference[index]["metrics"]
                                           or ev.artifacts["trace_sha256"] != trace_hashes[index]):
                raise ValueError("已选策略独立重放的逐步轨迹或指标与开发评价不同")
            check_protocol()
            save()
        if has_dates:
            report["independent_date_status"] = "evaluated"
        report["status"] = "complete"
    except Exception as exc:
        report.update(status="failed", error=str(exc))
        raise
    finally:
        save()
    print(f"策略定型复评 {dest}")


def valid(metrics):
    return metrics.get("feasible") == 1 and "error" not in metrics and math.isfinite(metrics.get("combined_score", math.nan))


def admit(population, candidate, island):
    return valid(candidate.metrics)


class CoolingEvolution(OpenEvolve):
    async def _add_initial_program(self, code, iteration, target_island=None):
        seed = await super()._add_initial_program(code, iteration, target_island)
        if not valid(seed.metrics):
            raise RuntimeError("初始策略未通过 24 小时物理验证")
        return seed


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--physics-python", default=os.environ.get("LCOPT_PYTHON", "D:/LC-Opt-runtime/env/python.exe"))
    parser.add_argument("--output", type=Path, default=ROOT.parent / "output" / "cooling_evolution")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--verify-only", type=Path, metavar="POLICY")
    mode.add_argument("--final-policy", type=Path, metavar="POLICY", help="复核已定型策略，执行开发重放和预登记留出检验")
    mode.add_argument("--check-gpt", action="store_true", help="用一次简短的 Chat Completions 请求验证当前配置的 GPT 模型")
    mode.add_argument("--configure-key", action="store_true", help="在 Windows 本机隐藏输入、保存并验证 OpenAI API key")
    parser.add_argument("--prompt-key", action="store_true", help="缺少 OPENAI_API_KEY 时，在本机终端隐藏输入")
    parser.add_argument("--holdout-manifest", type=Path, help="实验前登记开发日期、留出日期、来源和 CSV 的 JSON")
    parser.add_argument("--iterations", type=int, default=10)
    parser.add_argument("--tee-start-k", type=tee_temperature, default=DEFAULT_TEE_START_K, metavar="K|fmu",
                        help="预登记 20 个机柜三通的初温，默认 300 K，fmu 使用模型原值")
    args = parser.parse_args()
    if args.iterations < 1:
        parser.error("迭代次数必须为正")
    if args.holdout_manifest and (args.verify_only or args.check_gpt or args.configure_key):
        parser.error("--holdout-manifest 适用于搜索或 --final-policy")
    if args.configure_key:
        if sys.platform != "win32":
            parser.error("--configure-key 需要 Windows；当前平台可使用 --prompt-key")
        if not configure_openai_key():
            print("已取消密钥配置。")
            return 1
    if not (args.verify_only or args.final_policy):
        ensure_openai_key(parser, args.prompt_key)
    if args.check_gpt or args.configure_key:
        return await check_gpt(load_config(str(CONFIG)).llm.models[0])
    args.output.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix="run_", dir=args.output.resolve()))
    trials = run / "trials"
    trials.mkdir()
    runtime = run / "verifier"
    runtime.mkdir()
    frozen = {n: freeze_copy(ROOT / n, runtime / n) for n in FROZEN_FILES}
    plan = commit_days(run, args.holdout_manifest, None, runtime / "input_04-07-24.csv")
    config = load_config(str(runtime / CONFIG.name))
    development_plan = [{"stage": "development", "group": None}]
    settings = {"development_plan": development_plan, "tee_start_k": args.tee_start_k, "runtime": str(runtime), "frozen": frozen,
                "physics_python": str(Path(args.physics_python).resolve()), "trials": str(trials)}
    config.evaluator.evaluator_args = settings
    protocol_path = run / "protocol.json"
    protocol_path.write_text(json.dumps({**settings, **score_settings(), "sandbox_image": IMAGE, "seed": 123,
        "search_iterations": 0 if args.verify_only or args.final_policy else args.iterations,
        "openevolve_version": version("openevolve"), "search_python_version": sys.version,
        "load_recipe": PUBLISHED_STREAM_RECIPE,
        "final_validation_plan": plan, "model": config.llm.models[0].name,
        "manifest_sha256": digest(run / "private_inputs" / "manifest.json") if args.holdout_manifest else None,
        "config_sha256": frozen[CONFIG.name], "adapter_sha256": frozen[Path(__file__).name], "seed_sha256": frozen[SEED.name]},
        ensure_ascii=False, indent=2), encoding="utf-8")
    protocol_path.chmod(0o444)
    protocol_hash = digest(protocol_path)
    print(f"评估记录 {run}", flush=True)
    if args.holdout_manifest:
        log = run / "validate_inputs.log"
        if simulate([settings["physics_python"], "-B", str(runtime / "frontier_protocol.py"), str(protocol_path)],
                    log, runtime):
            raise ValueError(f"预登记的独立日期输入未通过验证，见 {log}")
    adapter = str(runtime / Path(__file__).name)
    if args.verify_only or args.final_policy:
        code = (args.verify_only or args.final_policy).read_text(encoding="utf-8-sig")
        evaluator = Evaluator(config.evaluator, adapter)
        metrics = await evaluator.evaluate_program(code, "verification")
        print(json.dumps({"metrics": metrics, "artifacts": evaluator.get_pending_artifacts("verification")}, ensure_ascii=False))
        if not valid(metrics):
            return 1
        if args.final_policy:
            finalize(run, code, metrics, settings, protocol_hash)
        return 0
    engine = CoolingEvolution(str(runtime / SEED.name), adapter, config, str(run),
                              population_strategy=PopulationStrategy(admit=admit))
    best = await engine.run(iterations=args.iterations)
    if best is None or not valid(best.metrics):
        raise RuntimeError("本轮没有通过验证的策略")
    finalize(run, best.code, best.metrics, settings, protocol_hash)
    print(json.dumps(best.metrics, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
