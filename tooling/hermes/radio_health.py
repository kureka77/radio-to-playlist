#!/usr/bin/env python3
"""Daily health check for radio.kureka.uk, printed as a Markdown brief section.

Runs from the Raspberry Pi as a Hermes no-agent cron job: the stdout is the
report. Read-only by design: it never calls /api/now-playing, which can run a
Shazam fingerprint on the 1 GB Droplet and writes play-history rows.

Always exits 0 so the report is delivered even when the site is down; the
first line carries the verdict instead.
"""
from __future__ import annotations

import json
import os
import socket
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone

SITE = "radio.kureka.uk"
BASE = f"https://{SITE}"
TIMEOUT_S = 10  # a healthy response is well under 1 s; 10 s separates "slow" from "down"
SLOW_MS = 2000  # above this a page load feels broken, so flag it
CERT_WARN_DAYS = 21  # Caddy renews at ~30 days left; under 21 means renewal is failing
USER_AGENT = "hermes-radio-health/1.0"  # lets this probe be filtered out of nginx/Caddy logs


@dataclass
class Check:
    name: str
    ok: bool
    detail: str


def http_get(path: str) -> tuple[int, bytes, float]:
    """GET a path on the site; return (status, body, elapsed ms). Status 0 = no response."""
    req = urllib.request.Request(BASE + path, headers={"User-Agent": USER_AGENT})
    start = time.monotonic()  # monotonic, not wall clock: immune to NTP jumps mid-request
    try:
        # Bandit B310 is a false positive here: the URL is always the hardcoded https BASE plus a fixed path, never input
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:  # nosec B310
            body = resp.read()
            return resp.status, body, (time.monotonic() - start) * 1000
    except urllib.error.HTTPError as e:
        # urllib raises on 4xx/5xx; we want the code as data, not an exception
        return e.code, b"", (time.monotonic() - start) * 1000
    except (urllib.error.URLError, TimeoutError, socket.timeout) as e:
        return 0, str(e).encode(), (time.monotonic() - start) * 1000


def check_page() -> Check:
    status, _, ms = http_get("/")
    ok = status == 200 and ms < SLOW_MS
    return Check("Site", ok, f"HTTP {status or 'no response'} in {ms:.0f} ms")


def check_api() -> Check:
    status, body, ms = http_get("/api/stations")
    if status != 200:
        return Check("API", False, f"/api/stations HTTP {status or 'no response'}")
    try:
        count = len(json.loads(body))
    except ValueError:
        # nginx's HTML fallback page would parse-fail here: means /api/ routing broke
        return Check("API", False, "/api/stations returned non-JSON")
    return Check("API", count > 0, f"{count} stations in {ms:.0f} ms")


def check_cert() -> Check:
    ctx = ssl.create_default_context()  # full verification: an untrusted cert must fail here
    try:
        with socket.create_connection((SITE, 443), timeout=TIMEOUT_S) as sock:
            with ctx.wrap_socket(sock, server_hostname=SITE) as tls:
                not_after = tls.getpeercert()["notAfter"]
    except (ssl.SSLError, OSError) as e:
        return Check("TLS", False, f"handshake failed: {e}")
    expires = datetime.fromtimestamp(ssl.cert_time_to_seconds(not_after), tz=timezone.utc)
    days = (expires - datetime.now(timezone.utc)).days
    return Check("TLS", days >= CERT_WARN_DAYS, f"cert valid {days} more days")


def check_last_identified() -> Check:
    """When was a track last identified? Informational: it only moves while someone listens."""
    status, body, _ = http_get("/api/track-history")
    if status != 200:
        return Check("Tracks", False, f"/api/track-history HTTP {status or 'no response'}")
    rows = json.loads(body)
    if not rows:
        return Check("Tracks", True, "no plays recorded yet")
    # started_at is naive UTC by the app's convention; attach the zone before comparing
    last = datetime.fromisoformat(rows[0]["started_at"]).replace(tzinfo=timezone.utc)
    hours = (datetime.now(timezone.utc) - last).total_seconds() / 3600
    return Check("Tracks", True, f"last identified {hours:.0f} h ago ({rows[0]['station']})")


