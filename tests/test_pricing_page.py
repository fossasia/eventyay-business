import pytest
from decimal import Decimal
from django.test import override_settings
from django.urls import reverse
from django.utils.timezone import now
from eventyay.base.models import Organizer, Team, User
from eventyay.base.models.auth import StaffSession
from eventyay.base.models.global_plugin_config import GlobalPluginConfig
from eventyay.base.settings import GlobalSettingsObject

from eventyay_business.forms import GlobalBusinessSettingsForm
from eventyay_business.models import (
    AddonAssignmentScope,
    AddonDefinition,
    AddonPricingMode,
    BillingInterval,
    Tier,
    TierEntitlement,
    TierPrice,
    TierStatus,
    TierVersion,
)
from eventyay_business.pricing import (
    PLAN_QUANTITY_DISPLAY_SETTING,
    PRICING_PAGE_VISIBILITY_SETTING,
    PlanQuantityDisplay,
    PricingPageVisibility,
    plan_comparison_settings,
    pricing_page_settings,
    pricing_page_visibility,
)

PRICING_TEMPLATE = "eventyay_business/pricing/pricing.html"


@pytest.fixture
def pricing_url():
    return reverse("plugins:eventyay_business:pricing")


@pytest.fixture
def published_tiers(db):
    plus = Tier.objects.create(
        slug="plus", name="Plus Plan", status=TierStatus.PUBLISHED, is_public=True
    )
    version = TierVersion.objects.create(tier=plus, version=1, published_at=now())
    TierPrice.objects.create(
        tier_version=version,
        billing_interval=BillingInterval.MONTHLY,
        amount=Decimal("69.00"),
        currency="EUR",
    )
    hidden = Tier.objects.create(
        slug="internal", name="Internal Plan", status=TierStatus.PUBLISHED
    )
    TierVersion.objects.create(tier=hidden, version=1, published_at=now())
    draft = Tier.objects.create(
        slug="draft", name="Draft Plan", status=TierStatus.DRAFT, is_public=True
    )
    TierVersion.objects.create(tier=draft, version=1)
    AddonDefinition.objects.create(
        name="Exhibition Module",
        slug="exhibition-module",
        capability="plugin.exhibition",
        entitlement_value="true",
        assignment_scope=AddonAssignmentScope.EVENT,
        price=Decimal("99.00"),
        currency="EUR",
        pricing_mode=AddonPricingMode.ONE_TIME,
        active=True,
        public=True,
    )


@pytest.fixture
def admin_user_client(client, db):
    admin = User.objects.create_adminuser(
        email="pricing-admin@example.com", password="x"
    )
    client.force_login(admin)
    return client


def set_visibility(value: str):
    GlobalSettingsObject().settings.set(PRICING_PAGE_VISIBILITY_SETTING, value)


@pytest.fixture
def user_client(client, db):
    user = User.objects.create_user("organiser@example.com", "secret")
    client.force_login(user)
    client.user = user
    return client


def add_organizer(user, name, slug):
    organizer = Organizer.objects.create(name=name, slug=slug)
    team = Team.objects.create(organizer=organizer, can_change_organizer_settings=True)
    team.members.add(user)
    return organizer


def assert_account_sidebar(response):
    links = {item["url"] for item in response.context["nav_items"]}
    assert reverse("eventyay_common:orders") in links
    assert reverse("plugins:eventyay_business:settings") not in links
    assert reverse("plugins:eventyay_business:tiers.list") not in links


