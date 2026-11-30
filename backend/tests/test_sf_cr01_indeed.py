"""SF-CR-01: supervised child output, cleanup and evidence contract, without live capture."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from jolt import discovery_execution as execution


@pytest.fixture
def search_env(monkeypatch, tmp_path):
    monkeypatch.setattr(execution, "_repo_root", lambda: tmp_path)
    monkeypatch.setattr(execution.shutil, "which", lambda name: "pwsh")
    monkeypatch.setenv("JOLT_API_BASE_URL", "http://127.0.0.1:8123")
    return SimpleNamespace(
        definition_json=json.dumps(
            {"search_url": "https://es.indeed.com/jobs?q=synthetic", "max_pages": 99}
        ),
        max_jobs=200,
    )


def _real_child(monkeypatch, payload: bytes, result, *, returncode=0, verify_contract=True):
    real_popen = subprocess.Popen
    processes = []
    program = (
        "import json,sys,zipfile; "
        f"sys.stdout.buffer.write({payload!r}); sys.stdout.buffer.flush(); "
        "result=json.loads(sys.argv[2]); "
        "z=zipfile.ZipFile(sys.argv[1],'w') if result is not None else None; "
        "z.writestr('api_result.json',json.dumps(result)) if z is not None else None; "
        "z.close() if z is not None else None; "
        f"sys.exit({returncode})"
    )

    def fake_popen(command, **kwargs):
        assert command[command.index("-MaxJobs") + 1] == "200"
        assert command[command.index("-MaxPages") + 1] == "20"
        assert command[command.index("-ApiUrl") + 1] == "http://127.0.0.1:8123"
        if verify_contract:
            assert kwargs.get("encoding") == "utf-8"
            assert kwargs.get("errors") == "replace"
            assert kwargs["env"]["PYTHONUTF8"] == "1"
            assert kwargs["env"]["PYTHONIOENCODING"] == "utf-8"
        output_zip = command[command.index("-OutputZip") + 1]
        process = real_popen(
            [sys.executable, "-c", program, output_zip, json.dumps(result)], **kwargs
        )
        processes.append(process)
        return process

    monkeypatch.setattr(execution.subprocess, "Popen", fake_popen)
    return processes


def test_utf8_contract_and_progress(monkeypatch, search_env):
    payload = "Capturing H₃O⁺ · Médico\nProgress: page 2/20 · captured 17/200\n".encode()
    processes = _real_child(monkeypatch, payload, {"capture_run_id": "synthetic-run"})
    phases = []
    result = execution.run_indeed_saved_search(
        search_env, "utf8", phase_callback=lambda *args: phases.append(args)
    )
    assert result == "synthetic-run"
    assert ("starting_chrome", None, None) in phases
    assert ("capturing", 2, 17) in phases
    assert processes[0].returncode == 0
    assert processes[0].stdout.closed


def test_invalid_utf8_does_not_abort_or_lose_later_progress(monkeypatch, search_env):
    payload = b"bad byte \xff\n" + "Progress: page 1/20 · captured 5/200\n".encode()
    _real_child(monkeypatch, payload, {"capture_run_id": "synthetic-run"})
    phases = []
    assert (
        execution.run_indeed_saved_search(
            search_env, "invalid", phase_callback=lambda *args: phases.append(args)
        )
        == "synthetic-run"
    )
    assert ("capturing", 1, 5) in phases


def test_nonzero_child_exit_preserves_diagnostics(monkeypatch, search_env):
    processes = _real_child(monkeypatch, "error: Médico\n".encode(), None, returncode=7)
    with pytest.raises(RuntimeError, match="exit code 7.*Médico"):
        execution.run_indeed_saved_search(search_env, "nonzero")
    assert processes[0].returncode == 7
    assert processes[0].stdout.closed


def test_known_only_success_returns_none(monkeypatch, search_env):
    _real_child(
        monkeypatch,
        b"done\n",
        {
            "status": "no_new_jobs",
            "reason": "all_visible_offers_previously_verified",
            "unique_visible_count": 12,
        },
    )
    assert execution.run_indeed_saved_search(search_env, "known-only") is None


def test_extraction_gap_is_not_known_only_success(monkeypatch, search_env):
    _real_child(
        monkeypatch,
        b"done\n",
        {
            "status": "no_new_jobs",
            "reason": "all_visible_offers_previously_verified",
            "unique_visible_count": 0,
        },
    )
    with pytest.raises(RuntimeError, match="did not persist a capture run"):
        execution.run_indeed_saved_search(search_env, "gap")


class FakeStream:
    def __init__(self, *, error=None, lines=()):
        self.error = error
        self.lines = lines
        self.closed = False

    def __iter__(self):
        if self.error is not None:
            raise self.error
        return iter(self.lines)

    def close(self):
        self.closed = True


class FakeProcess:
    def __init__(self, stdout, *, returncode=None, kill_error=None, wait_error=None):
        self.stdout = stdout
        self.returncode = returncode
        self.kill_error = kill_error
        self.wait_error = wait_error
        self.kills = 0
        self.waits = []

    def poll(self):
        return self.returncode

    def kill(self):
        self.kills += 1
        self.returncode = -9
        if self.kill_error is not None:
            raise self.kill_error

    def wait(self, *, timeout):
        self.waits.append(timeout)
        if self.wait_error is not None:
            raise self.wait_error
        return self.returncode


def _bounded_fake_clock(monkeypatch):
    # On the original implementation the reader exception is lost. Ensure the
    # negative-control run cannot wait for the real one-hour deadline.
    clock = Mock(side_effect=[0, 0, 0, 0, 3601])
    monkeypatch.setattr(execution, "time", SimpleNamespace(monotonic=clock))


def test_reader_failure_propagates_and_reaps_active_child(monkeypatch, search_env):
    cause = OSError("synthetic reader error")
    process = FakeProcess(FakeStream(error=cause))
    monkeypatch.setattr(execution.subprocess, "Popen", Mock(return_value=process))
    _bounded_fake_clock(monkeypatch)
    with pytest.raises(RuntimeError, match="output reader failed") as exc:
        execution.run_indeed_saved_search(search_env, "read-failure")
    assert exc.value.__cause__ is cause
    assert process.kills == 1
    assert process.waits == [5]
    assert process.stdout.closed


def test_timeout_reaps_and_closes(monkeypatch, search_env):
    process = FakeProcess(FakeStream())
    monkeypatch.setattr(execution.subprocess, "Popen", Mock(return_value=process))
    clock = Mock(side_effect=[0, 3601])
    monkeypatch.setattr(execution, "time", SimpleNamespace(monotonic=clock))
    with pytest.raises(RuntimeError, match="timed out after 3600 seconds"):
        execution.run_indeed_saved_search(search_env, "timeout")
    assert process.kills == 1
    assert process.waits == [5]
    assert process.stdout.closed


def test_reader_failure_after_exit_does_not_kill_again(monkeypatch, search_env):
    cause = OSError("late output error")
    process = FakeProcess(FakeStream(error=cause), returncode=0)
    monkeypatch.setattr(execution.subprocess, "Popen", Mock(return_value=process))
    with pytest.raises(RuntimeError, match="output reader failed") as exc:
        execution.run_indeed_saved_search(search_env, "already-exited")
    assert exc.value.__cause__ is cause
    assert process.kills == 0
    assert process.waits == [5]
    assert process.stdout.closed


def test_cleanup_timeout_does_not_mask_reader_cause(monkeypatch, search_env, caplog):
    cause = OSError("reader error before cleanup")
    process = FakeProcess(
        FakeStream(error=cause), wait_error=subprocess.TimeoutExpired("synthetic", 5)
    )
    monkeypatch.setattr(execution.subprocess, "Popen", Mock(return_value=process))
    _bounded_fake_clock(monkeypatch)
    with pytest.raises(RuntimeError, match="output reader failed") as exc:
        execution.run_indeed_saved_search(search_env, "cleanup-error")
    assert exc.value.__cause__ is cause
    assert "process cleanup failed: TimeoutExpired" in caplog.text
    assert process.stdout.closed


def test_kill_race_does_not_skip_wait_or_mask_error(monkeypatch, search_env, caplog):
    cause = OSError("reader error before exit race")
    process = FakeProcess(FakeStream(error=cause), kill_error=ProcessLookupError())
    monkeypatch.setattr(execution.subprocess, "Popen", Mock(return_value=process))
    _bounded_fake_clock(monkeypatch)
    with pytest.raises(RuntimeError, match="output reader failed") as exc:
        execution.run_indeed_saved_search(search_env, "kill-race")
    assert exc.value.__cause__ is cause
    assert process.waits == [5]
    assert "process termination failed: ProcessLookupError" in caplog.text


def test_phase_callback_failure_cleans_child(monkeypatch, search_env):
    process = FakeProcess(FakeStream(lines=("Chrome is ready.\n",)))
    monkeypatch.setattr(execution.subprocess, "Popen", Mock(return_value=process))

    def callback(phase, page, count):
        if phase == "waiting_results":
            raise ValueError("synthetic persistence failure")

    with pytest.raises(ValueError, match="synthetic persistence failure"):
        execution.run_indeed_saved_search(search_env, "callback-failure", phase_callback=callback)
    assert process.kills == 1
    assert process.waits == [5]
    assert process.stdout.closed


def _wrapper_block(source: str, name: str) -> str:
    return source.split(f"# SF-CR-01 UTF8 {name} BEGIN", 1)[1].split(
        f"# SF-CR-01 UTF8 {name} END", 1
    )[0]


def test_powershell_native_utf8_contract(tmp_path):
    # No Chrome or Indeed. Parse the real wrapper and exercise its exact encoding
    # setup/restore statements in a separate PowerShell -> Python child process.
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if shell is None:
        pytest.skip("PowerShell unavailable; native encoding test not executed")
    wrapper = Path(__file__).resolve().parents[2] / "tools" / "run-indeed-chrome-capture.ps1"
    source = wrapper.read_text(encoding="utf-8-sig")
    writer = tmp_path / "writer.py"
    writer.write_text(
        'print("Progress: page 2/20 " + chr(183) + " captured 17/200")\n', encoding="ascii"
    )
    probe = tmp_path / "probe.ps1"
    probe.write_text(
        "param([string]$Wrapper, [string]$Python, [string]$Writer)\n"
        '$ErrorActionPreference = "Stop"\n'
        "$tokens = $null; $errors = $null\n"
        "[System.Management.Automation.Language.Parser]::ParseFile("
        "$Wrapper, [ref]$tokens, [ref]$errors) | Out-Null\n"
        "if ($errors.Count -gt 0) { throw ($errors | Out-String) }\n"
        + _wrapper_block(source, "SAVE")
        + "\ntry {\n"
        + _wrapper_block(source, "SET")
        + "\n    & $Python -u $Writer\n"
        + "    if ($LASTEXITCODE -ne 0) { throw 'native writer failed' }\n"
        + "} finally {\n"
        + _wrapper_block(source, "RESTORE")
        + "\n}\n"
        + "if ($env:PYTHONUTF8 -ne $PreviousPythonUTF8) { throw 'UTF8 not restored' }\n"
        + "if ($env:PYTHONIOENCODING -ne $PreviousPythonIOEncoding) { throw 'IO not restored' }\n"
        + "if ([Console]::OutputEncoding.CodePage -ne $PreviousConsoleOutputEncoding.CodePage) "
        + "{ throw 'console encoding not restored' }\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            shell,
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(probe),
            str(wrapper),
            sys.executable,
            str(writer),
        ],
        capture_output=True,
        timeout=30,
        check=True,
    )
    assert "Progress: page 2/20 · captured 17/200" in result.stdout.decode("utf-8")


def test_cleanup_does_not_block_closing_pipe_owned_by_descendant(caplog):
    process = FakeProcess(Mock())
    reader = Mock(ident=1)
    reader.is_alive.return_value = True
    execution._cleanup_indeed_process(process, reader)
    assert process.kills == 1
    assert process.waits == [5]
    reader.join.assert_called_once_with(timeout=2)
    process.stdout.close.assert_not_called()
    assert "output reader did not stop" in caplog.text
