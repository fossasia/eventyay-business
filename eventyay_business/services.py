import logging
from decimal import Decimal
from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.db import DatabaseError, IntegrityError, transaction
from django.utils.timezone import now
from eventyay.base.settings import GlobalSettingsObject

from .models import CountryFeeSetting

logger = logging.getLogger(__name__)

DEFAULT_COLLECTION_RETRY_DAYS = (1, 3, 5)
DEFAULT_GRACE_REMINDER_DAYS = (3, 1)
MAX_COLLECTION_RETRY_INTERVALS = 10
MAX_COLLECTION_RETRY_DELAY_DAYS = 365


def normalize_collection_retry_days(value) -> tuple[int, ...]:
    if isinstance(value, str):
        values = [part.strip() for part in value.split(",") if part.strip()]
    elif isinstance(value, (list, tuple)):
        values = list(value)
    else:
        raise ValueError("Retry days must be a comma-separated list.")

    try:
        days = tuple(int(item) for item in values)
    except (TypeError, ValueError) as exc:
        raise ValueError("Retry days must contain whole numbers only.") from exc

    if not days:
        raise ValueError("At least one retry delay is required.")
    if len(days) > MAX_COLLECTION_RETRY_INTERVALS:
        raise ValueError(
            f"At most {MAX_COLLECTION_RETRY_INTERVALS} retry delays are allowed."
        )
    if any(day < 1 or day > MAX_COLLECTION_RETRY_DELAY_DAYS for day in days):
        raise ValueError(
            f"Retry delays must be between 1 and {MAX_COLLECTION_RETRY_DELAY_DAYS} days."
        )
    if any(current <= previous for previous, current in zip(days, days[1:])):
        raise ValueError("Retry delays must be unique and in ascending order.")
    return days


def get_collection_retry_days() -> tuple[int, ...]:
    configured = getattr(settings, "EVENTYAY_BUSINESS_COLLECTION_RETRY_DAYS", None)
    if configured is None:
        try:
            configured = GlobalSettingsObject().settings.get(
                "business_collection_retry_days", as_type=str
            )
        except (AttributeError, DatabaseError, TypeError, ValueError):
            configured = None

    if configured is not None:
        try:
            return normalize_collection_retry_days(configured)
        except ValueError:
            logger.warning(
                "Ignoring invalid business invoice collection retry schedule: %r",
                configured,
            )
    return DEFAULT_COLLECTION_RETRY_DAYS


def normalize_grace_reminder_days(value) -> tuple[int, ...]:
    if isinstance(value, str):
        values = [part.strip() for part in value.split(",") if part.strip()]
    elif isinstance(value, (list, tuple)):
        values = list(value)
    else:
        raise ValueError("Reminder days must be a comma-separated list.")
    try:
        days = tuple(int(item) for item in values)
    except (TypeError, ValueError) as exc:
        raise ValueError("Reminder days must contain whole numbers only.") from exc
    if not days or any(day < 1 or day > 365 for day in days):
        raise ValueError("Reminder days must be between 1 and 365 days.")
    if len(set(days)) != len(days):
        raise ValueError("Reminder days must be unique.")
    return tuple(sorted(days, reverse=True))


def get_grace_reminder_days() -> tuple[int, ...]:
    try:
        configured = GlobalSettingsObject().settings.get(
            "business_grace_reminder_days", as_type=str
        )
    except (AttributeError, DatabaseError, TypeError, ValueError):
        configured = None
    if configured:
        try:
            return normalize_grace_reminder_days(configured)
        except ValueError:
            logger.warning(
                "Ignoring invalid business billing reminder schedule: %r",
                configured,
            )
    return DEFAULT_GRACE_REMINDER_DAYS


def get_renewal_reminder_days() -> int:
    try:
        configured = GlobalSettingsObject().settings.get(
            "business_renewal_reminder_days", as_type=int
        )
        if configured is not None and 1 <= int(configured) <= 365:
            return int(configured)
    except (AttributeError, DatabaseError, TypeError, ValueError):
        pass
    return 7


