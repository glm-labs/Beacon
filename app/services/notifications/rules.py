import logging
from datetime import timedelta
from types import SimpleNamespace

from app.modules.db.models import (
    AlertGroup,
    User,
    UserNotificationDelivery,
    UserNotificationRule,
)
from app.notifiers.browser_push import service as browser_push
from app.notifiers.email.notifier import EmailNotifier
from app.notifiers.pushover.notifier import PushoverNotifier
from app.notifiers.voice.notifier import VoiceCallNotifier
from app.services.severity import normalize_severity, normalize_severity_list
from app.modules.db import alerts_repo
from app.modules.common import utc_now
from app.services import escalation_policies as escalation_policy_service
from app.services.alerts.maintenance_state import is_notification_lifecycle_suppressed
from app.settings import Config


logger = logging.getLogger("oncall.notification_rules")

NOTIFICATION_METHOD_BROWSER_PUSH = "browser_push"
NOTIFICATION_METHOD_EMAIL = "email"
NOTIFICATION_METHOD_VOICE_CALL = "voice_call"
NOTIFICATION_METHOD_PUSHOVER = "pushover"

NOTIFICATION_RULE_METHODS = {
    NOTIFICATION_METHOD_BROWSER_PUSH,
    NOTIFICATION_METHOD_EMAIL,
    NOTIFICATION_METHOD_VOICE_CALL,
    NOTIFICATION_METHOD_PUSHOVER,
}

DEFAULT_RULE_EVENT_TYPES = {
    "notification",
    "reminder",
    "escalation",
}

DIRECT_NOTIFIERS = {
    NOTIFICATION_METHOD_EMAIL: EmailNotifier(),
    NOTIFICATION_METHOD_VOICE_CALL: VoiceCallNotifier(),
    NOTIFICATION_METHOD_PUSHOVER: PushoverNotifier(),
}

SKIP_IF_NOT_FIRING_EVENT_TYPES = {
    "notification",
    "reminder",
    "escalation",
}


def _active_notification_user(user_id):
    if not user_id:
        return None
    return User.get_or_none(
        (User.id == user_id)
        & (User.active == True)  # noqa: E712
        & (User.deleted == False)  # noqa: E712
    )


def _ensure_alert_group(group):
    if group.__class__.__name__ != "AlertGroup":
        raise TypeError(
            "notification_rules expects AlertGroup, not Alert. "
            "Use group-level notifications only."
        )

    return group


def should_skip_delivery_for_group_status(delivery):
    """Return True when delayed delivery is no longer relevant."""

    if delivery.event_type not in SKIP_IF_NOT_FIRING_EVENT_TYPES:
        return False

    group = AlertGroup.get_by_id(delivery.group_id)

    if is_notification_lifecycle_suppressed(group):
        return True

    return group.status != "firing"


def serialize_rule(rule):
    return {
        "id": rule.id,
        "position": rule.position,
        "method": rule.method,
        "delay_seconds": rule.delay_seconds,
        "enabled": rule.enabled,
        "severities": rule.severities or [],
        "event_types": rule.event_types or [],
        "created_at": rule.created_at.isoformat() if rule.created_at else None,
        "updated_at": rule.updated_at.isoformat() if rule.updated_at else None,
    }


def list_user_rules(user):
    rows = (
        UserNotificationRule
        .select()
        .where(
            (UserNotificationRule.user == user.id)
            & (UserNotificationRule.deleted == False)
        )
        .order_by(UserNotificationRule.position.asc(), UserNotificationRule.id.asc())
    )

    return [serialize_rule(row) for row in rows]


def create_user_rule(
    user,
    *,
    method,
    delay_seconds=0,
    severities=None,
    event_types=None,
    enabled=True,
):
    validate_rule_payload(method, delay_seconds, severities, event_types)

    max_position = (
        UserNotificationRule
        .select()
        .where(
            (UserNotificationRule.user == user.id)
            & (UserNotificationRule.deleted == False)
        )
        .count()
    )

    return UserNotificationRule.create(
        user=user.id,
        position=max_position + 1,
        method=method,
        delay_seconds=delay_seconds or 0,
        severities=severities or [],
        event_types=event_types or [],
        enabled=enabled,
        created_at=utc_now(),
        updated_at=utc_now(),
    )


