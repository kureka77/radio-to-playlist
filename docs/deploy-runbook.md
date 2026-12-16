# Deployment Runbook: DigitalOcean Droplet + Caddy TLS

This runbook provisions a DigitalOcean Droplet running the Afterhours stack
with automatic TLS via Caddy. It records the steps as run for the live
deployment; replace `<domain>` with your own hostname throughout.

## Prerequisites

- DigitalOcean account
- DNS control for the domain (here: a zone on Cloudflare)
- A dedicated SSH key for the Droplet (§1)
- `glab` authenticated to the GitLab project (optional, to register the deploy key from the CLI)

## 1. Provision the Droplet

### Create a dedicated SSH key (on your Mac)

Use a key only for this Droplet, not your GitHub/GitLab key, so one can be
rotated or revoked without touching the others.

```bash
ssh-keygen -t ed25519 -f ~/.ssh/id_ed25519_do -C "afterhours-fm droplet"
ssh-add --apple-use-keychain ~/.ssh/id_ed25519_do   # store the passphrase in the keychain
pbcopy < ~/.ssh/id_ed25519_do.pub                   # paste into DigitalOcean below
```

### Create the Droplet (DigitalOcean console)

1. Create → Droplets → Region: **London, LON1** (required: UK data residency)
2. Image: **Ubuntu 24.04 (LTS) x64**
3. Size: Basic → Regular → **1 GB RAM / 1 vCPU ($6/mo)**. Enough to run the stack; swap (§3) covers the first build.
4. Authentication: **SSH Key** → New SSH Key → paste the key from above
5. Tick **Enable automated backups**, then choose **Usage-Based**, weekly (see §7 Backups)
6. Networking: **Public IPv4 on, Public IPv6 off.** DNS only has an A record, and IPv6 would add ufw/Docker rules to get right for no gain.
7. Monitoring: tick **improved metrics monitoring** (free; shows memory and swap, the constraint on 1 GB)
8. Hostname: `afterhours-fm`
9. Create Droplet

### Read the IP from the Droplet itself

Take the IP from **Droplets → your Droplet → ipv4**, and nowhere else.
On the first deploy, a DNS record created from a guessed IP pointed at a
stranger's server: it answered ping but SSH timed out.

### Add an SSH alias (on your Mac)

```
Host afterhours
  HostName <DROPLET_IP>
  User root
  IdentityFile ~/.ssh/id_ed25519_do
  IdentitiesOnly yes
  UseKeychain yes
  AddKeysToAgent yes
```

`IdentitiesOnly` offers only this key, so SSH doesn't run through every key you
own and trip the server's failed-auth limit. `ssh afterhours` is root;
`ssh deploy@afterhours` is the deploy user (§3).

## 2. Point DNS at the Droplet

1. In your DNS zone (here Cloudflare), create an A record for the subdomain the site
   runs on, e.g. name `radio` → `radio.example.com` → Droplet IP. A dedicated subdomain
   avoids touching an apex record that may already point at something else.
2. **Proxy status: DNS only (grey cloud).** Caddy terminates TLS and must answer the
   ACME HTTP-01 challenge itself. Proxied, Cloudflare answers instead and issuance fails.
3. Use that hostname as `DOMAIN` in `.env` (§5) and in every `<domain>` below.

Don't add a `www.` alias. The Caddyfile serves only `{$DOMAIN}`, so any second
name would get a certificate error.

Verify against a public resolver. The answer must equal the IP from §1:

```bash
dig +short <domain> @1.1.1.1
```

## 3. Initial Server Setup (as root)

```bash
ssh afterhours
```

### Packages, Docker, make

```bash
export DEBIAN_FRONTEND=noninteractive
apt-get update && apt-get -y upgrade
curl -fsSL https://get.docker.com | sh
apt-get install -y make   # Ubuntu ships without make
docker --version && docker compose version
```

If `/var/run/reboot-required` exists afterwards (kernel update), reboot once
after the firewall step below.

### Add 2 GB swap (before the first build)

