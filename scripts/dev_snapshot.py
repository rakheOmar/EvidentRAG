"""Capture and restore an offline baseline of the Docker development stack."""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "docker-compose.dev.yml"
VOLUMES = ("pgdata", "qdrant_storage", "document_storage")
ARCHIVES = {f"{name}.tar" for name in ("pgdata", "qdrant_storage", "document_storage")}
RUNTIME_KEYS = (
    "GEMINI_EMBEDDING_MODEL",
    "GEMINI_EMBEDDING_DIMENSIONS",
    "EVIDENCE_COLLECTION_NAME",
    "DOCUMENT_STORAGE_PATH",
    "POSTGRES_HOST",
    "POSTGRES_PORT",
    "POSTGRES_DB",
    "QDRANT_URL",
    "REDIS_URL",
)


def check_application_endpoints(services: dict) -> None:
    if not {"postgres", "api", "worker-query"} <= services.keys():
        raise ValueError(
            "postgres, api and worker-query containers are required to validate endpoints"
        )

    def environment(name: str) -> dict[str, str]:
        return dict(
            entry.split("=", 1)
            for entry in services[name]["Config"]["Env"]
            if "=" in entry
        )

    database = environment("postgres").get("POSTGRES_DB", "postgres")
    expected = {
        "POSTGRES_HOST": "postgres",
        "POSTGRES_PORT": "5432",
        "POSTGRES_DB": database,
        "QDRANT_URL": "http://qdrant:6333",
        "REDIS_URL": "redis://redis:6379/0",
        "DOCUMENT_STORAGE_PATH": "/app/data/documents",
    }
    for name in ("api", "worker-query"):
        if any(environment(name).get(key) != value for key, value in expected.items()):
            raise ValueError(f"{name} has unsupported storage endpoint configuration")


def runtime_fingerprint(services: dict) -> str:
    configs = {}
    for name in ("api", "worker-query"):
        if name not in services:
            raise ValueError(
                f"missing {name} container; effective runtime settings unavailable"
            )
        env = dict(
            entry.split("=", 1)
            for entry in services[name]["Config"]["Env"]
            if "=" in entry
        )
        configs[name] = {key: env.get(key) for key in RUNTIME_KEYS}
    if configs["api"] != configs["worker-query"]:
        raise ValueError("api and worker-query runtime settings differ")
    return hashlib.sha256(json.dumps(configs, sort_keys=True).encode()).hexdigest()


def check_network_configuration(name: str, service: dict, project: str) -> None:
    if (
        service["HostConfig"]["NetworkMode"] != f"{project}_default"
        or service["HostConfig"].get("PortBindings")
        or service["HostConfig"].get("PublishAllPorts")
        or any((service["NetworkSettings"]["Ports"] or {}).values())
    ):
        raise ValueError(f"{name} must not have published ports or host networking")
    if set(service["NetworkSettings"]["Networks"]) != {f"{project}_default"}:
        raise ValueError(f"unexpected {name} network attachments")