def update_user_rule(user, rule_id, payload):
    rule = get_user_rule(user, rule_id)

    method = payload.get("method", rule.method)
    delay_seconds = payload.get("delay_seconds", rule.delay_seconds)
    severities = payload.get("severities", rule.severities or [])
    event_types = payload.get("event_types", rule.event_types or [])

    validate_rule_payload(method, delay_seconds, severities, event_types)

    rule.method = method
    rule.delay_seconds = delay_seconds or 0
    rule.severities = severities or []
    rule.event_types = event_types or []
    rule.enabled = bool(payload.get("enabled", rule.enabled))
    rule.updated_at = utc_now()
    rule.save()

    return rule


def delete_user_rule(user, rule_id):
    rule = get_user_rule(user, rule_id)

    rule.deleted = True
    rule.deleted_at = utc_now()
    rule.enabled = False
    rule.updated_at = utc_now()
    rule.save()

    return rule


def get_user_rule(user, rule_id):
    rule = UserNotificationRule.get_or_none(
        (UserNotificationRule.id == rule_id)
        & (UserNotificationRule.user == user.id)
        & (UserNotificationRule.deleted == False)
    )

    if not rule:
        raise ValueError("notification rule was not found")

    return rule


def validate_rule_payload(method, delay_seconds, severities, event_types):
    if method not in NOTIFICATION_RULE_METHODS:
        raise ValueError("unsupported notification rule method")

    if delay_seconds is None:
        delay_seconds = 0

    if int(delay_seconds) < 0:
        raise ValueError("delay_seconds must be greater than or equal to 0")

    if severities:
        normalize_severity_list(severities)

    if event_types:
        invalid = set(event_types) - {
            "notification",
            "reminder",
            "escalation",
            "acknowledged",
            "resolved",
        }

        if invalid:
            raise ValueError(
                "unsupported notification rule event type: "
                + ", ".join(sorted(invalid))
            )


def has_custom_user_rules(user_id):
    """Return True when user has at least one non-deleted notification rule."""

    if not user_id:
        return False

    return (
        UserNotificationRule
        .select(UserNotificationRule.id)
        .where(
            (UserNotificationRule.user == user_id)
            & (UserNotificationRule.deleted == False)
        )
        .exists()
    )


def notification_recipient_ids(group):
    """Return the users whose own notification rules apply to a group.

    That is the assignee. A group without one whose current policy rule
    targets a team pages every responder of that team, until someone is
    assigned or acknowledges it.
    """

    assignee_id = getattr(group, "assignee_id", None)

    if assignee_id:
        return [assignee_id]

    rule = (
        group.escalation_rule
        if getattr(group, "escalation_rule_id", None)
        else None
    )

    if rule is None or rule.target_type != "team":
        return []

    return [user.id for user in escalation_policy_service.resolve_rule_users(rule)]


def list_matching_rules(group, event_type="notification", user_id=None):
    """Return a user's enabled rules matching alert group severity and event type.

    Without user_id this is the assignee's rules.
    """

    group = _ensure_alert_group(group)

    if user_id is None:
        user_id = getattr(group, "assignee_id", None)

    if not user_id:
        return []

    rules = (
        UserNotificationRule
        .select()
        .where(
            (UserNotificationRule.user == user_id)
            & (UserNotificationRule.enabled == True)
            & (UserNotificationRule.deleted == False)
        )
        .order_by(UserNotificationRule.position.asc(), UserNotificationRule.id.asc())
    )

    return [
        rule
        for rule in rules
        if rule_matches_group(rule, group, event_type)
    ]


