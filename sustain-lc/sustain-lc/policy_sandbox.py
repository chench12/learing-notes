"""Host-side action-only IPC. Only the scalar runtime and one candidate enter the container."""

import json
from pathlib import Path
from queue import Empty, Full, Queue
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
import uuid


IMAGE = "python@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df"
REPLY_BYTES = 8192


def require_linux_engine():
    """Check the Docker server used by the candidate sandbox."""
    try:
        result = subprocess.run(
            ["docker", "info", "--format", "{{.OSType}}"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("找不到 Docker 命令，请检查 Docker Desktop 安装和 PATH。") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Docker Linux 引擎未响应，请等待 Docker Desktop 启动完成后再运行。") from exc
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"Docker Linux 引擎未就绪，请启动 Docker Desktop 后再运行。\n{detail}")
    if result.stdout.strip() != "linux":
        raise RuntimeError("候选策略需要 Docker Linux 引擎，请将 Docker Desktop 切换到 Linux 容器。")


def container_args(name, directory):
    return ["docker", "run", "--rm", "--interactive", "--name", name, "--network", "none",
            "--read-only", "--user", "65534:65534", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges=true", "--pids-limit", "16",
            "--cpus", "1", "--memory", "96m", "--memory-swap", "96m", "--ipc", "none",
            "--ulimit", "core=0:0", "--ulimit", "nofile=64:64", "--log-driver", "none",
            "--mount", f"type=bind,source={directory},target=/policy,readonly",
            "--workdir", "/policy", IMAGE]


class SandboxedController:
    def __init__(self, policy_path):
        self.directory = TemporaryDirectory(prefix="lcopt_policy_")
        staging = Path(self.directory.name)
        self.name = "lcopt-policy-" + uuid.uuid4().hex
        self.process = None
        self.reader = None
        self.replies = Queue(maxsize=1)
        try:
            shutil.copyfile(Path(__file__).with_name("numeric_policy.py"), staging / "runtime.py")
            shutil.copyfile(policy_path, staging / "candidate.py")
            args = container_args(self.name, staging)
            self.process = subprocess.Popen([*args, "python", "-I", "-B", "-u", "/policy/runtime.py", "/policy/candidate.py"],
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            self.reader = Thread(target=self._read, daemon=True)
            self.reader.start()
            if self._reply(120) != {"ready": True}:
                raise RuntimeError("沙箱初始化握手失败")
        except BaseException:
            self.close()
            raise

    def _read(self):
        stream = self.process.stdout
        while True:
            line = stream.readline(REPLY_BYTES + 1)
            try:
                self.replies.put_nowait(line)
            except Full:
                return
            if not line or len(line) > REPLY_BYTES:
                return

    def _reply(self, timeout):
        try:
            line = self.replies.get(timeout=timeout)
        except Empty as exc:
            raise TimeoutError("候选沙箱响应超时") from exc
        if not line or len(line) > REPLY_BYTES or not line.endswith(b"\n"):
            raise ValueError("沙箱已退出或返回了无效动作帧")
        return json.loads(line)

    def decide(self, observation, *, time_s):
        frame = {k: v.tolist() for k, v in observation.items()}
        self.process.stdin.write((json.dumps(frame, allow_nan=False) + "\n").encode())
        self.process.stdin.flush()
        return self._reply(10)

    def close(self):
        proc = self.process
        if proc is not None:
            try:
                proc.stdin.close()
                proc.wait(timeout=5)
            except (BrokenPipeError, OSError, subprocess.TimeoutExpired):
                subprocess.run(["docker", "rm", "--force", self.name], capture_output=True, timeout=20)
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=5)
            finally:
                if self.reader is not None and self.reader.ident is not None:
                    self.reader.join(timeout=2)
                proc.stdout.close()
                self.process = None
        self.directory.cleanup()
