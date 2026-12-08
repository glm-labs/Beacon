"""Personal Pushover pages limited to the devices a user picked."""

import pytest

from app.modules.common import utc_now
from app.modules.db.models import User
from app.notifiers.pushover.devices import (
    PushoverDeviceLookupError,
    list_pushover_devices,
    normalize_pushover_devices,
)
from app.notifiers.pushover.notifier import PushoverNotifier
from app.services.notifications.rules import (
    NOTIFICATION_METHOD_PUSHOVER,
    build_direct_channel_config,
    create_delivery,
    send_delivery,
)
from app.settings import Config
from app.views.admin_users_view import admin_update_user
from tests.factories import (
    create_alert,
    create_channel,
    create_group,
    create_impact_alert_group,
    create_route,
    create_service,
    create_team,
    create_user,
)


class FakeResponse:
    def __init__(self, body, status_code=200):
        self._body = body
        self.status_code = status_code

    def raise_for_status(self):
        return None

    def json(self):
        return self._body


# normalize_pushover_devices


@pytest.mark.parametrize(
    "value, expected",
    [
        (None, None),
        ("", None),
        ("  ,  ", None),
        ("iphone", "iphone"),
        ("iphone, ipad", "iphone,ipad"),
        ("iphone ipad\nwork-phone", "iphone,ipad,work-phone"),
        ("iphone,iphone,ipad", "iphone,ipad"),
        (["iphone", " ipad ", ""], "iphone,ipad"),
        ("Pixel_8", "Pixel_8"),
    ],
)
def test_normalize_pushover_devices(value, expected):
    assert normalize_pushover_devices(value) == expected


@pytest.mark.parametrize("value", ["my phone!", "a" * 26, "iphone;ipad", "téléphone"])
def test_normalize_pushover_devices_rejects_names_pushover_refuses(value):
    with pytest.raises(ValueError, match="invalid Pushover device name"):
        normalize_pushover_devices(value)


def test_normalize_pushover_devices_rejects_a_list_that_does_not_fit():
    names = [f"device{i:02d}" for i in range(30)]

    with pytest.raises(ValueError, match="longer than"):
        normalize_pushover_devices(names)


# notifier and personal delivery


def _capture(monkeypatch):
    captured = {}

    def fake_request(method, url, *, json, timeout):
        captured["json"] = json
        return FakeResponse({"status": 1, "request": "abc"})

    monkeypatch.setattr("app.notifiers.pushover.notifier.safe_request", fake_request)
    return captured


def test_notifier_sends_device_when_config_has_one(monkeypatch, db):
    group = create_group(slug="infra")
    team = create_team(group, slug="sre")
    alert = create_alert(create_route(team))
    channel = create_channel(
        group,
        team,
        channel_type="pushover",
        config={"app_token": "apptok", "target": "uKEY", "device": "iphone,ipad"},
    )
    captured = _capture(monkeypatch)

    PushoverNotifier().send(channel, alert, "text")

    assert captured["json"]["device"] == "iphone,ipad"


def test_notifier_leaves_device_out_without_one(monkeypatch, db):
    group = create_group(slug="infra")
    team = create_team(group, slug="sre")
    alert = create_alert(create_route(team))
    channel = create_channel(
        group,
        team,
        channel_type="pushover",
        config={"app_token": "apptok", "target": "uKEY"},
    )
    captured = _capture(monkeypatch)

    PushoverNotifier().send(channel, alert, "text")

    assert "device" not in captured["json"]


def _personal_delivery(user, severity="critical", event_type="notification"):
    team = create_team(create_group(slug=f"g-{user.username}"), slug=f"t-{user.username}")
    alert_group = create_impact_alert_group(team=team, service=create_service(team), severity=severity)
    return create_delivery(
        group=alert_group,
        user=user,
        rule=None,
        method=NOTIFICATION_METHOD_PUSHOVER,
        event_type=event_type,
        scheduled_at=utc_now(),
    )


def test_personal_delivery_config_carries_the_users_devices(db):
    user = create_user(username="louis")
    user.pushover_user_key = "uLOUIS"
    user.pushover_devices = "louis-iphone"
    user.save()

    config = build_direct_channel_config(_personal_delivery(user))

    assert config["target"] == "uLOUIS"
    assert config["device"] == "louis-iphone"


