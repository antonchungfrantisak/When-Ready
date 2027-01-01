"""Tests for when_ready.py using a temporary state directory and a stand-in notification command."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import when_ready


def create_fake_notifier(directory: Path, *, fail_times: int = 0) -> tuple[Path, Path]:
    """Create a stand-in notification .cmd that logs calls to a JSONL file and optionally fails first N times."""
    log_path = directory / "notifier_calls.jsonl"
    counter_path = directory / "notifier_fail_counter.txt"
    counter_path.write_text(str(fail_times), encoding="utf-8")
    script_path = directory / "fake_notifier.py"
    script_path.write_text(
        "import json, os, pathlib, sys\n"
        f"log_path = pathlib.Path({str(log_path)!r})\n"
        f"counter_path = pathlib.Path({str(counter_path)!r})\n"
        "remaining = int(counter_path.read_text(encoding='utf-8').strip())\n"
        "if remaining > 0:\n"
        "    counter_path.write_text(str(remaining - 1), encoding='utf-8')\n"
        "    sys.stderr.write('temporary delivery error\\n')\n"
        "    sys.exit(1)\n"
        "entry = {\n"
        "    'chat_id': os.environ.get('WHEN_READY_CHAT_ID', ''),\n"
        "    'status': os.environ.get('WHEN_READY_STATUS', ''),\n"
        "    'title': os.environ.get('WHEN_READY_TITLE', ''),\n"
        "    'job_id': os.environ.get('WHEN_READY_JOB_ID', ''),\n"
        "    'exit_code': os.environ.get('WHEN_READY_EXIT_CODE', ''),\n"
        "    'message': sys.stdin.buffer.read().decode('utf-8'),\n"
        "}\n"
        "with log_path.open('a', encoding='utf-8') as handle:\n"
        "    handle.write(json.dumps(entry, ensure_ascii=False) + '\\n')\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    cmd_path = directory / "fake_notifier.cmd"
    cmd_path.write_text(f'@"{sys.executable}" "{script_path}" %*\r\n', encoding="utf-8")
    return cmd_path, log_path


def read_notification_calls(log_path: Path) -> list[dict[str, str]]:
    if not log_path.exists():
        return []
    return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]


def wait_until(predicate, timeout_seconds: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return False


class WhenReadyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.state_dir = self.root / "state"

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    @unittest.skipUnless(sys.platform == "win32", "Windows Recycle Bin behavior only exists on Windows")
    def test_move_path_to_trash_retries_transient_windows_failure(self) -> None:
        temporary_directory = Path(tempfile.mkdtemp(prefix="when-ready-trash-retry-"))
        try:
            with mock.patch.object(
                when_ready.subprocess,
                "run",
                side_effect=[
                    subprocess.CalledProcessError(1, ["powershell"], stderr="Recycle Bin is busy"),
                    subprocess.CompletedProcess(["powershell"], 0),
                ],
            ) as mocked_subprocess_run, mock.patch.object(when_ready.time, "sleep") as mocked_sleep:
                when_ready.move_path_to_trash(temporary_directory)
            self.assertEqual(mocked_subprocess_run.call_count, 2)
            mocked_sleep.assert_called_once_with(when_ready.WINDOWS_RECYCLE_BIN_RETRY_DELAY_SECONDS)
        finally:
            if temporary_directory.exists():
                when_ready.move_path_to_trash(temporary_directory)

    def run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(Path(when_ready.__file__).resolve()), "--state-dir", str(self.state_dir), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=when_ready.CREATE_NO_WINDOW,
        )

    def test_text_that_starts_with_an_escaped_quote_is_refused(self) -> None:
        for option, other in (("--then", "--until"), ("--until", "--then")):
            refused = self.run_cli("add", "--chat", "chat-1", "--title", "Sample", other, "echo hi", option, 'python -c \\"print(1)\\"')
            self.assertEqual(refused.returncode, 2)
            self.assertIn(option, refused.stderr)
        inside = self.run_cli("add", "--chat", "chat-1", "--title", "Sample", "--until", "echo hi", "--then", 'python -c "print(\\"x\\")"')
        self.assertEqual(inside.returncode, 0, inside.stderr)

    def test_add_list_cancel(self) -> None:
        added = self.run_cli("add", "--chat", "chat-1", "--title", "Sample", "--until", "cmd /c exit 1", "--then", "echo hi")
        self.assertEqual(added.returncode, 0, added.stderr)
        job_id = added.stdout.strip()
        self.assertTrue(job_id)

        listed = self.run_cli("list")
        self.assertEqual(listed.returncode, 0)
        self.assertIn(job_id, listed.stdout)
        self.assertIn("Sample", listed.stdout)

        cancelled = self.run_cli("cancel", job_id)
        self.assertEqual(cancelled.returncode, 0)
        self.assertTrue((self.state_dir / "done" / job_id / "job.json").is_file())
        self.assertFalse((self.state_dir / "jobs" / job_id).exists())

    def test_job_without_chat_or_notifier_archives_cleanly_on_failure(self) -> None:
        added = self.run_cli(
            "add", "--title", "No notifier",
            "--until", "cmd /c exit 0", "--then", "cmd /c exit 4", "--every", "0",
        )
        self.assertEqual(added.returncode, 0, added.stderr)
        job_id = added.stdout.strip()
        job_dir = self.state_dir / "jobs" / job_id

        listed = self.run_cli("list")
        self.assertEqual(listed.returncode, 0)
        self.assertNotIn("chat=", listed.stdout)
        self.assertIn("No notifier", listed.stdout)

        self.assertEqual(self.run_cli("tick").returncode, 0)
        self.assertTrue(wait_until(lambda: any(job_dir.glob("run-result-*.json"))))
        self.assertEqual(self.run_cli("tick").returncode, 0)

        done_job = json.loads((self.state_dir / "done" / job_id / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(done_job["status"], "failed")
        self.assertEqual(done_job["last_exit_code"], 4)
        self.assertEqual(done_job["notification_attempts"], 0)
        self.assertFalse(job_dir.exists())

    def test_success_default_no_message_and_special_characters_utf8(self) -> None:
        fake_notifier, log_path = create_fake_notifier(self.root)
        output_marker = self.root / "marker with spaces.txt"
        writer = self.root / "write_payload.py"
        writer.write_text(
            "import pathlib, sys\n"
            "pathlib.Path(sys.argv[1]).write_text(sys.argv[2], encoding='utf-8')\n"
            "print('UTF8-OK-한글-é')\n",
            encoding="utf-8",
        )
        # Quotes, $, &, and spaces passed through cmd.exe
        payload = "alpha $beta & gamma"
        then_command = f'"{sys.executable}" "{writer}" "{output_marker}" "{payload}"'
        added = self.run_cli(
            "add", "--chat", "chat-2", "--title", "Special chars",
            "--until", "cmd /c exit 0", "--then", then_command, "--every", "0",
        )
        job_id = added.stdout.strip()

        self.assertEqual(self.run_cli("tick", "--notify-command", str(fake_notifier)).returncode, 0)
        self.assertTrue(wait_until(lambda: output_marker.is_file()))
        self.assertEqual(output_marker.read_text(encoding="utf-8"), payload)

        # Wait for wrapper to write run-result, then tick to finalize
        job_dir = self.state_dir / "jobs" / job_id
        self.assertTrue(wait_until(lambda: any(job_dir.glob("run-result-*.json"))))
        self.assertEqual(self.run_cli("tick", "--notify-command", str(fake_notifier)).returncode, 0)

        done_job = json.loads((self.state_dir / "done" / job_id / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(done_job["status"], "succeeded")
        output_file = self.state_dir / "done" / job_id / done_job["last_output_file"]
        self.assertIn("UTF8-OK-한글-é", output_file.read_text(encoding="utf-8"))
        # Default --tell failure: no message on success
        self.assertEqual(read_notification_calls(log_path), [])

    def test_tell_always_sends_once_and_retries_undelivered(self) -> None:
        fake_notifier, log_path = create_fake_notifier(self.root, fail_times=1)
        added = self.run_cli(
            "add", "--chat", "chat-3", "--title", "Notify always",
            "--until", "cmd /c exit 0", "--then", "cmd /c echo done-ok",
            "--every", "0", "--tell", "always",
        )
        job_id = added.stdout.strip()
        job_dir = self.state_dir / "jobs" / job_id

        self.run_cli("tick", "--notify-command", str(fake_notifier))
        self.assertTrue(wait_until(lambda: any(job_dir.glob("run-result-*.json"))))

        # First delivery attempt fails -> job stays in jobs/ with notification_attempts == 1
        self.run_cli("tick", "--notify-command", str(fake_notifier))
        self.assertTrue(job_dir.is_dir())
        self.assertEqual(read_notification_calls(log_path), [])

        # Second delivery attempt succeeds -> job moves to done/ and message is never repeated
        self.run_cli("tick", "--notify-command", str(fake_notifier))
        self.assertFalse(job_dir.exists())
        self.assertTrue((self.state_dir / "done" / job_id / "job.json").is_file())
        calls = read_notification_calls(log_path)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["chat_id"], "chat-3")
        self.assertEqual(calls[0]["status"], "succeeded")
        self.assertEqual(calls[0]["exit_code"], "0")
        self.assertIn("Notify always", calls[0]["message"])

        # Extra tick does not resend
        self.run_cli("tick", "--notify-command", str(fake_notifier))
        self.assertEqual(len(read_notification_calls(log_path)), 1)

    def test_times_in_a_row_and_reset(self) -> None:
        fake_notifier, _ = create_fake_notifier(self.root)
        flag_file = self.root / "ready.flag"
        until_cmd = f'"{sys.executable}" -c "import pathlib, sys; sys.exit(0 if pathlib.Path({str(flag_file)!r}).exists() else 1)"'
        added = self.run_cli(
            "add", "--chat", "chat-4", "--title", "Streak",
            "--until", until_cmd, "--then", "cmd /c exit 0",
            "--times-in-a-row", "2", "--every", "0",
        )
        job_id = added.stdout.strip()
        job_file = self.state_dir / "jobs" / job_id / "job.json"

        flag_file.write_text("1", encoding="utf-8")
        self.run_cli("tick", "--notify-command", str(fake_notifier))
        record = json.loads(job_file.read_text(encoding="utf-8"))
        self.assertEqual(record["status"], "waiting")
        self.assertEqual(record["consecutive_passes"], 1)

        # Drop the flag -> resets streak
        flag_file.unlink()
        self.run_cli("tick", "--notify-command", str(fake_notifier))
        record = json.loads(job_file.read_text(encoding="utf-8"))
        self.assertEqual(record["consecutive_passes"], 0)

        # Two passes in a row -> launches
        flag_file.write_text("1", encoding="utf-8")
        self.run_cli("tick", "--notify-command", str(fake_notifier))
        self.run_cli("tick", "--notify-command", str(fake_notifier))
        record = json.loads(job_file.read_text(encoding="utf-8"))
        self.assertIn(record["status"], ("starting", "running"))

    def test_retry_on_exit_and_failure_notification(self) -> None:
        fake_notifier, log_path = create_fake_notifier(self.root)
        count_file = self.root / "attempts.txt"
        count_file.write_text("0", encoding="utf-8")
        then_script = self.root / "retry_script.py"
        then_script.write_text(
            "import pathlib, sys\n"
            f"p = pathlib.Path({str(count_file)!r})\n"
            "n = int(p.read_text(encoding='utf-8').strip()) + 1\n"
            "p.write_text(str(n), encoding='utf-8')\n"
            "sys.exit(75 if n == 1 else 2)\n",
            encoding="utf-8",
        )
        added = self.run_cli(
            "add", "--chat", "chat-5", "--title", "Retry test",
            "--until", "cmd /c exit 0", "--then", f'"{sys.executable}" "{then_script}"',
            "--retry-on-exit", "75", "--every", "0",
        )
        job_id = added.stdout.strip()
        job_dir = self.state_dir / "jobs" / job_id

        # Attempt 1 exits 75 -> back to waiting
        self.run_cli("tick", "--notify-command", str(fake_notifier))
        self.assertTrue(wait_until(lambda: any(job_dir.glob("run-result-*.json"))))
        self.run_cli("tick", "--notify-command", str(fake_notifier))
        record = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(record["status"], "waiting")
        self.assertEqual(record["attempts"], 1)

        # Attempt 2 exits 2 -> failed and notifies once
        self.run_cli("tick", "--notify-command", str(fake_notifier))
        self.assertTrue(wait_until(lambda: len(list(job_dir.glob("run-result-*.json"))) >= 2))
        self.run_cli("tick", "--notify-command", str(fake_notifier))
        done_record = json.loads((self.state_dir / "done" / job_id / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(done_record["status"], "failed")
        self.assertEqual(done_record["last_exit_code"], 2)
        calls = read_notification_calls(log_path)
        self.assertEqual(len(calls), 1)
        self.assertIn("failed (exit 2)", calls[0]["message"])

    def test_cut_off_without_and_with_safe_to_repeat_and_pid_reuse(self) -> None:
        fake_notifier, log_path = create_fake_notifier(self.root)
        # Case 1: PID reuse (current PID is alive, but recorded process_start does not match)
        self.assertFalse(when_ready.is_same_process_running(os.getpid(), "999999999999999999"))
        self.assertTrue(when_ready.is_same_process_running(os.getpid(), when_ready.read_process_start(os.getpid())))

        # Case 2: cut off without --safe-to-repeat -> notifies once
        added = self.run_cli(
            "add", "--chat", "chat-6", "--title", "Cut off job",
            "--until", "cmd /c exit 0", "--then", "cmd /c exit 0", "--every", "0",
        )
        job_id = added.stdout.strip()
        job_file = self.state_dir / "jobs" / job_id / "job.json"
        record = json.loads(job_file.read_text(encoding="utf-8"))
        record["status"] = "running"
        record["run_token"] = "deadtoken"
        record["runner_process_id"] = os.getpid()
        record["runner_process_start"] = "111111111111111111"  # mismatched start time simulates PID reuse
        when_ready.write_json_atomically(job_file, record)

        self.run_cli("tick", "--notify-command", str(fake_notifier))
        done_record = json.loads((self.state_dir / "done" / job_id / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(done_record["status"], "cut_off")
        self.assertEqual(len(read_notification_calls(log_path)), 1)

        # Case 3: cut off WITH --safe-to-repeat -> resets to waiting
        added2 = self.run_cli(
            "add", "--chat", "chat-6", "--title", "Repeatable job",
            "--until", "cmd /c exit 0", "--then", "cmd /c exit 0", "--every", "0", "--safe-to-repeat",
        )
        job_id2 = added2.stdout.strip()
        job_file2 = self.state_dir / "jobs" / job_id2 / "job.json"
        record2 = json.loads(job_file2.read_text(encoding="utf-8"))
        record2["status"] = "running"
        record2["run_token"] = "deadtoken2"
        record2["runner_process_id"] = os.getpid()
        record2["runner_process_start"] = "111111111111111111"
        when_ready.write_json_atomically(job_file2, record2)

        self.run_cli("tick", "--notify-command", str(fake_notifier))
        updated2 = json.loads(job_file2.read_text(encoding="utf-8"))
        self.assertEqual(updated2["status"], "waiting")

    def test_give_up_hours_uses_real_time(self) -> None:
        fake_notifier, log_path = create_fake_notifier(self.root)
        added = self.run_cli(
            "add", "--chat", "chat-7", "--title", "Expired job",
            "--until", "cmd /c exit 1", "--then", "cmd /c exit 0", "--give-up-hours", "1",
        )
        job_id = added.stdout.strip()
        job_file = self.state_dir / "jobs" / job_id / "job.json"
        record = json.loads(job_file.read_text(encoding="utf-8"))
        record["give_up_at_epoch"] = time.time() - 10.0
        when_ready.write_json_atomically(job_file, record)

        self.run_cli("tick", "--notify-command", str(fake_notifier))
        done_record = json.loads((self.state_dir / "done" / job_id / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(done_record["status"], "given_up")
        calls = read_notification_calls(log_path)
        self.assertEqual(len(calls), 1)
        self.assertIn("gave up", calls[0]["message"])

    def test_overlapping_tick_lock_blocks_second_tick(self) -> None:
        with when_ready.acquire_tick_lock(self.state_dir) as first:
            self.assertTrue(first)
            with when_ready.acquire_tick_lock(self.state_dir) as second:
                self.assertFalse(second)

    def test_cleanup_old_done_jobs_uses_trash(self) -> None:
        old_dir = self.state_dir / "done" / "old-job"
        old_dir.mkdir(parents=True)
        old_epoch = time.time() - 15 * 86400
        os.utime(old_dir, (old_epoch, old_epoch))

        trashed: list[Path] = []
        with mock.patch.object(when_ready, "move_path_to_trash", side_effect=trashed.append):
            when_ready.cleanup_old_done_jobs(self.state_dir)
        self.assertEqual(trashed, [old_dir])

    def test_empty_tick_does_not_create_lock_files(self) -> None:
        result = self.run_cli("tick")
        self.assertEqual(result.returncode, 0)
        self.assertFalse((self.state_dir / "tick.lock").exists())

    def add_job_and_return_id(self, *options: str) -> str:
        added = self.run_cli("add", "--chat", "chat-x", "--every", "0", *options)
        self.assertEqual(added.returncode, 0, added.stderr)
        return added.stdout.strip()

    def test_message_of_several_lines_arrives_whole(self) -> None:
        fake_notifier, log_path = create_fake_notifier(self.root)
        writer = self.root / "fail.py"
        writer.write_text("import sys\nprint('first line')\nprint('100% \"quoted\" & 한글')\nsys.exit(3)\n", encoding="utf-8")
        job_id = self.add_job_and_return_id("--title", "Lines", "--until", "exit 0", "--then", f'"{sys.executable}" "{writer}"')
        self.run_cli("tick", "--notify-command", str(fake_notifier))
        self.assertTrue(wait_until(lambda: any((self.state_dir / "jobs" / job_id).glob("run-result-*.json"))))
        self.run_cli("tick", "--notify-command", str(fake_notifier))
        message = read_notification_calls(log_path)[0]["message"].replace("\r\n", "\n")
        self.assertIn("(exit 3)", message)
        self.assertIn('first line\n100% "quoted" & 한글', message)

    def test_cancel_during_a_check_does_not_bring_the_job_back(self) -> None:
        started, command_ran = self.root / "check-started", self.root / "command-ran"
        job_id = self.add_job_and_return_id(
            "--title", "Slow check", "--until", f'echo x> "{started}" & ping -n 4 127.0.0.1 >nul', "--then", f'echo x> "{command_ran}"')
        tick = subprocess.Popen([sys.executable, when_ready.__file__, "--state-dir", str(self.state_dir), "tick"])
        self.assertTrue(wait_until(started.exists))
        self.assertEqual(self.run_cli("cancel", job_id).returncode, 0)
        self.assertEqual(tick.wait(30), 0)
        self.run_cli("tick")
        self.assertFalse((self.state_dir / "jobs" / job_id).exists())
        self.assertFalse(command_ran.exists())

    def test_slow_and_broken_jobs_do_not_hold_up_others(self) -> None:
        for number in range(3):
            self.add_job_and_return_id("--title", f"Slow {number}", "--until", "ping -n 5 127.0.0.1 >nul & exit 1", "--then", "exit 0")
        broken = self.state_dir / "jobs" / "0-broken"
        broken.mkdir()
        (broken / "job.json").write_text('{"job_id": "0-broken", "status": "waiting", "give_up_at_epoch": "not a number"}', encoding="utf-8")
        command_ran = self.root / "command-ran"
        self.add_job_and_return_id("--title", "Quick", "--until", "exit 0", "--then", f'echo x> "{command_ran}"')
        started_at = time.monotonic()
        self.assertEqual(self.run_cli("tick").returncode, 0)
        self.assertLess(time.monotonic() - started_at, 10)
        self.assertTrue(wait_until(command_ran.exists))
        self.assertIn("0-broken", (self.state_dir / "errors.log").read_text(encoding="utf-8"))

    def test_check_that_hangs_leaves_no_program_running(self) -> None:
        process_number_file = self.root / "process-number"
        hanging = self.root / "hang.py"
        hanging.write_text(f"import os, pathlib, time\npathlib.Path({str(process_number_file)!r}).write_text(str(os.getpid()))\ntime.sleep(60)\n", encoding="utf-8")
        with mock.patch.object(when_ready, "UNTIL_TIMEOUT_SECONDS", 3):
            self.assertFalse(when_ready.run_until_check(f'"{sys.executable}" "{hanging}"', str(self.root)))
        process_number = int(process_number_file.read_text())
        self.assertTrue(wait_until(lambda: not when_ready.is_process_alive(process_number)))

    def test_message_nobody_takes_is_tried_less_often_and_ends(self) -> None:
        self.add_job_and_return_id("--title", "Nobody listens", "--until", "exit 0", "--then", "exit 7")
        current_time = [time.time()]
        attempts = []

        def refuse(job_directory, record, notify_command_override):
            attempts.append(current_time[0])
            record["notification_attempts"] = int(record.get("notification_attempts") or 0) + 1
            when_ready.write_json_atomically(when_ready.job_file_in(job_directory), record)
            return False

        jobs_root = self.state_dir / "jobs"
        arguments = ["--state-dir", str(self.state_dir), "tick"]
        with mock.patch.object(when_ready, "deliver_notification", refuse), mock.patch.object(
            when_ready.time, "time", lambda: current_time[0]
        ):
            when_ready.main(arguments)
            self.assertTrue(wait_until(lambda: any(jobs_root.glob("*/run-result-*.json"))))
            for _ in range(180):
                current_time[0] += 60
                when_ready.main(arguments)
            self.assertLess(len(attempts), 70)
            current_time[0] += 15 * 86400
            when_ready.main(arguments)
        self.assertEqual(list(jobs_root.iterdir()), [])

    def test_damaged_job_is_put_aside_and_shown(self) -> None:
        damaged_directory = self.state_dir / "jobs" / "broken"
        damaged_directory.mkdir(parents=True)
        (damaged_directory / "job.json").write_text('{"job_id": ', encoding="utf-8")
        self.run_cli("tick")
        self.assertTrue(damaged_directory.is_dir())
        os.utime(damaged_directory, (time.time() - 7200, time.time() - 7200))
        self.run_cli("tick")
        self.assertIn("DAMAGED", self.run_cli("list").stdout)
        self.assertIn("cannot be read", (self.state_dir / "errors.log").read_text(encoding="utf-8"))

    def test_ticks_a_little_under_a_minute_apart_both_check(self) -> None:
        job_id = self.add_job_and_return_id("--title", "Each minute", "--until", "exit 1", "--then", "exit 0", "--every", "60")
        self.run_cli("tick")
        job_file = self.state_dir / "jobs" / job_id / "job.json"
        record = json.loads(job_file.read_text(encoding="utf-8"))
        record["last_checked_epoch"] = earlier = time.time() - 58
        job_file.write_text(json.dumps(record), encoding="utf-8")
        self.run_cli("tick")
        self.assertGreater(json.loads(job_file.read_text(encoding="utf-8"))["last_checked_epoch"], earlier)


if __name__ == "__main__":
    unittest.main()
