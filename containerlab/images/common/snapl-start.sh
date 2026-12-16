#!/bin/sh
# Start-up for the app_policy lab's nodes (spec 019 research R6), then the
# image's own command. Lab plumbing only: nothing here is under intent.
set -eu

# Key-only SSH as snapl: the lab's public key, bind-mounted by the topology,
# installed with the ownership and modes sshd's StrictModes demands.
install -d -o snapl -g snapl -m 700 /home/snapl/.ssh
install -o snapl -g snapl -m 600 /etc/snapl/authorized_keys /home/snapl/.ssh/authorized_keys

# New host keys on every deploy; dev.lab-deploy records them in known_hosts.
ssh-keygen -A >/dev/null
/usr/sbin/sshd

# A provider answers on its service ports, so the traffic checks can connect.
for port in ${SNAPL_LISTEN:-}; do
  socat TCP-LISTEN:"$port",fork,reuseaddr SYSTEM:'echo snapl' &
done

exec "$@"
