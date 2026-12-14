"""Exercise the GUI entry point and its real console subprocess on Windows."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Requires native Windows")


@pytest.mark.parametrize("exit_code", [0, 7])
def test_hidden_keepalive_preserves_output_and_exit_code(tmp_path, exit_code):
    config = tmp_path / "中文 startup ' folder"
    config.mkdir()
    probe = config / "probe.py"
    probe.write_text(
        "import ctypes, json\n"
        "console = ctypes.windll.kernel32.GetConsoleWindow()\n"
        "print(json.dumps({'console': console}))\n",
        encoding="utf-8",
    )
    script = config / "start-windows-webcodex.ps1"
    script.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        "[Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)\n"
        "& $env:WEBCODEX_TEST_PYTHON (Join-Path $PSScriptRoot 'probe.py')\n"
        f"exit {exit_code}\n",
        encoding="utf-8-sig",
    )
    launcher = Path(__file__).resolve().parents[1] / "examples/windows/start-hidden.py"
    result = subprocess.run(
        [str(Path(sys.executable).with_name("pythonw.exe")), str(launcher), str(config)],
        env={**os.environ, "WEBCODEX_TEST_PYTHON": sys.executable},
        timeout=30,
        check=False,
    )
    assert result.returncode == exit_code
    output = (config / "logs/keepalive-launcher.log").read_text(encoding="utf-8-sig")
    assert json.loads(output) == {"console": 0}


def test_server_recovery_decision_without_running_startup():
    source = Path(__file__).resolve().parents[1] / "examples/windows/start-windows-webcodex.ps1"
    script = r"""
$Source = $env:WEBCODEX_TEST_STARTUP
$ErrorActionPreference = 'Stop'
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile(
    $Source, [ref]$tokens, [ref]$errors
)
if ($errors.Count) { throw ($errors | Out-String) }
$definition = $ast.Find({
    param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
    $node.Name -eq 'Test-ServerNeedsStart'
}, $true)
if (-not $definition) { throw 'Missing recovery decision' }
. ([scriptblock]::Create($definition.Extent.Text))
function Test-ServerHealth { return $script:health }
function Test-ServerListener { return $script:listener }
function Wait-ServerHealth {
    $script:waits++
    if ($script:listenerRecovers) { $script:listener = $true }
    return $script:recovers
}
function Check([string]$Name, [bool]$Existing, [bool]$Health,
               [bool]$Listener, [bool]$Recovers, [bool]$ListenerRecovers,
               [bool]$Expected, [int]$ExpectedWaits) {
    $script:health = $Health
    $script:listener = $Listener
    $script:recovers = $Recovers
    $script:listenerRecovers = $ListenerRecovers
    $script:waits = 0
    $actual = Test-ServerNeedsStart $Existing
    if ($actual -ne $Expected -or $script:waits -ne $ExpectedWaits) {
        throw "$Name failed: start=$actual waits=$script:waits"
    }
    Write-Output "$Name PASS"
}
Check 'healthy' $true $true $true $false $false $false 0
Check 'listening-but-slow' $true $false $true $false $false $false 0
Check 'alive-without-listener' $true $false $false $false $false $true 1
Check 'startup-recovered' $true $false $false $true $true $false 1
Check 'listener-recovered' $true $false $false $false $true $false 1
Check 'missing-process' $false $false $false $false $false $true 0
"""
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        env={**os.environ, "WEBCODEX_TEST_STARTUP": str(source)},
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count(" PASS") == 6
