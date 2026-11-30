from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from queue import Empty, Queue
from uuid import uuid4

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from jolt.database import DiscoveryExecution, DiscoverySavedSearch, utc_now
from jolt.errors import JoltNotFoundError


class DiscoveryExecutionCreateRequest(BaseModel):
    source: str
    saved_search_id: str


class DiscoveryExecutionResponse(BaseModel):
    id: str
    source: str
    saved_search_id: str
    label: str
    status: str
    capture_run_id: str | None
    current_page: int
    pages_visited: int
    captured_count: int
    target_jobs: int
    max_pages: int
    error: str
    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _response(execution: DiscoveryExecution) -> DiscoveryExecutionResponse:
    return DiscoveryExecutionResponse(
        id=execution.id,
        source=execution.source,
        saved_search_id=execution.saved_search_id,
        label=execution.label_snapshot,
        status=execution.status,
        capture_run_id=execution.capture_run_id,
        current_page=execution.current_page,
        pages_visited=execution.pages_visited,
        captured_count=execution.captured_count,
        target_jobs=execution.target_jobs,
        max_pages=execution.max_pages,
        error=execution.error,
        started_at=execution.started_at,
        completed_at=execution.completed_at,
        created_at=execution.created_at,
    )


def list_discovery_executions(session: Session) -> list[DiscoveryExecutionResponse]:
    rows = session.scalars(
        select(DiscoveryExecution).order_by(
            DiscoveryExecution.created_at.desc(),
            DiscoveryExecution.id.desc(),
        )
    ).all()
    return [_response(row) for row in rows]


def get_discovery_execution(
    session: Session,
    execution_id: str,
) -> DiscoveryExecutionResponse:
    execution = session.get(DiscoveryExecution, execution_id)
    if execution is None:
        raise JoltNotFoundError("Discovery execution was not found.")
    return _response(execution)


def create_discovery_execution(
    session: Session,
    request: DiscoveryExecutionCreateRequest,
) -> DiscoveryExecutionResponse:
    if request.source not in {"indeed", "infojobs", "jobgether"}:
        raise ValueError(
            "This execution endpoint supports Indeed, InfoJobs and Jobgether saved searches only."
        )

    search = session.get(DiscoverySavedSearch, request.saved_search_id)
    if search is None or search.source != request.source:
        raise JoltNotFoundError("Saved discovery search was not found.")
    if not search.enabled:
        raise ValueError("Disabled discovery searches cannot be executed.")

    active = session.scalar(
        select(DiscoveryExecution.id)
        .where(
            DiscoveryExecution.source == request.source,
            DiscoveryExecution.status.in_(
                ("queued", "starting_chrome", "waiting_results", "capturing")
            ),
        )
        .limit(1)
    )
    if active is not None:
        raise ValueError(f"Another {request.source} discovery execution is already active.")

    definition = json.loads(search.definition_json)
    max_pages = max(
        1, min(20 if request.source == "indeed" else 10, int(definition.get("max_pages", 3) or 3))
    )
    if request.source in {"infojobs", "jobgether"}:
        max_pages = 1

    now = utc_now()
    execution = DiscoveryExecution(
        id=str(uuid4()),
        source=search.source,
        saved_search_id=search.id,
        label_snapshot=search.label,
        status="queued",
        capture_run_id=None,
        current_page=0,
        pages_visited=0,
        captured_count=0,
        target_jobs=(
            min(search.max_jobs, 5)
            if request.source in {"infojobs", "jobgether"}
            else search.max_jobs
        ),
        max_pages=max_pages,
        error="",
        started_at=None,
        completed_at=None,
        created_at=now,
    )
    session.add(execution)
    session.commit()
    return _response(execution)


def recover_interrupted_discovery_executions(session: Session) -> int:
    rows = list(
        session.scalars(
            select(DiscoveryExecution).where(
                DiscoveryExecution.status.in_(
                    ("queued", "starting_chrome", "waiting_results", "capturing")
                )
            )
        ).all()
    )
    if not rows:
        return 0
    now = utc_now()
    for row in rows:
        row.status = "failed"
        row.error = (
            "Discovery execution was interrupted because the JOLT backend stopped or restarted."
        )
        row.completed_at = now
    session.commit()
    return len(rows)


def _capture_run_id(output_zip: Path) -> str | None:
    if not output_zip.exists():
        raise RuntimeError("Indeed execution finished without creating its evidence package.")
    with zipfile.ZipFile(output_zip) as archive:
        result = json.loads(archive.read("api_result.json"))
    # No new capture exists when every visible job has been verified previously.
    # Never treat validation errors or extraction gaps as known-only success.
    if (
        result.get("status") == "no_new_jobs"
        and result.get("reason") == "all_visible_offers_previously_verified"
        and result.get("unique_visible_count", 0) > 0
    ):
        return None
    capture_run_id = str(result.get("capture_run_id", "") or "")
    if not capture_run_id:
        error = str(result.get("error", "") or result.get("response", "") or "")
        raise RuntimeError(
            "Indeed execution did not persist a capture run." + (f" {error}" if error else "")
        )
    return capture_run_id