The `prod` image compiles vibra's C++ extension, and 1 GB of RAM can OOM-kill the build.
Peak during the first build was ~520 MB used, ~45 MB swap.

```bash
fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
echo '/swapfile none swap sw 0 0' >> /etc/fstab   # persist across reboots
free -h                                            # verify Swap: 2.0Gi
```

### Create the deploy user (key-only, no sudo)

```bash
adduser --disabled-password --gecos "" deploy   # no password: login is by SSH key only
usermod -aG docker deploy                       # docker group is all it needs; no sudo
install -d -m 700 -o deploy -g deploy /home/deploy/.ssh
install -m 600 -o deploy -g deploy /root/.ssh/authorized_keys /home/deploy/.ssh/authorized_keys
chown deploy /opt                               # so deploy can clone into /opt
```

Anything needing root (reboot, apt, ufw) is done as `ssh afterhours`.

### Configure ufw

Allow SSH **before** enabling, so the rule that keeps you connected already exists:

```bash
ufw allow OpenSSH
ufw allow 80/tcp   # HTTP (ACME challenges + redirect)
ufw allow 443/tcp  # HTTPS
ufw --force enable
ufw status
```

Reboot now if a kernel update is pending (`systemctl reboot`).

## 4. Attach a DigitalOcean Cloud Firewall

**Docker-published ports bypass ufw.** Docker writes them straight into iptables, so
an accidental `make dev`, `make observability` or bare `docker compose up` on the
Droplet would expose ports 8000, Grafana and others despite ufw. A Cloud Firewall
filters traffic before it reaches the Droplet, so Docker can't route around it.

1. Networking → Firewalls → Create (or reuse an existing one)
2. Inbound: SSH 22, HTTP 80, HTTPS 443 from All IPv4 + All IPv6. Outbound: the defaults (all TCP/UDP/ICMP).
3. Droplets tab → add the Droplet

Keep ufw on too: it still protects the box if the Cloud Firewall is ever detached.
A new port must be opened in both places.

Verify the Cloud Firewall is what blocks a Docker-published port. Run this after §5, when the caddy image exists:

```bash
# on the Droplet: publish a throwaway container on 8081 (it bypasses ufw)
ssh deploy@afterhours 'docker run -d --rm --name fw-probe -p 8081:80 caddy:2-alpine caddy file-server --listen :80 --root /srv'
nc -z -G 5 <DROPLET_IP> 8081 && echo "OPEN: cloud firewall not filtering" || echo "blocked: OK"
ssh deploy@afterhours 'docker rm -f fw-probe'
```

## 5. Deploy the Application (as deploy)

```bash
ssh deploy@afterhours
```

### Add a read-only GitLab deploy key

```bash
ssh-keygen -q -t ed25519 -f ~/.ssh/afterhours_deploy -N '' -C 'afterhours-fm droplet (read-only)'
printf 'Host gitlab.com\n    IdentityFile ~/.ssh/afterhours_deploy\n    IdentitiesOnly yes\n' >> ~/.ssh/config
chmod 600 ~/.ssh/config
ssh-keyscan -t ed25519 gitlab.com >> ~/.ssh/known_hosts
ssh-keygen -lf ~/.ssh/known_hosts | grep gitlab
# must match GitLab's published ED25519 fingerprint:
# SHA256:eUXGGm1YGsMAS7vkcx6JOJdOGHPem5gQp4taiCfCLB8
cat ~/.ssh/afterhours_deploy.pub
```

Register the `.pub` with **write access off**, either in GitLab (project →
Settings → Repository → Deploy keys, "Grant write permissions" unchecked) or
from your Mac:

```bash
glab api -X POST "projects/<namespace>%2F<project>/deploy_keys" \
  -f title="afterhours-fm droplet (read-only)" -f key="<contents of .pub>" -F can_push=false
```

Then verify and clone:

```bash
ssh -T git@gitlab.com    # "Welcome to GitLab"
cd /opt && git clone git@gitlab.com:<namespace>/<project>.git && cd afterhours-fm
```

### Create the .env file

Start from `.env.example` so the template cannot go stale:

