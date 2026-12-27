import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
COMMAND = ROOT / "scripts" / "dev_snapshot.py"


def test_restore_requires_explicit_confirmation(tmp_path: Path):
    result = subprocess.run(
        [
            sys.executable,
            str(COMMAND),
            "restore",
            str(tmp_path),
            "--project",
            "test",
            "--context",
            "test",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "--confirm-restore" in result.stderr


def test_offline_recovery_requires_its_own_confirmation(tmp_path: Path):
    result = subprocess.run(
        [
            sys.executable,
            str(COMMAND),
            "recover",
            str(tmp_path),
            "--project",
            "test",
            "--context",
            "test",
            "--confirm-restore",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "--confirm-offline-recovery" in result.stderr


def test_offline_recovery_rejects_tampered_archive_before_contacting_docker(
    tmp_path: Path,
):
    archives = {}
    for name in ("pgdata.tar", "qdrant_storage.tar", "document_storage.tar"):
        with tarfile.open(tmp_path / name, "w"):
            pass
        archives[name] = hashlib.sha256((tmp_path / name).read_bytes()).hexdigest()
    (tmp_path / "manifest.json").write_text(
        json.dumps(
            {
                "version": 3,
                "target": {"context": "nonexistent", "project": "test"},
                "archives": archives,
                "images": {
                    name: "x"
                    for name in ("postgres", "qdrant", "redis", "api", "worker-query")
                },
                "code_sha256": "x",
            }
        )
    )
    (tmp_path / "pgdata.tar").write_bytes(b"tampered")
    result = subprocess.run(
        [
            sys.executable,
            str(COMMAND),
            "recover",
            str(tmp_path),
            "--project",
            "test",
            "--context",
            "nonexistent",
            "--confirm-offline-recovery",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "checksum mismatch" in result.stderr
    with tarfile.open(tmp_path / "pgdata.tar", "w"):
        pass
    mismatch = subprocess.run(
        [
            sys.executable,
            str(COMMAND),
            "recover",
            str(tmp_path),
            "--project",
            "other",
            "--context",
            "nonexistent",
            "--confirm-offline-recovery",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert mismatch.returncode != 0
    assert "target" in mismatch.stderr.lower()


def test_restore_rejects_missing_manifest_before_contacting_docker(tmp_path: Path):
    result = subprocess.run(
        [
            sys.executable,
            str(COMMAND),
            "restore",
            str(tmp_path),
            "--project",
            "test",
            "--context",
            "nonexistent",
            "--confirm-restore",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "manifest" in result.stderr.lower()


def test_restore_rejects_incomplete_manifest_before_contacting_docker(tmp_path: Path):
    (tmp_path / "manifest.json").write_text('{"version": 1, "archives": {}}')
    result = subprocess.run(
        [
            sys.executable,
            str(COMMAND),
            "restore",
            str(tmp_path),
            "--project",
            "test",
            "--context",
            "nonexistent",
            "--confirm-restore",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "manifest" in result.stderr.lower()


def test_capture_refuses_existing_destination(tmp_path: Path):
    result = subprocess.run(
        [
            sys.executable,
            str(COMMAND),
            "capture",
            str(tmp_path),
            "--project",
            "test",
            "--context",
            "nonexistent",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "already exists" in result.stderr.lower()


def test_restore_rejects_unsafe_archive_before_contacting_docker(tmp_path: Path):
    archives = {}
    for name in ("pgdata.tar", "qdrant_storage.tar", "document_storage.tar"):
        path = tmp_path / name
        with tarfile.open(path, "w") as archive:
            info = tarfile.TarInfo("../escape" if name == "pgdata.tar" else "safe")
            info.size = 1
            archive.addfile(info, io.BytesIO(b"x"))
        archives[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    (tmp_path / "manifest.json").write_text(
        json.dumps(
            {
                "version": 3,
                "archives": archives,
                "images": {
                    name: "x"
                    for name in ("postgres", "qdrant", "redis", "api", "worker-query")
                },
                "code_sha256": "x",
            }
        )
    )
    result = subprocess.run(
        [
            sys.executable,
            str(COMMAND),
            "restore",
            str(tmp_path),
            "--project",
            "test",
            "--context",
            "nonexistent",
            "--confirm-restore",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "unsafe archive member" in result.stderr


def test_restore_rejects_another_project_before_contacting_docker(tmp_path: Path):
    archives = {}
    for name in ("pgdata.tar", "qdrant_storage.tar", "document_storage.tar"):
        path = tmp_path / name
        with tarfile.open(path, "w"):
            pass
        archives[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    (tmp_path / "manifest.json").write_text(
        json.dumps(
            {
                "version": 3,
                "target": {"context": "test", "project": "original"},
                "archives": archives,
                "images": {
                    name: "x"
                    for name in ("postgres", "qdrant", "redis", "api", "worker-query")
                },
                "code_sha256": "x",
            }
        )
    )
    result = subprocess.run(
        [
            sys.executable,
            str(COMMAND),
            "restore",
            str(tmp_path),
            "--project",
            "other",
            "--context",
            "test",
            "--confirm-restore",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "target" in result.stderr.lower()


def test_runtime_fingerprint_ignores_secrets_but_changes_with_embedding_settings():
    import importlib.util

    spec = importlib.util.spec_from_file_location("dev_snapshot", COMMAND)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    env = ["GEMINI_EMBEDDING_MODEL=model-a", "GEMINI_API_KEY=secret-one"]
    services = {
        name: {"Config": {"Env": env.copy()}} for name in ("api", "worker-query")
    }
    fingerprint = module.runtime_fingerprint(services)
    services["api"]["Config"]["Env"][-1] = "GEMINI_API_KEY=secret-two"
    assert module.runtime_fingerprint(services) == fingerprint
    for service in services.values():
        service["Config"]["Env"][0] = "GEMINI_EMBEDDING_MODEL=model-b"
    assert module.runtime_fingerprint(services) != fingerprint
    assert "secret" not in json.dumps(fingerprint)


def test_external_storage_endpoint_is_rejected():
    import importlib.util

    import pytest

    spec = importlib.util.spec_from_file_location("dev_snapshot", COMMAND)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    env = [
        "POSTGRES_HOST=postgres",
        "POSTGRES_PORT=5432",
        "POSTGRES_DB=evidentrag",
        "QDRANT_URL=http://elsewhere:6333",
        "REDIS_URL=redis://redis:6379/0",
        "DOCUMENT_STORAGE_PATH=/app/data/documents",
    ]
    services = {
        name: {"Config": {"Env": env.copy()}} for name in ("api", "worker-query")
    }
    services["postgres"] = {"Config": {"Env": ["POSTGRES_DB=evidentrag"]}}
    with pytest.raises(ValueError, match="endpoint"):
        module.check_application_endpoints(services)


def test_redis_waits_for_readiness_before_flush(monkeypatch):
    import importlib.util
    from unittest.mock import Mock

    spec = importlib.util.spec_from_file_location("dev_snapshot", COMMAND)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    target = module.Target("test", "test")
    target.run = Mock()
    target.text = Mock(side_effect=["LOADING", "PONG", "OK", "OK"])
    monkeypatch.setattr(module.time, "sleep", lambda _: None)
    target.clear_redis("redis-id")
    assert [call.args[-1] for call in target.text.call_args_list] == [
        "PING",
        "PING",
        "SYNC",
        "SAVE",
    ]


def test_code_override_never_overrides_schema_or_runtime_compatibility():
    import importlib.util

    spec = importlib.util.spec_from_file_location("dev_snapshot", COMMAND)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    manifest = {
        "images": {"postgres": "id"},
        "code_sha256": "old",
        "schema_sha256": "schema",
        "runtime_sha256": "runtime",
    }
    assert not module.compatible(
        manifest, {"postgres": "id"}, "new", "schema", "runtime", False
    )
    assert module.compatible(
        manifest, {"postgres": "id"}, "new", "schema", "runtime", True
    )
    assert not module.compatible(
        manifest, {"postgres": "id"}, "new", "changed", "runtime", True
    )
    assert not module.compatible(
        manifest, {"postgres": "id"}, "new", "schema", "changed", True
    )


def test_configured_port_bindings_are_rejected():
    import importlib.util

    import pytest

    spec = importlib.util.spec_from_file_location("dev_snapshot", COMMAND)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    service = {
        "HostConfig": {
            "NetworkMode": "test_default",
            "PortBindings": {"6333/tcp": [{"HostPort": "6333"}]},
        },
        "NetworkSettings": {"Ports": {}, "Networks": {"test_default": {}}},
    }
    with pytest.raises(ValueError, match="published ports"):
        module.check_network_configuration("qdrant", service, "test")


def test_restore_failure_rolls_back_all_three_volumes(tmp_path: Path):
    import importlib.util

    import pytest

    spec = importlib.util.spec_from_file_location("dev_snapshot", COMMAND)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls = []

    class Target:
        def replace(self, name, path, image):
            calls.append((name, path.parent.name))
            if name == "qdrant_storage" and path.parent.name == "incoming":
                raise ValueError("injected failure")

        def clear_redis(self, _container):
            raise AssertionError("must not clear Redis after volume failure")

    with pytest.raises(ValueError, match="injected failure"):
        module.restore_volumes(
            Target(), tmp_path / "incoming", tmp_path / "rollback", "image", "redis"
        )
    assert calls == [
        ("pgdata", "incoming"),
        ("qdrant_storage", "incoming"),
        ("pgdata", "rollback"),
        ("qdrant_storage", "rollback"),
        ("document_storage", "rollback"),
    ]


def test_failed_automatic_rollback_reports_retained_archive(tmp_path: Path, capsys):
    import importlib.util

    import pytest

    spec = importlib.util.spec_from_file_location("dev_snapshot", COMMAND)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    rollback = tmp_path / "rollback"
    rollback.mkdir()
    archive = rollback / "pgdata.tar"
    archive.write_bytes(b"retained")

    class Target:
        def replace(self, _name, path, _image):
            raise ValueError(
                "replacement failed"
                if path.parent.name == "incoming"
                else "rollback failed"
            )

    with pytest.raises(ValueError, match="rollback failed"):
        module.restore_volumes(
            Target(), tmp_path / "incoming", rollback, "image", "redis"
        )
    assert str(rollback) in capsys.readouterr().err
    assert archive.read_bytes() == b"retained"


def test_disposable_dev_stack_round_trip(tmp_path: Path):
    """Opt in only against a local Docker daemon; never targets an existing project."""
    import pytest

    if os.environ.get("EVIDENTRAG_SNAPSHOT_DOCKER_TEST") != "1":
        pytest.skip(
            "set EVIDENTRAG_SNAPSHOT_DOCKER_TEST=1 for the disposable Docker round trip; "
            "it is skipped by default because the disposable stack binds the same host "
            "ports as the dev stack"
        )
    project = "snapshot-test-" + uuid.uuid4().hex[:12]
    context = os.environ.get("EVIDENTRAG_DOCKER_CONTEXT", "desktop-linux")
    docker = ["docker", "--context", context]
    compose = docker + [
        "compose",
        "-p",
        project,
        "-f",
        str(ROOT / "docker-compose.dev.yml"),
    ]
    baseline = tmp_path / "baseline"
    existing_containers = subprocess.check_output(
        docker
        + ["ps", "-aq", "--filter", f"label=com.docker.compose.project={project}"],
        text=True,
    )
    existing_volumes = subprocess.check_output(
        docker + ["volume", "ls", "-q"], text=True
    ).splitlines()
    assert not existing_containers.strip()
    assert not any(
        f"{project}_{name}" in existing_volumes
        for name in ("pgdata", "qdrant_storage", "document_storage")
    )
    try:
        subprocess.run(
            compose + ["up", "-d", "--wait", "postgres", "qdrant", "redis"], check=True
        )
        # The document volume exists even when application images are not built.
        subprocess.run(
            docker
            + [
                "volume",
                "create",
                "--label",
                f"com.docker.compose.project={project}",
                "--label",
                "com.docker.compose.volume=document_storage",
                f"{project}_document_storage",
            ],
            check=True,
        )
        for service in ("api", "worker-query"):
            subprocess.run(
                docker
                + [
                    "create",
                    "--name",
                    f"{project}-{service}-1",
                    "--label",
                    f"com.docker.compose.project={project}",
                    "--label",
                    f"com.docker.compose.service={service}",
                    "--label",
                    f"com.docker.compose.project.config_files={ROOT / 'docker-compose.dev.yml'}",
                    "--label",
                    "com.docker.compose.oneoff=False",
                    "--mount",
                    f"type=volume,src={project}_document_storage,dst=/app/data/documents",
                    "-e",
                    "POSTGRES_HOST=postgres",
                    "-e",
                    "POSTGRES_PORT=5432",
                    "-e",
                    "POSTGRES_DB=evidentrag",
                    "-e",
                    "QDRANT_URL=http://qdrant:6333",
                    "-e",
                    "REDIS_URL=redis://redis:6379/0",
                    "-e",
                    "DOCUMENT_STORAGE_PATH=/app/data/documents",
                    "python:3.13-slim",
                    "true",
                ],
                check=True,
            )
        postgres = compose + [
            "exec",
            "-T",
            "postgres",
            "psql",
            "-U",
            "evidentrag",
            "-d",
            "evidentrag",
            "-tAc",
        ]
        redis = compose + ["exec", "-T", "redis", "redis-cli", "--raw"]
        document = docker + [
            "run",
            "--rm",
            "--network",
            "none",
            "--mount",
            f"type=volume,src={project}_document_storage,dst=/data",
            "--entrypoint",
            "sh",
            "pgvector/pgvector:pg17",
            "-c",
        ]
        qdrant = docker + [
            "run",
            "--rm",
            "--network",
            f"{project}_default",
            "python:3.13-slim",
            "python",
            "-c",
        ]
        create_collection = (
            "import urllib.request; "
            "r=urllib.request.Request('http://qdrant:6333/collections/baseline',"
            'data=b\'{"vectors":{"size":4,"distance":"Cosine"}}\','
            "headers={'Content-Type':'application/json'},method='PUT');"
            "print(urllib.request.urlopen(r).status)"
        )
        subprocess.run(
            postgres
            + [
                "CREATE TABLE snapshot_test (value text); INSERT INTO snapshot_test VALUES ('baseline'); CREATE TABLE documents (status text); CREATE TABLE messages (status text)"
            ],
            check=True,
        )
        subprocess.run(document + ["printf baseline > /data/test.txt"], check=True)
        subprocess.run(qdrant + [create_collection], check=True)
        put_point = (
            "import urllib.request; "
            "r=urllib.request.Request('http://qdrant:6333/collections/baseline/points?wait=true',"
            'data=b\'{"points":[{"id":1,"vector":[1,0,0,0],"payload":{"text":"baseline"}}]}\','
            "headers={'Content-Type':'application/json'},method='PUT'); urllib.request.urlopen(r)"
        )
        subprocess.run(qdrant + [put_point], check=True)
        command = [
            sys.executable,
            str(COMMAND),
            "capture",
            str(baseline),
            "--project",
            project,
            "--context",
            context,
        ]
        subprocess.run(compose + ["stop", "qdrant"], check=True)
        assert subprocess.run(command, check=False).returncode != 0
        subprocess.run(compose + ["up", "-d", "qdrant"], check=True)
        subprocess.run(redis + ["SET", "snapshot-test", "queued"], check=True)
        assert subprocess.run(command, check=False).returncode != 0
        subprocess.run(redis + ["FLUSHALL"], check=True)
        subprocess.run(command, check=True)
        captured = json.loads((baseline / "manifest.json").read_text())
        assert set(captured["images"]) == {
            "postgres",
            "qdrant",
            "redis",
            "api",
            "worker-query",
        }
        subprocess.run(
            compose + ["up", "-d", "--wait", "postgres", "qdrant", "redis"], check=True
        )
        subprocess.run(
            postgres + ["UPDATE snapshot_test SET value = 'changed'"], check=True
        )
        subprocess.run(redis + ["SET", "snapshot-test", "changed"], check=True)
        subprocess.run(document + ["printf changed > /data/test.txt"], check=True)
        subprocess.run(
            qdrant
            + [
                "import urllib.request; r=urllib.request.Request('http://qdrant:6333/collections/baseline',method='DELETE'); urllib.request.urlopen(r)"
            ],
            check=True,
        )
        restore = [
            sys.executable,
            str(COMMAND),
            "restore",
            str(baseline),
            "--project",
            project,
            "--context",
            context,
            "--confirm-restore",
        ]
        changed_manifest = captured.copy()
        changed_manifest["images"] = {
            **captured["images"],
            "api": "different-image",
        }
        (baseline / "manifest.json").write_text(json.dumps(changed_manifest))
        assert subprocess.run(restore, check=False).returncode != 0
        (baseline / "manifest.json").write_text(json.dumps(captured))
        subprocess.run(compose + ["stop", "qdrant"], check=True)
        failed = subprocess.run(restore, capture_output=True, text=True, check=False)
        assert failed.returncode != 0
        assert "qdrant" in failed.stderr.lower()
        subprocess.run(compose + ["up", "-d", "qdrant"], check=True)
        assert subprocess.run(restore, check=False).returncode != 0
        assert (
            subprocess.check_output(redis + ["GET", "snapshot-test"], text=True).strip()
            == "changed"
        )
        subprocess.run(redis + ["FLUSHALL"], check=True)
        subprocess.run(restore, check=True)
        assert (baseline / "manifest.json").is_file()
        subprocess.run(
            compose + ["up", "-d", "--wait", "postgres", "qdrant", "redis"], check=True
        )
        assert (
            subprocess.check_output(
                postgres + ["SELECT value FROM snapshot_test"], text=True
            ).strip()
            == "baseline"
        )
        assert subprocess.check_output(redis + ["DBSIZE"], text=True).strip() == "0"
        assert (
            subprocess.check_output(
                document + ["cat /data/test.txt"], text=True
            ).strip()
            == "baseline"
        )
        check_collection = "import urllib.request; print(urllib.request.urlopen('http://qdrant:6333/collections/baseline').status)"
        assert (
            subprocess.check_output(qdrant + [check_collection], text=True).strip()
            == "200"
        )
        check_point = (
            "import json,urllib.request; "
            "print(json.load(urllib.request.urlopen('http://qdrant:6333/collections/baseline/points/1'))"
            "['result']['payload']['text'])"
        )
        assert (
            subprocess.check_output(qdrant + [check_point], text=True).strip()
            == "baseline"
        )
        first_rollbacks = list(tmp_path.glob("baseline-rollback-*"))
        assert len(first_rollbacks) == 1
        first_manifest = (first_rollbacks[0] / "manifest.json").read_bytes()
        subprocess.run(
            postgres + ["UPDATE snapshot_test SET value = 'changed again'"], check=True
        )
        subprocess.run(document + ["printf changed-again > /data/test.txt"], check=True)
        subprocess.run(restore, check=True)
        assert len(list(tmp_path.glob("baseline-rollback-*"))) == 2
        assert (first_rollbacks[0] / "manifest.json").read_bytes() == first_manifest
        subprocess.run(
            compose + ["up", "-d", "--wait", "postgres", "qdrant", "redis"], check=True
        )
        assert (
            subprocess.check_output(
                postgres + ["SELECT value FROM snapshot_test"], text=True
            ).strip()
            == "baseline"
        )
        assert (
            subprocess.check_output(
                document + ["cat /data/test.txt"], text=True
            ).strip()
            == "baseline"
        )
        recover = [
            sys.executable,
            str(COMMAND),
            "recover",
            str(first_rollbacks[0]),
            "--project",
            project,
            "--context",
            context,
            "--confirm-offline-recovery",
        ]
        refused = subprocess.run(recover, capture_output=True, text=True, check=False)
        assert refused.returncode != 0
        assert "running" in refused.stderr.lower()
        subprocess.run(
            postgres
            + [
                "INSERT INTO documents VALUES ('processing'); INSERT INTO messages VALUES ('pending')"
            ],
            check=True,
        )
        stranded = subprocess.run(restore, capture_output=True, text=True, check=False)
        assert stranded.returncode != 0
        assert "unfinished" in stranded.stderr.lower()
        subprocess.run(redis + ["SET", "preserved-job", "queued"], check=True)
        subprocess.run(compose + ["stop", "postgres", "qdrant", "redis"], check=True)
        busy = project + "-foreign-volume-user"
        try:
            subprocess.run(
                docker
                + [
                    "run",
                    "-d",
                    "--name",
                    busy,
                    "--network",
                    "none",
                    "--mount",
                    f"type=volume,src={project}_pgdata,dst=/data",
                    "python:3.13-slim",
                    "sleep",
                    "300",
                ],
                check=True,
            )
            refused = subprocess.run(
                recover, capture_output=True, text=True, check=False
            )
            assert refused.returncode != 0
            assert "another container uses" in refused.stderr.lower()
        finally:
            subprocess.run(
                docker + ["rm", "-f", busy], check=False, stdout=subprocess.DEVNULL
            )
        # Simulate an interrupted replacement that leaves PostgreSQL unstartable.
        damaged_pg = docker + [
            "run",
            "--rm",
            "--network",
            "none",
            "--mount",
            f"type=volume,src={project}_pgdata,dst=/data",
            "--entrypoint",
            "sh",
            "pgvector/pgvector:pg17",
            "-c",
        ]
        subprocess.run(damaged_pg + ["rm /data/PG_VERSION"], check=True)
        subprocess.run(document + ["printf damaged > /data/test.txt"], check=True)
        subprocess.run(recover, check=True)
        assert (first_rollbacks[0] / "manifest.json").read_bytes() == first_manifest
        assert (
            len(list(tmp_path.glob(first_rollbacks[0].name + "-pre-recovery-*"))) == 1
        )
        subprocess.run(
            compose + ["up", "-d", "--wait", "postgres", "qdrant", "redis"], check=True
        )
        assert (
            subprocess.check_output(
                postgres + ["SELECT value FROM snapshot_test"], text=True
            ).strip()
            == "changed"
        )
        assert (
            subprocess.check_output(
                document + ["cat /data/test.txt"], text=True
            ).strip()
            == "changed"
        )
        assert (
            subprocess.check_output(redis + ["GET", "preserved-job"], text=True).strip()
            == "queued"
        )
    finally:
        for service in ("api", "worker-query"):
            subprocess.run(
                docker + ["rm", f"{project}-{service}-1"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        subprocess.run(compose + ["down", "--volumes", "--remove-orphans"], check=False)