@pytest.mark.parametrize("event_type", ["notification", "acknowledged", "resolved"])
def test_personal_page_and_its_updates_go_only_to_the_picked_device(monkeypatch, db, event_type):
    user = create_user(username=f"louis-{event_type}")
    user.pushover_user_key = "uLOUIS"
    user.pushover_devices = "louis-iphone"
    user.save()
    monkeypatch.setattr(Config, "PUSHOVER_APP_TOKEN", "global-app-token")
    captured = _capture(monkeypatch)

    sent = send_delivery(_personal_delivery(user, event_type=event_type))

    assert sent == 1
    assert captured["json"]["user"] == "uLOUIS"
    assert captured["json"]["device"] == "louis-iphone"


def test_personal_page_without_devices_reaches_all_devices(monkeypatch, db):
    user = create_user(username="gilles")
    user.pushover_user_key = "uGILLES"
    user.save()
    monkeypatch.setattr(Config, "PUSHOVER_APP_TOKEN", "global-app-token")
    captured = _capture(monkeypatch)

    assert send_delivery(_personal_delivery(user)) == 1
    assert "device" not in captured["json"]


# list_pushover_devices


def test_list_pushover_devices_returns_the_names(monkeypatch):
    captured = {}

    def fake_request(method, url, *, json, timeout):
        captured.update(method=method, url=url, json=json)
        return FakeResponse({"status": 1, "group": 0, "devices": ["iphone", "ipad"]})

    monkeypatch.setattr("app.notifiers.pushover.devices.safe_request", fake_request)
    monkeypatch.setattr(Config, "PUSHOVER_APP_TOKEN", "global-app-token")

    assert list_pushover_devices(" uKEY ") == ["iphone", "ipad"]
    assert captured["method"] == "POST"
    assert captured["url"].endswith("/1/users/validate.json")
    assert captured["json"] == {"token": "global-app-token", "user": "uKEY"}


def test_list_pushover_devices_reports_a_key_pushover_refuses(monkeypatch):
    monkeypatch.setattr(
        "app.notifiers.pushover.devices.safe_request",
        lambda *a, **k: FakeResponse({"status": 0, "errors": ["user key is invalid"]}, 400),
    )
    monkeypatch.setattr(Config, "PUSHOVER_APP_TOKEN", "global-app-token")

    with pytest.raises(PushoverDeviceLookupError) as excinfo:
        list_pushover_devices("uBAD")

    assert excinfo.value.error == "pushover_user_key_invalid"
    assert excinfo.value.status_code == 400
    assert "user key is invalid" in excinfo.value.message


def test_list_pushover_devices_without_app_token(monkeypatch):
    monkeypatch.setattr(Config, "PUSHOVER_APP_TOKEN", "")

    with pytest.raises(PushoverDeviceLookupError) as excinfo:
        list_pushover_devices("uKEY")

    assert excinfo.value.error == "pushover_not_configured"


def test_list_pushover_devices_without_key(monkeypatch):
    monkeypatch.setattr(Config, "PUSHOVER_APP_TOKEN", "global-app-token")

    with pytest.raises(PushoverDeviceLookupError) as excinfo:
        list_pushover_devices("  ")

    assert excinfo.value.error == "pushover_user_key_missing"