def apply_due_subscription_change(subscription_id, reference=None):
    """Apply one due scheduled plan change and return the updated subscription."""
    from .models import Subscription, SubscriptionStatus
    from .signals import subscription_downgraded

    current_time = reference or now()
    with transaction.atomic():
        subscription = (
            Subscription.objects.select_for_update().filter(pk=subscription_id).first()
        )
        if (
            not subscription
            or not subscription.pending_tier_version
            or (
                subscription.pending_change_at
                and subscription.pending_change_at > current_time
            )
        ):
            return None

        target_version = subscription.pending_tier_version
        target_is_free = (
            target_version.tier.slug.lower() == "free"
            or not target_version.prices.filter(active=True, amount__gt=0).exists()
        )
        if subscription.status != SubscriptionStatus.ACTIVE and not (
            subscription.status == SubscriptionStatus.CANCELED and target_is_free
        ):
            return None

        effective_at = subscription.pending_change_at or current_time
        subscription.tier_version = target_version
        if subscription.pending_billing_interval:
            subscription.billing_interval = subscription.pending_billing_interval
        subscription.status = SubscriptionStatus.ACTIVE
        subscription.starts_at = effective_at
        subscription.ends_at = None
        subscription.cancel_at = None
        if target_is_free:
            subscription.stripe_subscription_id = None
        subscription.pending_tier_version = None
        subscription.pending_billing_interval = None
        subscription.pending_change_at = None
        subscription.save()

        organizer = subscription.organizer
        transaction.on_commit(
            lambda: (
                invalidate_entitlement_cache(organizer=organizer),
                subscription_downgraded.send(
                    sender=Subscription,
                    instance=subscription,
                ),
            ),
            robust=True,
        )
        return subscription


def record_usage(
    organizer,
    capability,
    quantity,
    unit,
    source_type,
    source_id,
    idempotency_key,
    event=None,
    metadata=None,
):
    """
    Atomically records a usage event.
    Relies on database unique constraints for idempotency.
    Returns the created UsageRecord or None if it was already processed.
    """
    from .models import UsageRecord

    try:
        with transaction.atomic():
            record = UsageRecord.objects.create(
                organizer=organizer,
                event=event,
                capability=capability,
                quantity=quantity,
                unit=unit,
                source_type=source_type,
                source_id=source_id,
                idempotency_key=idempotency_key,
                metadata=metadata or {},
                occurred_at=now(),
            )
            return record
    except IntegrityError as exc:
        cause = getattr(exc, "__cause__", None)
        diag = getattr(cause, "diag", None) if cause else None
        constraint_name = getattr(diag, "constraint_name", None) if diag else None

        if constraint_name == "unique_usage_idempotency_per_organizer":
            logger.info(
                f"Usage record with idempotency key {idempotency_key} already exists for organizer {organizer.slug}."
            )
            return None

        # Re-raise all other integrity errors
        raise


def seed_standard_entitlements_for_version(tier_version, TierEntitlementModel=None):
    """
    Populates standard catalogue capabilities as TierEntitlement database records
    for the given tier_version if they do not already exist.
    """
    if TierEntitlementModel is None:
        from .models import TierEntitlement as TierEntitlementModel

    from .capabilities import STANDARD_CAPABILITIES, CapabilityValueType

    existing_caps = set(
        TierEntitlementModel.objects.filter(tier_version=tier_version).values_list(
            "capability", flat=True
        )
    )

    entitlements_to_create = []
    for cap in STANDARD_CAPABILITIES:
        if cap.name in existing_caps:
            continue

        raw_val = cap.default_value
        if cap.value_type == CapabilityValueType.BOOLEAN:
            str_val = "true" if raw_val else "false"
        elif raw_val is not None:
            str_val = str(raw_val)
        else:
            str_val = ""

        entitlements_to_create.append(
            TierEntitlementModel(
                tier_version=tier_version,
                capability=cap.name,
                value=str_val,
                unit=cap.unit or "",
                overage_allowed=False,
            )
        )

    if entitlements_to_create:
        try:
            TierEntitlementModel.objects.bulk_create(
                entitlements_to_create, ignore_conflicts=True
            )
        except IntegrityError:
            pass


