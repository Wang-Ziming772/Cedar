"""Windows launcher packaging contracts."""

from __future__ import annotations

import shutil
import socket
import subprocess
import sys
import time
import venv
from pathlib import Path
from textwrap import dedent

import pytest

ROOT = Path(__file__).resolve().parents[2]
INSTALLER = ROOT / "scripts" / "install-windows-launcher.ps1"


def _powershell_literal(value: Path | str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _probe_unavailable_local_url(port: int) -> subprocess.CompletedProcess[str]:
    helper = ROOT / "scripts" / "native-runtime.ps1"
    command = (
        "$ErrorActionPreference = 'Stop'; "
        f". {_powershell_literal(helper)}; "
        "$timer = [Diagnostics.Stopwatch]::StartNew(); "
        f"$available = Test-CedarLocalUrl -Url 'http://127.0.0.1:{port}/healthz' "
        "-TimeoutSeconds 1; $timer.Stop(); "
        "if ($available) { exit 5 }; "
        "if ($timer.Elapsed.TotalSeconds -ge 1.8) { exit 6 }; exit 0"
    )
    return subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            command,
        ],
        capture_output=True,
        check=False,
        text=True,
        timeout=10,
    )


def test_installer_exposes_safe_test_mode() -> None:
    script = INSTALLER.read_text(encoding="utf-8")

    assert "[switch]$SkipShortcut" in script
    assert "WScript.Shell" in script
    assert "--project-root" in script
    assert "--diagnose" in script
    assert "build-windows-desktop.ps1" in script
    assert "desktop\\Cedar.exe" in script
    assert "cedar-shortcut.ico" in script


def test_build_uses_windows_framework_compiler_without_dotnet_sdk() -> None:
    script = (ROOT / "scripts" / "build-windows-desktop.ps1").read_text(
        encoding="utf-8"
    )

    assert "csc.exe" in script
    assert "/target:winexe" in script
    assert "dotnet publish" not in script


def test_native_start_script_uses_local_qdrant_and_uvicorn_without_docker() -> None:
    script = (ROOT / "scripts" / "start.ps1").read_text(encoding="utf-8")

    assert "docker compose" not in script
    assert "Get-CedarQdrantPath" in script
    assert "$QdrantEndpoint.Url + '/healthz'" in script
    assert "$env:QDRANT__SERVICE__HTTP_PORT = [string]$QdrantEndpoint.HttpPort" in script
    assert "uvicorn" in script
    assert "HF_HOME" not in script
    assert "Get-CedarModelCachePath" not in script
    assert '"qdrant-error.log"' in script
    assert "for ($Attempt = 1; $Attempt -le 300; $Attempt++)" in script
    assert script.count("-WindowStyle Hidden") == 2


def test_launcher_waits_for_health_independently_of_start_script() -> None:
    coordinator = (
        ROOT / "launcher" / "Cedar.Launcher" / "StartupCoordinator.cs"
    ).read_text(encoding="utf-8")

    assert '"-NoWait"' in coordinator
    assert "WaitForReadyAsync" in coordinator
    assert "Cedar did not become ready within 10 minutes" in coordinator


def test_launcher_close_and_exit_run_the_same_complete_shutdown_flow() -> None:
    build = (ROOT / "scripts" / "build-windows-desktop.ps1").read_text("utf-8")
    assert "ShutdownCoordinator.cs" in build
    desktop = (ROOT / "launcher" / "Cedar.Desktop" / "DesktopWindow.cs").read_text(encoding="utf-8")
    closing = desktop.split("protected override void OnFormClosing", 1)[1].split(
        "private async Task ExitAsync", 1
    )[0]
    assert "await ExitAsync()" in closing
    assert "Hide()" not in closing