def checksum(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def code_checksum() -> str:
    digest = hashlib.sha256()
    files = [
        COMPOSE,
        ROOT / "server/pyproject.toml",
        ROOT / "server/uv.lock",
        ROOT / "server/Dockerfile",
        ROOT / "server/alembic.ini",
    ]
    for directory in ("server/app", "server/migrations"):
        files.extend(
            p
            for p in (ROOT / directory).rglob("*")
            if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"
        )
    for path in sorted(files):
        digest.update(path.relative_to(ROOT).as_posix().encode())
        digest.update(bytes.fromhex(checksum(path)))
    return digest.hexdigest()


def schema_checksum() -> str:
    digest = hashlib.sha256()
    files = [ROOT / "server/app/infrastructure/db/models.py"]
    files.extend(
        p
        for p in (ROOT / "server/migrations").rglob("*.py")
        if "__pycache__" not in p.parts
    )
    for path in sorted(files):
        digest.update(path.relative_to(ROOT).as_posix().encode())
        digest.update(bytes.fromhex(checksum(path)))
    return digest.hexdigest()


def compatible(
    manifest: dict,
    images: dict,
    code: str,
    schema: str,
    runtime: str,
    allow_code_changes: bool,
) -> bool:
    return (
        manifest["images"] == images
        and manifest.get("schema_sha256") == schema
        and manifest.get("runtime_sha256") == runtime
        and (manifest["code_sha256"] == code or allow_code_changes)
    )


def check_archive(path: Path) -> None:
    with tarfile.open(path, "r:") as archive:
        for member in archive:
            if (
                member.name.startswith("/")
                or ".." in member.name.split("/")
                or not (member.isfile() or member.isdir())
            ):
                raise ValueError(f"unsafe archive member in {path.name}: {member.name}")


def validate_manifest(baseline: Path) -> dict:
    try:
        manifest = json.loads((baseline / "manifest.json").read_text(encoding="utf-8"))
        if manifest.get("version") != 3 or set(manifest["archives"]) != ARCHIVES:
            raise ValueError("unsupported version or incomplete archive set")
        if set(manifest["images"]) != {
            "postgres",
            "qdrant",
            "redis",
            "api",
            "worker-query",
        } or not isinstance(manifest["code_sha256"], str):
            raise ValueError("missing compatibility information")
        for name, expected in manifest["archives"].items():
            if not isinstance(expected, str) or not re.fullmatch(
                r"[0-9a-f]{64}", expected
            ):
                raise ValueError(f"invalid checksum for {name}")
            path = baseline / name
            if path.is_symlink() or checksum(path) != expected:
                raise ValueError(f"checksum mismatch for {name}")
            check_archive(path)
        return manifest
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        tarfile.TarError,
    ) as exc:
        raise ValueError(f"invalid baseline manifest: {exc}") from exc