def migrate_tier_subscribers(tier, target_version, from_version=None):
    """
    Migrates active and pending subscriptions belonging to a tier (or specific from_version)
    to target_version.
    Returns the number of subscriptions updated.
    """
    from .models import Subscription, SubscriptionStatus

    if target_version.tier_id != tier.pk:
        raise ValueError("Target version does not belong to the specified tier.")
    if from_version and from_version.tier_id != tier.pk:
        raise ValueError("From version does not belong to the specified tier.")

    qs = Subscription.objects.filter(
        tier_version__tier=tier,
        status__in=[SubscriptionStatus.ACTIVE, SubscriptionStatus.PENDING],
    ).exclude(tier_version=target_version)

    if from_version:
        qs = qs.filter(tier_version=from_version)

    count = qs.update(tier_version=target_version, updated_at=now())
    return count


def migrate_addon_assignments(addon_definition):
    """
    Synchronizes all active assignments of an AddonDefinition to match its current
    snapshot fields (capability, entitlement_value, price, currency).
    Returns the total number of assignments updated.
    """
    from .models import AddonStatus, EventAddon, OrganizerAddon

    org_count = OrganizerAddon.objects.filter(
        addon=addon_definition,
        status=AddonStatus.ACTIVE,
    ).update(
        capability=addon_definition.capability,
        entitlement_value=addon_definition.entitlement_value,
        price=addon_definition.price,
        currency=addon_definition.currency,
        updated_at=now(),
    )

    event_count = EventAddon.objects.filter(
        addon=addon_definition,
        status=AddonStatus.ACTIVE,
    ).update(
        capability=addon_definition.capability,
        entitlement_value=addon_definition.entitlement_value,
        price=addon_definition.price,
        currency=addon_definition.currency,
        updated_at=now(),
    )

    return org_count + event_count


def invalidate_entitlement_cache(organizer=None, event=None):
    """
    Invalidates any cached entitlement decisions for an organizer and/or event.
    """
    try:
        from django.core.cache import cache

        keys = []
        if organizer:
            org_id = getattr(organizer, "pk", organizer)
            keys.extend(
                [
                    f"entitlements:org:{org_id}",
                    f"business:entitlements:org:{org_id}",
                ]
            )
        if event:
            event_id = getattr(event, "pk", event)
            keys.extend(
                [
                    f"entitlements:event:{event_id}",
                    f"business:entitlements:event:{event_id}",
                ]
            )
        if keys:
            cache.delete_many(keys)
    except Exception:
        logger.debug("Failed to invalidate entitlement cache", exc_info=True)


def log_addon_lifecycle_action(instance, action: str, user=None, data=None):
    """
    Records an audit log entry on the target Organizer or Event for an add-on lifecycle change.
    """
    payload = data or {}
    payload.setdefault("addon_id", instance.addon_id)
    payload.setdefault("addon_name", instance.addon.name if instance.addon else "")
    payload.setdefault("status", instance.status)

    target = getattr(instance, "event", None) or getattr(instance, "organizer", None)
    if target and hasattr(target, "log_action"):
        try:
            target.log_action(
                f"eventyay_business.addon.{action}",
                user=user,
                data=payload,
            )
        except Exception:
            logger.debug(
                "Failed to create LogEntry for %s on %s", action, target, exc_info=True
            )


def get_grace_period_days(subscription=None) -> int:
    """
    Returns the configured grace period in days for past-due subscriptions.
    Hierarchy:
    1. subscription.configuration_snapshot["grace_period_days"]
    2. subscription.tier_version.configuration_snapshot["grace_period_days"]
    3. settings.EVENTYAY_BUSINESS_GRACE_PERIOD_DAYS
    4. GlobalSettingsObject().settings.get("business_grace_period_days")
    5. Default fallback: 7 days
    """
    if subscription:
        sub_snapshot = getattr(subscription, "configuration_snapshot", None)
        if isinstance(sub_snapshot, dict) and "grace_period_days" in sub_snapshot:
            try:
                return int(sub_snapshot["grace_period_days"])
            except (ValueError, TypeError):
                pass

        tier_ver = getattr(subscription, "tier_version", None)
        ver_snapshot = (
            getattr(tier_ver, "configuration_snapshot", None) if tier_ver else None
        )
        if isinstance(ver_snapshot, dict) and "grace_period_days" in ver_snapshot:
            try:
                return int(ver_snapshot["grace_period_days"])
            except (ValueError, TypeError):
                pass

    val = getattr(settings, "EVENTYAY_BUSINESS_GRACE_PERIOD_DAYS", None)
    if val is not None:
        try:
            return int(val)
        except (ValueError, TypeError):
            pass

    try:
        gs = GlobalSettingsObject()
        gs_val = gs.settings.get("business_grace_period_days", as_type=int)
        if gs_val is not None:
            return int(gs_val)
    except Exception:
        pass

    return 7


