# When Ready

When Ready waits until one command succeeds and then runs a second command in the background. It is for people on Windows who want a job to start by itself once a file, a download or another computer is ready, without keeping a terminal open.

## What It Does

You add a job that is made of two commands. By default, the check command (`--until`) runs once a minute until it exits with code 0. Then the job command (`--then`) starts in a hidden window, and its output goes to a log file. A Windows scheduled task does the checking by running `when_ready.py tick` every minute.

A job gives up after 24 hours by default. Finished jobs stay in the `state\done` folder next to `when_ready.py` for 14 days and then go to the Recycle Bin.

When Ready can send a notification when a job fails or finishes. It hands the message to a program or script that you choose, which can pass it on by email, chat or a desktop notification.

## What You Need

- Windows
- Python 3, with `python.exe` and `pythonw.exe` on the PATH (tested with Python 3.12). No other packages are needed.

## Installation

```powershell
git clone https://github.com/antonchungfrantisak/When-Ready.git
cd When-Ready
powershell -ExecutionPolicy Bypass -File .\install-task.ps1
```

`install-task.ps1` registers a scheduled task named `when-ready` for the current user. The task runs every minute while you are signed in. `install-task.ps1` takes three options: `-TaskName <name>` gives the task another name, `-Highest` runs it with the highest rights of your account, and `-Remove` deletes it again.

To run the tests, enter `python -m unittest test_when_ready.py` in the `When-Ready` folder.

## Use

Add a job from the folder in which its commands should run, or give that folder with `--cwd`. This job copies a report to a backup folder as soon as the report exists.

```powershell
python when_ready.py add --title "Copy report" --until "if exist D:\Exports\report.csv (exit 0) else (exit 1)" --then "copy D:\Exports\report.csv E:\Backup"
```

The command prints the job's id. `python when_ready.py list` shows every active job with its status, and `python when_ready.py cancel <id>` cancels one.

Options for `add`:

| Option | Default | What it does |
|---|---|---|
| `--every <seconds>` | 60 | Time between two checks |
| `--times-in-a-row <n>` | 1 | Number of successful checks in a row before the job command runs |
| `--give-up-hours <hours>` | 24 | Time after which the job stops waiting |
| `--retry-on-exit <codes>` | none | Exit codes of the job command, separated by commas, after which the job goes back to checking and runs again |
| `--safe-to-repeat` | off | Runs the job command again if it was interrupted, for instance by a restart |
| `--tell failure` or `--tell always` | `failure` | Notifies on failure only, or after success as well |
| `--cwd <folder>` | current folder | Folder in which both commands run |
| `--chat <id>` | none | Recipient passed on to your notification script |

### Notifications

Set the user environment variable `WHEN_READY_NOTIFY_COMMAND` to your notification program or script, for instance with `setx WHEN_READY_NOTIFY_COMMAND "C:\Tools\notify.cmd"`. Then sign out and in again, so that the scheduled task receives it. Your script gets the message as UTF-8 text on its standard input, with the last 800 characters of the job's output. It gets these environment variables as well:

- `WHEN_READY_JOB_ID`
- `WHEN_READY_STATUS`: `succeeded`, `failed`, `given_up` (stopped waiting) or `cut_off` (interrupted)
- `WHEN_READY_TITLE`, the title you gave with `--title` in `add`
- `WHEN_READY_EXIT_CODE`
- `WHEN_READY_CHAT_ID`, the value of `--chat`

Your script must exit with code 0 when it has delivered the message. Otherwise When Ready tries again every minute for an hour, then once an hour for up to 14 days.

## Limits

- Both commands run in `cmd.exe`, so its quoting rules apply.
- `cancel` does not stop a job command that has already started.
- When Ready stops a check command after 50 seconds and treats the check as failed.
- Set up a notification command before you use `--chat`. Otherwise When Ready keeps trying to send the message for 14 days, and the job stays in the active list all that time.