def rule_matches_group(rule, group, event_type):
    rule_event_types = set(rule.event_types or [])

    if rule_event_types:
        if event_type not in rule_event_types:
            return False
    elif event_type not in DEFAULT_RULE_EVENT_TYPES:
        return False

    allowed_severities = set(normalize_severity_list(rule.severities or []))

    if allowed_severities:
        group_severity = normalize_severity(getattr(group, "severity", None))

        if group_severity not in allowed_severities:
            return False

    return True


def notification_method_reaches_user(user, method):
    """Return True when a rule with this method can actually reach the user.

    Checks the same things the notifier would fail on: a Pushover user key
    plus the app token, an email address plus SMTP, a phone number, or a
    browser with an active push subscription.
    """

    if user is None:
        return False

    if method == NOTIFICATION_METHOD_PUSHOVER:
        return bool(
            str(getattr(user, "pushover_user_key", None) or "").strip()
            and getattr(Config, "PUSHOVER_APP_TOKEN", "")
        )

    if method == NOTIFICATION_METHOD_EMAIL:
        return bool(
            str(getattr(user, "email", None) or "").strip()
            and getattr(Config, "SMTP_HOST", "")
        )

    if method == NOTIFICATION_METHOD_VOICE_CALL:
        return bool(str(getattr(user, "phone", None) or "").strip())

    if method == NOTIFICATION_METHOD_BROWSER_PUSH:
        return browser_push.has_active_user_subscriptions(user.id)

    return False


def usable_default_rules(user):
    """Return the configured default rules that can reach this user.

    A default rule for a contact the user never filled in would send
    nothing, so it is left out; when none is left, the user keeps the
    implicit browser push.
    """

    return [
        rule
        for rule in getattr(Config, "NOTIFICATION_DEFAULT_RULES", None) or []
        if notification_method_reaches_user(user, rule.method)
    ]


def user_has_paging_method(user):
    """Return True when an enabled rule of the user, or a default, can reach them.

    The implicit browser push for users without rules does not count: it
    only shows up in a browser that happens to be open.
    """

    if user is None:
        return False

    if not has_custom_user_rules(user.id):
        return bool(usable_default_rules(user))

    rules = (
        UserNotificationRule
        .select(UserNotificationRule.method)
        .where(
            (UserNotificationRule.user == user.id)
            & (UserNotificationRule.enabled == True)  # noqa: E712
            & (UserNotificationRule.deleted == False)  # noqa: E712
        )
    )

    return any(notification_method_reaches_user(user, rule.method) for rule in rules)


def describe_default_rules(user):
    """Return the configured default rules and whether they page this user.

    applies is True when the user has no rules of their own and at least
    one default can reach them; reaches_user tells the profile page which
    contact is missing otherwise.
    """

    has_custom_rules = has_custom_user_rules(user.id)
    configured = [
        dict(
            rule.to_dict(),
            reaches_user=notification_method_reaches_user(user, rule.method),
        )
        for rule in getattr(Config, "NOTIFICATION_DEFAULT_RULES", None) or []
    ]

    return {
        "configured": bool(configured),
        "has_custom_rules": has_custom_rules,
        "applies": not has_custom_rules and any(rule["reaches_user"] for rule in configured),
        "rules": configured,
    }


def _user_can_receive(group, user_id, event_type):
    user = _active_notification_user(user_id)

    if user is None:
        return False

    if not has_custom_user_rules(user_id):
        default_rules = usable_default_rules(user)

        if default_rules:
            return any(
                rule_matches_group(rule, group, event_type)
                for rule in default_rules
            )

        return browser_push.has_active_user_subscriptions(user_id)

    return bool(list_matching_rules(group, event_type=event_type, user_id=user_id))


def has_deliverable_user_notification(group, event_type="notification"):
    """Return True if a recipient of the alert group can receive user-level notification."""

    group = _ensure_alert_group(group)

    return any(
        _user_can_receive(group, user_id, event_type)
        for user_id in notification_recipient_ids(group)
    )