def get_event_country(event=None, order=None):
    """
    Extract the 2-letter uppercase country code from an event or order.
    """
    if order:
        try:
            addr = getattr(order, "invoice_address", None)
            if addr is not None:
                country = getattr(addr, "country", None)
                if country is not None:
                    c_str = str(country).strip().upper()
                    if len(c_str) == 2 and c_str.isalpha():
                        return c_str
        except (AttributeError, ObjectDoesNotExist):
            pass
    if event and hasattr(event, "settings"):
        country = event.settings.get(
            "invoice_address_from_country"
        ) or event.settings.get("region")
        if country:
            c_str = str(country).strip().upper()
            if len(c_str) == 2 and c_str.isalpha():
                return c_str
    return None


def resolve_fee_settings(
    event=None, order=None, country=None, currency=None, tier_version=None
):
    """
    Resolves the applicable fee percentage and maximum fee limit.

    Hierarchy:
    1. CountryFeeSetting matching (country, currency)
    2. Tier entitlement 'commerce.platform_fee_percent' (if tier_version available)
    3. Fallback: explicit zero fee and zero maximum

    Returns:
        tuple: (service_fee_percent: Decimal, maximum_fee: Decimal, is_override: bool)
    """
    if not currency:
        if event and getattr(event, "currency", None):
            currency = event.currency
        elif (
            order
            and getattr(order, "event", None)
            and getattr(order.event, "currency", None)
        ):
            currency = order.event.currency

    if currency:
        currency = str(currency).strip().upper()

    if not country:
        country = get_event_country(event=event, order=order)

    # 1. Check CountryFeeSetting
    if country and currency:
        setting = CountryFeeSetting.objects.filter(
            country=country, currency=currency
        ).first()
        if setting:
            return (setting.service_fee_percent, setting.maximum_fee, True)

    # 2. Check Tier Entitlement if tier_version provided
    fee_percent = None
    if tier_version:
        ent = tier_version.entitlements.filter(
            capability="commerce.platform_fee_percent"
        ).first()
        if ent:
            fee_percent = ent.get_typed_value()

    # 3. Fallback: No fee
    max_fee = Decimal("0.00")

    return (fee_percent or Decimal("0.00"), max_fee, False)


FREE_TIER_SLUG = "free"


def get_free_tier_version(create=True):
    """Return the latest published Free tier version.

    With ``create=False`` nothing is written and None is returned if it is missing.
    """
    from .models import Tier, TierStatus, TierVersion

    if not create:
        return (
            TierVersion.objects.filter(
                tier__slug=FREE_TIER_SLUG, published_at__isnull=False
            )
            .select_related("tier")
            .order_by("-version")
            .first()
        )

    free_tier, _created = Tier.objects.get_or_create(
        slug=FREE_TIER_SLUG,
        defaults={
            "name": "Free",
            "description": "Default free tier",
            "is_public": True,
            "status": TierStatus.PUBLISHED,
        },
    )
    version = (
        free_tier.versions.filter(published_at__isnull=False)
        .order_by("-version")
        .first()
    )
    if not version:
        version, _created = TierVersion.objects.get_or_create(
            tier=free_tier, version=1, defaults={"published_at": now()}
        )
        if version.published_at is None:
            version.published_at = now()
            version.save(update_fields=["published_at"])
    if not version.entitlements.exists():
        seed_standard_entitlements_for_version(version)
    return version


def is_free_subscription(subscription) -> bool:
    tier_version = getattr(subscription, "tier_version", None)
    return bool(
        tier_version and getattr(tier_version.tier, "slug", "") == FREE_TIER_SLUG
    )


