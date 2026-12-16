# Hermes health checks for radio.kureka.uk

Two scripts that the Hermes agent on the Raspberry Pi runs as cron jobs. They
check the site from outside DigitalOcean, read-only: they never call
`/api/now-playing`, which can run Shazam on the Droplet and writes play history.

| Script | Hermes job | What it does |
|---|---|---|
| `radio_health.py` | attached to `morning-brief` and `morning-brief-weekend` with `--script` | stdout is injected into the brief's prompt: site and API status, TLS days left, last identified track, optional PostHog 24 h counts |
| `radio_health_alert.py` | `radio-health-alert`, hourly, `--no-agent` | prints only when the state changes (down, recovered); empty stdout means Hermes sends nothing |

Both use only the standard library, so they run on Hermes' own Python. When
checks fail, the scripts test the Pi's own connectivity first, so a Pi outage
reports as "Pi offline", not as "site down". The alert stores its last state in
`~/.hermes/radio_health.state`.

## Install or update

Hermes runs scripts only from `/home/hermes/.hermes/scripts/`, and that home is
private to the `hermes` user, so copy via `/tmp`:

```bash
scp tooling/hermes/radio_health*.py pi:/tmp/
ssh -t pi 'sudo install -o hermes -g hermes -m 700 /tmp/radio_health.py /tmp/radio_health_alert.py /home/hermes/.hermes/scripts/ && rm /tmp/radio_health*.py'
```

An update stops here: jobs reference the scripts by filename, so they use the new
copy on their next run. First install only, create and attach the jobs:

```bash
ssh -t pi 'sudo -iu hermes bash -lc "
hermes cron create \"0 * * * *\" --name radio-health-alert --script radio_health_alert.py --no-agent --deliver telegram --catch-up off --no-wrap-response &&
hermes cron edit f2394e5a4128 --script radio_health.py &&
hermes cron edit b68b9bab69f3 --script radio_health.py"'
```

`f2394e5a4128` and `b68b9bab69f3` are the job IDs of `morning-brief` and
`morning-brief-weekend` (check with `hermes cron list`).

## Optional: PostHog numbers

Add these to `/home/hermes/.hermes/.env` and the brief gains a line with the
last 24 h of page loads, exceptions and identifications:

- `POSTHOG_PERSONAL_API_KEY`: a personal API key with only the `query:read` scope.
  The project token in the app's `.env` can send events but not read them.
- `POSTHOG_PROJECT_ID`: the numeric project ID.
- `POSTHOG_APP_HOST` (optional): defaults to `https://eu.posthog.com`.

## Optional: Droplet memory and disk

Add these to `/home/hermes/.hermes/.env` and both scripts gain a `Droplet` check:
memory and disk use, averaged over 10 minutes, from DigitalOcean's monitoring API.
Over 90% memory or 80% disk counts as failing, so the watchdog alerts on Telegram,
using the same thresholds as the DigitalOcean alert policies.

- `DO_MONITORING_TOKEN`: a DigitalOcean API token with a custom scope of only
  `monitoring:read` (Control Panel → API → Generate New Token → Custom Scopes).
- `DO_DROPLET_ID`: the numeric Droplet ID, from the Droplet's URL in the console.

A revoked token or a stopped monitoring agent also shows as failing
(`DO API HTTP 401`, `no metrics`), so monitoring can't die silently.

## Tests

`tests/test_radio_health.py` swaps every network check for a stub and pins the
verdicts and alert transitions. It runs in `make test`.
