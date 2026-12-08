"""Send personal Pushover pages to some of a user's devices, not all.

A Pushover user key reaches every device on that Pushover account. When
someone shares an account with a person who is not on call (a family member
on the same login, a tablet at home), that person gets every page, and can
tap Acknowledge on an emergency one in the user's name. User.pushover_devices
holds the device names the user picked; the notifier passes them to
Pushover's `device` parameter, so only those devices get the message. Empty
keeps the old behaviour: all devices.

The names must match the ones Pushover knows for that key exactly. A name
Pushover does not know makes Pushover refuse the whole message, which fails
the delivery loudly instead of falling back to every device. That is on
purpose: a fallback would page exactly the devices the user excluded.
list_pushover_devices() asks Pushover for the current names, so the profile
page can offer them instead of having people type them.
"""

import re

from app.services.outbound_http import safe_request
from app.settings import Config


PUSHOVER_VALIDATE_URL = "https://api.pushover.net/1/users/validate.json"

# Pushover: "up to 25 characters long, letters, numbers, _ and -".
PUSHOVER_DEVICE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,25}$")

# Fits the CharField with room to spare: ten 25-character names plus commas.
PUSHOVER_DEVICES_MAX_LENGTH = 255


class PushoverDeviceLookupError(Exception):
    """Pushover could not list the devices for a user key."""

    def __init__(self, error, message, status_code):
        super().__init__(message)
        self.error = error
        self.message = message
        self.status_code = status_code


def normalize_pushover_devices(value):
    """Return device names as Pushover's comma-separated string, or None.

    Accepts a comma- or whitespace-separated string or a list of names.
    Drops empty entries and repeats, keeps the order. Raises ValueError on a
    name Pushover would never accept, so a typo is caught when it is saved
    and not when a page goes out.
    """
    if value is None:
        return None

    if isinstance(value, (list, tuple)):
        parts = [str(item or "") for item in value]
    else:
        parts = re.split(r"[\s,]+", str(value))

    names = []
    for part in parts:
        name = part.strip()
        if not name:
            continue
        if not PUSHOVER_DEVICE_NAME_RE.match(name):
            raise ValueError(
                f"invalid Pushover device name {name!r}: use up to 25 letters, "
                "digits, '_' or '-'"
            )
        if name not in names:
            names.append(name)

    if not names:
        return None

    joined = ",".join(names)
    if len(joined) > PUSHOVER_DEVICES_MAX_LENGTH:
        raise ValueError(
            f"Pushover device list is longer than {PUSHOVER_DEVICES_MAX_LENGTH} characters"
        )

    return joined


def list_pushover_devices(user_key, app_token=None):
    """Return the active device names Pushover knows for a user key.

    Raises PushoverDeviceLookupError when Pushover is not configured, the
    key is invalid, or Pushover cannot be reached.
    """
    user_key = str(user_key or "").strip()
    if not user_key:
        raise PushoverDeviceLookupError(
            "pushover_user_key_missing",
            "Set your Pushover user key first.",
            400,
        )

    token = str(app_token or getattr(Config, "PUSHOVER_APP_TOKEN", "") or "").strip()
    if not token:
        raise PushoverDeviceLookupError(
            "pushover_not_configured",
            "Pushover is not configured on this server.",
            409,
        )

    try:
        response = safe_request(
            "POST",
            PUSHOVER_VALIDATE_URL,
            json={"token": token, "user": user_key},
            timeout=10,
        )
        body = response.json()
    except Exception as exc:
        raise PushoverDeviceLookupError(
            "pushover_unreachable",
            "Pushover could not be reached.",
            502,
        ) from exc

    if not isinstance(body, dict):
        raise PushoverDeviceLookupError(
            "pushover_unreachable",
            "Pushover gave an unexpected answer.",
            502,
        )

    if body.get("status") != 1:
        # Pushover answers an unknown key with HTTP 400 and status 0.
        errors = body.get("errors") or ["the user key is not valid"]
        raise PushoverDeviceLookupError(
            "pushover_user_key_invalid",
            "Pushover refused the user key: " + ", ".join(str(e) for e in errors),
            400,
        )

    return [str(name) for name in body.get("devices") or [] if str(name or "").strip()]