```bash
cp .env.example .env && chmod 600 .env
openssl rand -base64 24 | tr -d '/+='   # POSTGRES_PASSWORD
nano .env
```

Fill in:

```bash
DOMAIN=<domain>                   # NOT in .env.example: add this line
POSTGRES_PASSWORD=<generated above>
POSTHOG_PROJECT_TOKEN=<token>            # replace the <placeholder>, don't leave it
POSTHOG_HOST=https://eu.i.posthog.com    # EU host. Both also switch on browser analytics (§9)
OTLP_ENDPOINT=https://eu.i.posthog.com/i/v1/traces   # traces to PostHog (§9); full URL, path included
OTLP_API_KEY=<same value as POSTHOG_PROJECT_TOKEN>
SPOTIFY_CLIENT_ID=<id>
SPOTIFY_CLIENT_SECRET=<secret>
SPOTIFY_REDIRECT_URI=https://<domain>/api/spotify/callback
```

Without `DOMAIN`, `docker-compose.caddy.yml` refuses to start (`${DOMAIN:?}`).
To check that every key is filled without printing secrets:

```bash
grep -E '^[A-Z_]+=' .env | while IFS== read -r k v; do
  case "$v" in "") s=EMPTY;; \<*) s=PLACEHOLDER;; *) s=set;; esac; echo "$k $s"; done
```

In the Spotify dashboard, register the same redirect URI on the app, and add
each person who may use "Add to Spotify" under User Management (5 at most).

Don't add `SPOTIFY_REFRESH_TOKEN`. It belonged to the old single-user flow, where
every save went to one account. Each visitor now signs in with their own Spotify
account, and the app no longer reads that key.

### First start: Let's Encrypt **staging** CA

Staging certs are untrusted but don't burn the production rate limit
(5 duplicate certs/week). Don't start until `dig +short <domain> @1.1.1.1`
returns the Droplet IP: failed challenges also count against rate limits.

1. Uncomment the staging block in `Caddyfile`:

   ```bash
   sed -i 's|^\t# tls {|\ttls {|; s|^\t#     ca https://acme-staging|\t    ca https://acme-staging|; s|^\t# }|\t}|' Caddyfile
   ```
2. Start the stack. The first build takes several minutes, so run it detached and follow the log:

   ```bash
   nohup make prod-tls > /tmp/prod-tls.log 2>&1 &
   tail -f /tmp/prod-tls.log
   ```
3. Confirm issuance:

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.caddy.yml logs caddy | grep "certificate obtained"
   curl -skIv https://<domain> 2>&1 | grep issuer   # shows "(STAGING)"
   ```
4. Switch to production. Restore the Caddyfile and wipe Caddy's cert storage; a plain
   reload keeps serving the staging cert:

   ```bash
   git checkout Caddyfile   # also keeps `git pull` conflict-free
   docker compose -f docker-compose.yml -f docker-compose.caddy.yml rm -sf caddy
   docker volume rm $(docker volume ls -q | grep caddy_data)
   make prod-tls
   ```
5. `curl -sIv https://<domain> 2>&1 | grep -E "issuer|verify ok"` shows a Let's Encrypt
   issuer and `SSL certificate verify ok`.

## 6. Verify the Deployment

| Check | Command / action | Expect |
|---|---|---|
| Site + TLS | `curl -sI https://<domain>` | `HTTP/2 200`, trusted cert |
| API | `curl -s -o /dev/null -w '%{http_code}' https://<domain>/api/stations` | `200` |
| Redirect | `curl -sI http://<domain>` | `308` to https |
| HSTS | `curl -sI https://<domain> \| grep -i strict-transport` | `max-age=300` |
| Containers | `docker ps --format '{{.Names}} {{.Ports}}'` | exactly db, prod, nginx, caddy; only caddy publishes 80/443 |
| Clean tree | `git status --short` | empty |
| Browser | open the site, play Ibiza Global Radio | padlock, audio, no mixed-content warnings |
| Reboot | `ssh afterhours systemctl reboot` (root: deploy has no sudo) | site back by itself (~30 s on first deploy) |
| Cloud Firewall | probe in §4 | port 8081 blocked from outside |
| Spotify sign-in | click Add to Spotify while signed out, approve | popup closes, track saved to your Liked Songs |
| Analytics config | `curl -s https://<domain>/api/analytics-config` | `{"posthog": {"token": "phc_…", "host": "https://eu.i.posthog.com"}}`. `null` means a `POSTHOG_*` key is missing from `.env` |
| Browser analytics | open the site, DevTools → Network, filter `posthog` | `array.no-external.js` 200 from jsdelivr, `POST eu.i.posthog.com/e/` 200, no cookies set |
| Health check | `python3 tooling/hermes/radio_health.py` (from any machine) | `✅ all checks passed` |

