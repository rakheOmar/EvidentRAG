import shutil
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest


@pytest.mark.skipif(
    sys.platform != "win32" or shutil.which("pwsh") is None,
    reason="Windows PowerShell required",
)
def test_job_closes_orphaned_descendants_without_touching_unrelated_process(
    tmp_path: Path,
):
    root = Path(__file__).resolve().parents[3]
    marker = tmp_path / "child.txt"
    output = tmp_path / "out.log"
    error = tmp_path / "err.log"
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        script = f"""
        . '{root / "dev-job.ps1"}'
        $job = New-DevJob
        $command = '$p = Start-Process -PassThru -FilePath "{sys.executable}" -ArgumentList "-c", "import time;time.sleep(60)"; [IO.File]::WriteAllText("{marker}", $p.Id)'
        $wrapper = Start-DevJobProcess $job (Get-Location).Path 'pwsh' @('-NoProfile', '-Command', $command) '{output}' '{error}'
        $wrapper.WaitForExit()
        if (!(Test-Path '{marker}')) {{ throw "child did not start: $(Get-Content '{error}' -Raw)" }}
        $childId = [int](Get-Content '{marker}')
        if (!(Get-Process -Id $childId -ErrorAction SilentlyContinue)) {{ throw "child exited prematurely" }}
        Close-DevJob $job
        for ($i = 0; $i -lt 50 -and (Get-Process -Id $childId -ErrorAction SilentlyContinue); $i++) {{ Start-Sleep -Milliseconds 100 }}
        if (Get-Process -Id $childId -ErrorAction SilentlyContinue) {{ throw "orphan survived" }}
        """
        result = subprocess.run(
            ["pwsh", "-NoProfile", "-Command", script],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert unrelated.poll() is None
    finally:
        unrelated.terminate()
        unrelated.wait(timeout=10)


@pytest.mark.skipif(
    sys.platform != "win32" or shutil.which("pwsh") is None,
    reason="Windows PowerShell required",
)
def test_job_kills_descendant_when_owning_launcher_is_killed(tmp_path: Path):
    root = Path(__file__).resolve().parents[3]
    marker = tmp_path / "child.txt"
    script = f"""
    . '{root / "dev-job.ps1"}'
    $job = New-DevJob
    $command = '$p = Start-Process -PassThru -FilePath "{sys.executable}" -ArgumentList "-c", "import time;time.sleep(60)"; [IO.File]::WriteAllText("{marker}", $p.Id)'
    $wrapper = Start-DevJobProcess $job (Get-Location).Path 'pwsh' @('-NoProfile', '-Command', $command) '{tmp_path / "out.log"}' '{tmp_path / "err.log"}'
    $wrapper.WaitForExit()
    Start-Sleep -Seconds 60
    """
    launcher = subprocess.Popen(
        ["pwsh", "-NoProfile", "-Command", script],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(100):
            if marker.exists():
                break
            assert launcher.poll() is None, "launcher exited before starting child"
            time.sleep(0.1)
        assert marker.exists()
        child = int(marker.read_text())
        launcher.kill()
        launcher.wait(timeout=10)
        for _ in range(50):
            result = subprocess.run(
                ["tasklist", "/FI", f"PID eq {child}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                check=True,
            )
            if f'"{child}"' not in result.stdout:
                break
            time.sleep(0.1)
        else:
            pytest.fail("job descendant survived launcher termination")
    finally:
        if launcher.poll() is None:
            launcher.kill()
            launcher.wait(timeout=10)


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is unavailable")
def test_launcher_reports_missing_configuration_before_starting_services(
    tmp_path: Path,
):
    root = Path(__file__).resolve().parents[3]
    result = subprocess.run(
        [
            "pwsh",
            "-NoProfile",
            "-File",
            str(root / "dev.ps1"),
            "-EnvFile",
            str(tmp_path / "missing.env"),
        ],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode != 0
    assert "Copy .env.example" in result.stderr


def _unused_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows launcher required")
def test_concurrent_launchers_do_not_inspect_or_create_same_project(tmp_path: Path):
    root = Path(__file__).resolve().parents[3]
    project = f"test-{uuid.uuid4().hex}"
    env_file = tmp_path / "local.env"
    env_file.write_text("POSTGRES_USER=test\n")
    entered = tmp_path / "entered"
    release = tmp_path / "release"
    second_call = tmp_path / "second-call"
    first_script = f"""
    function global:docker {{
        [IO.File]::WriteAllText('{entered}', 'entered')
        while (!(Test-Path '{release}')) {{ Start-Sleep -Milliseconds 100 }}
        throw 'test complete'
    }}
    & '{root / "dev.ps1"}' -EnvFile '{env_file}' -Project '{project}' -ApiPort {_unused_port()} -FrontendPort {_unused_port()}
    """
    second_script = f"""
    function global:docker {{ [IO.File]::WriteAllText('{second_call}', 'unsafe'); throw 'unexpected inspection' }}
    & '{root / "dev.ps1"}' -EnvFile '{env_file}' -Project '{project}' -ApiPort {_unused_port()} -FrontendPort {_unused_port()}
    """
    first = subprocess.Popen(
        ["pwsh", "-NoProfile", "-Command", first_script],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(200):
            if entered.exists():
                break
            assert first.poll() is None
            time.sleep(0.1)
        assert entered.exists()
        second = subprocess.run(
            ["pwsh", "-NoProfile", "-Command", second_script],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert second.returncode != 0
        assert "another launcher" in second.stderr.lower()
        assert not second_call.exists()
    finally:
        release.touch()
        first.wait(timeout=20)


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is unavailable")
def test_launcher_rejects_empty_postgres_credentials_before_docker(tmp_path: Path):
    root = Path(__file__).resolve().parents[3]
    env_file = tmp_path / "local.env"
    env_file.write_text("POSTGRES_USER=\n")
    called = tmp_path / "docker-called"
    script = f"""
    $env:POSTGRES_USER = 'from_parent'
    function global:docker {{ [IO.File]::WriteAllText('{called}', 'unsafe'); throw 'unexpected docker' }}
    & '{root / "dev.ps1"}' -EnvFile '{env_file}' -ApiPort {_unused_port()} -FrontendPort {_unused_port()}
    """
    result = subprocess.run(
        ["pwsh", "-NoProfile", "-Command", script],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode != 0
    assert "POSTGRES_USER" in result.stderr
    assert "empty" in result.stderr.lower()
    assert not called.exists()


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is unavailable")
def test_launcher_rejects_inherited_empty_postgres_credential(tmp_path: Path):
    root = Path(__file__).resolve().parents[3]
    env_file = tmp_path / "local.env"
    env_file.write_text("LOG_LEVEL=INFO\n")
    called = tmp_path / "docker-called"
    script = f"""
    [Environment]::SetEnvironmentVariable('POSTGRES_PASSWORD', '')
    if (-not [Environment]::GetEnvironmentVariables().Contains('POSTGRES_PASSWORD')) {{ Write-Output 'EMPTY_UNSUPPORTED'; exit 0 }}
    function global:docker {{ [IO.File]::WriteAllText('{called}', 'unsafe'); throw 'unexpected docker' }}
    & '{root / "dev.ps1"}' -EnvFile '{env_file}' -ApiPort {_unused_port()} -FrontendPort {_unused_port()}
    """
    result = subprocess.run(
        ["pwsh", "-NoProfile", "-Command", script],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    # Older PowerShell versions cannot represent an inherited empty value.
    if "EMPTY_UNSUPPORTED" in result.stdout:
        pytest.skip("PowerShell does not preserve empty environment variables")
    assert not called.exists()
    assert "POSTGRES_PASSWORD" in result.stderr
    assert "empty" in result.stderr.lower()


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is unavailable")
def test_launcher_selects_env_file_for_compose_interpolation(tmp_path: Path):
    root = Path(__file__).resolve().parents[3]
    env_file = tmp_path / "selected.env"
    env_file.write_text("POSTGRES_USER=from_file\n")
    calls = tmp_path / "calls.txt"
    script = f"""
    function global:docker {{
        Add-Content -LiteralPath '{calls}' -Value ($args -join '|')
        $global:LASTEXITCODE = 0
        if ($args[0] -eq 'compose') {{ throw 'intercepted' }}
    }}
    & '{root / "dev.ps1"}' -EnvFile '{env_file}' -Project 'test-{uuid.uuid4().hex}' -ApiPort {_unused_port()} -FrontendPort {_unused_port()}
    """
    subprocess.run(
        ["pwsh", "-NoProfile", "-Command", script],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert f"--env-file|{env_file}" in calls.read_text()


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is unavailable")
def test_launcher_uses_selected_env_file_over_parent_environment(tmp_path: Path):
    root = Path(__file__).resolve().parents[3]
    env_file = tmp_path / "local.env"
    env_file.write_text("POSTGRES_USER=from_file\n")
    output = tmp_path / "observed.txt"
    script = f"""
    $env:POSTGRES_USER = 'from_parent'
    function global:docker {{
        [IO.File]::WriteAllText('{output}', "$env:POSTGRES_USER/$env:PYTHON_DOTENV_DISABLED")
        throw 'intercepted'
    }}
    & '{root / "dev.ps1"}' -EnvFile '{env_file}' -ApiPort {_unused_port()} -FrontendPort {_unused_port()}
    """
    subprocess.run(
        ["pwsh", "-NoProfile", "-Command", script],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert output.read_text() == "from_file/1"


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is unavailable")
def test_launcher_preserves_explicit_empty_value_for_child(tmp_path: Path):
    root = Path(__file__).resolve().parents[3]
    env_file = tmp_path / "local.env"
    env_file.write_text("GEMINI_API_KEY=\n")
    output = tmp_path / "observed.txt"
    script = f"""
    $env:GEMINI_API_KEY = 'from_parent'
    function global:docker {{
        & '{sys.executable}' -c "import os,sys; open(sys.argv[1], 'w').write(repr(os.environ.get('GEMINI_API_KEY', 'missing')))" '{output}'
        throw 'intercepted'
    }}
    & '{root / "dev.ps1"}' -EnvFile '{env_file}' -ApiPort {_unused_port()} -FrontendPort {_unused_port()}
    """
    result = subprocess.run(
        ["pwsh", "-NoProfile", "-Command", script],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if output.exists():
        assert output.read_text() == "''"
    else:
        assert "cannot preserve the empty setting GEMINI_API_KEY" in result.stderr


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is unavailable")
def test_launcher_refuses_existing_compose_project_without_changing_it(tmp_path: Path):
    root = Path(__file__).resolve().parents[3]
    env_file = tmp_path / "local.env"
    env_file.write_text("POSTGRES_USER=from_file\n")
    calls = tmp_path / "calls.txt"
    script = f"""
    function global:docker {{
        Add-Content -LiteralPath '{calls}' -Value ($args -join ' ')
        $global:LASTEXITCODE = 0
        if ($args[0] -eq 'ps') {{ 'existing-container' }}
        if ($args[0] -eq 'compose') {{ throw 'unexpected compose call' }}
    }}
    & '{root / "dev.ps1"}' -EnvFile '{env_file}' -ApiPort {_unused_port()} -FrontendPort {_unused_port()}
    """
    result = subprocess.run(
        ["pwsh", "-NoProfile", "-Command", script],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode != 0
    assert "already exists" in result.stderr
    assert " up " not in calls.read_text()


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is unavailable")
@pytest.mark.parametrize("unhealthy", ["postgres", "redis", "qdrant"])
def test_launcher_refuses_unhealthy_recorded_infrastructure(
    tmp_path: Path, unhealthy: str
):
    root = Path(__file__).resolve().parents[3]
    project = f"test-{uuid.uuid4().hex}"
    marker = root / "logs" / "infrastructure" / f"{project}.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text('{"postgres":"pg-id","qdrant":"q-id","redis":"r-id"}')
    env_file = tmp_path / "local.env"
    env_file.write_text("POSTGRES_USER=from_file\n")
    calls = tmp_path / "calls.txt"
    script = f"""
    function global:docker {{
        Add-Content -LiteralPath '{calls}' -Value ($args -join ' ')
        $global:LASTEXITCODE = 0
        $all = $args -join ' '
        if ($all -match 'ps -aq') {{ 'pg-id'; 'q-id'; 'r-id' }}
        elseif ($all -match 'volume ls') {{ 'volume-id' }}
        elseif ($all -match 'service=postgres') {{ 'pg-id' }}
        elseif ($all -match 'service=qdrant') {{ 'q-id' }}
        elseif ($all -match 'service=redis') {{ 'r-id' }}
        elseif ($all -match 'config --hash') {{ 'service hash' }}
        elseif ($all -match 'State.Health') {{
            if (('{unhealthy}' -eq 'postgres' -and $all -match 'pg-id') -or ('{unhealthy}' -eq 'redis' -and $all -match 'r-id')) {{ 'unhealthy' }} else {{ 'healthy' }}
        }}
        elseif ($args[0] -eq 'inspect') {{ 'hash' }}
        else {{ throw 'unexpected docker call' }}
    }}
    function global:Invoke-WebRequest {{
        if ('{unhealthy}' -eq 'qdrant') {{ throw 'not ready' }}
        return @{{ StatusCode = 200 }}
    }}
    function global:Start-Process {{ throw 'started unhealthy services' }}
    & '{root / "dev.ps1"}' -EnvFile '{env_file}' -Project '{project}' -ApiPort {_unused_port()} -FrontendPort {_unused_port()}
    """
    try:
        result = subprocess.run(
            ["pwsh", "-NoProfile", "-Command", script],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert result.returncode != 0
        assert unhealthy in result.stderr.lower()
        assert " up " not in calls.read_text()
    finally:
        marker.unlink()


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is unavailable")
def test_launcher_automatically_reuses_its_recorded_matching_infrastructure(
    tmp_path: Path,
):
    root = Path(__file__).resolve().parents[3]
    project = f"test-{uuid.uuid4().hex}"
    marker = root / "logs" / "infrastructure" / f"{project}.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text('{"postgres":"pg-id","qdrant":"q-id","redis":"r-id"}')
    env_file = tmp_path / "local.env"
    env_file.write_text("POSTGRES_USER=from_file\n")
    calls = tmp_path / "calls.txt"
    started = tmp_path / "started.txt"
    script = f"""
    function global:docker {{
        Add-Content -LiteralPath '{calls}' -Value ($args -join ' ')
        $global:LASTEXITCODE = 0
        $all = $args -join ' '
        if ($all -match 'ps -aq') {{ 'pg-id'; 'q-id'; 'r-id' }}
        elseif ($all -match 'volume ls') {{ 'volume-id' }}
        elseif ($all -match 'service=postgres') {{ 'pg-id' }}
        elseif ($all -match 'service=qdrant') {{ 'q-id' }}
        elseif ($all -match 'service=redis') {{ 'r-id' }}
        elseif ($all -match 'config --hash') {{ 'service hash' }}
        elseif ($all -match 'State.Health') {{ 'healthy' }}
        elseif ($args[0] -eq 'inspect') {{ 'hash' }}
        else {{ throw 'unexpected docker call' }}
    }}
    function global:Invoke-WebRequest {{ return @{{ StatusCode = 200 }} }}
    function global:Start-Process {{ [IO.File]::WriteAllText('{started}', 'yes'); throw 'intercepted' }}
    & '{root / "dev.ps1"}' -EnvFile '{env_file}' -Project '{project}' -ApiPort {_unused_port()} -FrontendPort {_unused_port()}
    """
    try:
        result = subprocess.run(
            ["pwsh", "-NoProfile", "-Command", script],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert started.exists(), result.stderr
        assert " up " not in calls.read_text()
    finally:
        marker.unlink()


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is unavailable")
@pytest.mark.parametrize("eventually_ready", [True, False])
def test_fresh_infrastructure_waits_for_qdrant_before_local_processes(
    tmp_path: Path, eventually_ready: bool
):
    root = Path(__file__).resolve().parents[3]
    project = f"test-{uuid.uuid4().hex}"
    marker = root / "logs" / "infrastructure" / f"{project}.json"
    env_file = tmp_path / "local.env"
    env_file.write_text("POSTGRES_USER=from_file\n")
    attempts = tmp_path / "attempts.txt"
    started = tmp_path / "started.txt"
    script = f"""
    function global:docker {{
        $global:LASTEXITCODE = 0
        if (($args -join ' ') -match 'ps -q ') {{ 'container-id' }}
    }}
    $global:readinessAttempts = 0
    function global:Invoke-WebRequest {{
        $global:readinessAttempts++
        [IO.File]::WriteAllText('{attempts}', "$global:readinessAttempts")
        if ('{eventually_ready}' -eq 'True' -and $global:readinessAttempts -ge 3) {{ return @{{ StatusCode = 200 }} }}
        throw 'not ready'
    }}
    function global:Start-Sleep {{}}
    function global:Start-Process {{ [IO.File]::WriteAllText('{started}', 'yes'); throw 'intercepted' }}
    & '{root / "dev.ps1"}' -EnvFile '{env_file}' -Project '{project}' -ApiPort {_unused_port()} -FrontendPort {_unused_port()}
    """
    try:
        result = subprocess.run(
            ["pwsh", "-NoProfile", "-Command", script],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert attempts.exists(), "Qdrant readiness was never checked"
        if eventually_ready:
            assert int(attempts.read_text()) == 3
            assert started.exists(), result.stderr
        else:
            assert 1 < int(attempts.read_text()) <= 60
            assert not started.exists()
            assert "qdrant" in result.stderr.lower()
            assert "not ready" in result.stderr.lower()
            assert marker.exists(), "created infrastructure must remain recorded"
    finally:
        marker.unlink(missing_ok=True)


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is unavailable")
def test_launcher_writes_logs_in_a_new_session_directory(tmp_path: Path):
    root = Path(__file__).resolve().parents[3]
    project = f"test-{uuid.uuid4().hex}"
    marker = root / "logs" / "infrastructure" / f"{project}.json"
    env_file = tmp_path / "local.env"
    env_file.write_text("POSTGRES_USER=from_file\n")
    output = tmp_path / "observed.txt"
    script = f"""
    function global:docker {{
        $global:LASTEXITCODE = 0
        if (($args -join ' ') -match 'ps -q ') {{ 'container-id' }}
    }}
    function global:Invoke-WebRequest {{ return @{{ StatusCode = 200 }} }}
    function global:Start-Process {{
        param($FilePath, $ArgumentList, $WorkingDirectory, [switch]$PassThru, [switch]$NoNewWindow, $RedirectStandardOutput, $RedirectStandardError)
        [IO.File]::WriteAllText('{output}', $RedirectStandardOutput)
        throw 'intercepted'
    }}
    & '{root / "dev.ps1"}' -EnvFile '{env_file}' -Project '{project}' -ApiPort {_unused_port()} -FrontendPort {_unused_port()}
    """
    try:
        result = subprocess.run(
            ["pwsh", "-NoProfile", "-Command", script],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    finally:
        marker.unlink(missing_ok=True)
    assert output.exists(), result.stderr
    log_path = Path(output.read_text())
    assert log_path.name == "backend.log"
    assert log_path.parent.parent == root / "logs"
    assert log_path.parent.name.startswith("session-")
