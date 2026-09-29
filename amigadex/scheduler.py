"""Periodic crawl inside the web process, for hosts without cron.

Azure App Service on Linux does not run WebJobs on this plan, so the web app
starts the crawl itself: a daemon thread runs `python -m amigadex update` in
a subprocess every AMIGADEX_CRAWL_HOURS hours. The subprocess keeps crawl
memory out of the web process, and its output goes to the container log.

A marker file next to the database records when the last run finished, so a
restart or a deploy does not trigger a fresh crawl, a crawl cut short by a
restart is resumed a minute after the app comes back, and a failing crawl is
retried at the next interval, not in a loop. The crawl lock in __main__ still
guards against two runs at once (a manual run from SSH, say).
"""

import os
import subprocess
import sys
import threading
import time

from . import ROOT

_started = False


def marker_path(db_path):
    return f"{db_path}.last-update"


def due_in(db_path, hours, now=None):
    """Seconds until the next crawl is due; 0 or less means now."""
    try:
        last = os.path.getmtime(marker_path(db_path))
    except OSError:
        return 0
    return last + hours * 3600 - (now if now is not None else time.time())


def run_once(db_path):
    print(f"[scheduler] crawl starting on {db_path}", flush=True)
    result = subprocess.run([sys.executable, "-m", "amigadex", "update", "--db", db_path],
                            cwd=str(ROOT), check=False)
    print(f"[scheduler] crawl finished with exit code {result.returncode}", flush=True)
    marker = marker_path(db_path)
    os.makedirs(os.path.dirname(os.path.abspath(marker)), exist_ok=True)
    with open(marker, "w") as f:
        f.write(time.strftime("%Y-%m-%dT%H:%M:%SZ\n", time.gmtime()))


def run_command(db_path, command):
    """Run one crawl command now, in a background thread (the crawl lock refuses a second concurrent crawl)."""
    def target():
        print(f"[scheduler] {command} requested from the site", flush=True)
        result = subprocess.run([sys.executable, "-m", "amigadex", command, "--db", db_path], cwd=str(ROOT), check=False)
        print(f"[scheduler] {command} finished with exit code {result.returncode}", flush=True)
    threading.Thread(target=target, name=f"amigadex-{command}", daemon=True).start()


def _loop(db_path, hours, first_delay):
    time.sleep(first_delay)
    while True:
        wait = due_in(db_path, hours)
        if wait > 0:
            time.sleep(min(wait, 600))
            continue
        try:
            run_once(db_path)
        except Exception as e:  # never let the thread die
            print(f"[scheduler] crawl could not start: {e}", flush=True)
            time.sleep(600)


def start(db_path, hours, first_delay=60):
    """Start the crawl thread once per process. hours <= 0 disables it."""
    global _started
    if _started or hours <= 0:
        return False
    _started = True
    threading.Thread(target=_loop, args=(db_path, hours, first_delay),
                     name="amigadex-crawl", daemon=True).start()
    print(f"[scheduler] crawling every {hours} h, db={db_path}", flush=True)
    return True


def hours_from_env():
    try:
        return float(os.environ.get("AMIGADEX_CRAWL_HOURS", "0"))
    except ValueError:
        return 0.0
