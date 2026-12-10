import pytest
from datetime import timedelta
from django.test import override_settings
from django.urls import reverse
from django.utils.timezone import now

from eventyay_business.models import Subscription, SubscriptionStatus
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


def test_free_organizer_sees_free_plan_message(client, lifecycle_data):
    organizer, *_rest, user = lifecycle_data
    content = _get(client, user, organizer, "organizer.plan")
    assert "Current plan:" in content
    assert "You are currently using the Free plan." in content
    assert "without an assigned plan" not in content
    assert "Cancel Subscription" not in content


def test_organizer_without_subscription_row_still_shows_free(client, lifecycle_data):
    organizer, *_rest, user = lifecycle_data
    Subscription.objects.filter(organizer=organizer).delete()
    content = _get(client, user, organizer, "organizer.plan")
    assert "without an assigned plan" not in content
    assert "You are currently using the Free plan." in content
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


def test_assigned_plan_shows_validity_date(client, lifecycle_data):
    organizer, _ft, _fv, _fp, _pt, pro_version, _pp, user = lifecycle_data
    Subscription.objects.filter(organizer=organizer).update(
        tier_version=pro_version, ends_at=now() + timedelta(days=20)
    )
    content = _get(client, user, organizer, "organizer.plan")
    assert "Assigned by Eventyay" in content
    assert "Valid until:" in content
    assert "Cancel Subscription" in content


def test_expired_assigned_plan_falls_back_to_free_on_page(client, lifecycle_data):
    organizer, _ft, _fv, _fp, _pt, pro_version, _pp, user = lifecycle_data
    Subscription.objects.filter(organizer=organizer).update(
        tier_version=pro_version,
        starts_at=now() - timedelta(days=40),
        ends_at=now() - timedelta(days=1),
    )
    content = _get(client, user, organizer, "organizer.plan")
    assert "You are currently using the Free plan." in content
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
