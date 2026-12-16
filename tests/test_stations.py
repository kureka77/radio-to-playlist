"""stations.json's optional logoBackground flag is a closed set.

The frontend renders it as a CSS modifier class (see logoBackgroundClass in
static/utils.js). An unknown value silently falls back to the default logo
card, so a typo like "Dark" would look like "no flag" with no error anywhere.
These tests make that failure loud.
"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Must stay in sync with the .on-dark / .on-light rules in static/style.css.
ALLOWED_LOGO_BACKGROUNDS: frozenset[str] = frozenset({"dark", "light"})


def _stations() -> list[dict]:
    # stations.json is a top-level list of station objects.
    return json.loads((ROOT / "stations.json").read_text())


def test_logo_background_values_are_known() -> None:
    offenders = [
        (s["name"], s["logoBackground"])
        for s in _stations()
        if "logoBackground" in s and s["logoBackground"] not in ALLOWED_LOGO_BACKGROUNDS
    ]
    assert not offenders, (
        f"Unknown logoBackground value(s): {offenders}. "
        f"Allowed: {sorted(ALLOWED_LOGO_BACKGROUNDS)}"
    )


def test_logo_background_only_set_on_stations_with_a_logo() -> None:
    # The flag styles the logo <img>; with no logo it can never apply.
    offenders = [
        s["name"] for s in _stations() if "logoBackground" in s and not s.get("logo")
    ]
    assert not offenders, f"logoBackground set without a logo on: {offenders}"


def test_attribution_is_a_non_empty_string_when_present() -> None:
    # The page renders it verbatim as a credit line under the deck; an empty or
    # non-string value would show a blank credit (or "[object Object]").
    offenders = [
        s["name"]
        for s in _stations()
        if "attribution" in s
        and not (isinstance(s["attribution"], str) and s["attribution"].strip())
    ]
    assert not offenders, f"Bad attribution value on: {offenders}"


def test_bbc_stations_carry_an_attribution() -> None:
    # BBC streams are played from the BBC's own Akamai CDN; the credit line is
    # the agreed minimum while those stations stay in the list.
    missing = [
        s["name"] for s in _stations()
        if s["name"].startswith("BBC ") and not s.get("attribution")
    ]
    assert not missing, f"BBC station(s) without attribution: {missing}"