def _cleanup_indeed_process(process: subprocess.Popen[str], reader: threading.Thread) -> None:
    """Reap the directly supervised process without masking its primary error."""
    logger = logging.getLogger(__name__)
    try:
        if process.poll() is None:
            process.kill()
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Indeed supervisor process termination failed: %s", type(exc).__name__)
    try:
        process.wait(timeout=5)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Indeed supervisor process cleanup failed: %s", type(exc).__name__)

    if reader.ident is not None:
        reader.join(timeout=2)
    if reader.is_alive():
        # A descendant may still own the pipe. Closing a stream while its reader
        # holds the IO lock can block indefinitely. Do not kill unrelated Chrome.
        logger.warning("Indeed output reader did not stop after bounded cleanup.")
        return
    if process.stdout is not None:
        try:
            process.stdout.close()
        except (OSError, ValueError) as exc:
            logger.warning("Indeed supervisor stream cleanup failed: %s", type(exc).__name__)


def run_indeed_saved_search(
    search: DiscoverySavedSearch,
    execution_id: str,
    *,
    api_url: str | None = None,
    phase_callback: Callable[[str, int | None, int | None], None] | None = None,
) -> str | None:
    api_url = api_url or os.environ.get("JOLT_API_BASE_URL", "http://127.0.0.1:8000")
    definition = json.loads(search.definition_json)
    search_url = str(definition.get("search_url", "") or "").strip()
    if not search_url:
        raise ValueError("Indeed saved search is missing search_url.")
    max_pages = int(definition.get("max_pages", 3) or 3)
    max_pages = max(1, min(20, max_pages))

    shell = shutil.which("pwsh") or shutil.which("powershell")
    if shell is None:
        raise RuntimeError("PowerShell is required to run supervised Indeed discovery.")

    root = _repo_root()
    evidence_dir = root / ".jolt" / "discovery-executions" / execution_id
    evidence_dir.mkdir(parents=True, exist_ok=True)
    output_zip = evidence_dir / "indeed_capture.zip"
    script = root / "tools" / "run-indeed-chrome-capture.ps1"

    command = [
        shell,
        "-NoProfile",
        "-File",
        str(script),
        "-SearchUrl",
        search_url,
        "-MaxJobs",
        str(search.max_jobs),
        "-MaxPages",
        str(max_pages),
        "-ApiUrl",
        api_url,
        "-OutputZip",
        str(output_zip),
        "-SkipSync",
    ]
    if phase_callback is not None:
        phase_callback("starting_chrome", None, None)

    process = subprocess.Popen(
        command,
        cwd=root,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
        bufsize=1,
    )
    output_lines: list[str] = []
    output_queue: Queue[str | Exception | None] = Queue()

    def read_output() -> None:
        try:
            assert process.stdout is not None
            for line in process.stdout:
                output_queue.put(line.rstrip())
        except Exception as exc:
            output_queue.put(exc)
        finally:
            output_queue.put(None)

    reader = threading.Thread(target=read_output, daemon=True)
    try:
        reader.start()

        deadline = time.monotonic() + 3600
        stream_finished = False
        while True:
            if time.monotonic() >= deadline:
                raise RuntimeError("Indeed supervised capture timed out after 3600 seconds.")

            try:
                text_line = output_queue.get(timeout=0.25)
            except Empty:
                pass
            else:
                if isinstance(text_line, Exception):
                    raise RuntimeError(
                        f"Indeed output reader failed: {type(text_line).__name__}."
                    ) from text_line
                if text_line is None:
                    stream_finished = True
                elif text_line:
                    output_lines.append(text_line)
                    if len(output_lines) > 200:
                        output_lines = output_lines[-200:]
                    normalized = text_line.casefold()
                    if phase_callback is not None:
                        progress = re.search(
                            r"^progress: page (\d+)/(\d+) · captured (\d+)/(\d+)$",
                            normalized,
                        )
                        if progress is not None:
                            phase_callback(
                                "capturing",
                                int(progress.group(1)),
                                int(progress.group(3)),
                            )
                        elif (
                            "chrome is ready" in normalized
                            or "waiting for visible indeed job results" in normalized
                        ):
                            phase_callback("waiting_results", None, None)
                        elif (
                            normalized.startswith("page ")
                            or "opening indeed results page" in normalized
                            or "jolt is attached to google chrome" in normalized
                        ):
                            phase_callback("capturing", None, None)

            returncode = process.poll()
            if returncode is not None and stream_finished:
                break

        if returncode != 0:
            diagnostic = "\n".join(output_lines[-80:])
            raise RuntimeError(
                f"Indeed supervised capture failed with exit code {returncode}."
                + (f" {diagnostic}" if diagnostic else "")
            )
        return _capture_run_id(output_zip)
    finally:
        _cleanup_indeed_process(process, reader)


