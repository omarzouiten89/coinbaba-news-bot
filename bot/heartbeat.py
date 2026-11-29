"""Hybrid mode: while the Mac bot runs, it tells GitHub "I'm alive" every few minutes.

It force-pushes one empty commit (dated now) to the branch `heartbeat` of the bot's own
repository. The GitHub job reads that date and skips its run while the Mac is alive.
No file of the project is changed and the history of `main` is not touched.
"""
from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import time
from pathlib import Path

log = logging.getLogger(__name__)

BRANCH = "heartbeat"
EVERY = 240          # seconds between two heartbeats
STEADY = 600         # the Mac publishes only after 10 minutes of heartbeats without a gap:
                     # longer than one GitHub run (9 min max), so the two bots never post together
_state = {"hybrid": False, "last_ok": 0.0, "streak_start": 0.0}


def may_publish() -> bool:
    """False while the Mac is not surely the active bot (just woke up, or GitHub can't be reached).
    In that case GitHub keeps posting, and the Mac only reads and marks things as seen."""
    if not _state["hybrid"]:
        return True
    now = time.time()
    return now - _state["last_ok"] < EVERY + 120 and _state["last_ok"] - _state["streak_start"] >= STEADY


def _record(ok: bool) -> None:
    now = time.time()
    if not ok:
        _state["streak_start"] = 0.0
        return
    if not _state["streak_start"] or now - _state["last_ok"] > EVERY + 120:  # first beat, or after sleep
        _state["streak_start"] = now
    _state["last_ok"] = now


def _git(repo: Path, *args: str, stdin: str = "") -> str:
    env = dict(os.environ,
               GIT_AUTHOR_NAME="coinbaba-bot", GIT_AUTHOR_EMAIL="coinbaba-bot@users.noreply.github.com",
               GIT_COMMITTER_NAME="coinbaba-bot", GIT_COMMITTER_EMAIL="coinbaba-bot@users.noreply.github.com")
    out = subprocess.run(["git", *args], cwd=repo, input=stdin, capture_output=True, text=True,
                         env=env, timeout=60)
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip()[:300])
    return out.stdout.strip()


def send_heartbeat(repo: Path) -> None:
    empty_tree = _git(repo, "mktree")
    commit = _git(repo, "commit-tree", empty_tree, "-m", "mac alive")
    _git(repo, "push", "--force", "--quiet", "origin", f"{commit}:refs/heads/{BRANCH}")


async def heartbeat_loop(repo: Path, every_seconds: int = EVERY) -> None:
    _state["hybrid"] = True
    failures = 0
    was_active = None
    while True:
        try:
            await asyncio.to_thread(send_heartbeat, repo)
            _record(True)
            failures = 0
        except Exception as exc:
            _record(False)
            failures += 1
            if failures in (1, 12):
                log.warning("Heartbeat failed (%s): the Mac stays on standby, GitHub posts", exc)
        active = may_publish()
        if active != was_active:
            log.info("Mac is %s", "the active bot: publishing" if active else
                     "on standby (GitHub may be posting): reading only")
            was_active = active
        await asyncio.sleep(every_seconds)
