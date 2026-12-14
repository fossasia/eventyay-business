# flake8: noqa: F811
import pytest
from datetime import timedelta
from django.test import override_settings
from django.urls import reverse
from django.utils.timezone import now
from eventyay.base.settings import GlobalSettingsObject

from eventyay_business.models import (
    Subscription,
    SubscriptionStatus,
    TierEntitlement,
)
from eventyay_business.pricing import PLAN_QUANTITY_DISPLAY_SETTING, PlanQuantityDisplay
from tests.test_subscription_lifecycle import lifecycle_data  # noqa: F401

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("settings_site_url"),
]


@pytest.fixture
def settings_site_url():
    with override_settings(SITE_URL="https://testserver"):
        yield


def _get(client, user, organizer, name):
    client.force_login(user)
    url = reverse(
        f"plugins:eventyay_business:{name}", kwargs={"organizer": organizer.slug}
    )
    response = client.get(url)
    assert response.status_code == 200
    return response.content.decode("utf-8")


def test_free_organizer_sees_current_plan_and_billing_actions(client, lifecycle_data):
    organizer, *_rest, user = lifecycle_data
    content = _get(client, user, organizer, "organizer.plan")
    assert 'id="current-plan-name">Free</h2>' in content
    assert "plan_pricing.css" in content
    assert "plan_usage.css" in content
    assert '<details class="plan-usage-section" open>' in content
    summary = content.split('aria-labelledby="current-plan-name"', 1)[1].split(
        "</section>", 1
    )[0]
    header, actions = summary.split("</header>", 1)
    assert "Upgrade plan" in header
    assert "Invoices" in actions
    assert "Current charges" in actions
    for view, label in (
        ("organizer.plan.upgrade", "Upgrade plan"),
        ("organizer.invoices", "Invoices"),
        ("organizer.current_charges", "Current charges"),
    ):
        url = reverse(
            f"plugins:eventyay_business:{view}", kwargs={"organizer": organizer.slug}
        )
        assert f'href="{url}"' in content
        assert label in content
    assert "without an assigned plan" not in content
    assert "Cancel Subscription" not in content


def test_organizer_without_subscription_row_still_shows_free(client, lifecycle_data):
    organizer, *_rest, user = lifecycle_data
    Subscription.objects.filter(organizer=organizer).delete()
    content = _get(client, user, organizer, "organizer.plan")
    assert "without an assigned plan" not in content
    assert 'id="current-plan-name">Free</h2>' in content
    assert Subscription.objects.filter(organizer=organizer).count() == 1


def test_free_organizer_is_not_offered_downgrade_to_free(client, lifecycle_data):
    organizer, *_rest, user = lifecycle_data
    content = _get(client, user, organizer, "organizer.plan.upgrade")
    assert "Downgrade to Free" not in content
    assert "Downgrade" not in content
    assert "Current plan" in content
    assert "Upgrade" in content


def test_paid_organizer_is_offered_downgrade_to_free(client, lifecycle_data):
    organizer, _ft, _fv, _fp, _pt, pro_version, _pp, user = lifecycle_data
    Subscription.objects.filter(organizer=organizer).update(
        tier_version=pro_version, stripe_subscription_id="sub_x"
    )
    content = _get(client, user, organizer, "organizer.plan.upgrade")
    assert "Downgrade to Free" in content
    assert "Current plan" in content
    assert 'id="downgradePlanModal"' in content
    assert 'data-target="#downgradePlanModal"' in content


def test_assigned_plan_shows_validity_date(client, lifecycle_data):
    organizer, _ft, _fv, _fp, _pt, pro_version, _pp, user = lifecycle_data
    Subscription.objects.filter(organizer=organizer).update(
        tier_version=pro_version, ends_at=now() + timedelta(days=20)
    )
    content = _get(client, user, organizer, "organizer.plan")
    assert 'id="current-plan-name">Pro Tier</h2>' in content
    assert "Assigned by Eventyay" in content
    assert "Change plan" in content
    assert "Valid until:" in content
    assert 'data-target="#cancelSubscriptionModal"' in content
    assert 'id="cancelSubscriptionModal"' in content


def test_expired_assigned_plan_falls_back_to_free_on_page(client, lifecycle_data):
    organizer, _ft, _fv, _fp, _pt, pro_version, _pp, user = lifecycle_data
    Subscription.objects.filter(organizer=organizer).update(
        tier_version=pro_version,
        starts_at=now() - timedelta(days=40),
        ends_at=now() - timedelta(days=1),
    )
    content = _get(client, user, organizer, "organizer.plan")
    assert 'id="current-plan-name">Free</h2>' in content
    assert "Assigned by Eventyay" not in content