A `net::ERR_CONNECTION_REFUSED` in the browser console just after a reboot or
redeploy is the page polling while the stack was down. Reload.

Two things that look like failures but aren't:

- **`curl -I` on an `/api/` route returns 405.** `-I` sends HEAD, and FastAPI
  only routes GET. Use `curl -s -o /dev/null -D - <url>` to see a GET's headers.
- **Unknown paths return 200, including `/.env`, `/.git/config` and `/docs`.**
  nginx answers any path it can't find with `index.html` (the SPA fallback), so
  nothing leaks. Check the body, not the status: every such response is the
  same size as `/`.

## 7. Maintenance

All commands below run as `deploy` in `/opt/afterhours-fm`.

### Logs, restart, stop

```bash
docker compose -f docker-compose.yml -f docker-compose.caddy.yml logs -f
docker compose -f docker-compose.yml -f docker-compose.caddy.yml restart db prod nginx caddy
docker compose -f docker-compose.yml -f docker-compose.caddy.yml down
```

### Pull updates and redeploy

Always run both, in one go:

```bash
git pull origin main && make prod-tls
```

`static/` and `nginx/nginx.conf` are bind-mounted from the clone, so a pull alone
changes the page and nginx config immediately while `prod` still runs the old
backend. A new page calling a route the old backend lacks breaks until the rebuild.
Only containers whose image or config changed are recreated, so expect a few
seconds of downtime on `prod`.

### Change a value in .env

`env_file` is read when a container is created, not on restart, so an edited
`.env` has no effect until `prod` is recreated:

```bash
nano .env
docker compose -f docker-compose.yml -f docker-compose.caddy.yml up -d --no-build --force-recreate prod
docker exec afterhours-fm-prod-1 sh -c 'env | grep -c ^SPOTIFY_CLIENT_ID='   # 1: the new env is loaded
```

To delete a secret, remove the line without making a backup copy: a `.env.bak`
would leave it on disk. Removing it here does not revoke it with the provider.

### Backups

- **DigitalOcean Droplet backups** (enabled in §1): **Usage-Based**, weekly, kept
  4 weeks, run Sundays 00:00–04:00 GMT. Billed at $0.04 per GiB of disk the Droplet
  actually uses, not its full 25 GB: about $0.32/month at 8 GiB used, against $1.20
  for the fixed 20% plan. Pruning build cache (below) keeps the bill down. Change it
  under Droplet → Backups → Edit Settings. DigitalOcean stores them "in the same datacenter as the
  corresponding Droplet", so LON1 stays UK-resident (docs.digitalocean.com/products/backups,
  checked 2026-12-12). Same-datacenter also means they don't cover a LON1-wide outage.
- **Nightly `pg_dump`** for point-in-time DB restore, kept on-box for 7 days in
  `/home/deploy/backups/` (deploy has no root, so not `/var/backups`).

`/home/deploy/bin/pg-backup.sh`, as installed:

```bash
#!/usr/bin/env bash
# pipefail: without it a failed pg_dump is masked by gzip succeeding, leaving an empty "backup".
set -euo pipefail
cd /opt/afterhours-fm
out=~/backups/afterhours_fm-$(date +%F).sql.gz
# Write to .partial then rename, so an interrupted dump never looks like a complete one.
docker compose exec -T db pg_dump -U afterhours_fm afterhours_fm | gzip > "$out.partial"
mv "$out.partial" "$out"
find ~/backups -name "afterhours_fm-*.sql.gz" -mtime +7 -delete
```