def test_list_pushover_devices_when_pushover_is_down(monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr("app.notifiers.pushover.devices.safe_request", boom)
    monkeypatch.setattr(Config, "PUSHOVER_APP_TOKEN", "global-app-token")

    with pytest.raises(PushoverDeviceLookupError) as excinfo:
        list_pushover_devices("uKEY")

    assert excinfo.value.error == "pushover_unreachable"
    assert excinfo.value.status_code == 502


# profile API


def test_profile_saves_devices_as_one_string(client, auth_headers):
    response = client.put(
        "/api/profile",
        json={"pushover_user_key": "uADMIN", "pushover_devices": "iphone, ipad"},
        headers=auth_headers,
    )

    assert response.status_code == 200
    assert response.get_json()["pushover_devices"] == "iphone,ipad"
    assert client.get("/api/profile", headers=auth_headers).get_json()["pushover_devices"] == "iphone,ipad"


def test_profile_accepts_a_list_and_clears_with_null(client, auth_headers):
    response = client.put("/api/profile", json={"pushover_devices": ["iphone"]}, headers=auth_headers)
    assert response.get_json()["pushover_devices"] == "iphone"

    response = client.put("/api/profile", json={"pushover_devices": None}, headers=auth_headers)
    assert response.get_json()["pushover_devices"] is None


def test_profile_refuses_a_device_name_pushover_would_refuse(client, auth_headers):
    response = client.put("/api/profile", json={"pushover_devices": "my phone!"}, headers=auth_headers)

    assert response.status_code == 400


def test_profile_update_without_the_field_keeps_the_devices(client, auth_headers):
    client.put("/api/profile", json={"pushover_devices": "iphone"}, headers=auth_headers)

    response = client.put("/api/profile", json={"display_name": "Admin"}, headers=auth_headers)

    assert response.get_json()["pushover_devices"] == "iphone"


def test_profile_device_lookup_uses_the_key_in_the_body(monkeypatch, client, auth_headers):
    seen = {}

    def fake_list(user_key):
        seen["key"] = user_key
        return ["iphone", "ipad"]

    monkeypatch.setattr("app.views.profile_view.list_pushover_devices", fake_list)
    client.put("/api/profile", json={"pushover_devices": "ipad"}, headers=auth_headers)

    response = client.post(
        "/api/profile/pushover/devices",
        json={"pushover_user_key": "uTYPED"},
        headers=auth_headers,
    )

    assert response.status_code == 200
    assert response.get_json() == {"devices": ["iphone", "ipad"], "selected": ["ipad"]}
    assert seen["key"] == "uTYPED"


def test_profile_device_lookup_falls_back_to_the_saved_key(monkeypatch, client, auth_headers):
    seen = {}

    def fake_list(user_key):
        seen["key"] = user_key
        return []

    monkeypatch.setattr("app.views.profile_view.list_pushover_devices", fake_list)
    client.put("/api/profile", json={"pushover_user_key": "uSAVED"}, headers=auth_headers)

    response = client.post("/api/profile/pushover/devices", headers=auth_headers)

    assert response.status_code == 200
    assert seen["key"] == "uSAVED"


def test_profile_device_lookup_passes_pushover_errors_on(monkeypatch, client, auth_headers):
    monkeypatch.setattr(Config, "PUSHOVER_APP_TOKEN", "")

    response = client.post(
        "/api/profile/pushover/devices",
        json={"pushover_user_key": "uKEY"},
        headers=auth_headers,
    )

    assert response.status_code == 409
    assert response.get_json()["error"] == "pushover_not_configured"


def test_openapi_documents_the_device_lookup(client, auth_headers):
    spec = client.get("/api/openapi.json", headers=auth_headers).get_json()

    assert "post" in spec["paths"]["/api/profile/pushover/devices"]


# admin API


def _admin_payload(user, **extra):
    body = {
        "username": user.username,
        "display_name": user.display_name,
        "email": user.email,
        "phone": user.phone,
        "telegram_user_id": user.telegram_user_id,
        "slack_user_id": user.slack_user_id,
        "mattermost_user_id": user.mattermost_user_id,
        "pushover_user_key": user.pushover_user_key,
        "password": None,
        "is_admin": bool(user.is_admin),
        "active": True,
    }
    body.update(extra)
    return body


def _admin_put(app, admin, user, body):
    with app.test_request_context(f"/api/admin/users/{user.id}", method="PUT", json=body):
        from flask import request

        request.current_user = admin
        return admin_update_user(user.id)


def test_admin_update_without_the_field_keeps_the_users_devices(app):
    admin = create_user(is_admin=True)
    user = create_user(username="louis2")
    user.pushover_user_key = "uLOUIS"
    user.pushover_devices = "louis-iphone"
    user.save()

    response = _admin_put(app, admin, user, _admin_payload(user, display_name="Louis"))

    assert response.status_code == 200
    assert User.get_by_id(user.id).pushover_devices == "louis-iphone"


def test_admin_can_set_and_clear_devices(app):
    admin = create_user(is_admin=True)
    user = create_user(username="louis3")

    _admin_put(app, admin, user, _admin_payload(user, pushover_devices="louis-iphone"))
    assert User.get_by_id(user.id).pushover_devices == "louis-iphone"

    _admin_put(app, admin, user, _admin_payload(user, pushover_devices=None))
    assert User.get_by_id(user.id).pushover_devices is None
