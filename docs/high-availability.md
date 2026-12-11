# High availability

## What runs today (one host)

- Two gateway processes, `glimmer-gateway@1` and `@2`, accept connections from one shared socket
  (`glimmer-gateway.socket`, port 8443). Either one can serve any request; state lives in the shared
  database, so nothing is tied to a process.
- If one process dies, the other keeps answering and systemd restarts the dead one within seconds.
  Drill on 2026-11-30: one instance killed outright under load - 579 of 581 requests succeeded; the two
  failures were requests in flight on the killed process (a client retry covers them), and all 455
  requests sent after the kill succeeded.
- A planned restart (`scripts/deploy.sh`) drains each instance in turn and loses no request.
- Jobs that must run once (alerts, purge, batch scheduler, backup) take a lease in the database, so
  only one instance runs them at a time and the other takes over if it stops.

What this does **not** cover: loss of the whole machine (power, kernel, disk, network).

## Adding a second host (when one is available)

1. Same OS packages, the repository (e.g. `/opt/glimmer`) checked out at the same commit, own Python venv (`./install.sh`,
   or copy `.venv`), `/etc/glimmer/tls` with a certificate issued by the same CA for the new name/IP
   (`scripts/make-certs.sh gateway` with `LAN_IP` set).
2. Shared state: SQLite cannot be shared across machines. Move `database:` to a server database both
   hosts reach (PostgreSQL), or run the second host as a warm standby that restores the nightly
   encrypted backup (`gateway/backup.py`) and takes over by hand.
3. Vault: point both hosts at one Vault (or a Vault cluster) so upstream keys and the log key match.
4. One address for clients: a virtual IP moved by keepalived (VRRP) between the hosts, or a load
   balancer in front checking `GET /readyz` on each.
5. Model servers: either each host runs its own vLLM (needs its own GPU), or both gateways list the
   same upstreams by network address instead of 127.0.0.1.

Until then high availability covers one host only.