def test_selecting_free_while_on_free_is_rejected(client, lifecycle_data):
    organizer, _ft, free_version, *_rest, user = lifecycle_data
    client.force_login(user)
    response = client.post(
        reverse(
            "plugins:eventyay_business:organizer.plan.upgrade",
            kwargs={"organizer": organizer.slug},
        ),
        {"tier_version_id": free_version.id},
    )
    assert response.status_code == 302
    assert response.url.endswith(
        reverse(
            "plugins:eventyay_business:organizer.plan",
            kwargs={"organizer": organizer.slug},
        )
    )
    assert Subscription.objects.get(organizer=organizer).status == (
        SubscriptionStatus.ACTIVE
    )


def test_current_charges_shows_free_plan(client, lifecycle_data):
    organizer, *_rest, user = lifecycle_data
    content = _get(client, user, organizer, "organizer.current_charges")
    assert "No plan charge" in content
    assert "No billable plan price" not in content


def test_equal_display_order_tiers_are_not_all_downgrades(client, lifecycle_data):
    from eventyay_business.models import Tier

    organizer, _ft, _fv, _fp, pro_tier, _pv, _pp, user = lifecycle_data
    Tier.objects.filter(pk=pro_tier.pk).update(display_order=0)
    content = _get(client, user, organizer, "organizer.plan.upgrade")
    assert "Downgrade" not in content


def test_post_free_on_expired_assigned_plan_does_not_schedule_past_change(
    client, lifecycle_data
):
    organizer, _ft, free_version, _fp, _pt, pro_version, _pp, user = lifecycle_data
    Subscription.objects.filter(organizer=organizer).update(
        tier_version=pro_version,
        starts_at=now() - timedelta(days=40),
        ends_at=now() - timedelta(days=1),
    )
    client.force_login(user)
    response = client.post(
        reverse(
            "plugins:eventyay_business:organizer.plan.upgrade",
            kwargs={"organizer": organizer.slug},
        ),
        {"tier_version_id": free_version.id},
    )
    assert response.status_code == 302
    sub = Subscription.objects.get(organizer=organizer)
    assert sub.tier_version == free_version
    assert sub.pending_tier_version is None


def test_post_paid_plan_over_future_pending_row_does_not_crash(client, lifecycle_data):
    organizer, _ft, free_version, _fp, _pt, pro_version, _pp, user = lifecycle_data
    Subscription.objects.filter(organizer=organizer).update(
        tier_version=pro_version,
        status=SubscriptionStatus.PENDING,
        starts_at=now() + timedelta(days=3),
    )
    client.force_login(user)
    response = client.post(
        reverse(
            "plugins:eventyay_business:organizer.plan.upgrade",
            kwargs={"organizer": organizer.slug},
        ),
        {"tier_version_id": free_version.id},
    )
    assert response.status_code == 302
    assert Subscription.objects.filter(organizer=organizer).count() == 1


def test_current_tier_only_marks_matching_billing_interval_as_current(
    client, lifecycle_data
):
    from decimal import Decimal

    from eventyay_business.models import BillingInterval, TierPrice

    organizer, _ft, _fv, _fp, _pt, pro_version, _pp, user = lifecycle_data
    TierPrice.objects.create(
        tier_version=pro_version,
        billing_interval=BillingInterval.ANNUAL,
        currency="EUR",
        amount=Decimal("490.00"),
        active=True,
    )
    Subscription.objects.filter(organizer=organizer).update(
        tier_version=pro_version,
        billing_interval=BillingInterval.MONTHLY,
        stripe_subscription_id="sub_x",
    )
    content = _get(client, user, organizer, "organizer.plan.upgrade")
    assert "Current plan" in content
    assert "Switch to Annual" in content
    assert "Switch to Monthly" not in content


def test_organizer_cards_show_the_same_plan_comparison(client, lifecycle_data):
    organizer, free_tier, free_version, _fp, _pt, pro_version, _pp, user = (
        lifecycle_data
    )
    TierEntitlement.objects.update_or_create(
        tier_version=free_version,
        capability="organizer.full_admins",
        defaults={"value": "2"},
    )
    TierEntitlement.objects.update_or_create(
        tier_version=pro_version,
        capability="organizer.full_admins",
        defaults={"value": "6"},
    )

    content = _get(client, user, organizer, "organizer.plan.upgrade")

    assert f"Changes from {free_tier.name}" in content
    assert "2 admin seats" in content
    assert "6 admin seats" in content
    assert "plan_pricing.css" in content
    assert 'id="compare-plans"' in content
    assert "Compare plans" in content
    assert "Team Admin Seats" in content
    assert 'id="plan-quantity-display"' not in content

    GlobalSettingsObject().settings.set(
        PLAN_QUANTITY_DISPLAY_SETTING, PlanQuantityDisplay.RELATIVE
    )
    content = _get(client, user, organizer, "organizer.plan.upgrade")
    assert f"3× the allowance in {free_tier.name}" in content
    assert f"3× {free_tier.name}" in content
    assert "6 admin seats" not in content
    assert 'id="plan-quantity-display"' not in content
