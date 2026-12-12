"""Docker sandbox: every command the agent runs (bash, python, pytest, git) executes inside a container.

Isolation: only the workspace is mounted (read-write) at /workspace; the root filesystem is read-only; no network by
default; all capabilities dropped, no-new-privileges, non-root user, memory/CPU/process limits. The harness itself
(file tools, MCP servers, the LLM client) stays on the host, confined to the workspace by path checks.

    python -m harness.sandbox --build      # build the image
    python -m harness.sandbox --cleanup    # remove containers left by crashed harness processes
"""
from __future__ import annotations

import atexit
import os
import shutil
import sys
import threading
import uuid
from pathlib import Path

from .tools.builtin import run_process

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = REPO_ROOT / "docker" / "sandbox.Dockerfile"
LABEL = "harness.sandbox"
WORKDIR = "/workspace"

_live: set["DockerSandbox"] = set()
_live_lock = threading.Lock()


class SandboxError(RuntimeError):
    """The sandbox cannot be used (no Docker, image build failed...). Shown to the user, not to the model."""


def _docker(*args: str, timeout: float = 120) -> tuple[int, str, str]:
    exe = shutil.which("docker")
    if not exe:
        raise SandboxError("Docker не найден. Установите Docker Desktop или запустите без изоляции: HARNESS_SANDBOX=none.")
    code, out, err, timed_out = run_process([exe, *args], REPO_ROOT, timeout)
    if timed_out:
        raise SandboxError(f"docker {args[0]} не ответил за {timeout:.0f} с")
    return code, out, err


def docker_available() -> bool:
    try:
        return _docker("version", "--format", "{{.Server.Version}}", timeout=20)[0] == 0
    except SandboxError:
        return False


def _dockerfile_hash() -> str:
    import hashlib
    return hashlib.sha256(DOCKERFILE.read_bytes()).hexdigest()[:16]


def ensure_image(image: str, log=print) -> None:
    """Build the image if it is missing or was built from an older docker/sandbox.Dockerfile."""
    code, out, _ = _docker("image", "inspect", image, "--format", f'{{{{index .Config.Labels "{LABEL}.dockerfile"}}}}',
                           timeout=30)
    if code == 0 and out.strip() == _dockerfile_hash():
        return
    if not docker_available():
        raise SandboxError("Docker не запущен (docker version не отвечает). Запустите Docker Desktop "
                           "или работайте без изоляции: HARNESS_SANDBOX=none.")
    log(f"[sandbox] building image {image} (first run or Dockerfile changed)...")
    code, out, err = _docker("build", "-q", "-t", image, "--label", f"{LABEL}.dockerfile={_dockerfile_hash()}",
                             "-f", str(DOCKERFILE), str(DOCKERFILE.parent), timeout=900)
    if code != 0:
        raise SandboxError(f"Не удалось собрать образ {image}: {(err or out).strip()[-1500:]}")


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not h:
            return False
        try:
            return k32.WaitForSingleObject(h, 0) == 0x102  # WAIT_TIMEOUT = still running
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def cleanup_orphans() -> list[str]:
    """Remove sandbox containers whose harness process is gone (crash, killed terminal)."""
    code, out, _ = _docker("ps", "-a", "--filter", f"label={LABEL}=1", "--format",
                           f'{{{{.Names}}}} {{{{.Label "{LABEL}.owner"}}}}', timeout=30)
    if code != 0:
        return []
    dead = [name for name, _, owner in (line.partition(" ") for line in out.split("\n") if line.strip())
            if not owner.strip().isdigit() or not _pid_alive(int(owner))]
    if dead:
        _docker("rm", "-f", *dead, timeout=60)
    return dead


