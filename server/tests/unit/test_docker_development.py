import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def test_deployment_qdrant_upgrade_pins_project_and_env_on_every_compose_command():
    readme = (ROOT / "docs" / "previous-operations-guide.md").read_text(
        encoding="utf-8"
    )
    procedure = readme.split("### Upgrading an existing Qdrant volume", 1)[1].split(
        "## Docker development", 1
    )[0]
    blocks = re.findall(r"```bash\n(.*?)```", procedure, flags=re.DOTALL)
    commands = [
        line
        for block in blocks
        for line in block.splitlines()
        if "docker compose" in line
    ]
    assert commands
    for line in commands:
        assert (
            'docker compose -p "$COMPOSE_PROJECT" --env-file .env.docker '
            "-f docker-compose.yml" in line
        )
    assert "COMPOSE_PROJECT='<existing-deployment-project>'" in procedure
    assert "Do not guess" in procedure


@pytest.mark.skipif(shutil.which("docker") is None, reason="Docker CLI required")
def test_deployment_credentials_follow_compose_interpolation(tmp_path: Path):
    shutil.copy(ROOT / "docker-compose.yml", tmp_path / "docker-compose.yml")
    (tmp_path / ".env.docker").write_text(
        "POSTGRES_USER=file_user\nPOSTGRES_PASSWORD=file_password\nPOSTGRES_DB=file_db\n"
    )
    env = os.environ | {
        "POSTGRES_USER": "shell_user",
        "POSTGRES_PASSWORD": "shell_password",
        "POSTGRES_DB": "shell_db",
    }
    result = subprocess.run(
        [
            "docker",
            "compose",
            "-p",
            "evidentrag-config-test",
            "--env-file",
            str(tmp_path / ".env.docker"),
            "-f",
            str(tmp_path / "docker-compose.yml"),
            "config",
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    services = json.loads(result.stdout)["services"]
    for key in ("POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB"):
        assert services["postgres"]["environment"][key] == env[key]
        for service in ("backend", "worker"):
            assert services[service]["environment"][key] == env[key]


@pytest.mark.skipif(shutil.which("docker") is None, reason="Docker CLI required")
def test_default_development_project_uses_dedicated_volume_namespace():
    result = subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            str(ROOT / ".env.example"),
            "-f",
            str(ROOT / "docker-compose.dev.yml"),
            "config",
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        check=True,
        env={
            key: value
            for key, value in os.environ.items()
            if key != "COMPOSE_PROJECT_NAME"
        },
    )
    config = json.loads(result.stdout)
    assert config["name"] == "evidentrag-docker-dev"
    assert all(
        volume["name"].startswith("evidentrag-docker-dev_")
        for volume in config["volumes"].values()
    )


@pytest.mark.skipif(shutil.which("docker") is None, reason="Docker CLI required")
def test_development_stack_is_isolated_and_shares_document_storage():
    result = subprocess.run(
        [
            "docker",
            "compose",
            "-p",
            "evidentrag-config-test",
            "--env-file",
            str(ROOT / ".env.example"),
            "-f",
            str(ROOT / "docker-compose.dev.yml"),
            "config",
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    config = json.loads(result.stdout)
    services = config["services"]
    assert {"postgres", "qdrant", "redis", "backend", "worker", "frontend"} <= set(
        services
    )
    assert services["qdrant"]["image"] == "qdrant/qdrant:v1.20.3"
    for service in ("backend", "worker"):
        mounts = services[service]["volumes"]
        assert any(
            mount["type"] == "volume"
            and mount["source"] == "document_storage"
            and mount["target"] == "/app/data/documents"
            for mount in mounts
        )
    assert services["frontend"]["environment"]["VITE_PROXY_TARGET"] == (
        "http://backend:8000"
    )
    for service in ("backend", "worker"):
        for key in ("POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB"):
            assert (
                services[service]["environment"][key]
                == services["postgres"]["environment"][key]
            )
