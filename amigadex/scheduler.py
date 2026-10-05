"""Periodic crawl inside the web process, for hosts without cron.

Azure App Service on Linux does not run WebJobs on this plan, so the web app
starts the crawl itself: a daemon thread runs `python -m amigadex update` in
a subprocess every AMIGADEX_CRAWL_HOURS hours. The subprocess keeps crawl
memory out of the web process, and its output goes to the container log.

The database records when the last complete crawl finished (the overlaps
phase), so a restart or a deploy does not trigger a fresh crawl, a crawl cut
short by a restart is resumed a minute after the app comes back, and a
crawl that fails is tried again ten minutes later, doing only the phases
that are left. News is lighter and more pressing: a second thread reads the
feeds every AMIGADEX_NEWS_MINUTES (60), next to the long crawl, with its own
lock, so new threads and articles never wait hours for a full pass. A deploy that changes config/sources.toml is followed by a
crawl of the phases that read it, so a new source does not wait hours. The crawl lock in __main__ still guards against two runs at
once (a manual run from SSH, say).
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


def last_finished(db_path):
    """When the last complete crawl finished, as a Unix time, or None.

    The truth is in the database: `update` records when its last phase
    (overlaps) finished, and that survives a restart and a lost marker. A
    database without that record has never completed a crawl with this
    code, so one is due now; the marker file is written for information only.
    """
    from . import db
    try:
        conn = db.connect(db.working_copy(db_path))
        try:
            done = db.get_meta(conn, "phase:overlaps")
        finally:
            conn.close()
        if done:
            from datetime import datetime
            return datetime.fromisoformat(done).timestamp()
    except Exception:
        pass
    return None


def sources_changed(db_path):
    """True when config/sources.toml is not the file the last crawl used: a deploy that adds a source is followed
    by a crawl right away, and `update` then does only the phases that read the file."""
    from . import DEFAULT_SOURCES, db
    from .__main__ import config_pending
    try:
        conn = db.connect(db.working_copy(db_path))
        try:
            return config_pending(conn, DEFAULT_SOURCES)
        finally:
            conn.close()
    except Exception:
        return False


def due_in(db_path, hours, now=None):
    """Seconds until the next crawl is due; 0 or less means now."""
    last = last_finished(db_path)
    if last is None or sources_changed(db_path):
        return 0
    return last + hours * 3600 - (now if now is not None else time.time())


RETRY_AFTER_FAILURE = 600     # a crawl that exits with an error is tried again after this many seconds


def run_once(db_path):
    """Run `update` once. Returns True when it finished cleanly."""
    print(f"[scheduler] crawl starting on {db_path}", flush=True)
    result = subprocess.run([sys.executable, "-m", "amigadex", "update", "--db", db_path],
                            cwd=str(ROOT), check=False)
    print(f"[scheduler] crawl finished with exit code {result.returncode}", flush=True)
    if result.returncode < 0:
        _record_kill(db_path, -result.returncode)
    if result.returncode == 0:
        marker = marker_path(db_path)
        os.makedirs(os.path.dirname(os.path.abspath(marker)), exist_ok=True)
        with open(marker, "w") as f:
            f.write(time.strftime("%Y-%m-%dT%H:%M:%SZ\n", time.gmtime()))
    return result.returncode == 0


def _record_kill(db_path, signum):
    """A crawl that died by signal (9 = killed, usually the container's memory limit) shows up on /sources."""
    from . import db
    try:
        conn = db.connect(db.working_copy(db_path))
        try:
            mem = ", ".join(f"{k} {v} MB" for k, v in memory().items())
            db.log_error(conn, "crawl process", RuntimeError(
                f"the crawl was killed by signal {signum}" + (" (out of memory?)" if signum == 9 else "")
                + f"; web process view: {mem}"))
        finally:
            conn.close()
    except Exception as e:
        print(f"[scheduler] could not record the kill: {e}", flush=True)


def memory():
    """What the container and this process use, in MB, for the admin page. Best effort on Linux."""
    out = {}
    try:
        import resource
        out["process_peak_rss"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
    except Exception:
        pass
    try:
        info = dict(line.split(":")[0:1] + [line.split()[1]] for line in open("/proc/meminfo") if ":" in line)
        out["host_total"] = int(info["MemTotal"]) // 1024
        out["host_available"] = int(info["MemAvailable"]) // 1024
    except Exception:
        pass
    for path, key in (("/sys/fs/cgroup/memory.max", "limit"), ("/sys/fs/cgroup/memory.current", "used"),
                      ("/sys/fs/cgroup/memory/memory.limit_in_bytes", "limit"), ("/sys/fs/cgroup/memory/memory.usage_in_bytes", "used")):
        try:
            v = open(path).read().strip()
            if v.isdigit() and int(v) < 1 << 50:
                out.setdefault(f"container_{key}", int(v) // (1024 * 1024))
        except Exception:
            pass
    try:
        out["container_uptime_min"] = int(float(open("/proc/uptime").read().split()[0]) // 60)
    except Exception:
        pass
    return out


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
            ok = run_once(db_path)
        except Exception as e:  # never let the thread die
            print(f"[scheduler] crawl could not start: {e}", flush=True)
            ok = False
        if not ok or due_in(db_path, hours) <= 0:
            # The phases already done are recorded, so the retry only does what is left. A run that leaves the
            # crawl still due (another crawl held the lock, say) waits the same way rather than spinning.
            time.sleep(RETRY_AFTER_FAILURE)


def news_age(db_path):
    """Seconds since the news phase last finished (in a full crawl or alone); infinite when it never did."""
    from . import db
    try:
        conn = db.connect(db.working_copy(db_path))
        try:
            done = db.get_meta(conn, "phase:news")
        finally:
            conn.close()
        if done:
            from datetime import datetime
            return time.time() - datetime.fromisoformat(done).timestamp()
    except Exception:
        pass
    return float("inf")


def _news_loop(db_path, minutes, first_delay):
    time.sleep(first_delay)
    while True:
        if news_age(db_path) >= minutes * 60:
            try:
                print("[scheduler] news run starting", flush=True)
                result = subprocess.run([sys.executable, "-m", "amigadex", "news", "--db", db_path],
                                        cwd=str(ROOT), check=False)
                print(f"[scheduler] news run finished with exit code {result.returncode}", flush=True)
            except Exception as e:  # never let the thread die
                print(f"[scheduler] news run could not start: {e}", flush=True)
        time.sleep(300)


def start(db_path, hours, first_delay=60):
    """Start the crawl thread, and the news thread, once per process. hours <= 0 disables both."""
    global _started
    if _started or hours <= 0:
        return False
    _started = True
    threading.Thread(target=_loop, args=(db_path, hours, first_delay),
                     name="amigadex-crawl", daemon=True).start()
    minutes = news_minutes_from_env()
    if minutes > 0:
        threading.Thread(target=_news_loop, args=(db_path, minutes, first_delay + 120),
                         name="amigadex-news", daemon=True).start()
    print(f"[scheduler] crawling every {hours} h, news every {minutes} min, db={db_path}", flush=True)
    return True


def news_minutes_from_env():
    try:
        return float(os.environ.get("AMIGADEX_NEWS_MINUTES", "60"))
    except ValueError:
        return 60.0


def hours_from_env():
    try:
        return float(os.environ.get("AMIGADEX_CRAWL_HOURS", "0"))
    except ValueError:
        return 0.0