def enqueue_user_notifications(group, event_type="notification"):
    """Create/send user-level notifications for the alert group's recipients."""

    group = _ensure_alert_group(group)

    if (
        event_type in SKIP_IF_NOT_FIRING_EVENT_TYPES
        and is_notification_lifecycle_suppressed(group)
    ):
        return 0

    now = utc_now()
    sent_count = 0

    for user_id in notification_recipient_ids(group):
        user = _active_notification_user(user_id)

        if user is not None:
            sent_count += _enqueue_user_notifications_for(group, user, event_type, now)

    return sent_count


def _enqueue_user_notifications_for(group, user, event_type, now):
    if not has_custom_user_rules(user.id):
        default_rules = usable_default_rules(user)

        # Configured defaults stand in for the rules the user never made.
        if default_rules:
            return _enqueue_rule_deliveries(
                group,
                user,
                [
                    rule
                    for rule in default_rules
                    if rule_matches_group(rule, group, event_type)
                ],
                event_type,
                now,
            )

        # Default profile browser push when the user has no custom rules.
        if event_type not in DEFAULT_RULE_EVENT_TYPES:
            return 0

        delivery = create_delivery(
            group=group,
            user=user,
            rule=None,
            method=NOTIFICATION_METHOD_BROWSER_PUSH,
            event_type=event_type,
            scheduled_at=now,
        )

        return send_delivery(delivery)

    return _enqueue_rule_deliveries(
        group,
        user,
        list_matching_rules(group, event_type=event_type, user_id=user.id),
        event_type,
        now,
    )


def _enqueue_rule_deliveries(group, user, matching_rules, event_type, now):
    sent_count = 0

    for rule in matching_rules:
        scheduled_at = now + timedelta(
            seconds=max(int(rule.delay_seconds or 0), 0)
        )

        delivery = create_delivery(
            group=group,
            user=user,
            # A default rule only exists in config, so its delivery has no rule row.
            rule=rule if isinstance(rule, UserNotificationRule) else None,
            method=rule.method,
            event_type=event_type,
            scheduled_at=scheduled_at,
        )

        if rule.delay_seconds and rule.delay_seconds > 0:
            continue

        sent_count += send_delivery(delivery)

    return sent_count


def cancel_pending_group_deliveries(
    group,
    *,
    event_types,
    reason,
):
    """Skip pending user deliveries that are no longer relevant for a group."""

    group = _ensure_alert_group(group)
    event_types = tuple(sorted({str(value) for value in event_types if value}))

    if not event_types:
        return 0

    return (
        UserNotificationDelivery
        .update(
            status="skipped",
            provider_status="skipped",
            last_error=reason,
            updated_at=utc_now(),
        )
        .where(
            (UserNotificationDelivery.group == group.id)
            & (UserNotificationDelivery.status == "pending")
            & (UserNotificationDelivery.event_type.in_(event_types))
        )
        .execute()
    )


def create_delivery(group, user, rule, method, event_type, scheduled_at):
    group = _ensure_alert_group(group)

    return UserNotificationDelivery.create(
        group=group.id,
        user=user.id,
        rule=rule.id if rule else None,
        method=method,
        event_type=event_type,
        status="pending",
        scheduled_at=scheduled_at,
        created_at=utc_now(),
        updated_at=utc_now(),
    )


def process_due_user_notifications(limit=100):
    """Process due user notification deliveries and return sent count."""
    now = utc_now()
    processed = 0

    due_deliveries = (
        UserNotificationDelivery
        .select()
        .where(
            (UserNotificationDelivery.status == "pending")
            & (UserNotificationDelivery.scheduled_at <= now)
        )
        .order_by(UserNotificationDelivery.scheduled_at.asc())
        .limit(limit)
    )

    for due_delivery in due_deliveries:
        claimed = (
            UserNotificationDelivery
            .update(
                status="processing",
                updated_at=utc_now(),
            )
            .where(
                (UserNotificationDelivery.id == due_delivery.id)
                & (UserNotificationDelivery.status == "pending")
            )
            .execute()
        )

        if not claimed:
            continue

        delivery = UserNotificationDelivery.get_by_id(due_delivery.id)

        if _active_notification_user(delivery.user_id) is None:
            mark_delivery_skipped(delivery, "user_inactive")
            continue

        group = AlertGroup.get_by_id(delivery.group_id)

        if (
            delivery.event_type in SKIP_IF_NOT_FIRING_EVENT_TYPES
            and is_notification_lifecycle_suppressed(group)
        ):
            mark_delivery_skipped(
                delivery,
                "maintenance_suppressed",
            )
            continue

        if should_skip_delivery_for_group_status(delivery):
            mark_delivery_skipped(
                delivery,
                "alert_not_firing",
            )
            continue

        processed += send_delivery(delivery)

    return processed