def used_templates(response) -> set[str]:
    return {template.name for template in response.templates}


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_public_pricing_page_lists_published_public_tiers_and_addons(
    client, published_tiers, pricing_url
):
    set_visibility(PricingPageVisibility.EVERYONE)

    response = client.get(pricing_url)

    assert response.status_code == 200
    assert PRICING_TEMPLATE in used_templates(response)
    content = response.content.decode()
    assert 'id="startpage-sidebar"' not in content
    assert "Plus Plan" in content
    assert "69.00 EUR" in content
    assert "Exhibition Module" in content
    assert "Internal Plan" not in content
    assert "Draft Plan" not in content
    assert "Only platform administrators can see this page" not in content
    assert "Get started" in content


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_public_pricing_offers_both_billing_intervals(
    client, published_tiers, pricing_url
):
    set_visibility(PricingPageVisibility.EVERYONE)
    TierPrice.objects.create(
        tier_version=TierVersion.objects.get(tier__slug="plus"),
        billing_interval=BillingInterval.ANNUAL,
        amount=Decimal("690.00"),
        currency="EUR",
    )

    content = client.get(pricing_url).content.decode()

    for interval in ("monthly", "annual"):
        assert f'data-interval-option="{interval}"' in content
        assert f'data-billing-interval="{interval}"' in content
    assert 'data-default-interval="monthly"' in content
    assert "69.00 EUR" in content
    assert "690.00 EUR" in content


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_hidden_pricing_page_is_not_found_for_visitors(
    client, published_tiers, pricing_url
):
    response = client.get(pricing_url)

    assert response.status_code == 404
    assert b"Plus Plan" not in response.content


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_admins_always_see_pricing_page(
    admin_user_client, published_tiers, pricing_url
):
    response = admin_user_client.get(pricing_url)

    assert response.status_code == 200
    assert PRICING_TEMPLATE in used_templates(response)
    assert b"Plus Plan" in response.content
    # Outside admin mode, administrators see the page as other users do.
    assert "can see this page" not in response.content.decode()
    assert_account_sidebar(response)

    session = admin_user_client.session
    session.save()
    StaffSession.objects.create(
        user=User.objects.get(email="pricing-admin@example.com"),
        session_key=session.session_key,
    )
    response = admin_user_client.get(pricing_url)
    assert_account_sidebar(response)
    content = response.content.decode()
    assert "Only platform administrators can see this page" in content

    set_visibility(PricingPageVisibility.SIGNED_IN)
    content = admin_user_client.get(pricing_url).content.decode()
    assert "Only signed-in users can see this page" in content


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_globally_disabled_plugin_hides_pricing_page(
    admin_user_client, published_tiers, pricing_url
):
    set_visibility(PricingPageVisibility.EVERYONE)
    GlobalPluginConfig.objects.create(module="eventyay_business", is_active=False)

    response = admin_user_client.get(pricing_url)

    assert response.status_code == 404