class Target:
    def __init__(self, context: str, project: str):
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", project):
            raise ValueError("invalid project name")
        self.command = ["docker", "--context", context]
        self.project = project

    def run(self, *args: str, **kwargs):
        return subprocess.run(self.command + list(args), check=True, **kwargs)

    def text(self, *args: str) -> str:
        return self.run(*args, stdout=subprocess.PIPE, text=True).stdout.strip()

    def inspect(self, *args: str):
        return json.loads(self.text(*args))

    def volume(self, name: str) -> str:
        return f"{self.project}_{name}"

    def validate(self):
        ids = self.text(
            "ps", "-aq", "--filter", f"label=com.docker.compose.project={self.project}"
        ).splitlines()
        if not ids:
            raise ValueError("no containers for selected project")
        containers = self.inspect("inspect", *ids)
        services = {}
        for container in containers:
            labels = container["Config"]["Labels"] or {}
            if (
                Path(
                    labels.get("com.docker.compose.project.config_files", "")
                ).resolve()
                != COMPOSE.resolve()
                or labels.get("com.docker.compose.oneoff", "").lower() == "true"
            ):
                raise ValueError(
                    "container does not belong to the development Compose file"
                )
            service = labels.get("com.docker.compose.service")
            if service in services:
                raise ValueError(f"multiple containers for {service}")
            services[service] = container
        check_application_endpoints(services)
        for service, name, destination in (
            ("postgres", "pgdata", "/var/lib/postgresql/data"),
            ("qdrant", "qdrant_storage", "/qdrant/storage"),
            ("api", "document_storage", "/app/data/documents"),
            ("worker-query", "document_storage", "/app/data/documents"),
        ):
            if service not in services:
                if service in ("postgres", "qdrant"):
                    raise ValueError(f"missing {service} container")
                continue
            mounts = [
                m
                for m in services[service]["Mounts"]
                if m["Destination"] == destination
            ]
            if (
                len(mounts) != 1
                or mounts[0]["Type"] != "volume"
                or mounts[0]["Name"] != self.volume(name)
            ):
                raise ValueError(f"unexpected {service} storage mount")
        if "redis" not in services:
            raise ValueError("missing redis container")
        redis = services["redis"]
        for name in ("postgres", "qdrant", "redis"):
            service = services[name]
            check_network_configuration(name, service, self.project)
            networks = service["NetworkSettings"]["Networks"]
            for network_name in networks:
                attached = (
                    self.inspect("network", "inspect", network_name)[0].get(
                        "Containers"
                    )
                    or {}
                )
                known = {c["Id"] for c in containers}
                if any(container_id not in known for container_id in attached):
                    raise ValueError(
                        f"another container is attached to the {name} network"
                    )
        if redis["Config"]["Image"] != "redis:7-alpine" or redis["Config"]["Cmd"] != [
            "redis-server"
        ]:
            raise ValueError("unexpected Redis image or command")
        redis_mounts = [m for m in redis["Mounts"] if m["Destination"] == "/data"]
        if (
            len(redis_mounts) != 1
            or redis_mounts[0]["Type"] != "volume"
            or not redis_mounts[0]["RW"]
        ):
            raise ValueError("unexpected Redis data mount")
        redis_users = self.text(
            "ps", "-q", "--filter", f"volume={redis_mounts[0]['Name']}"
        ).splitlines()
        if any(not redis["Id"].startswith(user) for user in redis_users):
            raise ValueError("another container uses the Redis data volume")
        for name in VOLUMES:
            volume = self.inspect("volume", "inspect", self.volume(name))[0]
            labels = volume["Labels"] or {}
            if (
                volume["Driver"] != "local"
                or volume.get("Options")
                or labels.get("com.docker.compose.project") != self.project
                or labels.get("com.docker.compose.volume") != name
            ):
                raise ValueError(f"unsafe or foreign volume {self.volume(name)}")
            users = self.text(
                "ps", "-q", "--filter", f"volume={self.volume(name)}"
            ).splitlines()
            if any(
                not any(c["Id"].startswith(user) for c in containers) for user in users
            ):
                raise ValueError(f"another container uses {self.volume(name)}")
        return containers, services

    def stop(self, containers):
        for group in (
            {"web", "api", "worker-query"},
            {"ready", "postgres", "qdrant", "redis"},
        ):
            if "postgres" in group:
                _, services = self.validate()
                for name in ("postgres", "redis"):
                    if not services[name]["State"]["Running"]:
                        raise ValueError(
                            f"{name} must be running to verify a quiescent capture"
                        )
                qdrant = services["qdrant"]
                if not qdrant["State"]["Running"]:
                    raise ValueError(
                        "Qdrant must be running and ready before capture or restore"
                    )
                self.run(
                    "run",
                    "--rm",
                    "--pull",
                    "never",
                    "--read-only",
                    "--network",
                    f"container:{qdrant['Id']}",
                    "python:3.13-slim",
                    "python",
                    "-c",
                    "import urllib.request; assert urllib.request.urlopen('http://127.0.0.1:6333/readyz', timeout=5).status == 200",
                    stdout=subprocess.DEVNULL,
                )
                query = "SELECT (SELECT count(*) FROM documents WHERE status NOT IN ('ready','ready_with_warnings','failed','deleted')) + (SELECT count(*) FROM messages WHERE status IN ('pending','running'));"
                result = self.text(
                    "exec",
                    services["postgres"]["Id"],
                    "sh",
                    "-c",
                    'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "$1"',
                    "sh",
                    query,
                )
                if result != "0":
                    raise ValueError("unfinished documents or messages prevent capture")
                keyspace = self.text(
                    "exec",
                    services["redis"]["Id"],
                    "redis-cli",
                    "--raw",
                    "INFO",
                    "keyspace",
                )
                if "# Keyspace" not in keyspace or re.search(
                    r"(?m)^db\d+:keys=[1-9]", keyspace
                ):
                    raise ValueError(
                        "Redis must be empty before capture or restore; resolve queued jobs first"
                    )
            running = [
                c["Id"]
                for c in containers
                if c["State"]["Running"]
                and c["Config"]["Labels"].get("com.docker.compose.service") in group
            ]
            if running:
                self.run("stop", *running, stdout=subprocess.DEVNULL)
        containers, _ = self.validate()
        if any(c["State"]["Running"] for c in containers):
            raise ValueError("project containers are still running")
        if any(
            c["State"].get("OOMKilled") or c["State"]["ExitCode"] == 137
            for c in containers
        ):
            raise ValueError(
                "a project container was forcibly killed; consistency cannot be assured"
            )
        for name in VOLUMES:
            if self.text("ps", "-q", "--filter", f"volume={self.volume(name)}"):
                raise ValueError(f"volume in use: {name}")

    def archive(self, name: str, path: Path, image: str):
        with path.open("xb") as output:
            self.run(
                "run",
                "--rm",
                "--network",
                "none",
                "--read-only",
                "--pull",
                "never",
                "--mount",
                f"type=volume,src={self.volume(name)},dst=/data,readonly",
                "--entrypoint",
                "tar",
                image,
                "-C",
                "/data",
                "-cf",
                "-",
                ".",
                stdout=output,
            )
        check_archive(path)

    def replace(self, name: str, path: Path, image: str):
        if self.text("ps", "-q", "--filter", f"volume={self.volume(name)}"):
            raise ValueError(f"volume in use: {name}")
        with path.open("rb") as source:
            self.run(
                "run",
                "--rm",
                "-i",
                "--network",
                "none",
                "--read-only",
                "--pull",
                "never",
                "--mount",
                f"type=volume,src={self.volume(name)},dst=/data",
                "--entrypoint",
                "sh",
                image,
                "-c",
                "find /data -mindepth 1 -maxdepth 1 -exec rm -rf -- {} + && tar -C /data -xpf -",
                stdin=source,
            )

    def clear_redis(self, container: str):
        try:
            self.run("start", container, stdout=subprocess.DEVNULL)
            for _ in range(60):
                try:
                    if (
                        self.text("exec", container, "redis-cli", "--raw", "PING")
                        == "PONG"
                    ):
                        break
                except subprocess.CalledProcessError:
                    pass
                time.sleep(0.5)
            else:
                raise ValueError("Redis did not become ready")
            for command in (("FLUSHALL", "SYNC"), ("SAVE",)):
                if self.text("exec", container, "redis-cli", "--raw", *command) != "OK":
                    raise ValueError(f"Redis {' '.join(command)} failed")
        finally:
            self.run("stop", container, stdout=subprocess.DEVNULL)