def send_browser_push_delivery(delivery):
    """Send browser push delivery and update delivery history."""
    now = utc_now()
    group = delivery.group

    try:
        sent = browser_push.send_alert_push_to_user(
            delivery.user,
            group,
            event_type=delivery.event_type,
        )
    except Exception as exc:
        mark_delivery_failed(delivery, exc)

        alerts_repo.create_alert_event(
            group_id=group.id,
            event_type=f"{delivery.event_type}_browser_push_failed",
            message=f"browser_push: {exc}",
        )

        return 0

    if not sent:
        mark_delivery_skipped(
            delivery,
            "no_active_push_subscriptions",
        )
        return 0

    (
        UserNotificationDelivery
        .update(
            status="sent",
            sent_at=now,
            provider="browser_push",
            provider_status="sent",
            provider_payload={
                "sent": sent,
            },
            last_error=None,
            updated_at=now,
        )
        .where(UserNotificationDelivery.id == delivery.id)
        .execute()
    )

    alerts_repo.create_alert_event(
        group_id=group.id,
        event_type=f"{delivery.event_type}_browser_push_sent",
        message=f"Sent browser push to {sent} device(s)",
    )

    return 1


def send_delivery(delivery):
    """Send pending user notification delivery."""

    if _active_notification_user(delivery.user_id) is None:
        mark_delivery_skipped(delivery, "user_inactive")
        return 0

    group = AlertGroup.get_or_none(AlertGroup.id == delivery.group_id)

    if not group:
        mark_delivery_skipped(delivery, "alert_group_not_found")
        return 0

    if delivery.event_type in SKIP_IF_NOT_FIRING_EVENT_TYPES:
        if is_notification_lifecycle_suppressed(group):
            mark_delivery_skipped(delivery, "maintenance_suppressed")
            return 0

        if group.status != "firing":
            mark_delivery_skipped(delivery, "alert_not_firing")
            return 0

    try:
        if delivery.method == NOTIFICATION_METHOD_BROWSER_PUSH:
            return send_browser_push_delivery(delivery)

        if delivery.method in DIRECT_NOTIFIERS:
            delivery.attempts = (delivery.attempts or 0) + 1
            result = send_direct_notifier_delivery(delivery, group)
        else:
            mark_delivery_failed(
                delivery,
                f"unsupported method: {delivery.method}",
            )
            return 0

    except Exception as exc:
        if delivery.method in DIRECT_NOTIFIERS:
            _retry_or_fail_delivery(delivery, exc)
        else:
            mark_delivery_failed(delivery, str(exc))
        return 0

    delivery.status = "sent"
    delivery.sent_at = utc_now()
    delivery.provider = result.get("provider") or delivery.method
    delivery.external_message_id = result.get("external_message_id")
    delivery.external_channel_id = result.get("external_channel_id")
    delivery.provider_status = result.get("provider_status")
    delivery.provider_payload = result.get("provider_payload")
    delivery.last_error = None
    delivery.updated_at = utc_now()
    delivery.save()

    return 1


def send_direct_notifier_delivery(delivery, group):
    from app.services.notifications.delivery import format_alert_message

    notifier = DIRECT_NOTIFIERS[delivery.method]

    channel = SimpleNamespace(
        id=delivery.id,
        name=f"Notification rule #{delivery.rule_id or 'default'}",
        channel_type=delivery.method,
        config=build_direct_channel_config(delivery),
    )

    text = format_alert_message(group, delivery.event_type)

    result = notifier.send(
        channel,
        group,
        text,
        event_type=delivery.event_type,
    ) or {}

    return result