@pytest.mark.django_db
def test_settings_form_saves_pricing_page_options():
    form = GlobalBusinessSettingsForm(
        data={
            PRICING_PAGE_VISIBILITY_SETTING: PricingPageVisibility.SIGNED_IN,
            "business_pricing_title": "Plans for every event",
            "business_pricing_intro": "Simple, transparent pricing.",
            "business_pricing_show_tiers": "on",
            "business_pricing_compare_plans": "on",
            "business_pricing_show_feature_descriptions": "on",
            PLAN_QUANTITY_DISPLAY_SETTING: PlanQuantityDisplay.BOTH,
            "business_pricing_show_signup_button": "on",
            "business_pricing_signup_label": "Start free",
            "business_pricing_signup_url": "/common/",
            "business_pricing_footer_note": "Prices exclude VAT.",
        }
    )
    assert form.is_valid(), form.errors

    form.save()

    page = pricing_page_settings()
    assert pricing_page_visibility() == PricingPageVisibility.SIGNED_IN
    assert page["title"] == "Plans for every event"
    assert page["show_tiers"] is True
    assert page["show_addons"] is False
    assert page["show_features"] is False
    assert page["signup_url"] == "/common/"
    assert page["footer_note"] == "Prices exclude VAT."
    assert plan_comparison_settings() == {
        "compare_plans": True,
        "show_feature_descriptions": True,
        "quantity_display": PlanQuantityDisplay.BOTH,
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url", ["javascript:alert(1)", "//evil.example", "example.com"]
)
def test_settings_form_rejects_unsafe_signup_links(url):
    form = GlobalBusinessSettingsForm(data={"business_pricing_signup_url": url})

    assert not form.is_valid()
    assert "business_pricing_signup_url" in form.errors


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_pricing_page_uses_admin_texts_and_switches(
    client, published_tiers, pricing_url
):
    set_visibility(PricingPageVisibility.EVERYONE)
    gs = GlobalSettingsObject().settings
    gs.set("business_pricing_title", "Plans for every event")
    gs.set("business_pricing_intro", "Simple, transparent pricing.")
    gs.set("business_pricing_signup_label", "Start free")
    gs.set("business_pricing_signup_url", "/common/")
    gs.set("business_pricing_footer_note", "Prices exclude VAT.")
    gs.set("business_pricing_show_addons", False)

    content = client.get(pricing_url).content.decode()

    assert "Plans for every event" in content
    assert "Simple, transparent pricing." in content
    assert "Start free" in content
    assert 'href="/common/"' in content
    assert "Prices exclude VAT." in content
    assert "Plus Plan" in content
    assert "Exhibition Module" not in content

    gs.set("business_pricing_show_tiers", False)
    gs.set("business_pricing_show_addons", True)
    content = client.get(pricing_url).content.decode()

    assert "Plus Plan" not in content
    assert "Exhibition Module" in content


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_signed_in_visibility_shows_page_to_signed_in_users_only(
    client, user_client, published_tiers, pricing_url
):
    set_visibility(PricingPageVisibility.SIGNED_IN)

    assert user_client.get(pricing_url).status_code == 200
    user_client.logout()
    assert client.get(pricing_url).status_code == 404


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_signed_in_organiser_goes_to_plan_purchase(
    user_client, published_tiers, pricing_url
):
    set_visibility(PricingPageVisibility.SIGNED_IN)
    acme = add_organizer(user_client.user, "Acme", "acme")
    acme_upgrade = reverse(
        "plugins:eventyay_business:organizer.plan.upgrade",
        kwargs={"organizer": acme.slug},
    )

    response = user_client.get(pricing_url)
    assert_account_sidebar(response)
    content = response.content.decode()

    assert f'href="{acme_upgrade}"' in content
    assert "Choose this plan" in content
    assert "Get started" not in content

    globex = add_organizer(user_client.user, "Globex", "globex")
    content = user_client.get(pricing_url).content.decode()

    assert content.count('name="pricing-organizers"') == content.count(
        'class="plan-tier-card"'
    )
    assert 'name="pricing-organizers"' in content
    assert f'href="{acme_upgrade}"' in content
    assert (
        reverse(
            "plugins:eventyay_business:organizer.plan.upgrade",
            kwargs={"organizer": globex.slug},
        )
        in content
    )


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
@pytest.mark.parametrize(
    ("display", "exact", "relative"),
    [
        (PlanQuantityDisplay.EXACT, True, False),
        (PlanQuantityDisplay.RELATIVE, False, True),
        (PlanQuantityDisplay.BOTH, True, True),
    ],
)
def test_public_pricing_compares_successive_public_plans(
    client, pricing_url, display, exact, relative
):
    set_visibility(PricingPageVisibility.EVERYONE)
    settings = GlobalSettingsObject().settings
    settings.set("business_pricing_compare_plans", True)
    settings.set("business_pricing_show_features", True)
    settings.set(PLAN_QUANTITY_DISPLAY_SETTING, display)

    # Create the tiers out of order and include an unpublished version.
    for name, order, seats, jitsi in (
        ("Premier", 30, 4, False),
        ("Standard", 10, 2, True),
        ("Growth", 20, 8, True),
    ):
        tier = Tier.objects.create(
            slug=name.lower(),
            name=name,
            display_order=order,
            status=TierStatus.PUBLISHED,
            is_public=True,
        )
        version = TierVersion.objects.create(tier=tier, version=1, published_at=now())
        TierVersion.objects.create(tier=tier, version=2)
        TierEntitlement.objects.bulk_create(
            [
                TierEntitlement(
                    tier_version=version,
                    capability="organizer.full_admins",
                    value=str(seats),
                ),
                TierEntitlement(
                    tier_version=version,
                    capability="video.jitsi",
                    value=str(jitsi).lower(),
                ),
                TierEntitlement(
                    tier_version=version, capability="video.loungemesh", value="false"
                ),
            ]
        )

    response = client.get(pricing_url)
    assert response.status_code == 200
    content = response.content.decode()
    cards_html, matrix_html = content.split('id="compare-plans"', 1)
    assert "plan_pricing.css" in content
    assert "Everything in Standard, plus" in cards_html
    assert "Changes from Growth" in cards_html
    assert "2 admin seats" in cards_html
    assert ("8 admin seats" in cards_html) == exact
    assert ("4× the allowance in Standard" in cards_html) == relative
    assert ("0.50× the allowance in Growth" in cards_html) == relative
    assert cards_html.count("Jitsi Video Rooms") == 2
    assert "Spatial Networking Lounge" not in cards_html
    assert "line-through" not in content

    assert "Compare plans" in matrix_html
    assert "Organisation" in matrix_html
    assert "Video" in matrix_html
    assert matrix_html.index("Video") < matrix_html.index("Organisation")
    assert "Jitsi Video Rooms" in matrix_html
    assert "Spatial Networking Lounge" in matrix_html
    assert ("8 admin seats" in matrix_html) == exact
    assert ("4× Standard" in matrix_html) == relative

    settings.set("business_pricing_category_order", "Organisation,Video")
    reordered_matrix = (
        client.get(pricing_url).content.decode().split('id="compare-plans"', 1)[1]
    )
    assert reordered_matrix.index("Organisation") < reordered_matrix.index("Video")

    assert 'id="plan-quantity-display"' not in content

    settings.set("business_pricing_compare_plans", False)
    content = client.get(pricing_url).content.decode()
    assert "Everything in Standard" not in content
    assert "8 admin seats" in content

    settings.set("business_pricing_show_features", False)
    content = client.get(pricing_url).content.decode()
    assert 'id="compare-plans"' not in content