def posthog_counts() -> str | None:
    """Last-24h visitors and exceptions from PostHog, or None when not configured.

    Needs a personal API key with only the query:read scope, not the project
    token: the project token can send events but cannot read them back.
    """
    key = os.environ.get("POSTHOG_PERSONAL_API_KEY")
    project = os.environ.get("POSTHOG_PROJECT_ID")
    if not key or not project:
        return None
    host = os.environ.get("POSTHOG_APP_HOST", "https://eu.posthog.com")  # app host, not the eu.i ingestion host
    if not host.startswith("https://"):
        # urlopen would also follow file:// or ftp://; an env typo must not read local files or send the key in clear
        return "- PostHog: POSTHOG_APP_HOST must start with https://"
    # One query for all three numbers: each API call costs rate-limit budget
    hogql = (
        "SELECT countIf(event = '$pageview'), "
        "countIf(event = '$exception'), "
        "countIf(event = 'track_identification_completed') "
        "FROM events WHERE timestamp > now() - INTERVAL 1 DAY"
    )
    req = urllib.request.Request(
        f"{host}/api/projects/{project}/query/",
        data=json.dumps({"query": {"kind": "HogQLQuery", "query": hogql}}).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        # HogQL can take seconds on a cold cache. B310 is covered: the scheme is checked to be https above
        with urllib.request.urlopen(req, timeout=30) as resp:  # nosec B310
            pageviews, exceptions, identified = json.loads(resp.read())["results"][0]
    except (urllib.error.URLError, KeyError, IndexError, ValueError) as e:
        return f"- PostHog: query failed ({e.__class__.__name__})"
    flag = "❌" if exceptions else "✅"
    return (
        f"- {flag} PostHog 24 h: {pageviews} page loads, {exceptions} exceptions, "
        f"{identified} identifications"
    )


DO_API = "https://api.digitalocean.com/v2/monitoring/metrics/droplet"
MEM_MAX_PCT = 90  # matches the DO alert policy: a Shazam spike past this risks the OOM killer
DISK_MAX_PCT = 80  # matches the DO alert policy: leaves room for one more image build
METRIC_WINDOW_S = 600  # average 10 min, so one Shazam burst doesn't flap the alert


def _do_metric(metric: str, droplet_id: str, token: str) -> list[dict]:
    """Fetch one DO monitoring metric for the last METRIC_WINDOW_S; return its series list."""
    end = int(time.time())
    query = f"host_id={droplet_id}&start={end - METRIC_WINDOW_S}&end={end}"
    req = urllib.request.Request(
        f"{DO_API}/{metric}?{query}",
        headers={"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT},
    )
    # B310 false positive: DO_API is a hardcoded https URL; droplet_id is checked numeric by the caller
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:  # nosec B310
        # Prometheus "matrix" shape: data.result = [{metric: {labels}, values: [[ts, "value"], ...]}]
        return json.loads(resp.read())["data"]["result"]


def _avg(series: dict) -> float:
    """Mean of one series' samples (values arrive as strings, Prometheus-style)."""
    values = [float(v) for _, v in series["values"]]
    return sum(values) / len(values)


def _root_fs(results: list[dict]) -> dict:
    """Pick the series for the / mount; the Droplet reports one per filesystem."""
    for series in results:
        if series.get("metric", {}).get("mountpoint") == "/":
            return series
    return results[0]  # single-filesystem Droplet that omits the label


def check_droplet() -> Check | None:
    """Memory and disk use from DO monitoring, or None when not configured.

    Needs a DO token with only the monitoring:read scope: this script never
    changes anything, so a full-access token would only widen the blast radius.
    """
    token = os.environ.get("DO_MONITORING_TOKEN")
    droplet_id = os.environ.get("DO_DROPLET_ID", "")
    if not token or not droplet_id:
        return None
    if not droplet_id.isdigit():
        # It goes into the query string: reject anything that could add parameters
        return Check("Droplet", False, "DO_DROPLET_ID must be numeric")
    try:
        mem_avail = _avg(_do_metric("memory_available", droplet_id, token)[0])
        mem_total = _avg(_do_metric("memory_total", droplet_id, token)[0])
        fs_free = _avg(_root_fs(_do_metric("filesystem_free", droplet_id, token)))
        fs_size = _avg(_root_fs(_do_metric("filesystem_size", droplet_id, token)))
    except urllib.error.HTTPError as e:
        # 401/403 = token revoked or missing scope: surface it, or monitoring dies silently
        return Check("Droplet", False, f"DO API HTTP {e.code}")
    except (urllib.error.URLError, TimeoutError, socket.timeout, KeyError, IndexError, ValueError, ZeroDivisionError) as e:
        # Empty result (agent stopped reporting) lands here as IndexError/ZeroDivisionError
        return Check("Droplet", False, f"no metrics ({e.__class__.__name__})")
    mem_pct = 100 * (1 - mem_avail / mem_total)
    disk_pct = 100 * (1 - fs_free / fs_size)
    ok = mem_pct < MEM_MAX_PCT and disk_pct < DISK_MAX_PCT
    return Check("Droplet", ok, f"memory {mem_pct:.0f}% used, disk {disk_pct:.0f}% used (10 min avg)")


def pi_is_online() -> bool:
    """Can the Pi reach the internet at all? Separates 'site down' from 'Pi offline'.

    Connects to Cloudflare's resolver by IP, so a broken local DNS (the Pi's
    failure mode on 2026-12-11) still counts as offline rather than passing.
    """
    try:
        socket.getaddrinfo("cloudflare.com", 443)  # DNS works
        socket.create_connection(("1.1.1.1", 443), timeout=5).close()  # routing works
        return True
    except OSError:
        return False


def evaluate() -> tuple[list[Check], str, str]:
    """Run every check; return (checks, state, verdict). state is ok | down | pi_offline."""
    checks = [check_page(), check_api(), check_cert(), check_last_identified()]
    droplet = check_droplet()
    if droplet:
        # Optional: joins the verdict only when configured, so the watchdog alerts on memory/disk too
        checks.append(droplet)
    failed = [c.name for c in checks if not c.ok]
    if not failed:
        return checks, "ok", "✅ all checks passed"
    if not pi_is_online():
        # Only checked on failure: the common healthy path costs no extra connections
        return checks, "pi_offline", "⚠️ Pi offline, site status unknown"
    return checks, "down", f"❌ failing: {', '.join(failed)}"


def main() -> None:
    """Brief mode: Hermes injects this stdout into the morning-brief prompt."""
    checks, _, verdict = evaluate()
    # The agent reads this as part of its prompt, so say plainly what to do with it
    print("Include the following site-health section in the brief, verbatim:\n")
    print(f"## radio.kureka.uk: {verdict}")
    for c in checks:
        print(f"- {'✅' if c.ok else '❌'} {c.name}: {c.detail}")
    ph = posthog_counts()
    if ph:
        print(ph)


if __name__ == "__main__":
    main()
