#!/usr/bin/env python3
"""
vault-sync.py
Background daemon - watches vault for changes and syncs automatically.

- Commits pending changes immediately on startup
- Commits and pushes local changes within 5 seconds of last edit
- Pulls from all remotes every 2 minutes
- Restarts itself when updated
- Runs silently in background, no window

Setup (run once per device):
    python /path/to/vault/scripts/setup-autosync.py
"""
from __future__ import annotations

import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

VAULT = Path(__file__).resolve().parent.parent
PULL_INTERVAL = 120
DEBOUNCE = 5
CHECK_INTERVAL = 2

LOG = VAULT / "scripts" / "vault-sync.log"


_lock_handle = None


def acquire_single_instance_lock(wait: float = 5.0) -> bool:
    """One daemon per vault, enforced by an OS file lock.

    Two daemons against one vault both run `git add -A` / commit / push on a
    2-second loop: they fight over index.lock and interleave each other's
    commits. That state is easy to reach — see restart_if_updated for the
    Windows watchdog race, and on Linux the cron line printed by
    setup-autosync.py launches another instance every two minutes whether one
    is running or not. The lock is held by the process, so the OS releases it
    on any kind of death: no stale PID file to clean up. The short wait covers
    a hand-off from a supervisor, which takes milliseconds.
    """
    global _lock_handle
    lock_path = VAULT / "scripts" / ".vault-sync.lock"
    deadline = time.time() + wait
    while True:
        f = None
        try:
            f = open(lock_path, "a+")
            f.seek(0)
            try:
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except ImportError:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            _lock_handle = f
            return True
        except OSError:
            if f is not None:
                try:
                    f.close()
                except Exception:
                    pass
            if time.time() >= deadline:
                return False
            time.sleep(1)


def release_single_instance_lock():
    global _lock_handle
    if _lock_handle is None:
        return
    try:
        import msvcrt
        _lock_handle.seek(0)
        msvcrt.locking(_lock_handle.fileno(), msvcrt.LK_UNLCK, 1)
    except Exception:
        pass
    try:
        _lock_handle.close()
    except Exception:
        pass
    _lock_handle = None


def log(msg: str):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with LOG.open("a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
        lines = LOG.read_text(encoding="utf-8").splitlines()
        if len(lines) > 500:
            LOG.write_text("\n".join(lines[-400:]) + "\n", encoding="utf-8")
    except Exception:
        pass


def git(cmd: str) -> tuple[int, str, str]:
    result = subprocess.run(
        f'git -C "{VAULT}" {cmd}',
        shell=True, capture_output=True, text=True
    )
    return result.returncode, result.stdout.strip(), result.stderr.strip()


def has_changes() -> bool:
    _, out, _ = git("status --porcelain")
    return bool(out)


def get_remotes() -> list[str]:
    _, out, _ = git("remote")
    return [r for r in out.splitlines() if r.strip()]


def ensure_git_identity():
    _, name, _ = git("config user.name")
    if not name:
        git("config user.name vault-sync")
        git("config user.email vault-sync@local")


def sync_branch() -> str:
    """The branch this daemon syncs — whatever HEAD is currently on (main,
    master, …). Hardcoding 'main' silently breaks a vault on 'master' (push
    fails 'src refspec main does not match any'). Falls back to 'main' only
    if HEAD is detached/unknown."""
    _, branch, _ = git("rev-parse --abbrev-ref HEAD")
    return branch if branch and branch != "HEAD" else "main"


def pull():
    branch = sync_branch()
    for remote in get_remotes():
        code, out, err = git(f"pull {remote} {branch}")
        if code != 0 and err:
            log(f"PULL {remote} ERROR: {err[:120]}")
        elif "Already up to date" not in out and out:
            log(f"Pulled from {remote}")


_last_pushed: dict[str, str] = {}


def push_commits():
    """Push the branch to every remote whose last successful push was an
    older HEAD.

    Kept separate from push() because push() returns on "nothing to commit"
    before it ever reaches a push. A commit made outside the daemon — you
    write a note, commit it yourself, the working tree is clean — was
    therefore never pushed: it sat local until some unrelated file change
    happened to trigger an auto-commit. With two remotes that also let one
    remote sit commits behind the other indefinitely, so a teammate syncing
    from the lagging one reads stale docs. Called on the pull interval as
    well, which levels the remotes after a pull. Costs nothing while HEAD has
    not moved: no network call at all.
    """
    _, head, _ = git("rev-parse HEAD")
    if not head:
        return
    branch = sync_branch()
    for remote in get_remotes():
        if _last_pushed.get(remote) == head:
            continue
        code, out, err = git(f"push {remote} {branch}")
        if code == 0:
            _last_pushed[remote] = head
            if "Everything up-to-date" not in f"{out}{err}":
                log(f"Pushed to {remote}")
        elif err:
            log(f"Push {remote} error: {err[:120]}")


def push():
    ensure_git_identity()
    git("add -A")
    ts = datetime.now().strftime("%H:%M")
    code, out, err = git(f'commit -m "vault: auto-sync {ts}"')
    if "nothing to commit" not in out:
        if code != 0:
            log(f"Commit error: {err or out}")
            return
        log(f"Committed: {out[:80]}")
    push_commits()


def restart_if_updated(script_mtime: float) -> float:
    """Exit when the script on disk changes; the supervisor starts the new one.

    This used to spawn its own replacement and exit, which left two daemons
    running. setup-autosync.py registers a watchdog that runs this process
    *synchronously* in a loop (Run ..., True / Sleep 5000), so the moment this
    one exited the watchdog started one of its own — alongside the child just
    spawned here. Every edit to this script doubled the daemons, and they
    stayed doubled. Worse, the survivor was then the detached child rather
    than the watchdog's, so the watchdog kept relaunching instances forever.
    Exiting and leaving the restart to whatever supervises the daemon keeps
    exactly one: the Startup watchdog on Windows (≤5s), the cron line on
    Linux (≤2min). Run by hand with no supervisor, it stops after an update
    and says so in the log.
    """
    current = Path(__file__).stat().st_mtime
    if current != script_mtime:
        log("vault-sync.py updated - exiting; supervisor will start the new one.")
        release_single_instance_lock()
        sys.exit(0)
    return script_mtime


def main():
    if not acquire_single_instance_lock():
        log(f"Another vault-sync already running for {VAULT} - exiting.")
        return
    log(f"vault-sync started - watching {VAULT}")
    _, status, _ = git("status --porcelain")
    log(f"Status: {status[:120] if status else 'clean'}")

    if status:
        push()

    last_pull = time.time()
    pending_since: float | None = None
    script_mtime = Path(__file__).stat().st_mtime

    while True:
        try:
            now = time.time()

            if now - last_pull >= PULL_INTERVAL:
                pull()
                last_pull = now
                push_commits()
                script_mtime = restart_if_updated(script_mtime)

            if has_changes():
                if pending_since is None:
                    pending_since = now
            else:
                pending_since = None

            if pending_since is not None and now - pending_since >= DEBOUNCE:
                push()
                pending_since = None

        except Exception as e:
            log(f"ERROR: {e}")

        time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    main()
