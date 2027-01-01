"""Run a command once a condition holds, without keeping a terminal or chat awake.

Commands run in Windows cmd.exe (shell=True) with UTF-8 output (PYTHONUTF8=1).
Usage:
    python when_ready.py add --title "<what>" --until "<cmd>" --then "<cmd>" [--chat <id>]
    python when_ready.py list
    python when_ready.py cancel <id>
    python when_ready.py tick [--notify-command <cmd>]
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import ctypes
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from typing import Iterator

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


DEFAULT_STATE_DIRECTORY = Path(__file__).resolve().parent / "state"
UNTIL_TIMEOUT_SECONDS = 50
# On a full computer the program that starts a job may need more than a minute for itself.
STARTING_GRACE_SECONDS = 180
NOTIFICATION_TIMEOUT_SECONDS = 60
DONE_RETENTION_DAYS = 14
# Ticks come a little earlier or later than a full minute; without this every second one would be skipped.
TICK_TOLERANCE_SECONDS = 10
MAXIMUM_JOBS_CHECKED_AT_ONCE = 16
CANCEL_REQUEST_NAME = "cancel-requested"
CLEANUP_INTERVAL_SECONDS = 3600
MAXIMUM_TICK_LOCK_AGE_SECONDS = 600
CORRUPT_LOCK_GRACE_SECONDS = 30
# A chat that was deleted never takes its message: ask less often after an hour, and stop when the job would be cleared away.
QUICK_NOTIFICATION_ATTEMPTS = 60
SLOW_NOTIFICATION_INTERVAL_SECONDS = 3600
STILL_ACTIVE_EXIT_CODE = 259
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
ERROR_ACCESS_DENIED = 5
OUTPUT_EXCERPT_CHARACTERS = 800
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0)
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
WINDOWS_RECYCLE_BIN_RETRY_ATTEMPTS = 3
WINDOWS_RECYCLE_BIN_RETRY_DELAY_SECONDS = 0.5


def utc_timestamp_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def move_path_to_trash(target_path: Path) -> None:
    if not target_path.exists() and not target_path.is_symlink():
        return
    if sys.platform == "win32":
        escaped_path = str(target_path).replace("'", "''")
        delete_method = "DeleteDirectory" if target_path.is_dir() and not target_path.is_symlink() else "DeleteFile"
        powershell_command = (
            "Add-Type -AssemblyName Microsoft.VisualBasic; "
            f"[Microsoft.VisualBasic.FileIO.FileSystem]::{delete_method}"
            f"('{escaped_path}','OnlyErrorDialogs','SendToRecycleBin')"
        )
        for attempt_number in range(WINDOWS_RECYCLE_BIN_RETRY_ATTEMPTS):
            try:
                subprocess.run(
                    ["powershell", "-NoProfile", "-Command", powershell_command],
                    check=True,
                    capture_output=True,
                    text=True,
                    creationflags=CREATE_NO_WINDOW,
                )
                return
            except subprocess.CalledProcessError:
                if attempt_number + 1 == WINDOWS_RECYCLE_BIN_RETRY_ATTEMPTS:
                    raise
                time.sleep(WINDOWS_RECYCLE_BIN_RETRY_DELAY_SECONDS)
        return
    trash_command = shutil.which("trash-put") or shutil.which("gio")
    if trash_command and Path(trash_command).name == "gio":
        subprocess.run([trash_command, "trash", str(target_path)], check=True)
        return
    if trash_command:
        subprocess.run([trash_command, str(target_path)], check=True)
        return
    raise RuntimeError(f"No trash command available to remove {target_path}")


def write_json_atomically(destination_path: Path, payload: dict[str, object]) -> None:
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    encoded_bytes = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    file_descriptor, temporary_name = tempfile.mkstemp(
        dir=destination_path.parent,
        prefix=f".{destination_path.name}.",
        suffix=".new",
    )
    try:
        with os.fdopen(file_descriptor, "wb") as temporary_file:
            temporary_file.write(encoded_bytes)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        # Windows refuses the replacement while another program reads the file. A lost note about a sent message would send it again.
        for tries_left in reversed(range(20)):
            try:
                os.replace(temporary_name, destination_path)
                break
            except PermissionError:
                if not tries_left:
                    raise
                time.sleep(0.1)
    except BaseException:
        temporary_path = Path(temporary_name)
        if temporary_path.exists():
            move_path_to_trash(temporary_path)
        raise


def read_json_object(json_path: Path) -> dict[str, object] | None:
    try:
        parsed = json.loads(json_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def is_process_alive(process_id: int) -> bool:
    if not isinstance(process_id, int) or process_id <= 0:
        return False
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, process_id)
        if not handle:
            return ctypes.get_last_error() == ERROR_ACCESS_DENIED
        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == STILL_ACTIVE_EXIT_CODE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(process_id, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def read_process_start(process_id: int) -> str | None:
    """Return the creation timestamp of a running process to distinguish PID reuse."""
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, process_id)
        if not handle:
            return None
        try:
            process_times = [ctypes.c_ulonglong() for _ in range(4)]
            if not kernel32.GetProcessTimes(handle, *(ctypes.byref(entry) for entry in process_times)):
                return None
            return str(process_times[0].value)
        finally:
            kernel32.CloseHandle(handle)
    environment = os.environ.copy()
    environment["LC_ALL"] = "C"
    environment["TZ"] = "UTC"
    completed = subprocess.run(
        ["ps", "-o", "lstart=", "-p", str(process_id)],
        capture_output=True,
        text=True,
        env=environment,
    )
    return completed.stdout.strip() or None


def is_same_process_running(process_id: object, recorded_start: object) -> bool:
    if not isinstance(process_id, int) or process_id <= 0:
        return False
    if not is_process_alive(process_id):
        return False
    if not isinstance(recorded_start, str) or not recorded_start:
        return True
    current_start = read_process_start(process_id)
    if current_start is None:
        return False
    return current_start == recorded_start


@contextmanager
def hold_guard_file_lock(guard_path: Path) -> Iterator[None]:
    guard_path.parent.mkdir(parents=True, exist_ok=True)
    with guard_path.open("a+b") as guard_file:
        guard_file.seek(0, os.SEEK_END)
        if guard_file.tell() == 0:
            guard_file.write(b"0")
            guard_file.flush()
        guard_file.seek(0)
        if sys.platform == "win32":
            deadline = time.monotonic() + 10.0
            while True:
                try:
                    msvcrt.locking(guard_file.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Could not acquire lock guard {guard_path}")
                    time.sleep(0.02)
            try:
                yield
            finally:
                guard_file.seek(0)
                msvcrt.locking(guard_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(guard_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(guard_file.fileno(), fcntl.LOCK_UN)


def lock_owner_is_dead(owner_record: dict[str, object] | None, path_age_seconds: float) -> bool:
    if owner_record is None:
        return path_age_seconds >= CORRUPT_LOCK_GRACE_SECONDS
    owner_process_id = owner_record.get("process_id")
    if not isinstance(owner_process_id, int):
        return path_age_seconds >= CORRUPT_LOCK_GRACE_SECONDS
    if not is_process_alive(owner_process_id):
        return True
    recorded_start = owner_record.get("process_start")
    current_start = read_process_start(owner_process_id)
    if isinstance(recorded_start, str) and recorded_start and current_start:
        return recorded_start != current_start
    return path_age_seconds >= MAXIMUM_TICK_LOCK_AGE_SECONDS


@contextmanager
def acquire_tick_lock(state_directory: Path) -> Iterator[bool]:
    lock_path = state_directory / "tick.lock"
    guard_path = state_directory / "tick.guard"
    last_lock_path = state_directory / "tick.last-lock.json"
    owner_token = secrets.token_hex(12)
    acquired = False

    with hold_guard_file_lock(guard_path):
        if lock_path.exists():
            existing_owner = read_json_object(lock_path)
            age_seconds = max(0.0, time.time() - lock_path.stat().st_mtime)
            if lock_owner_is_dead(existing_owner, age_seconds):
                os.replace(lock_path, last_lock_path)
        if not lock_path.exists():
            payload: dict[str, object] = {
                "process_id": os.getpid(),
                "process_start": read_process_start(os.getpid()),
                "owner_token": owner_token,
                "started_at": utc_timestamp_now(),
            }
            write_json_atomically(lock_path, payload)
            acquired = True

    try:
        yield acquired
    finally:
        if acquired:
            with hold_guard_file_lock(guard_path):
                current_owner = read_json_object(lock_path)
                if current_owner and current_owner.get("owner_token") == owner_token:
                    os.replace(lock_path, last_lock_path)


def build_utf8_environment() -> dict[str, str]:
    environment = os.environ.copy()
    environment["PYTHONUTF8"] = "1"
    environment["PYTHONIOENCODING"] = "utf-8"
    # Include ~/.local/bin so user-installed CLI tools are found under Task Scheduler.
    environment["PATH"] = os.pathsep.join([environment["PATH"], str(Path.home() / ".local" / "bin")])
    return environment


def resolve_state_directory(cli_state_directory: str | None) -> Path:
    if cli_state_directory:
        return Path(cli_state_directory).resolve()
    env_state_directory = os.environ.get("WHEN_READY_STATE_DIR")
    if env_state_directory:
        return Path(env_state_directory).resolve()
    return DEFAULT_STATE_DIRECTORY


def resolve_notification_command(cli_notify_command: str | None) -> list[str] | None:
    configured = cli_notify_command or os.environ.get("WHEN_READY_NOTIFY_COMMAND")
    if not configured:
        return None
    if Path(configured).is_file():
        return [configured]
    if sys.platform == "win32":
        parts = shlex.split(configured, posix=False)
        return [
            part[1:-1] if len(part) >= 2 and part[0] == part[-1] and part[0] in ('"', "'") else part
            for part in parts
        ]
    return shlex.split(configured, posix=True)


def resolve_detached_python_executable() -> str:
    current_executable = Path(sys.executable)
    if sys.platform == "win32" and current_executable.name.lower() == "python.exe":
        windowless_candidate = current_executable.with_name("pythonw.exe")
        if windowless_candidate.is_file():
            return str(windowless_candidate)
    return str(current_executable)


def parse_retry_exit_codes(raw_codes: str | None) -> list[int]:
    if not raw_codes:
        return []
    parsed_codes: list[int] = []
    for piece in raw_codes.split(","):
        cleaned = piece.strip()
        if not cleaned:
            continue
        parsed_codes.append(int(cleaned))
    return sorted(set(parsed_codes))


def job_directory_for(state_directory: Path, job_id: str) -> Path:
    return state_directory / "jobs" / job_id


def done_directory_for(state_directory: Path, job_id: str) -> Path:
    return state_directory / "done" / job_id


def job_file_in(directory: Path) -> Path:
    return directory / "job.json"


def run_started_file_in(directory: Path, run_token: str) -> Path:
    return directory / f"run-started-{run_token}.json"


def run_result_file_in(directory: Path, run_token: str) -> Path:
    return directory / f"run-result-{run_token}.json"


def run_output_file_in(directory: Path, run_token: str) -> Path:
    return directory / f"run-output-{run_token}.log"


def read_tail_text(file_path: Path, maximum_characters: int = OUTPUT_EXCERPT_CHARACTERS) -> str:
    try:
        content = file_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if len(content) <= maximum_characters:
        return content
    return content[-maximum_characters:]


def add_job(arguments: argparse.Namespace) -> int:
    state_directory = resolve_state_directory(arguments.state_dir)
    job_id = f"{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(4)}"
    job_directory = job_directory_for(state_directory, job_id)
    for option, command in (("--until", arguments.until), ("--then", arguments.then)):
        # cmd.exe hands \" on as a character, so a text that starts with it falls apart, hours later when the job is due.
        if re.search(r'^[^"]*\\"', command):
            print(f'Not added: {option} starts a text with \\". Write a plain " there: {command}', file=sys.stderr)
            return 2
    now_epoch = time.time()
    give_up_epoch = now_epoch + arguments.give_up_hours * 3600.0
    working_directory = str(Path(arguments.cwd).resolve()) if arguments.cwd else str(Path.cwd())
    retry_exit_codes = parse_retry_exit_codes(arguments.retry_on_exit)

    job_record: dict[str, object] = {
        "job_id": job_id,
        "chat_id": arguments.chat,
        "title": arguments.title,
        "until_command": arguments.until,
        "then_command": arguments.then,
        "working_directory": working_directory,
        "times_in_a_row": arguments.times_in_a_row,
        "every_seconds": arguments.every,
        "give_up_hours": arguments.give_up_hours,
        "give_up_at_epoch": give_up_epoch,
        "give_up_at": datetime.fromtimestamp(give_up_epoch, tz=timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "retry_on_exit": retry_exit_codes,
        "safe_to_repeat": bool(arguments.safe_to_repeat),
        "tell": arguments.tell,
        "status": "waiting",
        "created_at": utc_timestamp_now(),
        "consecutive_passes": 0,
        "last_checked_epoch": 0.0,
        "attempts": 0,
        "run_token": None,
        "started_at_epoch": None,
        "runner_process_id": None,
        "runner_process_start": None,
        "last_exit_code": None,
        "last_output_file": None,
        "finished_at": None,
        "notified_at": None,
        "notification_attempts": 0,
        "last_notification_error": None,
    }
    write_json_atomically(job_file_in(job_directory), job_record)
    print(job_id)
    return 0


def list_jobs(arguments: argparse.Namespace) -> int:
    state_directory = resolve_state_directory(arguments.state_dir)
    jobs_root = state_directory / "jobs"
    active_records: list[dict[str, object]] = []
    if jobs_root.is_dir():
        for entry in sorted(jobs_root.iterdir()):
            if entry.is_dir():
                record = read_json_object(job_file_in(entry))
                if record:
                    active_records.append(record)
    for damaged_directory in sorted((state_directory / "damaged").glob("*")):
        print(f"{damaged_directory.name} | DAMAGED, its command did not run | {damaged_directory}")
    if not active_records:
        print("No active jobs.")
        return 0
    for record in active_records:
        chat_id = record.get("chat_id")
        chat_part = f"chat={chat_id} | " if chat_id else ""
        print(f"{record.get('job_id')} | {record.get('status')} | {chat_part}{record.get('title')}")
    return 0


def archive_job_directory(state_directory: Path, job_id: str) -> None:
    source_directory = job_directory_for(state_directory, job_id)
    destination_directory = done_directory_for(state_directory, job_id)
    destination_directory.parent.mkdir(parents=True, exist_ok=True)
    if destination_directory.exists():
        move_path_to_trash(destination_directory)
    os.replace(source_directory, destination_directory)


def cancel_job(arguments: argparse.Namespace) -> int:
    state_directory = resolve_state_directory(arguments.state_dir)
    job_directory = job_directory_for(state_directory, arguments.job_id)
    job_path = job_file_in(job_directory)
    record = read_json_object(job_path)
    if record is None:
        print(f"Job not found: {arguments.job_id}", file=sys.stderr)
        return 1
    (job_directory / CANCEL_REQUEST_NAME).touch()
    with acquire_tick_lock(state_directory) as acquired:
        if acquired:
            process_active_job(state_directory, job_directory, None)
    if job_directory.exists():
        print(f"Cancelled {arguments.job_id}. Its command is already running and is not stopped; no message will follow."
              if record.get("status") in ("starting", "running") else f"Cancelled {arguments.job_id}; the next tick removes it.")
    else:
        print(f"Cancelled {arguments.job_id}")
    return 0


def archive_if_cancelled(state_directory: Path, job_directory: Path, record: dict[str, object]) -> bool:
    if not (job_directory / CANCEL_REQUEST_NAME).exists():
        return False
    record["status"] = "cancelled"
    record["finished_at"] = utc_timestamp_now()
    write_json_atomically(job_file_in(job_directory), record)
    archive_job_directory(state_directory, str(record["job_id"]))
    return True


def run_until_check(command: str, working_directory: str) -> bool:
    try:
        process = subprocess.Popen(
            command,
            shell=True,
            cwd=working_directory if Path(working_directory).is_dir() else None,
            env=build_utf8_environment(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW,
        )
    except OSError:
        return False
    try:
        return process.wait(timeout=UNTIL_TIMEOUT_SECONDS) == 0
    except subprocess.TimeoutExpired:
        # Ending only cmd.exe would leave the program it started running, one more at each check.
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True, creationflags=CREATE_NO_WINDOW)
        return False


def launch_then_wrapper(job_directory: Path, record: dict[str, object]) -> None:
    run_token = secrets.token_hex(12)
    record["status"] = "starting"
    record["run_token"] = run_token
    record["started_at_epoch"] = time.time()
    record["runner_process_id"] = None
    record["runner_process_start"] = None
    record["attempts"] = int(record.get("attempts") or 0) + 1
    write_json_atomically(job_file_in(job_directory), record)

    python_executable = resolve_detached_python_executable()
    script_path = str(Path(__file__).resolve())
    creation_flags = CREATE_NO_WINDOW | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    process = subprocess.Popen(
        [python_executable, script_path, "_run-wrapper", str(job_directory), run_token],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=creation_flags,
        env=build_utf8_environment(),
    )
    record["status"] = "running"
    record["runner_process_id"] = process.pid
    record["runner_process_start"] = read_process_start(process.pid)
    write_json_atomically(job_file_in(job_directory), record)


def run_wrapper(arguments: argparse.Namespace) -> int:
    job_directory = Path(arguments.job_directory).resolve()
    run_token = arguments.run_token
    started_payload: dict[str, object] = {
        "run_token": run_token,
        "process_id": os.getpid(),
        "process_start": read_process_start(os.getpid()),
        "started_at": utc_timestamp_now(),
    }
    write_json_atomically(run_started_file_in(job_directory, run_token), started_payload)

    record = read_json_object(job_file_in(job_directory))
    if record is None:
        return 1

    then_command = str(record["then_command"])
    working_directory = str(record.get("working_directory") or "")
    output_path = run_output_file_in(job_directory, run_token)

    try:
        with output_path.open("wb") as output_file:
            completed = subprocess.run(
                then_command,
                shell=True,
                cwd=working_directory if Path(working_directory).is_dir() else None,
                env=build_utf8_environment(),
                stdin=subprocess.DEVNULL,
                stdout=output_file,
                stderr=subprocess.STDOUT,
                creationflags=CREATE_NO_WINDOW,
            )
        exit_code = completed.returncode
    except OSError as error:
        output_path.write_text(f"Failed to start command: {error}\n", encoding="utf-8")
        exit_code = 127

    result_payload: dict[str, object] = {
        "run_token": run_token,
        "exit_code": exit_code,
        "output_file": output_path.name,
        "finished_at": utc_timestamp_now(),
    }
    write_json_atomically(run_result_file_in(job_directory, run_token), result_payload)
    return 0


def build_notification_message(job_directory: Path, record: dict[str, object]) -> str:
    title = str(record.get("title") or record.get("job_id"))
    status = str(record.get("status"))
    output_name = record.get("last_output_file")
    excerpt = read_tail_text(job_directory / str(output_name)) if isinstance(output_name, str) and output_name else ""

    if status == "succeeded":
        base = f"Automatic message from when_ready.py. '{title}' finished (exit 0)."
    elif status == "failed":
        exit_code = record.get("last_exit_code")
        base = f"Automatic message from when_ready.py. '{title}' failed (exit {exit_code})."
    elif status == "given_up":
        give_up_hours = record.get("give_up_hours")
        base = f"Automatic message from when_ready.py. '{title}' gave up after {give_up_hours} hours."
    elif status == "cut_off":
        base = (
            f"Automatic message from when_ready.py. '{title}' was cut off "
            "before finishing (for example, by a restart) and was not repeated."
        )
    else:
        base = f"Automatic message from when_ready.py. '{title}' ended with status '{status}'."

    if excerpt:
        return f"{base} Output: {excerpt}"
    return base


def should_notify_for_status(record: dict[str, object]) -> bool:
    status = str(record.get("status"))
    if status in ("failed", "given_up", "cut_off"):
        return True
    if status == "succeeded" and record.get("tell") == "always":
        return True
    return False


def deliver_notification(
    job_directory: Path,
    record: dict[str, object],
    notify_command_override: str | None,
) -> bool:
    notify_command = resolve_notification_command(notify_command_override)
    if not notify_command:
        record["notification_attempts"] = int(record.get("notification_attempts") or 0) + 1
        record["last_notification_error"] = "No notification command configured (--notify-command or WHEN_READY_NOTIFY_COMMAND)."
        write_json_atomically(job_file_in(job_directory), record)
        return False

    message = build_notification_message(job_directory, record)
    notification_environment = build_utf8_environment()
    notification_environment["WHEN_READY_JOB_ID"] = str(record.get("job_id") or "")
    notification_environment["WHEN_READY_STATUS"] = str(record.get("status") or "")
    notification_environment["WHEN_READY_TITLE"] = str(record.get("title") or "")
    notification_environment["WHEN_READY_EXIT_CODE"] = (
        "" if record.get("last_exit_code") is None else str(record.get("last_exit_code"))
    )
    notification_environment["WHEN_READY_CHAT_ID"] = str(record.get("chat_id") or "")
    try:
        completed = subprocess.run(
            notify_command,
            input=message,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=notification_environment,
            timeout=NOTIFICATION_TIMEOUT_SECONDS,
            creationflags=CREATE_NO_WINDOW,
        )
    except (subprocess.TimeoutExpired, OSError) as error:
        record["notification_attempts"] = int(record.get("notification_attempts") or 0) + 1
        record["last_notification_error"] = str(error)
        write_json_atomically(job_file_in(job_directory), record)
        return False

    if completed.returncode == 0:
        record["notified_at"] = utc_timestamp_now()
        record["last_notification_error"] = None
        write_json_atomically(job_file_in(job_directory), record)
        return True

    error_output = (completed.stderr or completed.stdout).strip()[-300:]
    record["notification_attempts"] = int(record.get("notification_attempts") or 0) + 1
    record["last_notification_error"] = f"exit {completed.returncode}: {error_output}"
    write_json_atomically(job_file_in(job_directory), record)
    return False


def process_active_job(
    state_directory: Path,
    job_directory: Path,
    notify_command_override: str | None,
) -> None:
    job_path = job_file_in(job_directory)
    record = read_json_object(job_path)
    if record is None:
        # A new job has no job.json for a moment. Later it is damaged: kept aside, written down once, shown by `list`.
        if time.time() - job_directory.stat().st_mtime > 3600:
            damaged_root = state_directory / "damaged"
            damaged_root.mkdir(exist_ok=True)
            os.replace(job_directory, damaged_root / job_directory.name)
            raise RuntimeError(f"job.json cannot be read; the job is kept in {damaged_root}")
        return

    now_epoch = time.time()
    status = str(record.get("status"))
    give_up_at_epoch = float(record.get("give_up_at_epoch") or 0.0)

    if status not in ("starting", "running") and archive_if_cancelled(state_directory, job_directory, record):
        return

    if status == "waiting":
        if give_up_at_epoch > 0.0 and now_epoch >= give_up_at_epoch:
            record["status"] = "given_up"
            record["finished_at"] = utc_timestamp_now()
            write_json_atomically(job_path, record)
            status = "given_up"
        else:
            raw_every = record.get("every_seconds")
            every_seconds = float(raw_every) if raw_every is not None else 60.0
            last_checked_epoch = float(record.get("last_checked_epoch") or 0.0)
            if last_checked_epoch > 0.0 and (now_epoch - last_checked_epoch) < every_seconds - TICK_TOLERANCE_SECONDS:
                return
            passed = run_until_check(str(record["until_command"]), str(record.get("working_directory") or ""))
            record["last_checked_epoch"] = now_epoch
            if passed:
                record["consecutive_passes"] = int(record.get("consecutive_passes") or 0) + 1
            else:
                record["consecutive_passes"] = 0
            write_json_atomically(job_path, record)
            if archive_if_cancelled(state_directory, job_directory, record):
                return
            if int(record["consecutive_passes"]) >= int(record.get("times_in_a_row") or 1):
                launch_then_wrapper(job_directory, record)
            return

    if status in ("starting", "running"):
        run_token = str(record.get("run_token") or "")
        result_record = read_json_object(run_result_file_in(job_directory, run_token)) if run_token else None
        if result_record is not None:
            exit_code = int(result_record.get("exit_code", 1))
            record["last_exit_code"] = exit_code
            record["last_output_file"] = result_record.get("output_file")
            retry_codes = [int(code) for code in (record.get("retry_on_exit") or [])]
            if exit_code == 0:
                record["status"] = "succeeded"
                record["finished_at"] = str(result_record.get("finished_at") or utc_timestamp_now())
                write_json_atomically(job_path, record)
                status = "succeeded"
            elif exit_code in retry_codes and (give_up_at_epoch <= 0.0 or now_epoch < give_up_at_epoch):
                record["status"] = "waiting"
                record["consecutive_passes"] = 0
                record["run_token"] = None
                record["started_at_epoch"] = None
                record["runner_process_id"] = None
                record["runner_process_start"] = None
                write_json_atomically(job_path, record)
                return
            else:
                record["status"] = "failed"
                record["finished_at"] = str(result_record.get("finished_at") or utc_timestamp_now())
                write_json_atomically(job_path, record)
                status = "failed"
        else:
            started_record = read_json_object(run_started_file_in(job_directory, run_token)) if run_token else None
            if started_record is not None:
                runner_pid = started_record.get("process_id")
                runner_start = started_record.get("process_start")
                if is_same_process_running(runner_pid, runner_start):
                    if status == "starting":
                        record["status"] = "running"
                        record["runner_process_id"] = runner_pid
                        record["runner_process_start"] = runner_start
                        write_json_atomically(job_path, record)
                    return
            elif status == "running":
                if is_same_process_running(record.get("runner_process_id"), record.get("runner_process_start")):
                    return
            elif status == "starting":
                started_at_epoch = float(record.get("started_at_epoch") or 0.0)
                if started_at_epoch > 0.0 and (now_epoch - started_at_epoch) < STARTING_GRACE_SECONDS:
                    return

            if bool(record.get("safe_to_repeat")) and (give_up_at_epoch <= 0.0 or now_epoch < give_up_at_epoch):
                record["status"] = "waiting"
                record["consecutive_passes"] = 0
                record["run_token"] = None
                record["started_at_epoch"] = None
                record["runner_process_id"] = None
                record["runner_process_start"] = None
                write_json_atomically(job_path, record)
                return

            record["status"] = "cut_off"
            record["finished_at"] = utc_timestamp_now()
            write_json_atomically(job_path, record)
            status = "cut_off"

    if status in ("succeeded", "failed", "given_up", "cut_off", "cancelled"):
        if archive_if_cancelled(state_directory, job_directory, record):
            return
        has_notification_target = bool(
            notify_command_override or os.environ.get("WHEN_READY_NOTIFY_COMMAND") or record.get("chat_id")
        )
        if should_notify_for_status(record) and has_notification_target and not record.get("notified_at"):
            first_attempt_epoch = float(record.setdefault("first_notification_epoch", now_epoch))
            if now_epoch - first_attempt_epoch < DONE_RETENTION_DAYS * 86400.0:
                if (int(record.get("notification_attempts") or 0) >= QUICK_NOTIFICATION_ATTEMPTS
                        and now_epoch - float(record["last_notification_epoch"]) < SLOW_NOTIFICATION_INTERVAL_SECONDS):
                    return
                record["last_notification_epoch"] = now_epoch
                if not deliver_notification(job_directory, record, notify_command_override):
                    return
        archive_job_directory(state_directory, str(record["job_id"]))


def process_job_alone(state_directory: Path, job_directory: Path, notify_command_override: str | None) -> None:
    """A fault in one job must not hold up the others; it stays in errors.log and the job is tried again."""
    try:
        process_active_job(state_directory, job_directory, notify_command_override)
    except Exception:
        with (state_directory / "errors.log").open("a", encoding="utf-8") as error_log:
            error_log.write(f"{utc_timestamp_now()} {job_directory.name}\n{traceback.format_exc()}\n")


def cleanup_old_done_jobs(state_directory: Path) -> None:
    done_root = state_directory / "done"
    if not done_root.is_dir():
        return
    marker_path = state_directory / "last-cleanup.epoch"
    now_epoch = time.time()
    try:
        if marker_path.is_file() and (now_epoch - float(marker_path.read_text(encoding="utf-8").strip())) < CLEANUP_INTERVAL_SECONDS:
            return
    except (OSError, ValueError):
        pass

    cutoff_epoch = now_epoch - DONE_RETENTION_DAYS * 86400.0
    for entry in done_root.iterdir():
        try:
            if entry.stat().st_mtime < cutoff_epoch:
                move_path_to_trash(entry)
        except OSError:
            continue
    marker_path.write_text(f"{now_epoch}\n", encoding="utf-8")


def run_tick(arguments: argparse.Namespace) -> int:
    state_directory = resolve_state_directory(arguments.state_dir)
    jobs_root = state_directory / "jobs"
    has_jobs = jobs_root.is_dir() and any(jobs_root.iterdir())
    done_root = state_directory / "done"
    if not has_jobs and not done_root.is_dir():
        return 0

    with acquire_tick_lock(state_directory) as acquired:
        if not acquired:
            return 0
        if has_jobs:
            job_directories = [entry for entry in jobs_root.iterdir() if entry.is_dir()]
            with ThreadPoolExecutor(max_workers=MAXIMUM_JOBS_CHECKED_AT_ONCE) as checks:
                for job_directory in job_directories:
                    checks.submit(process_job_alone, state_directory, job_directory, arguments.notify_command)
        cleanup_old_done_jobs(state_directory)
    return 0


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Wait for a condition and run a command when ready.")
    parser.add_argument("--state-dir", default=None, help="Directory for jobs, done archive, and lock files.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    add_parser = subparsers.add_parser("add", help="Add a waiting job and print its id.")
    add_parser.add_argument("--chat", default=None, help="Optional recipient or chat id passed as WHEN_READY_CHAT_ID to the notification command.")
    add_parser.add_argument("--title", required=True, help="Short description of the job.")
    add_parser.add_argument("--until", required=True, help="Command whose exit code 0 means ready.")
    add_parser.add_argument("--then", required=True, help="Command to run once ready.")
    add_parser.add_argument("--times-in-a-row", type=int, default=1, help="Consecutive passes needed before running.")
    add_parser.add_argument("--every", type=int, default=60, help="Minimum seconds between checks.")
    add_parser.add_argument("--give-up-hours", type=float, default=24.0, help="Real hours before giving up.")
    add_parser.add_argument("--retry-on-exit", default="", help="Comma-separated exit codes of --then to retry.")
    add_parser.add_argument("--safe-to-repeat", action="store_true", help="Retry if cut off without an exit code.")
    add_parser.add_argument("--tell", choices=("failure", "always"), default="failure", help="When to send a notification.")
    add_parser.add_argument("--cwd", default=None, help="Working directory for --until and --then.")

    subparsers.add_parser("list", help="List active jobs.")

    cancel_parser = subparsers.add_parser("cancel", help="Cancel an active job.")
    cancel_parser.add_argument("job_id", help="Job id to cancel.")

    tick_parser = subparsers.add_parser("tick", help="Run one scheduler tick.")
    tick_parser.add_argument("--notify-command", default=None, help="Command to deliver notifications; reads the message from stdin (or set WHEN_READY_NOTIFY_COMMAND).")

    wrapper_parser = subparsers.add_parser("_run-wrapper", help=argparse.SUPPRESS)
    wrapper_parser.add_argument("job_directory")
    wrapper_parser.add_argument("run_token")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_argument_parser()
    arguments = parser.parse_args(argv)
    if arguments.command == "add":
        return add_job(arguments)
    if arguments.command == "list":
        return list_jobs(arguments)
    if arguments.command == "cancel":
        return cancel_job(arguments)
    if arguments.command == "tick":
        return run_tick(arguments)
    if arguments.command == "_run-wrapper":
        return run_wrapper(arguments)
    return 1


if __name__ == "__main__":
    sys.exit(main())
