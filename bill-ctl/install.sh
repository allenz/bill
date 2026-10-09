#!/bin/sh
# Install bill-ctl: root daemon + unit + CLI client.
#
#   cd /srv/code/bill/bill-ctl && sudo ./install.sh
#
# Copies the daemon to /opt/bill-ctl (root-owned, so user a — who can edit
# the repo — cannot change what root executes) and the client to
# /usr/local/bin/bill-ctl. Re-run after editing files here to update the
# running install.
set -eu

[ "$(id -u)" = 0 ] || { echo "run as root: sudo ./install.sh" >&2; exit 1; }
DEST=/opt/bill-ctl

install -d -m 0755 -o root -g root "$DEST"
install -m 0755 -o root -g root bill-ctl.py "$DEST/bill-ctl.py"
install -m 0644 -o root -g root bill-ctl.service /etc/systemd/system/bill-ctl.service
install -m 0755 -o root -g root bill-ctl /usr/local/bin/bill-ctl
systemctl daemon-reload
systemctl enable --now bill-ctl.service

echo
systemctl --no-pager status bill-ctl | head -n 6
ls -l /run/bill-ctl/bill-ctl.sock
echo
echo "installed. Try:  bill-ctl status bill-app"
