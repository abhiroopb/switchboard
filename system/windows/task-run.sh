#!/usr/bin/env bash
# task-run.sh: the run step every \switchboard\ scheduled task shares on Windows.
#
# Sourced by the task action that register-scheduled-tasks.ps1 writes, then called as:
#
#   switchboard_task_run <log file> <command> [args...]
#
# It runs the command with stdin from /dev/null (conhost --headless gives a task no stdin
# handle, and a child that inherits none fails), appends stdout and stderr to the log, and
# writes "[switchboard task] exit <code> at <time> (attempt N of M)" for a nonzero exit, because
# Task Scheduler's LastTaskResult can show 0 under conhost and its history log is off.
#
# Exit 127 is retried (rt-44759ffdf476). When the machine sleeps
# through a scheduled start, Task Scheduler runs the missed start (StartWhenAvailable) in a
# Modern Standby maintenance wake that can end within the same millisecond, and the
# run sits frozen until the real wake hours later. Then its command can die before writing a
# byte, and the task logs "exit 127" with no error text. Git Bash reports a Windows
# crash status it does not know, such as 0xC0000142 (a process that could not finish
# starting), as a silent 127, while a missing command prints "command not found". The bash
# running this function survives, and a new child it starts runs normally even after Task
# Scheduler stops the run, so a retry here recovers the run.
#
# Only a 127 that left nothing in the log is retried, as in every incident run. A command
# that is really missing prints "command not found", and a script that stops partway has
# written its own lines, so neither runs again: a set -e script whose tool is missing
# halfway would otherwise redo its first half twice. The loops also hold tick locks, and
# the backup uses --if-due, so a retry that overlaps a new run does no harm.
#
# No command substitution and no extra process on the success path: a kernel leak seen on
# Windows keeps every exited process until reboot (rt-9f3bc620b98a).
#
# SWITCHBOARD_TASK_ATTEMPTS (default 3) and SWITCHBOARD_TASK_RETRY_WAIT (seconds, default 30) tune it.

# True when <log> holds data written at or after <start> ($EPOCHREALTIME). Failure path only.
_switchboard_task_wrote_since() {
  local log="$1" start="${2/[.,]/}" mtime
  [ -s "$log" ] || return 1
  mtime=$(stat -c %.6Y -- "$log" 2>/dev/null) || return 0
  mtime="${mtime/[.,]/}"
  [ "$mtime" -ge "$start" ] 2>/dev/null || return 1
}

switchboard_task_run() {
  local log="$1" attempt=1 rc start
  local max="${SWITCHBOARD_TASK_ATTEMPTS:-3}" wait="${SWITCHBOARD_TASK_RETRY_WAIT:-30}"
  shift
  while :; do
    start=$EPOCHREALTIME
    "$@" < /dev/null >> "$log" 2>&1
    rc=$?
    if [ "$rc" -eq 0 ]; then
      [ "$attempt" -gt 1 ] && printf '[switchboard task] ok at %(%Y-%m-%d %H:%M:%S %z)T on attempt %s of %s\n' -1 "$attempt" "$max" >> "$log"
      return 0
    fi
    if [ "$rc" -eq 127 ] && [ "$attempt" -lt "$max" ] && ! _switchboard_task_wrote_since "$log" "$start"; then
      printf '[switchboard task] exit %s at %(%Y-%m-%d %H:%M:%S %z)T (attempt %s of %s, retrying in %ss)\n' "$rc" -1 "$attempt" "$max" "$wait" >> "$log"
      attempt=$((attempt + 1))
      sleep "$wait"
      continue
    fi
    printf '[switchboard task] exit %s at %(%Y-%m-%d %H:%M:%S %z)T (attempt %s of %s)\n' "$rc" -1 "$attempt" "$max" >> "$log"
    return "$rc"
  done
}