Install it, run it once by hand, and schedule it at 03:00 UTC (the Droplet clock is UTC):

```bash
mkdir -p ~/bin ~/backups && chmod 700 ~/backups
chmod 700 ~/bin/pg-backup.sh && ~/bin/pg-backup.sh && ls -lh ~/backups
echo "0 3 * * * /home/deploy/bin/pg-backup.sh >> /home/deploy/backups/backup.log 2>&1" | crontab -
crontab -l   # confirm the entry is actually there
```

Check `crontab -l` afterwards. On the first deploy, a `crontab -l | grep -v … | crontab -`
one-liner under `set -e` silently installed an empty crontab: `grep` exits 1 when
there's no existing crontab, and that killed the line before the new entry was added.

On-box dumps don't survive losing the Droplet. That case is covered by the Droplet
backups, or by copying dumps off-box to a DO Spaces bucket in **LON1** (any other
region leaves the UK).

Restore:

```bash
gunzip -c <file> | docker compose exec -T db psql -U afterhours_fm afterhours_fm
```

### Reclaim disk from old builds

Every `make prod-tls` leaves build cache behind (1.7 GB after the first week). On
a 25 GB disk, prune it every month or so:

```bash
docker builder prune -f && docker image prune -f && df -h /
```

### Raise HSTS (due around 2026-12-26)

HSTS is `max-age=300` (5 minutes), so a TLS rollback can't lock browsers out for
long. Once HTTPS has been stable for two weeks, raise it in steps: 1 week, then
1 month, then 1 year. Edit the `Strict-Transport-Security` line in `Caddyfile`
through a merge request, deploy, and update the HSTS row in §6. The `Caddyfile`
comment says when `includeSubDomains` and `preload` become safe to add.

### Stop and remove volumes (including database!)

```bash
docker compose -f docker-compose.yml -f docker-compose.caddy.yml down -v
```

## 8. Troubleshooting

### SSH times out but the Droplet answers ping

The IP is wrong, or a Cloud Firewall without a port-22 rule is attached. Compare
the IP in `~/.ssh/config` and DNS with the Droplet's ipv4 in the console. If they
match, use Droplet → Access → **Launch Droplet Console** (works without SSH) and check
`systemctl status ssh` and `ufw status`.

### Caddy can't issue certificate

- `dig +short <domain> @1.1.1.1` must return the Droplet IP, and the record must be grey-cloud
- Port 80 open in both ufw and the Cloud Firewall: `curl http://<domain>`
- Caddy logs: `docker compose ... logs caddy`
- Let's Encrypt rate limits: use the staging CA first (§5)

### Build killed / exit 137

Swap is not enabled. See §3 "Add 2 GB swap".

### nginx returns 502

- Check the `prod` container is running: `docker compose ... ps`
- Check `prod` logs: `docker compose ... logs prod`

### Spotify callback fails

- Ensure the Spotify app's redirect URI matches: `https://<domain>/api/spotify/callback`
- Check SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET and SPOTIFY_REDIRECT_URI in `.env`
- "Not on allowlist" on save: add that Spotify account under the app's User Management

## 9. Monitoring

Independent views, so no single outage hides the others:

| What | Where | Watches |
|---|---|---|
| Backend events, exceptions, logs | PostHog EU, from `posthog_client.py` | identification outcomes, server errors |
| Request traces | PostHog EU tracing, from `otel_client.py` (`OTLP_ENDPOINT`) | one span per HTTP request: route, status, duration |
| Browser analytics | PostHog EU, from posthog-js in `static/index.html` | page loads, front-end exceptions |
| Health from outside | Hermes on the Raspberry Pi, scripts in `tooling/hermes/` | site, API, TLS expiry, last identified track, Droplet memory/disk |
| Host alerts | DigitalOcean alert policies and uptime check, email | memory, disk, CPU, `/api/stations` reachable |

