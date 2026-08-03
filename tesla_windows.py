#!/usr/bin/env python3
"""Send a Tesla window command (vent/close) through the local tesla-http-proxy.

The proxy (teslamotors/vehicle-command) signs the command with your virtual-key
private key before forwarding it to Fleet API. This script only has to:

  1. Keep a valid OAuth access token (refreshing with the stored refresh token).
  2. Wake the vehicle.
  3. POST the window_control command to the proxy.

For `close`, Tesla requires lat/lon near the vehicle (except on M3-platform cars).
We satisfy this by reading the vehicle's own location and passing that back.

Usage:
    python tesla_windows.py vent
    python tesla_windows.py close
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from pathlib import Path

import requests

# --- Configuration (via environment variables) -----------------------------

# Region base URL for Fleet API. EU/ME/Africa vs NA/APAC.
#   EU: https://fleet-api.prd.eu.vn.cloud.tesla.com
#   NA: https://fleet-api.prd.na.vn.cloud.tesla.com
FLEET_API_BASE = os.environ.get(
    "TESLA_FLEET_API_BASE", "https://fleet-api.prd.eu.vn.cloud.tesla.com"
)

# Global OAuth token endpoint for Fleet API third-party apps.
TOKEN_URL = os.environ.get(
    "TESLA_TOKEN_URL", "https://fleet-auth.prd.vn.cloud.tesla.com/oauth2/v3/token"
)

# The local signing proxy. Commands are sent here, NOT directly to Fleet API.
PROXY_BASE = os.environ.get("TESLA_PROXY_BASE", "https://localhost:4443")

# Path to the proxy's self-signed TLS cert so we can verify the connection.
# Set to "false" (string) to disable verification (not recommended).
PROXY_CA = os.environ.get("TESLA_PROXY_CA", "/opt/tesla/tls-cert.pem")

CLIENT_ID = os.environ.get("TESLA_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("TESLA_CLIENT_SECRET", "")
VIN = os.environ.get("TESLA_VIN", "")

# Where the OAuth token (access + refresh + expiry) is cached on disk.
TOKEN_FILE = Path(os.environ.get("TESLA_TOKEN_FILE", "/opt/tesla/token.json"))

# Optional manual override for the close command's coordinates. If unset we read
# the vehicle's location. Format: "lat,lon".
CLOSE_LATLON = os.environ.get("TESLA_CLOSE_LATLON", "")

WAKE_TIMEOUT_S = int(os.environ.get("TESLA_WAKE_TIMEOUT", "60"))

# --- Rain guard (vent only) -------------------------------------------------
# Skip venting if rain is forecast for today. Uses Open-Meteo (free, no key).
WEATHER_GUARD = os.environ.get("TESLA_WEATHER_GUARD", "true").lower() != "false"
# Coordinates used for the forecast. Falls back to CLOSE_LATLON, then to the
# vehicle's own location. Format: "lat,lon".
WEATHER_LATLON = os.environ.get("TESLA_WEATHER_LATLON", "")
# Skip vent if forecast daily precipitation exceeds this (mm)...
RAIN_MM_THRESHOLD = float(os.environ.get("TESLA_RAIN_MM_THRESHOLD", "0.2"))
# ...or if the max precipitation probability exceeds this (percent).
RAIN_PROB_THRESHOLD = float(os.environ.get("TESLA_RAIN_PROB_THRESHOLD", "50"))
WEATHER_TZ = os.environ.get("TESLA_WEATHER_TZ", "Europe/Amsterdam")
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("tesla-windows")


def _proxy_verify():
    if PROXY_CA.lower() == "false":
        return False
    return PROXY_CA


class TokenError(RuntimeError):
    pass


def load_token() -> dict:
    if not TOKEN_FILE.exists():
        raise TokenError(
            f"Token file {TOKEN_FILE} not found. Seed it with your initial "
            "refresh_token (see README)."
        )
    return json.loads(TOKEN_FILE.read_text())


def save_token(tok: dict) -> None:
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.write_text(json.dumps(tok, indent=2))
    os.chmod(TOKEN_FILE, 0o600)


def get_access_token() -> str:
    """Return a valid access token, refreshing if it is missing or near expiry."""
    tok = load_token()
    now = time.time()
    # Refresh if we have no access token or it expires within 2 minutes.
    if not tok.get("access_token") or tok.get("expires_at", 0) < now + 120:
        log.info("Refreshing access token")
        data = {
            "grant_type": "refresh_token",
            "client_id": CLIENT_ID,
            "refresh_token": tok["refresh_token"],
        }
        if CLIENT_SECRET:
            data["client_secret"] = CLIENT_SECRET
        resp = requests.post(TOKEN_URL, data=data, timeout=30)
        if resp.status_code != 200:
            raise TokenError(f"Token refresh failed {resp.status_code}: {resp.text}")
        payload = resp.json()
        tok["access_token"] = payload["access_token"]
        # Tesla rotates refresh tokens; persist the new one if present.
        if payload.get("refresh_token"):
            tok["refresh_token"] = payload["refresh_token"]
        tok["expires_at"] = now + int(payload.get("expires_in", 28800))
        save_token(tok)
    return tok["access_token"]


def auth_headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def wake_vehicle(token: str) -> None:
    """Wake the car and wait until it reports 'online'.

    wake_up is a state change, not a signed command, so it can go to Fleet API
    directly. We still route it through the proxy for a single consistent path.
    """
    url = f"{PROXY_BASE}/api/1/vehicles/{VIN}/wake_up"
    deadline = time.time() + WAKE_TIMEOUT_S
    attempt = 0
    while time.time() < deadline:
        attempt += 1
        resp = requests.post(
            url, headers=auth_headers(token), verify=_proxy_verify(), timeout=30
        )
        if resp.status_code == 200:
            state = resp.json().get("response", {}).get("state")
            log.info("wake_up attempt %d -> state=%s", attempt, state)
            if state == "online":
                return
        else:
            log.warning("wake_up attempt %d -> HTTP %d: %s", attempt, resp.status_code, resp.text)
        time.sleep(5)
    raise RuntimeError("Vehicle did not come online within timeout")


def get_vehicle_location(token: str) -> tuple[float, float]:
    """Read the vehicle's current lat/lon (requires vehicle_location scope)."""
    url = (
        f"{FLEET_API_BASE}/api/1/vehicles/{VIN}/vehicle_data"
        "?endpoints=location_data"
    )
    resp = requests.get(url, headers=auth_headers(token), timeout=30)
    resp.raise_for_status()
    drive = resp.json()["response"]["drive_state"]
    lat = drive.get("latitude") or drive.get("active_route_latitude")
    lon = drive.get("longitude") or drive.get("active_route_longitude")
    if lat is None or lon is None:
        raise RuntimeError("Could not read vehicle location for close command")
    return float(lat), float(lon)


