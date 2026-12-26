"""Native runner: private environment files are parsed, never sourced."""

import argparse
import asyncio
import os
import signal
import subprocess
from pathlib import Path

from config_context import Context
from worker_capacity import capacity_arguments

DOCKER = Path(__file__).resolve().parents[1] / "docker"
ROOT = DOCKER.parent
BACKEND = (ROOT / "app").is_dir()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action")
    action = parser.parse_args().action
    if action == "install":
        from web_install import standalone

        kind = standalone("backend" if BACKEND else "frontend", True)
        action = "init-deploy" if kind == "create" else "deploy"
    if action == "configure":
        from config_ui import run
        from configure import configure

        result = run(configure(native=True))
        action = {
            0: "saved",
            10: "cancelled",
            20: "build",
            21: "deploy",
            22: "init-deploy",
            30: "init-db",
            31: "migrate",
            32: "export-node",
            33: "sync",
        }.get(result, "failed")
        if action in ("saved", "cancelled"):
            print("配置已保存。" if action == "saved" else "已退出，未保存本次修改。")
            return
        if action == "failed":
            raise SystemExit(1)
    initialize_then_start = action == "init-deploy"
    if initialize_then_start and not BACKEND:
        raise SystemExit("此操作请在后端仓库执行。")
    ctx = Context(DOCKER, "backend" if BACKEND else "frontend", native=True)
    ctx.materialize()
    if action == "render" and ctx.document:
        print("根目录配置已应用。")
        return
    if not ctx.config_path.exists() or not ctx.env_path.exists():
        raise SystemExit("请先运行 ./setup.sh --native 完成配置。")
    environment = {
        **ctx.env,
        **os.environ,
        "CONFIG_FILE": str(ctx.root_path),
        "EVERUNFOLD_DATA_DIR": str(ctx.data),
        "PYTHONUNBUFFERED": "1",
        "NEXT_TELEMETRY_DISABLED": "1",
    }
    if not BACKEND:
        for name in ctx.env:
            if name not in os.environ:
                environment.pop(name, None)
    environment.pop("EVERUNFOLD_CONNECTION_BASE64", None)
    python = str(ROOT / ".venv/bin/python")

    def execute(command: list[str]) -> None:
        print(
            "Everunfold · " + ("Backend" if BACKEND else "Frontend") + " · " + command[0],
            flush=True,
        )
        subprocess.run(command, cwd=ROOT, env=environment, check=True)

    def build() -> None:
        if BACKEND:
            execute(["uv", "sync", "--locked", "--no-dev"])
        else:
            environment["NODE_OPTIONS"] = ctx.compose.get(
                "FRONTEND_BUILD_NODE_OPTIONS", "--max-old-space-size=3072"
            )
            environment["FRONTEND_BUILD_WORKERS"] = ctx.compose.get("FRONTEND_BUILD_WORKERS", "2")
            execute(
                [
                    "npm",
                    "ci",
                    "--ignore-scripts",
                    "--prefer-offline",
                    "--loglevel=verbose",
                    "--timing",
                ]
            )
            execute(["npm", "run", "build:host"])
            execute(["npm", "run", "plugins:build", "--", "--output", str(ctx.data / "plugins")])

    def check() -> None:
        if BACKEND:
            execute([python, "deploy/runtime_check.py"])
        else:
            execute(
                [
                    "node",
                    "--import",
                    "tsx",
                    "deploy/check.mjs",
                    *(["--require-backend"] if action == "check" else []),
                ]
            )

    if action in ("build", "deploy", "init-deploy"):
        build()
        if action == "build":
            print("构建完成。运行 ./setup.sh --native start 启动。")
            return
        action = "start"
    if action == "sync":
        if not BACKEND:
            raise SystemExit("此操作请在后端仓库执行。")
        if not Path(python).exists():
            raise SystemExit("后端依赖尚未构建。请先启动后端再触发同步。")
        execute([python, "-m", "tools.trigger_frontend_sync"])
        return
    if action in ("init-db", "migrate", "export-node"):
        if not BACKEND:
            raise SystemExit("此操作请在后端仓库执行。")
        if not Path(python).exists():
            build()
        if action == "init-db":
            execute([python, "deploy/runtime_check.py", "--initialize"])
            print("数据库已就绪。此操作只初始化；执行 ./setup.sh --native start 启动服务。")
            return
        elif action == "migrate":
            execute([python, "-m", "alembic", "-c", "migrations/alembic.ini", "upgrade", "head"])
        else:
            from config_copy import frontend_base64_import_command
            from connection_bundle import exported_connection

            result = subprocess.run(
                [python, "deploy/node_bundle.py"],
                cwd=ROOT,
                env=environment,
                check=True,
                stdout=subprocess.PIPE,
                text=True,
            )
            encoded = exported_connection(result.stdout)
            print("节点连接 Base64（包含令牌，请按密钥保管）：\n" + encoded)
            print("在前端项目根目录执行，按提示粘贴编码：")
            print(frontend_base64_import_command(True))
            print("还需在后端 /_nodes 添加或启用该节点的公开地址。")
            result_file = os.environ.get("EVERUNFOLD_SETUP_RESULT_FILE")
            if result_file:
                descriptor = os.open(result_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(descriptor, "w") as output:
                    output.write(encoded)
            return
        execute(
            [
                python,
                "-m",
                "tools.register_backend_plugins",
                "--deployment",
                "--config",
                environment["CONFIG_FILE"],
                "--apply",
            ]
        )
        check()
        return
    if action == "check":
        check()
        return
    worker_capacity = (
        capacity_arguments(environment) if BACKEND and action in {"start", "worker"} else []
    )
    if action == "start":
        if BACKEND:
            execute(
                [
                    python,
                    "deploy/runtime_check.py",
                    "--initialize" if initialize_then_start else "--prepare",
                ]
            )
            execute([python, "-m", "tools.register_backend_plugins", "--apply", "--deployment"])
        else:
            check()
    if BACKEND:
        commands = {
            "api": [
                python,
                "-m",
                "app.entrypoints.serve_api",
                "app.entrypoints.api:app",
                "--host",
                environment.get("API_HOST", "127.0.0.1"),
                "--port",
                environment.get("API_PORT", "8001"),
                "--workers",
                environment.get("API_WORKERS", "1"),
                "--log-level",
                environment.get("API_LOG_LEVEL", "INFO").lower(),
                "--no-proxy-headers",
                "--no-access-log",
            ],
            "worker": [
                python,
                "-m",
                "celery",
                "-A",
                "app.entrypoints.worker:celery_app",
                "worker",
                *worker_capacity,
                "--loglevel",
                environment.get("WORKER_LOG_LEVEL", "WARNING").upper(),
            ],
            "scheduler": [python, "-m", "app.entrypoints.scheduler"],
        }
    else:
        environment.update(NODE_ENV="production", PLUGINS_DIRECTORY=str(ctx.data / "plugins"))
        commands = {
            "web": [
                "node",
                "--import",
                "tsx",
                "tools/plugins/run.mts",
                "start",
            ],
        }
    if action in commands:
        os.chdir(ROOT)
        os.execvpe(commands[action][0], commands[action], environment)
    if action != "start":
        raise SystemExit("未知操作。")
    processes: list[subprocess.Popen] = []

    def stop(*_: object) -> None:
        for process in processes:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        for command in commands.values():
            processes.append(
                subprocess.Popen(command, cwd=ROOT, env=environment, start_new_session=True)
            )

        async def supervise() -> int:
            while True:
                for process in processes:
                    status = process.poll()
                    if status is not None:
                        return status
                await asyncio.sleep(0.25)

        status = asyncio.run(supervise())
    finally:
        stop()
        for process in processes:
            try:
                process.wait(timeout=130)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
    raise SystemExit(status)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        raise SystemExit(error.returncode) from None
    except (OSError, ValueError) as error:
        raise SystemExit(str(error)) from None