class DockerSandbox:
    def __init__(self, workdir: str | Path, *, image: str = "harness-sandbox:1", network: str = "none",
                 memory: str = "2g", cpus: str = "2", mounts: list[tuple[str | Path, str, bool]] | None = None):
        self.workdir = Path(workdir).resolve()
        self.image, self.network, self.memory, self.cpus = image, network, memory, cpus
        self.mounts = mounts or []  # extra (host_path, container_path, read_only)
        self.name = f"harness-{uuid.uuid4().hex[:10]}"
        self._started = False
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            ensure_image(self.image)
            cleanup_orphans()
            mounts = [f"type=bind,src={self.workdir},dst={WORKDIR}"]
            mounts += [f"type=bind,src={Path(h).resolve()},dst={c}" + (",readonly" if ro else "")
                       for h, c, ro in self.mounts]
            user = ["--user", f"{os.getuid()}:{os.getgid()}"] if hasattr(os, "getuid") else []
            args = ["run", "-d", "--name", self.name,
                    "--label", f"{LABEL}=1", "--label", f"{LABEL}.owner={os.getpid()}",
                    "--network", self.network, "--memory", self.memory, "--memory-swap", self.memory,
                    "--cpus", self.cpus, "--pids-limit", "512",
                    "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--read-only",
                    "--tmpfs", "/tmp:rw,exec,size=512m", "--tmpfs", "/home/agent:rw,exec,size=256m,uid=1000,gid=1000",
                    "-e", "HOME=/home/agent", *user, "-w", WORKDIR]
            for m in mounts:
                args += ["--mount", m]
            code, out, err = _docker(*args, self.image, "sleep", "infinity", timeout=120)
            if code != 0:
                raise SandboxError(f"Не удалось запустить контейнер песочницы: {(err or out).strip()[:1500]}")
            self._started = True
            with _live_lock:
                _live.add(self)

    def close(self) -> None:
        with self._lock:
            if not self._started:
                return
            self._started = False
        with _live_lock:
            _live.discard(self)
        try:
            _docker("rm", "-f", self.name, timeout=60)
        except SandboxError:
            pass

    # ------------------------------------------------------------------ execution
    def container_path(self, host_path: Path) -> str:
        rel = Path(host_path).resolve().relative_to(self.workdir).as_posix()
        return WORKDIR if rel == "." else f"{WORKDIR}/{rel}"

    def exec(self, argv: list[str], timeout: float, cwd: str = WORKDIR) -> tuple[int, str, str, bool]:
        """Run argv in the container. Returns (exit_code, stdout, stderr, timed_out), like run_process."""
        self.start()
        secs = str(max(1, int(timeout)))
        cmd = ["exec", "-w", cwd, self.name, "timeout", "-k", "5", secs, *argv]
        code, out, err, host_timeout = self._run(cmd, timeout + 30)
        if code in (125, 126, 127) and ("is not running" in err or "No such container" in err):
            self._started = False  # died (OOM kill, docker restart): start a fresh one and retry once
            self.start()
            code, out, err, host_timeout = self._run(cmd, timeout + 30)
        if host_timeout:  # docker itself hung: drop the container, the next call starts a new one
            self.close()
        return code, out, err, host_timeout or code in (124, 137)

    def _run(self, cmd: list[str], timeout: float) -> tuple[int, str, str, bool]:
        return run_process([shutil.which("docker") or "docker", *cmd], REPO_ROOT, timeout)

    def describe(self) -> str:
        return (f"Docker container ({self.image}); workspace mounted at {WORKDIR}; network: {self.network}; "
                f"memory {self.memory}, {self.cpus} CPUs; read-only system, non-root user")


@atexit.register
def _close_all() -> None:
    with _live_lock:
        boxes = list(_live)
    for b in boxes:
        b.close()


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="harness.sandbox")
    ap.add_argument("--build", action="store_true", help="build the sandbox image if it is missing")
    ap.add_argument("--image", default=os.environ.get("HARNESS_SANDBOX_IMAGE", "harness-sandbox:1"))
    ap.add_argument("--cleanup", action="store_true", help="remove containers of dead harness processes")
    a = ap.parse_args(argv)
    try:
        if a.build:
            ensure_image(a.image)
            print(f"образ {a.image} готов")
        if a.cleanup:
            print(f"удалено контейнеров: {len(cleanup_orphans())}")
    except SandboxError as e:
        print(f"ОШИБКА: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
