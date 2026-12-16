"""Tests for the Hermes health-check scripts in tooling/hermes/.

No network: every check function is swapped for a stub, so these pin the
verdict and alert-transition logic, not the live site.
"""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

# The scripts are standalone files Hermes runs from ~/.hermes/scripts, not a package
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tooling" / "hermes"))
import radio_health  # noqa: E402
import radio_health_alert  # noqa: E402

CHECK_FUNCS = ["check_page", "check_api", "check_cert", "check_last_identified"]


@pytest.fixture
def site(monkeypatch):
    """Control the site's health and the Pi's connectivity from a test."""
    state = {"up": True, "online": True}

    def make(name):
        return lambda: radio_health.Check(name, state["up"], "stub")

    for fn in CHECK_FUNCS:
        monkeypatch.setattr(radio_health, fn, make(fn))
    monkeypatch.setattr(radio_health, "pi_is_online", lambda: state["online"])
    # Optional check left unconfigured here; its own tests below cover it
    monkeypatch.setattr(radio_health, "check_droplet", lambda: None)
    return state


@pytest.fixture
def state_file(monkeypatch, tmp_path):
    # Never touch a real ~/.hermes: point the alert's memory at a throwaway file
    path = tmp_path / "radio_health.state"
    monkeypatch.setattr(radio_health_alert, "STATE_FILE", path)
    return path


@pytest.mark.parametrize("up,online,expected", [
    (True, True, "ok"),
    (False, True, "down"),
    (False, False, "pi_offline"),
    (True, False, "ok"),  # connectivity is only probed after a failure
])
def test_evaluate_state(site, up, online, expected):
    site["up"], site["online"] = up, online
    _, state, _ = radio_health.evaluate()
    assert state == expected


def test_alert_fires_once_per_transition(site, state_file, capsys):
    def run() -> str:
        radio_health_alert.main()
        return capsys.readouterr().out

    assert run() == ""                      # healthy first run: silent
    site["up"] = False
    assert run().startswith("🚨")           # goes down: one alert
    assert run() == ""                      # still down: no repeat
    site["online"] = False
    assert run() == ""                      # Pi offline: can't judge, stay silent
    assert state_file.read_text() == "down"  # ...and keep the last known state
    site["up"], site["online"] = True, True
    assert "recovered" in run()             # back up: one recovery message
    assert run() == ""                      # still up: silent


def test_brief_output_tells_the_agent_to_include_it(site, capsys):
    radio_health.main()
    out = capsys.readouterr().out
    assert out.startswith("Include the following site-health section")
    assert "## radio.kureka.uk: ✅ all checks passed" in out


def test_last_identified_reads_started_at_as_utc(monkeypatch):
    # The API serialises started_at as naive UTC; a local-time reading would be off by the UTC offset
    two_hours_ago = (datetime.now(timezone.utc) - timedelta(hours=2)).replace(tzinfo=None)
    body = json.dumps([{"started_at": two_hours_ago.isoformat(), "station": "Test FM"}]).encode()
    monkeypatch.setattr(radio_health, "http_get", lambda path: (200, body, 5.0))
    check = radio_health.check_last_identified()
    assert check.ok and check.detail == "last identified 2 h ago (Test FM)"


def test_posthog_refuses_non_https_host(monkeypatch):
    # urlopen would happily read file:// — a bad env value must stop before any request is built
    monkeypatch.setenv("POSTHOG_PERSONAL_API_KEY", "phx_test")
    monkeypatch.setenv("POSTHOG_PROJECT_ID", "1")
    monkeypatch.setenv("POSTHOG_APP_HOST", "file:///etc")
    monkeypatch.setattr(radio_health.urllib.request, "urlopen",
                        lambda *a, **k: pytest.fail("urlopen must not be called"))
    assert "must start with https://" in radio_health.posthog_counts()


def _matrix(*values: float, mountpoint: str | None = None) -> list[dict]:
    """One DO monitoring series in the Prometheus matrix shape the API returns."""
    labels = {"mountpoint": mountpoint} if mountpoint else {}
    return [{"metric": labels, "values": [[1700000000 + i, str(v)] for i, v in enumerate(values)]}]


@pytest.fixture
def do_env(monkeypatch):
    monkeypatch.setenv("DO_MONITORING_TOKEN", "dop_v1_test")
    monkeypatch.setenv("DO_DROPLET_ID", "629272155")


def _stub_metrics(monkeypatch, mem_avail: float, disk_free: float) -> None:
    series = {
        "memory_available": _matrix(mem_avail, mem_avail),
        "memory_total": _matrix(1000, 1000),
        # A second, non-root filesystem first: the check must pick / by its label, not by position
        "filesystem_free": _matrix(1, mountpoint="/boot") + _matrix(disk_free, mountpoint="/"),
        "filesystem_size": _matrix(1, mountpoint="/boot") + _matrix(100, mountpoint="/"),
    }
    monkeypatch.setattr(radio_health, "_do_metric", lambda metric, droplet_id, token: series[metric])


def test_droplet_check_skipped_when_unconfigured(monkeypatch):
    monkeypatch.delenv("DO_MONITORING_TOKEN", raising=False)
    assert radio_health.check_droplet() is None


@pytest.mark.parametrize("mem_avail,disk_free,ok", [
    (500, 50, True),    # 50% memory, 50% disk
    (50, 50, False),    # 95% memory: over MEM_MAX_PCT
    (500, 10, False),   # 90% disk: over DISK_MAX_PCT
])
def test_droplet_check_thresholds(monkeypatch, do_env, mem_avail, disk_free, ok):
    _stub_metrics(monkeypatch, mem_avail, disk_free)
    check = radio_health.check_droplet()
    assert check.ok is ok
    assert check.detail.startswith(f"memory {100 - mem_avail / 10:.0f}% used, disk {100 - disk_free:.0f}% used")


def test_droplet_check_rejects_non_numeric_id(monkeypatch, do_env):
    # The ID goes into a query string: "1&start=0" must not reach urlopen
    monkeypatch.setenv("DO_DROPLET_ID", "1&start=0")
    monkeypatch.setattr(radio_health, "_do_metric", lambda *a: pytest.fail("no request expected"))
    check = radio_health.check_droplet()
    assert not check.ok and "numeric" in check.detail


def test_droplet_check_reports_bad_token(monkeypatch, do_env):
    def unauthorised(*a):
        raise radio_health.urllib.error.HTTPError("u", 401, "Unauthorized", None, None)
    monkeypatch.setattr(radio_health, "_do_metric", unauthorised)
    check = radio_health.check_droplet()
    assert not check.ok and check.detail == "DO API HTTP 401"


def test_droplet_check_reports_empty_metrics(monkeypatch, do_env):
    # Monitoring agent stopped: the API answers 200 with no series
    monkeypatch.setattr(radio_health, "_do_metric", lambda *a: [])
    check = radio_health.check_droplet()
    assert not check.ok and check.detail.startswith("no metrics")


def test_droplet_failure_triggers_watchdog(monkeypatch, site, state_file, capsys):
    monkeypatch.setattr(radio_health, "check_droplet",
                        lambda: radio_health.Check("Droplet", False, "memory 95% used"))
    radio_health_alert.main()
    out = capsys.readouterr().out
    assert out.startswith("🚨") and "Droplet: memory 95% used" in out
