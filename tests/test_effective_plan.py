import pytest
from datetime import timedelta
from django.utils.timezone import now
from django_scopes import scopes_disabled
from eventyay.base.models import Organizer

from eventyay_business.models import (
    BusinessInvoice,
    Subscription,
    SubscriptionStatus,
    Tier,
    TierStatus,
    TierVersion,
)
from eventyay_business.services import (
    ensure_free_subscription,
    find_effective_subscription,
    get_effective_subscription,
    is_free_subscription,
)
from eventyay_business.tasks import manage_subscription_lifecycles

pytestmark = pytest.mark.django_db


@pytest.fixture
def paid_version():
    tier = Tier.objects.create(
        name="Pro",
        slug="pro",
        status=TierStatus.PUBLISHED,
        is_public=True,
        display_order=1,
    )
    return TierVersion.objects.create(tier=tier, version=1, published_at=now())


@pytest.fixture
def organizer():
    return Organizer.objects.create(name="Plan Org", slug="plan-org")


def _subs(organizer):
    return Subscription.objects.filter(organizer=organizer)


def test_new_organizer_gets_free_without_invoice_or_stripe_ids(organizer):
    sub = get_effective_subscription(organizer)
    assert is_free_subscription(sub)
    assert sub.status == SubscriptionStatus.ACTIVE
    assert sub.stripe_subscription_id in (None, "")
    assert not BusinessInvoice.objects.filter(organizer=organizer).exists()
    assert _subs(organizer).count() == 1


def test_ensure_free_is_idempotent(organizer):
    ensure_free_subscription(organizer)
    ensure_free_subscription(organizer)
    assert _subs(organizer).count() == 1


def test_missing_subscription_is_healed_to_free(organizer):
    _subs(organizer).delete()
    assert find_effective_subscription(organizer) is None
    sub = get_effective_subscription(organizer)
    assert is_free_subscription(sub)
    assert _subs(organizer).count() == 1


def test_ensure_false_never_writes(organizer):
    _subs(organizer).delete()
    assert get_effective_subscription(organizer, ensure=False) is None
    assert not _subs(organizer).exists()


def test_active_paid_plan_is_preserved(organizer, paid_version):
    _subs(organizer).update(
        tier_version=paid_version, ends_at=now() + timedelta(days=10)
    )
    sub = get_effective_subscription(organizer)
    assert sub.tier_version == paid_version
    assert _subs(organizer).count() == 1


def test_expired_promotional_plan_returns_to_free_in_place(organizer, paid_version):
    _subs(organizer).update(
        tier_version=paid_version,
        starts_at=now() - timedelta(days=40),
        ends_at=now() - timedelta(days=1),
    )
    sub = get_effective_subscription(organizer)
    assert is_free_subscription(sub)
    assert sub.ends_at is None
    assert _subs(organizer).count() == 1


def test_promotional_plan_before_expiry_keeps_validity_date(organizer, paid_version):
    ends = now() + timedelta(days=5)
    _subs(organizer).update(tier_version=paid_version, ends_at=ends)
    sub = get_effective_subscription(organizer)
    assert sub.ends_at == ends
    assert not is_free_subscription(sub)


def test_past_due_in_grace_keeps_plan_and_after_grace_falls_back(
    organizer, paid_version
):
    _subs(organizer).update(
        tier_version=paid_version,
        status=SubscriptionStatus.PAST_DUE,
        past_due_since=now() - timedelta(days=1),
    )
    assert get_effective_subscription(organizer).tier_version == paid_version

    _subs(organizer).update(past_due_since=now() - timedelta(days=365))
    sub = get_effective_subscription(organizer)
    assert is_free_subscription(sub)
    assert _subs(organizer).filter(status=SubscriptionStatus.PAST_DUE).count() == 0
    assert _subs(organizer).filter(status=SubscriptionStatus.EXPIRED).count() == 1


def test_scheduled_future_plan_is_not_overwritten(organizer, paid_version):
    _subs(organizer).update(
        tier_version=paid_version,
        status=SubscriptionStatus.PENDING,
        starts_at=now() + timedelta(days=3),
    )
    assert ensure_free_subscription(organizer) is None
    assert _subs(organizer).get().status == SubscriptionStatus.PENDING


def test_lifecycle_task_returns_lapsed_organizers_to_free(organizer, paid_version):
    _subs(organizer).update(
        tier_version=paid_version,
        starts_at=now() - timedelta(days=40),
        ends_at=now() - timedelta(days=1),
    )
    with scopes_disabled():
        result = manage_subscription_lifecycles()
    assert result["free_assigned"] == 1
    assert is_free_subscription(_subs(organizer).get())


def test_lapsed_stripe_plan_is_detached_from_stripe_when_converted(
    organizer, paid_version
):
    _subs(organizer).update(
        tier_version=paid_version,
        starts_at=now() - timedelta(days=40),
        ends_at=now() - timedelta(days=1),
        stripe_subscription_id="sub_lapsed",
        past_due_since=None,
    )
    sub = get_effective_subscription(organizer)
    assert is_free_subscription(sub)
    assert not sub.stripe_subscription_id


def test_expired_past_due_row_is_detached_so_it_cannot_be_reactivated(
    organizer, paid_version
):
    _subs(organizer).update(
        tier_version=paid_version,
        status=SubscriptionStatus.PAST_DUE,
        past_due_since=now() - timedelta(days=365),
        stripe_subscription_id="sub_past_due",
    )
    ensure_free_subscription(organizer)
    expired = _subs(organizer).get(status=SubscriptionStatus.EXPIRED)
    assert not expired.stripe_subscription_id
    assert _subs(organizer).filter(status=SubscriptionStatus.ACTIVE).count() == 1


def test_in_grace_past_due_wins_over_free_sibling(organizer, paid_version):
    free = _subs(organizer).get()
    Subscription.objects.create(
        organizer=organizer,
        tier_version=paid_version,
        status=SubscriptionStatus.PAST_DUE,
        starts_at=now() - timedelta(days=30),
        past_due_since=now() - timedelta(days=1),
    )
    assert free.status == SubscriptionStatus.ACTIVE
    assert ensure_free_subscription(organizer).tier_version == paid_version