def _subscription_is_effective(subscription, at) -> bool:
    from .models import SubscriptionStatus

    if subscription.starts_at and subscription.starts_at > at:
        return False
    if subscription.status == SubscriptionStatus.PAST_DUE:
        return subscription.is_in_grace_period(reference=at)
    if subscription.status != SubscriptionStatus.ACTIVE:
        return False
    return subscription.ends_at is None or subscription.ends_at >= at


def find_effective_subscription(organizer, at=None):
    """Return the paid, promotional, admin-assigned or Free subscription in force, or None."""
    from .models import Subscription, SubscriptionStatus

    at = at or now()
    candidates = (
        Subscription.objects.filter(
            organizer=organizer,
            status__in=[SubscriptionStatus.ACTIVE, SubscriptionStatus.PAST_DUE],
            starts_at__lte=at,
        )
        .select_related("tier_version__tier", "pending_tier_version__tier")
        .order_by("-starts_at", "-id")
    )
    effective = [sub for sub in candidates if _subscription_is_effective(sub, at)]
    effective.sort(key=lambda sub: is_free_subscription(sub))
    return effective[0] if effective else None


def ensure_free_subscription(organizer):
    """Put an organizer without a subscription in force onto the Free plan.

    At most one active or pending subscription may exist per organizer, so a lapsed
    one is converted in place instead of adding a second row. Never creates charges.
    Returns None only when a plan scheduled for the future holds the only slot.
    """
    from eventyay.base.models import Organizer

    from .models import Subscription, SubscriptionStatus

    with transaction.atomic():
        # Serialises concurrent healing, including when no subscription row exists yet.
        Organizer.objects.select_for_update().filter(pk=organizer.pk).first()
        current_time = now()
        locked = list(
            Subscription.objects.select_for_update()
            .filter(
                organizer=organizer,
                status__in=[
                    SubscriptionStatus.ACTIVE,
                    SubscriptionStatus.PENDING,
                    SubscriptionStatus.PAST_DUE,
                ],
            )
            .select_related("tier_version__tier")
        )

        # Past-due rows whose grace period ended no longer hold a plan. Detach them
        # from Stripe so a late webhook cannot reactivate them next to a Free row.
        for sub in locked:
            if sub.status == SubscriptionStatus.PAST_DUE and not (
                _subscription_is_effective(sub, current_time)
            ):
                sub.status = SubscriptionStatus.EXPIRED
                sub.stripe_subscription_id = None
                sub.save()
        locked = [s for s in locked if s.status != SubscriptionStatus.EXPIRED]

        effective = [s for s in locked if _subscription_is_effective(s, current_time)]
        if effective:
            effective.sort(key=is_free_subscription)
            return effective[0]

        if any(
            s.status == SubscriptionStatus.PENDING and s.starts_at > current_time
            for s in locked
        ):
            # A plan scheduled to start later holds the single active/pending slot.
            return None

        free_version = get_free_tier_version()
        reusable = next(
            (
                s
                for s in locked
                if s.status in (SubscriptionStatus.ACTIVE, SubscriptionStatus.PENDING)
            ),
            None,
        )
        if reusable:
            reusable.tier_version = free_version
            reusable.status = SubscriptionStatus.ACTIVE
            reusable.starts_at = min(reusable.starts_at, current_time)
            reusable.ends_at = None
            reusable.cancel_at = None
            reusable.stripe_subscription_id = None
            reusable.past_due_since = None
            reusable.pending_tier_version = None
            reusable.pending_billing_interval = None
            reusable.pending_change_at = None
            reusable.save()
            sub = reusable
        else:
            sub = Subscription.objects.create(
                organizer=organizer,
                tier_version=free_version,
                status=SubscriptionStatus.ACTIVE,
                starts_at=current_time,
            )
        transaction.on_commit(
            lambda: invalidate_entitlement_cache(organizer=organizer), robust=True
        )
        return sub


def get_effective_subscription(organizer, at=None, ensure=True):
    """Single source of truth for an organizer's current plan.

    With ``ensure`` an organizer is never left without a plan: the Free plan is
    assigned when nothing else is in force. Pass ``ensure=False`` for historical
    lookups, which never write.
    """
    sub = find_effective_subscription(organizer, at=at)
    if sub or not ensure:
        return sub
    return ensure_free_subscription(organizer)
