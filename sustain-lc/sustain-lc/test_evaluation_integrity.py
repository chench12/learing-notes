"""Run in the OpenEvolve environment with the Linux Docker engine available."""

import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

import openevolve_cooling as app
from policy_sandbox import SandboxedController
from validation_plan import CABINET_GROUPS, commit_days, digest


class IntegrityTests(unittest.TestCase):
    def test_running_candidate_container(self):
        with patch.dict("os.environ", {"LCOPT_HOST_TEST_MARKER": "for-test-only"}):
            controller = SandboxedController(app.SEED)
        try:
            details, = json.loads(subprocess.check_output(["docker", "inspect", controller.name]))
            host = details["HostConfig"]
            self.assertEqual((host["NetworkMode"], host["ReadonlyRootfs"], host["PidsLimit"]), ("none", True, 16))
            self.assertEqual((host["Memory"], host["MemorySwap"], host["NanoCpus"]), (96 << 20, 96 << 20, 10**9))
            self.assertEqual(host["CapDrop"], ["ALL"])
            self.assertEqual([(m["Destination"], m["RW"]) for m in details["Mounts"]], [("/policy", False)])
            probe = """
import os
from pathlib import Path
assert os.getuid() == 65534
assert 'LCOPT_HOST_TEST_MARKER' not in os.environ
status = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines())
assert int(status['NoNewPrivs']) == 1 and int(status['CapEff'], 16) == 0
assert set(os.listdir('/sys/class/net')) == {'lo'}
assert set(os.listdir('/policy')) == {'candidate.py', 'runtime.py'}
try:
    Path('/policy/readonly-test').touch()
except OSError:
    pass
else:
    raise AssertionError('candidate mount is writable')
"""
            subprocess.run(["docker", "exec", controller.name, "python", "-I", "-c", probe], check=True, timeout=20)
            obs = {f"cdu-cabinet-{i}": np.zeros(6) for i in range(1, 6)}
            actions = controller.decide({**obs, "cooling-tower-1": np.zeros(4)}, time_s=0.)
            self.assertEqual(actions["cooling-tower-1"], 4)
        finally:
            controller.close()
        self.assertNotIn(controller.name, subprocess.check_output(["docker", "ps", "-a", "--format", "{{.Names}}"], text=True).splitlines())

    def test_missing_engine_and_invalid_source(self):
        with patch("policy_sandbox.subprocess.Popen", side_effect=FileNotFoundError("docker")):
            with self.assertRaises(FileNotFoundError):
                SandboxedController(app.SEED)
        with tempfile.TemporaryDirectory() as directory:
            policy = Path(directory) / "policy.py"
            policy.write_text("combined_score = 100", encoding="utf-8")
            with self.assertRaises(ValueError):
                SandboxedController(policy)

    def test_report_must_match_verifier_log(self):
        with tempfile.TemporaryDirectory() as directory:
            report, log = (Path(directory) / n for n in ("report.json", "simulation.log"))
            report.write_text('{"test": 1}', encoding="utf-8")
            log.write_text("frontier_comparison_sha256=" + digest(report) + "\n", encoding="utf-8")
            self.assertEqual(app.verified_report(report, log), {"test": 1})
            report.write_text('{"test": 2}', encoding="utf-8")
            with self.assertRaises(ValueError):
                app.verified_report(report, log)

    def test_changed_verifier_rejected_before_simulation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "verifier.py").write_bytes(b"changed")
            with patch.object(app, "FROZEN_FILES", ("verifier.py",)), patch.object(app, "simulate") as simulate:
                result = app.run_policy(app.SEED, {"stage": "development", "group": 1},
                                        {"verifier.py": "different"}, "unused", root, root)
                simulate.assert_not_called()
            self.assertNotIn("combined_score", result.metrics)
            self.assertFalse(app.admit(None, SimpleNamespace(metrics=result.metrics), 0))

    def test_five_group_search_and_replay_require_group_five(self):
        plan = [{"stage": "development", "group": group} for group in CABINET_GROUPS]
        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory)
            trials = run / "trials"
            trials.mkdir()
            settings = {"frozen": {}, "physics_python": "unused", "trials": str(trials), "runtime": str(run)}
            protocol = run / "protocol.json"
            protocol.write_text(json.dumps({"development_plan": plan, "final_validation_plan": []}), encoding="utf-8")

            def group_result(path, scenario, *options):
                group = scenario["group"]
                return app.EvaluationResult(
                    metrics={"feasible": 1., "combined_score": float(group)},
                    artifacts={"policy_sha256": digest(path), "trace_sha256": f"trace-{group}"},
                )

            with patch.object(app, "run_policy", side_effect=group_result) as simulate:
                result = app.evaluate(app.SEED, development_plan=plan, **settings)
                self.assertEqual(result.metrics["combined_score"], 3.)
                app.finalize(run, app.SEED.read_text(encoding="utf-8"), result.metrics, settings, digest(protocol))
                self.assertEqual([call.args[1] for call in simulate.call_args_list], plan + plan)
            report = app.read(run / "final_validation" / "report.json")
            self.assertEqual(report["status"], "complete")
            self.assertEqual([case["scenario"] for case in report["cases"]], plan)

            def invalid_last_group(path, scenario, *options):
                if scenario["group"] == 5:
                    return app.EvaluationResult(metrics={"feasible": 0.}, artifacts={"reason": "fixture"})
                return group_result(path, scenario, *options)

            with patch.object(app, "run_policy", side_effect=invalid_last_group):
                result = app.evaluate(app.SEED, development_plan=plan, **settings)
            self.assertNotIn("combined_score", result.metrics)
            self.assertEqual(len(app.read(Path(result.artifacts["report"]))["cases"]), 5)

    def test_duplicate_date_data_and_missing_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            development = root / "development.csv"
            development.write_bytes(b"day one")
            (root / "independent.csv").write_bytes(b"day two")
            entry = {"date": "2024-04-08", "file": "independent.csv", "source": "fixture"}
            for days in ([{**entry, "date": "2024-04-07"}], [{**entry, "source": "  "}],
                         [{**entry, "file": "development.csv"}], [entry, entry],
                         [entry, {**entry, "date": "2024-04-09"}]):
                manifest = root / "dates.json"
                manifest.write_text(json.dumps({"development_date": "2024-04-07", "days": days}), encoding="utf-8")
                with self.subTest(days=days), tempfile.TemporaryDirectory(dir=root) as run:
                    with self.assertRaises(ValueError):
                        commit_days(Path(run), manifest, 1, development)


if __name__ == "__main__":
    unittest.main()