def build_direct_channel_config(delivery):
    config = {}

    # A rule delivers to its own user, who is not the assignee when the
    # alert is at a team rule.
    if delivery.method == NOTIFICATION_METHOD_VOICE_CALL:
        config["callback_url"] = build_voice_rule_callback_url(delivery)
        config["recipient_phone"] = getattr(delivery.user, "phone", None)

    if delivery.method == NOTIFICATION_METHOD_EMAIL:
        config["recipient_email"] = getattr(delivery.user, "email", None)

    if delivery.method == NOTIFICATION_METHOD_PUSHOVER:
        config["target"] = getattr(delivery.user, "pushover_user_key", None)
        # Only these devices of the account get the page, so someone who
        # shares a Pushover account does not get (or acknowledge) it.
        config["device"] = getattr(delivery.user, "pushover_devices", None)

    return config


def build_voice_rule_callback_url(delivery):
    from app.settings import Config

    if not getattr(Config, "VOICE_CALLBACK_SECRET", ""):
        return None

    return (
        f"{Config.PUBLIC_BASE_URL.rstrip()}"
        f"/api/integrations/voice/rule-callback/{delivery.id}"
    )


def mark_delivery_skipped(delivery, reason):
    """Mark user notification delivery as skipped."""
    now = utc_now()

    (
        UserNotificationDelivery
        .update(
            status="skipped",
            provider_status="skipped",
            last_error=reason,
            updated_at=now,
        )
        .where(UserNotificationDelivery.id == delivery.id)
        .execute()
    )


def _retry_or_fail_delivery(delivery, error):
    """Try a failed direct delivery again later, or give up on it.

    A page that hits a DNS error or a timeout is not lost on the first try:
    it goes back to pending with a later scheduled_at, so
    process_due_user_notifications sends it again, and an acknowledge or
    resolve cancels it like any other pending delivery. Each wait doubles,
    starting at [notifications] delivery_retry_seconds. Every failed attempt
    and the final give-up are on the alert timeline under the person's name,
    because a page that never arrived is the one thing a responder needs to
    find there afterwards.
    """
    attempts = delivery.attempts or 1
    allowed = 1 + Config.NOTIFICATION_DELIVERY_RETRIES
    user = User.get_or_none(User.id == delivery.user_id)
    recipient = user.username if user else f"user #{delivery.user_id}"
    log_extra = {
        "extra": {
            "alert_group_id": delivery.group_id,
            "delivery_id": delivery.id,
            "method": delivery.method,
            "event_type": delivery.event_type,
            "attempt": attempts,
            "error": str(error),
        }
    }

    if attempts < allowed:
        delay = Config.NOTIFICATION_DELIVERY_RETRY_SECONDS * (2 ** (attempts - 1))
        now = utc_now()

        delivery.status = "pending"
        delivery.scheduled_at = now + timedelta(seconds=delay)
        delivery.last_error = str(error)
        delivery.updated_at = now
        delivery.save()

        alerts_repo.create_alert_event(
            group_id=delivery.group_id,
            event_type=f"{delivery.event_type}_{delivery.method}_retry",
            message=(
                f"{delivery.method} to {recipient} failed "
                f"(attempt {attempts} of {allowed}): {error}. "
                f"Trying again in {delay} s."
            ),
        )
        logger.warning("user notification delivery failed, retrying", extra=log_extra)
        return

    mark_delivery_failed(delivery, error)

    alerts_repo.create_alert_event(
        group_id=delivery.group_id,
        event_type=f"{delivery.event_type}_{delivery.method}_failed",
        message=(
            f"{delivery.method} to {recipient} failed after {attempts} "
            f"attempt(s), giving up: {error}"
        ),
    )
    logger.error("user notification delivery failed, giving up", extra=log_extra)


def mark_delivery_failed(delivery, error):
    delivery.status = "failed"
    delivery.last_error = str(error)
    delivery.updated_at = utc_now()
    delivery.save()