Jaeger, Prometheus and Grafana stay local (`make observability`): Docker-published
ports bypass ufw, and the 1 GB Droplet has no memory to spare for them.

### Traces in PostHog

`OTLP_ENDPOINT` and `OTLP_API_KEY` in `.env` (§5) switch the exporter on. PostHog
tracing was in alpha when this was set up (2026-12), so the endpoint may change.
Span URLs carry no query string, so the Spotify OAuth `code` never leaves the box.
After changing either value, recreate `prod` (§7, Change a value in .env).

### PostHog in the browser

`startAnalytics()` in `static/index.html` asks `/api/analytics-config` for the
project token. When `POSTHOG_PROJECT_TOKEN` or `POSTHOG_HOST` is empty, the route
returns `null` and the page loads no analytics script.

- **No cookies.** `persistence: "memory"` keeps the PostHog ID in memory only,
  so each page load is a new anonymous visitor. Nothing is stored on the
  device, so there is no consent banner. Changing persistence to a cookie or
  localStorage would require one under PECR.
- **No session recording.** It is switched off in `posthogInitOptions`
  (`static/utils.js`).
- **The script is pinned.** posthog-js is loaded from jsdelivr at a fixed
  version with an SRI hash (Subresource Integrity: the browser refuses the file
  if its hash differs). To upgrade, change the version in `POSTHOG_JS_URL`, then
  regenerate the hash and put it in `POSTHOG_JS_SRI`:

  ```bash
  curl -s https://cdn.jsdelivr.net/npm/posthog-js@<version>/dist/array.no-external.js \
    | openssl dgst -sha384 -binary | openssl base64 -A
  ```

  A wrong hash fails safe: the analytics are blocked and the player still works.

### Hermes health checks

Both jobs probe the site from the Pi, outside DigitalOcean. They are read-only and
never call `/api/now-playing`, which can trigger a Shazam run.

- `radio-health-alert` runs every 15 minutes. It sends a Telegram message only
  when the state changes (down, then recovered). If the Pi itself is offline, it
  stays silent rather than report the site as down.
- `morning-brief` and `morning-brief-weekend` include a site-health section:
  status, TLS days left, the last identified track, and optionally PostHog 24 h
  counts.

Install, update and the PostHog read key: `tooling/hermes/README.md`. To see
what Hermes will report, run `python3 tooling/hermes/radio_health.py` from any
machine.

### DigitalOcean alerts

Hermes depends on the Pi being up, so DigitalOcean watches too, by email (free):

- **Uptime check** on `https://<domain>/api/stations`, from a European region.
- **Alert policies** on the Droplet, each averaged over 5 minutes: memory above
  90%, disk above 80%, CPU above 90%. A Shazam spike can exhaust the 1 GB of
  RAM, and build cache fills the disk.

Hermes reads the same memory and disk numbers through the DO monitoring API
(`check_droplet()` in `radio_health.py`), with the same thresholds, so a breach
also reaches Telegram. Setup is in `tooling/hermes/README.md`.

## Security Notes

- `.env` is never committed. It exists only on the Droplet, mode 600.
- "Add to Spotify" is gated by each visitor's own Spotify sign-in (session cookie); the app has no other auth
- Two firewall layers: the DigitalOcean Cloud Firewall in front (catches Docker-published ports) and ufw on the host
- `deploy` has no password and no sudo; root is reachable only by SSH key
- Caddy handles TLS with secure defaults (TLS 1.2+). HSTS is 5 min while the deploy is reversible; see the Caddyfile comment for when to raise it
- Observability/dev services are compose-profile-gated, so a plain `make prod-tls` never starts them
- The GitLab deploy key is read-only and scoped to this one project
- No HTTP basic auth: nginx has no `auth_basic`, and `nginx/.htpasswd` was removed from the Droplet. Don't recreate it
- `make security` runs bandit (Python static analysis, same flags as CI) and `npm audit`. `pip-audit` runs only in CI
- The analytics project token served by `/api/analytics-config` is public by design: it can send events but not read them
- Consider adding fail2ban for SSH brute-force protection