def test_native_runtime_records_owned_processes_and_stop_script_validates_them() -> None:
    start_script = (ROOT / "scripts" / "start.ps1").read_text(encoding="utf-8")
    stop_script = (ROOT / "scripts" / "stop.ps1").read_text(encoding="utf-8")
    runtime = (ROOT / "scripts" / "native-runtime.ps1").read_text(encoding="utf-8")

    assert '-PassThru' in start_script
    assert 'cedar-api.pid.json' in start_script
    assert 'qdrant.pid.json' in start_script
    assert 'StartTimeUtc' in start_script
    assert 'ConvertTo-Json' in start_script
    assert "\"--app-dir\", ('\"{0}\"' -f $ProjectRoot)" in start_script
    assert "\"--config-path\", ('\"{0}\"' -f $QdrantConfig)" in start_script
    assert 'Test-CedarOwnedProcess' in stop_script
    assert 'Stop-CedarOwnedProcess' in stop_script
    assert 'Read-CedarProcessIdentity' in start_script
    assert 'Read-CedarProcessIdentity' in stop_script
    assert 'ExpectedStartTimeUtc' in stop_script
    assert 'Test-CedarProcessStartTime' in runtime
    assert 'Test-CedarCommandArgument' in runtime
    assert (
        "Test-CedarOwnedProcess -ProcessId $ProcessId -Kind $Kind "
        "-ExpectedStartTimeUtc $ExpectedStartTimeUtc"
    ) in stop_script
    assert '$ObservedStartTimeUtc' in stop_script
    assert 'catch {' in stop_script
    assert 'Stop-CedarOwnedProcess -ProcessId ([int]$Identity.ProcessId)' in stop_script
    assert 'Get-NetTCPConnection' in stop_script
    assert 'taskkill' not in stop_script.lower()
    assert '$null = $Process.Handle' in stop_script and '$Process.Kill()' in stop_script
    assert 'Assert-CedarPortOwnership -Port $QdrantEndpoint.HttpPort' in start_script
    assert 'Stop-CedarFromPort -Port $QdrantEndpoint.HttpPort' in stop_script


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh.exe"])
def test_process_identity_keeps_exact_start_time(shell: str, tmp_path: Path) -> None:
    if shutil.which(shell) is None:
        pytest.skip(f"{shell} is unavailable")
    helper = _powershell_literal(ROOT / "scripts" / "native-runtime.ps1")
    path = _powershell_literal(tmp_path / "identity.json")
    command = dedent(f"""
        $ErrorActionPreference = 'Stop'
        . {helper}
        $Stamp = Get-CedarProcessStartTimeUtc -ProcessId $PID
        @{{ProcessId=$PID; StartTimeUtc=$Stamp}} | ConvertTo-Json |
            Set-Content -LiteralPath {path} -Encoding UTF8
        $Identity = Read-CedarProcessIdentity -Path {path}
        $MatchesProcess = Test-CedarProcessStartTime -ProcessId $Identity.ProcessId `
            -ExpectedStartTimeUtc $Identity.StartTimeUtc
        if ($Identity.StartTimeUtc -cne $Stamp -or -not $MatchesProcess) {{
            throw "The recorded process start time changed."
        }}
    """)
    subprocess.run(
        [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
        capture_output=True,
        check=True,
        timeout=10,
    )


@pytest.mark.skipif(
    shutil.which("powershell.exe") is None,
    reason="native Windows process argument probe requires Windows PowerShell",
)
def test_stop_script_identifies_owned_commands_with_spaces(tmp_path: Path) -> None:
    stop = ROOT / "scripts" / "native-runtime.ps1"
    project = tmp_path / "Cedar installation"
    config = project / "config" / "qdrant" / "production.yaml"
    command = (
        "$ErrorActionPreference = 'Stop'; "
        f"$file = {_powershell_literal(stop)}; "
        "$tree = [System.Management.Automation.Language.Parser]::ParseFile("
        "$file, [ref]$null, [ref]$null); "
        "$definition = $tree.Find({ param($node) "
        "$node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and "
        "$node.Name -eq 'Test-CedarCommandArgument' }, $true); "
        ". ([scriptblock]::Create($definition.Extent.Text)); "
        f"$rootPath = {_powershell_literal(project)}; "
        f"$configPath = {_powershell_literal(config)}; "
        "$api = '-m uvicorn app.main:app --app-dir \"{0}\" --port 8080' -f $rootPath; "
        "$qdrant = 'qdrant.exe --config-path \"{0}\"' -f $configPath; "
        "if (-not (Test-CedarCommandArgument $api '--app-dir' $rootPath)) { exit 4 }; "
        "if (-not (Test-CedarCommandArgument $qdrant '--config-path' $configPath)) { exit 5 }; "
        "if (Test-CedarCommandArgument $api '--app-dir' ($rootPath + ' old')) { exit 6 }; exit 0"
    )
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command", command],
        capture_output=True, check=False, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(
    sys.platform != "win32" or shutil.which("powershell.exe") is None,
    reason="native Windows stop probe requires Windows PowerShell",
)
def test_stop_function_checks_the_listening_venv_process_identity(tmp_path: Path) -> None:
    project = tmp_path / "Cedar installation"
    venv_dir = project / ".venv"
    venv.EnvBuilder(with_pip=False).create(venv_dir)
    wrong_project = tmp_path / "Another installation"
    wrong_venv_dir = wrong_project / ".venv"
    wrong_venv_dir.mkdir(parents=True)
    shutil.copyfile(venv_dir / "pyvenv.cfg", wrong_venv_dir / "pyvenv.cfg")

    (project / "uvicorn.py").write_text(
        dedent("""\
        import os
        import socket
        import sys
        import time
        from pathlib import Path

        port = int(sys.argv[sys.argv.index("--port") + 1])
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", port))
            listener.listen()
            pid_file = Path("listener.pid.tmp")
            pid_file.write_text(str(os.getpid()), encoding="ascii")
            pid_file.replace("listener.pid")
            time.sleep(20)
        """),
        encoding="utf-8",
    )
    with socket.socket() as candidate:
        candidate.bind(("127.0.0.1", 0))
        port = int(candidate.getsockname()[1])
    assert port != 6333

    server = subprocess.Popen(
        [
            str(venv_dir / "Scripts" / "python.exe"),
            "-E",
            "-m",
            "uvicorn",
            "app.main:app",
            "--app-dir",
            str(project),
            "--port",
            str(port),
        ],
        cwd=project,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    try:
        pid_file = project / "listener.pid"
        deadline = time.monotonic() + 5
        while not pid_file.exists() and server.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert pid_file.is_file(), "The temporary listener did not start."
        listener_pid = int(pid_file.read_text(encoding="ascii"))

        runtime = ROOT / "scripts" / "native-runtime.ps1"
        stop = ROOT / "scripts" / "stop.ps1"
        command = f"""
        $ErrorActionPreference = 'Stop'
        . {_powershell_literal(runtime)}
        $stopPath = {_powershell_literal(stop)}
        $tree = [System.Management.Automation.Language.Parser]::ParseFile(
            $stopPath, [ref]$null, [ref]$null)
        $definition = $tree.Find({{ param($node)
            $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
                $node.Name -eq 'Stop-CedarOwnedProcess'
        }}, $true)
        . ([scriptblock]::Create($definition.Extent.Text))
        $ProjectRoot = {_powershell_literal(project)}
        $Python = Get-CedarPythonPath $ProjectRoot
        $HttpPort = {port}
        $Stopped = [System.Collections.Generic.HashSet[int]]::new()
        $targetProcess = Get-Process -Id {listener_pid}
        $null = $targetProcess.Handle
        $started = $targetProcess.StartTime.ToUniversalTime()
        $correctStartTime = $started.ToString('o')
        $staleStartTime = $started.AddMinutes(-1).ToString('o')
        $identity = @{{
            ProcessId = $targetProcess.Id
            Kind = 'api'
            RequireProjectArgument = $true
        }}

        Stop-CedarOwnedProcess @identity -ExpectedStartTimeUtc $staleStartTime
        if ($targetProcess.HasExited) {{ throw 'A stale start time stopped the listener.' }}

        $ProjectRoot = {_powershell_literal(wrong_project)}
        Stop-CedarOwnedProcess @identity -ExpectedStartTimeUtc $correctStartTime
        if ($targetProcess.HasExited) {{ throw 'The wrong project path stopped the listener.' }}

        $ProjectRoot = {_powershell_literal(project)}
        Stop-CedarOwnedProcess @identity -ExpectedStartTimeUtc $correctStartTime
        if (-not $targetProcess.HasExited -or -not $Stopped.Contains($targetProcess.Id)) {{
            throw 'The stop function did not stop its own listener.'
        }}
        """
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True,
            check=False,
            text=True,
            timeout=12,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        server.wait(timeout=3)
    finally:
        if server.poll() is None:
            try:
                server.wait(timeout=21)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=3)


def test_startup_script_finishes_ownership_record_before_cancellation() -> None:
    coordinator = (
        ROOT / "launcher" / "Cedar.Launcher" / "StartupCoordinator.cs"
    ).read_text(encoding="utf-8")

    assert "ProcessRunner.RunAsync(" in coordinator
    assert "CancellationToken.None" in coordinator


def test_native_runtime_helper_resolves_project_local_dependencies() -> None:
    helper = ROOT / "scripts" / "native-runtime.ps1"

    assert helper.exists()
    script = helper.read_text(encoding="utf-8")
    assert ".venv\\Scripts\\python.exe" in script
    assert "tools\\qdrant\\qdrant.exe" in script
    assert "data\\qdrant" in script


@pytest.mark.skipif(
    sys.platform != "win32" or shutil.which("powershell.exe") is None,
    reason="native Qdrant configuration probe requires Windows PowerShell",
)
def test_native_qdrant_endpoint_reads_dotenv_and_process_environment(tmp_path: Path) -> None:
    project = tmp_path / "Qdrant settings"
    project.mkdir()
    (project / ".env").write_text(
        'export QDRANT_URL="http://localhost:46320/" # local clone\n', encoding="utf-8"
    )
    helper = ROOT / "scripts" / "native-runtime.ps1"
    command = f"""
    $ErrorActionPreference = 'Stop'
    . {_powershell_literal(helper)}
    $ProjectRoot = {_powershell_literal(project)}
    $env:QDRANT_URL = $null
    $endpoint = Get-CedarQdrantEndpoint {_powershell_literal(tmp_path)}
    if ($endpoint.HttpPort -ne 6333 -or $endpoint.Url -ne 'http://127.0.0.1:6333') {{ exit 4 }}
    $endpoint = Get-CedarQdrantEndpoint $ProjectRoot
    if ($endpoint.HttpPort -ne 46320 -or $endpoint.Url -ne 'http://127.0.0.1:46320') {{ exit 5 }}
    $env:QDRANT_URL = 'http://[::1]:46322'
    $endpoint = Get-CedarQdrantEndpoint $ProjectRoot
    if ($endpoint.HttpPort -ne 46322 -or $endpoint.Url -ne 'http://[::1]:46322') {{ exit 6 }}
    function Get-NetTCPConnection {{
        [CmdletBinding()]
        param([string]$State, [int]$LocalPort)
        if ($LocalPort -eq 46321) {{ return [pscustomobject]@{{ LocalPort = $LocalPort }} }}
    }}
    $env:QDRANT__SERVICE__GRPC_PORT = $null
    if ((Get-CedarQdrantGrpcPort -HttpPort 46320 -ApiPort 18080) -ne 46319) {{ exit 7 }}
    $env:QDRANT__SERVICE__GRPC_PORT = '46324'
    if ((Get-CedarQdrantGrpcPort -HttpPort 46320 -ApiPort 18080) -ne 46324) {{ exit 8 }}
    $env:QDRANT_URL = 'http://example.test:46324'
    try {{ $null = Get-CedarQdrantEndpoint $ProjectRoot }} catch {{
        if ($_.Exception.Message -match 'QDRANT_URL.*loopback') {{ exit 0 }}
        throw
    }}
    exit 9
    """
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True,
        check=False,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_first_run_does_not_request_model_files():
    setup = (ROOT / "launcher/Cedar.Desktop/FirstRunDialog.cs").read_text("utf-8")
    assert "EMBEDDING_PROVIDER=none" in setup
    assert "RERANKER_PROVIDER=none" in setup
    assert "EMBEDDING_DEVICE=" not in setup
    lock = (ROOT / "uv.lock").read_text("utf-8")
    for package in ("torch", "transformers", "sentence-transformers", "huggingface-hub"):
        assert f'name = "{package}"' not in lock


@pytest.mark.skipif(
    shutil.which("powershell.exe") is None,
    reason="native Windows runtime probe requires Windows PowerShell",
)
def test_native_runtime_rejects_an_unavailable_local_url_quickly() -> None:
    with socket.socket() as candidate:
        candidate.bind(("127.0.0.1", 0))
        port = int(candidate.getsockname()[1])

    result = _probe_unavailable_local_url(port)

    assert result.returncode == 0, result.stderr