def restore_volumes(
    target: Target, staged: Path, rollback: Path, image: str, redis: str
):
    try:
        for name in VOLUMES:
            target.replace(name, staged / f"{name}.tar", image)
        target.clear_redis(redis)
    except (OSError, subprocess.CalledProcessError, ValueError):
        print(
            f"Restore failed; attempting rollback from {rollback}. Redis may have been cleared.",
            file=sys.stderr,
        )
        for name in VOLUMES:
            target.replace(name, rollback / f"{name}.tar", image)
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("capture", "restore", "recover"))
    parser.add_argument("baseline")
    parser.add_argument("--project", required=True)
    parser.add_argument("--context", required=True)
    parser.add_argument("--confirm-restore", action="store_true")
    parser.add_argument("--confirm-offline-recovery", action="store_true")
    parser.add_argument(
        "--allow-code-changes",
        action="store_true",
        help="accept changed application code after reviewing storage compatibility",
    )
    args = parser.parse_args()
    if args.action == "capture" and Path(args.baseline).exists():
        parser.error("baseline destination already exists")
    if args.action == "restore" and not args.confirm_restore:
        parser.error("restore requires --confirm-restore")
    if args.action == "recover" and not args.confirm_offline_recovery:
        parser.error("recover requires --confirm-offline-recovery")
    baseline = Path(args.baseline)
    try:
        manifest = validate_manifest(baseline) if args.action != "capture" else None
        if manifest and manifest.get("target") != {
            "context": args.context,
            "project": args.project,
        }:
            raise ValueError("baseline target context or project does not match")
        target = Target(args.context, args.project)
        daemon = target.text("info", "--format", "{{.ID}}")
        if not daemon:
            raise ValueError("Docker daemon identity unavailable")
        if manifest and manifest.get("daemon") != daemon:
            raise ValueError("baseline Docker daemon identity does not match")
        containers, services = target.validate()
        images = {
            name: services[name]["Image"]
            for name in ("postgres", "qdrant", "redis", "api", "worker-query")
        }
        code = code_checksum()
        schema = schema_checksum()
        runtime = runtime_fingerprint(services)
        if manifest and not compatible(
            manifest, images, code, schema, runtime, args.allow_code_changes
        ):
            raise ValueError(
                "baseline incompatible with current images or application code"
            )
        if args.action == "recover":
            if any(c["State"]["Running"] for c in containers):
                raise ValueError(
                    "offline recovery requires all project containers stopped; running containers found"
                )
            for name in VOLUMES:
                if target.text("ps", "-q", "--filter", f"volume={target.volume(name)}"):
                    raise ValueError(f"volume in use: {name}")
            preserved = Path(
                tempfile.mkdtemp(
                    prefix=baseline.name + "-pre-recovery-", dir=baseline.parent
                )
            )
            print(f"Preserving current volume contents in {preserved}", flush=True)
            staged = preserved / "incoming"
            staged.mkdir()
            for name in ("manifest.json", *sorted(ARCHIVES)):
                shutil.copyfile(baseline / name, staged / name)
            if validate_manifest(staged) != manifest:
                raise ValueError("baseline changed while staging")
            for name in VOLUMES:
                target.archive(name, preserved / f"{name}.tar", images["postgres"])
            containers, _ = target.validate()
            if any(c["State"]["Running"] for c in containers):
                raise ValueError("project containers started during offline recovery")
            for name in VOLUMES:
                if target.text("ps", "-q", "--filter", f"volume={target.volume(name)}"):
                    raise ValueError(f"volume in use: {name}")
            for name in VOLUMES:
                target.replace(name, staged / f"{name}.tar", images["postgres"])
            print(
                "Offline recovery complete; stack remains stopped. Redis was not checked or cleared; reconcile its jobs before starting workers."
            )
            return
        target.stop(containers)
        if args.action == "capture":
            baseline.mkdir(mode=0o700)
            for name in VOLUMES:
                target.archive(name, baseline / f"{name}.tar", images["postgres"])
            manifest = {
                "version": 3,
                "target": {"context": args.context, "project": args.project},
                "daemon": daemon,
                "images": images,
                "code_sha256": code,
                "schema_sha256": schema,
                "runtime_sha256": runtime,
                "archives": {
                    f"{name}.tar": checksum(baseline / f"{name}.tar")
                    for name in VOLUMES
                },
            }
            (baseline / "manifest.json").write_text(
                json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
            )
            print(f"Baseline captured: {baseline}. Stack remains stopped.")
        else:
            rollback = Path(
                tempfile.mkdtemp(
                    prefix=baseline.name + "-rollback-", dir=baseline.parent
                )
            )
            staged = rollback / "incoming"
            staged.mkdir()
            for name in ("manifest.json", *sorted(ARCHIVES)):
                shutil.copyfile(baseline / name, staged / name)
            if validate_manifest(staged) != manifest:
                raise ValueError("baseline changed while staging")
            for name in VOLUMES:
                target.archive(name, rollback / f"{name}.tar", images["postgres"])
            rollback_manifest = {
                "version": 3,
                "target": {"context": args.context, "project": args.project},
                "daemon": daemon,
                "images": images,
                "code_sha256": code,
                "schema_sha256": schema,
                "runtime_sha256": runtime,
                "archives": {
                    f"{name}.tar": checksum(rollback / f"{name}.tar")
                    for name in VOLUMES
                },
            }
            (rollback / "manifest.json").write_text(
                json.dumps(rollback_manifest, indent=2) + "\n", encoding="utf-8"
            )
            restore_volumes(
                target, staged, rollback, images["postgres"], services["redis"]["Id"]
            )
            print(
                f"Baseline restored; Redis cleared. Stack remains stopped. Rollback: {rollback}"
            )
    except (
        OSError,
        ValueError,
        KeyError,
        subprocess.CalledProcessError,
        tarfile.TarError,
    ) as exc:
        parser.exit(1, f"dev snapshot failed: {exc}\n")


if __name__ == "__main__":
    main()