def run_infojobs_saved_search(
    search: DiscoverySavedSearch,
    execution_id: str,
    *,
    phase_callback: Callable[[str, int | None, int | None], None] | None = None,
) -> str | None:
    """Run a bounded supervised InfoJobs listing through its existing evidence pipeline.

    The operator can use the isolated Chrome window if InfoJobs needs authentication.
    A blocked listing fails truthfully; no job is promoted without validated detail.
    """
    from urllib.parse import urlparse

    definition = json.loads(search.definition_json)
    search_url = str(definition.get("search_url", "") or "").strip()
    parsed = urlparse(search_url)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in {"www.infojobs.net", "infojobs.net"}
        or (
            parsed.path.rstrip("/") != "/ofertas-trabajo"
            and not parsed.path.startswith("/ofertas-trabajo/")
        )
    ):
        raise ValueError("InfoJobs requires an HTTPS InfoJobs listing URL.")

    shell = shutil.which("pwsh") or shutil.which("powershell")
    if shell is None:
        raise RuntimeError("PowerShell is required to open the supervised InfoJobs browser.")

    root = _repo_root()
    evidence_dir = root / ".jolt" / "discovery-executions" / execution_id
    evidence_dir.mkdir(parents=True, exist_ok=True)
    capture_path = evidence_dir / "infojobs_observations.json"
    import_path = evidence_dir / "infojobs_import.json"
    max_jobs = min(5, max(1, search.max_jobs))

    if phase_callback is not None:
        phase_callback("starting_chrome", None, None)
    launch = subprocess.run(
        [
            shell,
            "-NoProfile",
            "-File",
            str(root / "tools" / "infojobs-browser.ps1"),
            "-Mode",
            "Open",
            "-SearchUrl",
            search_url,
        ],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if launch.returncode != 0:
        raise RuntimeError(
            "InfoJobs Chrome could not open: " + (launch.stderr or launch.stdout)[-1500:]
        )

    if phase_callback is not None:
        phase_callback("waiting_results", None, None)
    capture = subprocess.run(
        [
            sys.executable,
            "-m",
            "jolt.infojobs_supervised_capture",
            "--cdp-endpoint",
            "http://127.0.0.1:9223",
            "--search-url",
            search_url,
            "--limit",
            str(max_jobs),
            "--output",
            str(capture_path),
        ],
        cwd=root / "backend",
        capture_output=True,
        text=True,
        timeout=210,
        check=False,
    )
    if capture.returncode != 0:
        diagnostic = capture_path.read_text(encoding="utf-8") if capture_path.exists() else ""
        raise RuntimeError(
            "InfoJobs did not expose enough reliable job detail. "
            "Check the isolated Chrome listing and try again. "
            + (diagnostic or capture.stderr or capture.stdout)[-1800:]
        )

    from jolt.infojobs_observations import inspect_offer

    raw_report = json.loads(capture_path.read_text(encoding="utf-8"))
    accepted: list[dict] = []
    for offer in raw_report.get("offers", []):
        try:
            inspect_offer(offer)
        except (TypeError, ValueError, AttributeError):
            continue
        accepted.append(offer)
    if not accepted:
        raise RuntimeError(
            "InfoJobs returned no job descriptions meeting JOLT's evidence checks. "
            "The original read-only report was retained."
        )
    prepared_path = evidence_dir / "infojobs_validated_offers.json"
    prepared_path.write_text(
        json.dumps({**raw_report, "offers": accepted}, ensure_ascii=False),
        encoding="utf-8",
    )
    if phase_callback is not None:
        phase_callback("capturing", 1, len(accepted))
    imported = subprocess.run(
        [
            sys.executable,
            "-m",
            "jolt.infojobs_operational_run",
            "--input",
            str(prepared_path),
            "--commit",
            "--output",
            str(import_path),
        ],
        cwd=root / "backend",
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    if imported.returncode != 0 or not import_path.exists():
        raise RuntimeError(
            "InfoJobs evidence validation/import failed: "
            + (imported.stderr or imported.stdout)[-1800:]
        )
    result = json.loads(import_path.read_text(encoding="utf-8"))
    if result.get("review_inbox_verified", 0) < 1:
        raise RuntimeError("InfoJobs did not produce any reviewable job opportunities.")
    return result.get("capture_run_id")


def run_jobgether_saved_search(
    search: DiscoverySavedSearch,
    execution_id: str,
    *,
    phase_callback: Callable[[str, int | None, int | None], None] | None = None,
) -> str | None:
    """Capture a supervised Jobgether search and import only complete descriptions."""
    from urllib.parse import urlparse

    from jolt.jobgether_preview import jobgether_identity

    definition = json.loads(search.definition_json)
    search_url = str(definition.get("search_url", "") or "").strip()
    parsed = urlparse(search_url)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in {"jobgether.com", "www.jobgether.com"}
        or jobgether_identity(search_url)
    ):
        raise ValueError("Jobgether requires a verified HTTPS listing URL.")
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if shell is None:
        raise RuntimeError("PowerShell is required for supervised Jobgether discovery.")
    root = _repo_root()
    evidence_dir = root / ".jolt" / "discovery-executions" / execution_id
    evidence_dir.mkdir(parents=True, exist_ok=True)
    capture_path = evidence_dir / "jobgether_observations.json"
    import_path = evidence_dir / "jobgether_import.json"
    max_jobs = min(5, max(1, search.max_jobs))

    if phase_callback is not None:
        phase_callback("starting_chrome", None, None)
    capture = subprocess.run(
        [
            shell,
            "-NoProfile",
            "-File",
            str(root / "tools" / "run-jobgether-batch-capture.ps1"),
            "-SearchUrl",
            search_url,
            "-MaxJobs",
            str(max_jobs),
            "-DebugPort",
            "9224",
            "-NoPrompt",
            "-SkipSync",
            "-OutputPath",
            str(capture_path),
        ],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=240,
        check=False,
    )
    if capture.returncode != 0:
        diagnostic = capture_path.read_text(encoding="utf-8") if capture_path.exists() else ""
        raise RuntimeError(
            "Jobgether did not expose reliable job details. "
            "Inspect the isolated Chrome listing before retrying. "
            + (diagnostic or capture.stderr or capture.stdout)[-1800:]
        )
    from jolt.jobgether_operational_run import validated_offers

    raw_report = json.loads(capture_path.read_text(encoding="utf-8"))
    accepted_count = len(validated_offers(raw_report))
    if phase_callback is not None:
        phase_callback("capturing", 1, accepted_count)
    imported = subprocess.run(
        [
            sys.executable,
            "-m",
            "jolt.jobgether_operational_run",
            "--input",
            str(capture_path),
            "--commit",
            "--output",
            str(import_path),
        ],
        cwd=root / "backend",
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    if imported.returncode != 0 or not import_path.exists():
        raise RuntimeError(
            "Jobgether evidence import failed: " + (imported.stderr or imported.stdout)[-1800:]
        )
    result = json.loads(import_path.read_text(encoding="utf-8"))
    if result.get("review_inbox_verified", 0) < 1:
        raise RuntimeError("Jobgether did not produce any reviewable job opportunities.")
    return result.get("capture_run_id")


def execute_discovery_execution(
    session: Session,
    execution_id: str,
    *,
    runner: Callable[..., str | None] | None = None,
) -> None:
    execution = session.get(DiscoveryExecution, execution_id)
    if execution is None:
        raise JoltNotFoundError("Discovery execution was not found.")
    if execution.status != "queued":
        raise ValueError("Only queued discovery executions can be started.")

    search = session.get(DiscoverySavedSearch, execution.saved_search_id)
    if search is None or search.source != execution.source:
        raise JoltNotFoundError("Saved discovery search was not found.")

    execution.status = "starting_chrome"
    execution.started_at = utc_now()
    execution.error = ""
    session.commit()

    def set_phase(
        phase: str,
        current_page: int | None = None,
        captured_count: int | None = None,
    ) -> None:
        current = session.get(DiscoveryExecution, execution_id)
        if current is None:
            return
        current.status = phase
        if current_page is not None:
            current.current_page = current_page
            current.pages_visited = max(current.pages_visited, current_page)
        if captured_count is not None:
            current.captured_count = captured_count
        session.commit()

    portal_runners = {
        "indeed": run_indeed_saved_search,
        "infojobs": run_infojobs_saved_search,
        "jobgether": run_jobgether_saved_search,
    }
    selected_runner = runner or portal_runners[execution.source]
    try:
        if runner is None:
            capture_run_id = selected_runner(
                search,
                execution.id,
                phase_callback=set_phase,
            )
        else:
            capture_run_id = selected_runner(search, execution.id)
        execution.capture_run_id = capture_run_id
        execution.status = "completed"
        execution.completed_at = utc_now()
        session.commit()
    except Exception as exc:
        session.rollback()
        execution = session.get(DiscoveryExecution, execution_id)
        if execution is not None:
            execution.status = "failed"
            execution.error = str(exc)
            execution.completed_at = utc_now()
            session.commit()
        raise
