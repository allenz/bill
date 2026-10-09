# bill-ctl — restart bill-app / chrome-remote from pi-web

pi-web (the agent harness) runs as user `a` with `NoNewPrivileges=true`,
so the kernel refuses every privilege-gain path from its process tree:
`sudo` declines to run, `pkexec` and setuid helpers are blocked, file
capabilities are off the table. From inside a pi-web session you can only
act as unprivileged `a` — but `bill-app` and `chrome-remote` are *system*
services, and restarting them needs root.

bill-ctl bridges that gap with the narrowest possible surface: a root
daemon that listens on a group-ACL'd unix socket and accepts exactly two
verbs on exactly two units, plus a plain CLI client the LLM can run from
the bash tool. No custom harness tooling is involved.

## Files

| File                   | Role                                                                  |
|------------------------|-----------------------------------------------------------------------|
| `bill-ctl.py`          | The daemon (stdlib only). Runs as root from `/opt/bill-ctl/`.         |
| `bill-ctl.service`     | systemd unit for the daemon, heavily sandboxed (see below).           |
| `bill-ctl`             | CLI client (stdlib only). Installed to `/usr/local/bin/bill-ctl`.     |
| `install.sh`           | One-shot installer: copies daemon + client to root-owned locations, installs the unit. Run with `sudo`. |

Runtime layout:

```
/etc/systemd/system/bill-ctl.service     unit
/opt/bill-ctl/bill-ctl.py                code root executes (root-owned;
                                         user a can NOT modify it)
/run/bill-ctl/                         created by systemd (RuntimeDirectory=),
                                         owned root:a per the unit's User=/Group=
/run/bill-ctl/bill-ctl.sock            mode 0660 root:a — the ACL
/usr/local/bin/bill-ctl                  CLI client (root-owned copy)
```

## Usage

```sh
bill-ctl                        # status of both units
bill-ctl status bill-app        # -> OK bill-app=active
bill-ctl restart bill-app       # -> OK restart bill-app
bill-ctl restart chrome-remote
```

From pi-web the LLM just runs these via the bash tool — after a restart,
call `status` again (a few seconds later) to verify the unit is back.

## Protocol

One line per connection to `/run/bill-ctl/bill-ctl.sock` (ASCII, `\n`-terminated,
CR rejected), reply is one line:

```
status  bill-app        ->  OK bill-app=active
status  chrome-remote   ->  OK chrome-remote=active
restart bill-app        ->  OK restart bill-app
restart chrome-remote   ->  OK restart chrome-remote
```

Anything else (unknown verb, unknown unit, malformed line, >128 bytes) is
rejected with `ERR ...`. Verb and unit are checked against hard-coded
tuples **in the daemon** — the client's own validation is UX only; there
is no configuration surface, and nothing the client sends is ever
interpolated into a command line.

## Security model (layered)

1. **Kernel ACL** — the socket is `0660 root:a`. The daemon runs as
   `User=root, Group=a` with an empty capability set (under
   `NoNewPrivileges` root can no `chown`), so the group comes from the
   process's own primary gid on the socket it binds inside the unit's
   `RuntimeDirectory` — no chown, no capabilities needed anywhere. Only
   group-`a` members can connect; `a` is exactly the operator group
   (bill-app itself runs `Group=a`). No token is needed: a token readable by `a` adds nothing,
   and one that is not, is useless to `a`.
2. **Hard-coded allowlist** — the daemon only knows `restart|status` ×
   `bill-app|chrome-remote`. No other unit, verb, or argument exists, and
   the check happens on the root side, so it cannot be bypassed by any
   client (CLI or hand-rolled socket code in a bash command).
3. **Root-owned code** — the daemon runs from `/opt/bill-ctl`
   (root:root) and the client from `/usr/local/bin`. User `a` owns this
   repo and can edit the copies here, but that changes nothing until a
   human re-runs `install.sh`. A compromised LLM session cannot alter what
   root executes.
4. **Sandboxed daemon** — `bill-ctl.service` sets `NoNewPrivileges`,
   `ProtectSystem=strict`, `ProtectHome`, `PrivateTmp`, `PrivateDevices`,
   `CapabilityBoundingSet=` (empty), `RestrictAddressFamilies=AF_UNIX`,
   `RestrictNamespaces`, `LockPersonality`, `RestrictRealtime`,
   `RestrictSUIDSGID`, `ProtectKernel*`, `ProtectControlGroups`,
   `ProtectClock`, `ProtectHostname`. Its only egress is the local socket
   and `systemctl` (system bus as root).
5. **Rate limit** — restarts are serialized and spaced ≥ 3 s apart
   (`BILL_CTL_MIN_RESTART`), so a misbehaving/looping client cannot flap
   the services.
6. **Audit** — every request and result is in the journal:
   `journalctl -u bill-ctl` (systemd's own restart records follow).

**Worst case with a fully compromised session:** the attacker (as `a`) can
restart `bill-app` and `chrome-remote` (bounded flapping) and read their
`active/failed` state — the same as any other member of group `a`. Nothing
else: no files, no other units, no escalation.

## Why not the obvious alternatives

- **`sudo`/`pkexec` from pi-web** — kernel-blocked by
  `NoNewPrivileges=true` on `pi-web.service`; `sudo` refuses outright.
- **polkit rule granting `manage-units`** — polkit cannot scope
  `org.freedesktop.systemd1.manage-units` to one unit (the unit name is a
  D-Bus argument the rule can't see), so user `a` could manage *every*
  system unit, passwordlessly, from an LLM session. Broader than needed.
- **in-app self-restart endpoint** — when the app is hung or crashed, its
  own endpoint is dead too; an out-of-band trigger is the whole point.

## Install

Prereqs: this box's `bill-app.service` and `chrome-remote.service`
(the latter's install notes are in `../chrome-remote.service`), group `a`.

```sh
cd /srv/code/bill/bill-ctl
sudo ./install.sh
bill-ctl                 # as a: expect OK ...=active for both
```

No harness changes needed: the `bill-ctl` client is in the LLM's PATH.

## Operations

```sh
journalctl -u bill-ctl -f                       # watch requests
systemctl status bill-ctl
sudo systemctl restart bill-ctl                 # daemon itself
```

- `restart bill-app` drops in-flight requests; the service is `Type=exec`
  with `Restart=always`, so call `bill-ctl status bill-app` after a few
  seconds to confirm `active`.
- `restart chrome-remote` keeps site logins (profile in
  `/srv/allen/ecw/chrome-remote`) but resets tabs to `about:blank`.
- If `bill-app` is crash-looping, restarts will keep "succeeding" — read
  `journalctl -u bill-app` / `logs/uvicorn.log` instead.

## Testing a manual instance (no root)

```sh
BILL_CTL_SOCK=/tmp/bill-ctl.sock python3 bill-ctl.py &   # as a: socket is a:a
BILL_CTL_SOCK=/tmp/bill-ctl.sock bill-ctl
kill %1
```

## Updating / uninstalling

```sh
# update (after editing files in this dir)
sudo ./install.sh
# uninstall
sudo systemctl disable --now bill-ctl
sudo rm /etc/systemd/system/bill-ctl.service /opt/bill-ctl/bill-ctl.py \
        /usr/local/bin/bill-ctl
sudo systemctl daemon-reload
```
