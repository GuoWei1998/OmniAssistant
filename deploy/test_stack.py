"""Run the service acceptance test in an isolated Compose project with temporary secrets."""

import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parents[1]


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def run(directory):
    env = os.environ.copy()
    env.update(
        {
            key: secrets.token_hex(32)
            for key in ("PGPASSWORD", "MQ_PASSWORD", "JWT_KEY", "WORKER_TOKEN")
        }
    )
    env.update(
        ADMIN_USERNAME="suite-admin", ADMIN_PASSWORD=secrets.token_hex(16), OMNI_LEASE_SECONDS="6"
    )
    overlay = directory / "ports.yml"
    overlay.write_text(
        "services:\n"
        + "".join(
            f"  {name}:\n    ports: ['127.0.0.1:0:{port}']\n"
            for name, port in (("postgres", 5432), ("redis", 6379), ("rabbit", 5672))
        )
    )
    compose = [
        "docker",
        "compose",
        "--env-file",
        os.devnull,
        "-p",
        "omni-it-" + uuid4().hex[:12],
        "-f",
        "deploy/docker-compose.yml",
        "-f",
        str(overlay),
    ]

    def address(service, port):
        return subprocess.check_output(
            [*compose, "port", service, str(port)], text=True, env=env
        ).strip()

    try:
        subprocess.run(
            [*compose, "up", "-d", "--wait", "postgres", "redis", "rabbit"], env=env, check=True
        )
        port = free_port()
        env.update(
            SERVER_PORT=str(port),
            OMNI_TEST_BACKEND=f"http://127.0.0.1:{port}",
            DATABASE_URL="jdbc:postgresql://" + address("postgres", 5432) + "/omni",
            REDIS_URL="redis://" + address("redis", 6379),
            AMQP_URL=f"amqp://omni:{env['MQ_PASSWORD']}@" + address("rabbit", 5672) + "/",
            SNAPSHOT_DIR=str(directory / "snapshots"),
            ARTIFACT_DIR=str(directory / "artifacts"),
        )
        jar = next((ROOT / "backend/target").glob("backend-*.jar"))
        with (directory / "backend.log").open("w") as log:
            app = subprocess.Popen(["java", "-jar", str(jar)], env=env, stdout=log, stderr=log)
            try:
                with httpx.Client(trust_env=False, timeout=2) as client:
                    for _ in range(60):
                        if app.poll() is not None:
                            raise RuntimeError("Backend exited during startup")
                        try:
                            if (
                                client.get(env["OMNI_TEST_BACKEND"] + "/api/v1/auth/me").status_code
                                == 401
                            ):
                                break
                        except httpx.HTTPError:
                            pass
                        time.sleep(1)
                    else:
                        raise TimeoutError("Backend did not become ready")
                subprocess.run(
                    [sys.executable, "-m", "pytest", "-q", "tests/test_service_stack.py"],
                    env=env,
                    check=True,
                )
            finally:
                app.terminate()
                app.wait(timeout=20)
    finally:
        subprocess.run([*compose, "down", "--volumes"], env=env, check=True)


if __name__ == "__main__":
    os.chdir(ROOT)
    with tempfile.TemporaryDirectory(prefix="omni-it-") as tmp:
        run(Path(tmp))
