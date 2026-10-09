#!/usr/bin/env python3
"""bill-ctl: minimal local control daemon for bill-app and chrome-remote.

Lets members of group `a` (and only them) check the state of, or restart,
exactly two systemd units, over a unix socket:

    /run/bill-ctl/bill-ctl.sock   mode 0660 root:a

The unit runs the daemon as User=root, Group=a with RuntimeDirectory=
bill-ctl, so systemd creates /run/bill-ctl owned root:a and the
process's primary group is a — a socket bound inside that directory
inherits group `a` from the process itself. The daemon (root with an
empty capability set, since it runs under NoNewPrivileges +
CapabilityBoundingSet=) therefore never needs to chown anything.

Protocol (one line per connection, ASCII, newline-terminated):

    <verb> <unit>\n
        verb in {restart, status}
        unit in {bill-app, chrome-remote}

Reply (one line):

    OK <...>     action performed / state reported
    ERR <...>    rejected or failed

Why a daemon instead of sudo/pkexec: the pi-web agent runs with
NoNewPrivileges=true, so the kernel refuses any privilege gain from its
process tree (setuid binaries, file capabilities) — `sudo` flatly declines.
This daemon keeps the privileged operation (systemctl restart) on the root
side and exposes only a fixed two-verb, two-unit surface to group `a`.

Security notes:
  * the socket group is the ACL — only group `a` can connect
  * at runtime this code runs as root from a root-owned copy in
    /opt/bill-ctl; user `a` can edit the repo copy but cannot change what
    the daemon does (re-run install.sh to pick up changes)
  * every request is logged to the journal: journalctl -u bill-ctl
  * restarts are rate-limited (BILL_CTL_MIN_RESTART, default 3 s) so a
    misbehaving client cannot flap the services
"""

import grp
import logging
import os
import signal
import socketserver
import subprocess
import sys
import threading
import time

SOCK_PATH = os.environ.get("BILL_CTL_SOCK", "/run/bill-ctl/bill-ctl.sock")
GROUP = os.environ.get("BILL_CTL_GROUP", "a")
UNITS = ("bill-app", "chrome-remote")          # hard-coded allowlist
VERBS = ("restart", "status")
MIN_RESTART = float(os.environ.get("BILL_CTL_MIN_RESTART", "3"))
MAX_LINE = 128
STATES = ("active", "activating", "inactive", "deactivating", "failed", "unknown")

log = logging.getLogger("bill-ctl")

class Gate:
    """Serializes restarts and enforces a minimum interval between them."""

    def __init__(self, min_interval):
        self.min_interval = min_interval
        self.lock = threading.Lock()
        self.last = 0.0

    def acquire(self):
        with self.lock:
            wait = self.last + self.min_interval - time.monotonic()
            if wait > 0:
                log.info("rate limit: sleeping %.1fs", wait)
                time.sleep(wait)      # inside the lock: restarts serialize
            self.last = time.monotonic()


GATE = Gate(MIN_RESTART)


def systemctl(*args, timeout=90):
    p = subprocess.run(["systemctl", *args], capture_output=True, text=True,
                       timeout=timeout)
    out = (p.stdout or p.stderr).strip()
    return p.returncode, out


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        line = self.rfile.readline(MAX_LINE + 1)
        if not line or len(line) > MAX_LINE or b"\r" in line:
            return self.reply("ERR malformed request")
        try:
            parts = line.decode("ascii").strip().split()
        except UnicodeDecodeError:
            return self.reply("ERR malformed request")
        if len(parts) != 2 or parts[0] not in VERBS or parts[1] not in UNITS:
            log.warning("rejected request %r", line[:MAX_LINE])
            return self.reply("ERR request not allowed")
        verb, unit = parts

        if verb == "status":
            rc, state = systemctl("is-active", unit, timeout=15)
            if state in STATES:
                self.reply("OK %s=%s" % (unit, state))
            else:
                self.reply("ERR status %s: %s" % (unit, state or "no output"))
            log.info("status %s -> %s", unit, state)
            return

        # restart
        GATE.acquire()
        try:
            rc, out = systemctl("restart", unit)
        except subprocess.TimeoutExpired:
            self.reply("ERR restart %s: timed out" % unit)
            log.error("restart %s timed out", unit)
            return
        if rc == 0:
            self.reply("OK restart %s" % unit)
            log.info("restart %s ok", unit)
        else:
            self.reply("ERR restart %s: %s" % (unit, out or "exit %d" % rc))
            log.error("restart %s failed rc=%s: %s", unit, rc, out)

    def reply(self, line):
        try:
            self.wfile.write((line + "\n").encode("ascii"))
            self.wfile.flush()
        except OSError:
            pass


def main():
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    try:
        gid = grp.getgrnam(GROUP).gr_gid
    except KeyError:
        log.critical("group %r not found; refusing to start", GROUP)
        return 1

    if os.path.exists(SOCK_PATH):
        try:
            os.unlink(SOCK_PATH)      # stale socket from a previous run
        except OSError:
            pass

    # Socket parent directory: under systemd, RuntimeDirectory= already
    # created it, owned root:<GROUP> (per the unit's User=/Group=). For a
    # manual instance we create it ourselves.
    dir_ = os.path.dirname(SOCK_PATH) or "/"
    try:
        os.makedirs(dir_, exist_ok=True)
    except OSError as e:
        log.critical("cannot create directory %s: %s", dir_, e)
        return 1

    # umask 007 -> socket mode 0660, group inherited from the process.
    os.umask(0o007)
    server = socketserver.ThreadingUnixStreamServer(SOCK_PATH, Handler)
    server.daemon_threads = True
    # The socket's group must be the operator group, or nobody can connect:
    # fail loudly rather than serve a socket no client may touch.
    st_gid = os.stat(SOCK_PATH).st_gid
    if st_gid != gid:
        log.critical("socket %s has group %d, but group %s (%d) is "
                     "required; re-check the unit's Group=%s or run as a "
                     "user in that group", SOCK_PATH, st_gid, GROUP, gid, GROUP)
        return 1
    log.info("listening on %s (group %s)", SOCK_PATH, GROUP)

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    t = threading.Thread(target=server.serve_forever,
                         kwargs={"poll_interval": 0.2}, daemon=True)
    t.start()
    try:
        while not stop.wait(0.2):
            pass
    finally:
        server.shutdown()
        server.server_close()
        try:
            os.unlink(SOCK_PATH)
        except OSError:
            pass
        log.info("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