def is_rain_expected(token: str) -> bool:
    """Return True if rain is forecast for today at the vent location.

    Resolves coordinates from TESLA_WEATHER_LATLON, then TESLA_CLOSE_LATLON,
    then the vehicle's own location. On any error we fail *open* (return False)
    so a weather hiccup never blocks venting.
    """
    coords = WEATHER_LATLON or CLOSE_LATLON
    try:
        if coords:
            lat_s, lon_s = coords.split(",")
            lat, lon = float(lat_s), float(lon_s)
        else:
            lat, lon = get_vehicle_location(token)
        resp = requests.get(
            OPEN_METEO_URL,
            params={
                "latitude": lat,
                "longitude": lon,
                "daily": "precipitation_sum,precipitation_probability_max",
                "timezone": WEATHER_TZ,
                "forecast_days": 1,
            },
            timeout=20,
        )
        resp.raise_for_status()
        daily = resp.json()["daily"]
        precip = (daily.get("precipitation_sum") or [None])[0]
        prob = (daily.get("precipitation_probability_max") or [None])[0]
        log.info("Forecast today: precip=%smm prob=%s%%", precip, prob)
        if precip is not None and precip >= RAIN_MM_THRESHOLD:
            return True
        if prob is not None and prob >= RAIN_PROB_THRESHOLD:
            return True
        return False
    except Exception as exc:  # noqa: BLE001 - fail open, never block venting
        log.warning("Weather check failed (%s); venting anyway", exc)
        return False


def window_control(token: str, command: str) -> None:
    if command == "close":
        if CLOSE_LATLON:
            lat_s, lon_s = CLOSE_LATLON.split(",")
            lat, lon = float(lat_s), float(lon_s)
            log.info("Using configured close coordinates %s,%s", lat, lon)
        else:
            lat, lon = get_vehicle_location(token)
            log.info("Using vehicle location %s,%s for close", lat, lon)
    else:  # vent ignores lat/lon
        lat, lon = 0, 0

    url = f"{PROXY_BASE}/api/1/vehicles/{VIN}/command/window_control"
    body = {"command": command, "lat": lat, "lon": lon}
    resp = requests.post(
        url,
        headers=auth_headers(token),
        json=body,
        verify=_proxy_verify(),
        timeout=30,
    )
    log.info("window_control(%s) -> HTTP %d: %s", command, resp.status_code, resp.text or "<empty>")
    if resp.status_code != 200:
        raise RuntimeError(f"window_control failed: {resp.status_code} {resp.text}")
    # Fleet API commands return {"response": {"result": true/false, "reason": ...}}
    try:
        result = resp.json().get("response", {})
        if result.get("result") is False:
            raise RuntimeError(f"Command rejected: {result.get('reason')}")
    except ValueError:
        pass  # empty body is treated as success by convention


def main() -> int:
    parser = argparse.ArgumentParser(description="Tesla window vent/close")
    parser.add_argument("command", choices=["vent", "close"])
    args = parser.parse_args()

    missing = [n for n, v in (("TESLA_CLIENT_ID", CLIENT_ID), ("TESLA_VIN", VIN)) if not v]
    if missing:
        log.error("Missing required env vars: %s", ", ".join(missing))
        return 2

    try:
        token = get_access_token()
        if args.command == "vent" and WEATHER_GUARD and is_rain_expected(token):
            log.info("Rain expected today; skipping vent")
            return 0
        wake_vehicle(token)
        window_control(token, args.command)
    except Exception as exc:  # noqa: BLE001 - top-level guard for cron logging
        log.error("Failed: %s", exc)
        return 1
    log.info("Done: %s", args.command)
    return 0


if __name__ == "__main__":
    sys.exit(main())
