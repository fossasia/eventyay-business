"""Public pricing page listing the published tiers and add-ons."""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from django.db import models
from django.db.models import Prefetch
from django.http import Http404, HttpRequest, HttpResponse
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.generic import TemplateView
from eventyay.base.models.global_plugin_config import GlobalPluginConfig
from eventyay.base.models.page import Page
from eventyay.base.settings import GlobalSettingsObject
from eventyay.common.permissions import is_admin_mode_active
from eventyay.eventyay_common.navigation import get_global_navigation

from .capabilities import CapabilityValueType, default_registry
from .models import (
    AddonDefinition,
    BillingInterval,
    Tier,
    TierEntitlement,
    TierPrice,
    TierStatus,
    TierVersion,
)

PRICING_PAGE_VISIBILITY_SETTING = "business_pricing_page_visibility"
PRICING_SETTING_PREFIX = "business_pricing_"
# Sections of the pricing page administrators can switch on and off, with defaults.
PRICING_PAGE_SWITCHES = {
    "business_pricing_show_tiers": True,
    "business_pricing_show_features": True,
    "business_pricing_show_developer_features": True,
    "business_pricing_show_addons": True,
    "business_pricing_show_signup_button": True,
}
# Texts administrators can edit; when blank the page shows its translated default.
PRICING_PAGE_TEXTS = (
    "business_pricing_title",
    "business_pricing_intro",
    "business_pricing_signup_label",
    "business_pricing_signup_url",
    "business_pricing_footer_note",
)


PLAN_QUANTITY_DISPLAY_SETTING = "business_pricing_quantity_display"
PRICING_CATEGORY_ORDER_SETTING = "business_pricing_category_order"
PLAN_COMPARISON_SWITCHES = {
    "business_pricing_compare_plans": True,
    "business_pricing_show_feature_descriptions": False,
}


class PlanQuantityDisplay(models.TextChoices):
    EXACT = "exact", _("Exact allowances")
    RELATIVE = "relative", _("Multipliers where available")
    BOTH = "both", _("Exact allowances and multipliers")


class PricingPageVisibility(models.TextChoices):
    EVERYONE = "everyone", _("Everyone")
    SIGNED_IN = "signed_in", _("Signed-in users")
    ADMINS = "admins", _("Platform administrators only")


def pricing_page_visibility() -> str:
    visibility = GlobalSettingsObject().settings.get(
        PRICING_PAGE_VISIBILITY_SETTING,
        as_type=str,
        default=PricingPageVisibility.ADMINS,
    )
    if visibility not in PricingPageVisibility.values:
        return PricingPageVisibility.ADMINS
    return visibility


def plan_quantity_display() -> str:
    value = GlobalSettingsObject().settings.get(
        PLAN_QUANTITY_DISPLAY_SETTING, as_type=str
    )
    return value if value in PlanQuantityDisplay.values else PlanQuantityDisplay.EXACT


def plan_comparison_settings() -> dict[str, bool | str]:
    settings = GlobalSettingsObject().settings
    return {
        **{
            key.removeprefix(PRICING_SETTING_PREFIX): settings.get(
                key, as_type=bool, default=default
            )
            for key, default in PLAN_COMPARISON_SWITCHES.items()
        },
        "quantity_display": plan_quantity_display(),
    }


def pricing_page_settings() -> dict[str, bool | str]:
    """Return the pricing page switches and texts, keyed without the setting prefix."""
    global_settings = GlobalSettingsObject().settings
    values = {
        key: global_settings.get(key, as_type=bool, default=default)
        for key, default in PRICING_PAGE_SWITCHES.items()
    }
    values.update(
        {
            key: (global_settings.get(key, as_type=str, default="") or "").strip()
            for key in PRICING_PAGE_TEXTS
        }
    )
    return {
        key.removeprefix(PRICING_SETTING_PREFIX): value for key, value in values.items()
    }


@dataclass(frozen=True)
class PlanFeature:
    entitlement: TierEntitlement
    value: str = ""
    multiplier: Decimal | None = None
    exception: bool = False


def feature_comparison_key(entitlement: TierEntitlement) -> tuple:
    if entitlement.is_boolean:
        return ("boolean", "", ""), entitlement.is_enabled
    try:
        value = entitlement.get_typed_value()
    except (ValueError, InvalidOperation):
        value = entitlement.value
    if isinstance(value, Decimal) and not value.is_finite():
        value = entitlement.value
    capability = entitlement.capability_def
    unit = (entitlement.unit or (capability.unit if capability else "")).strip()
    currency = entitlement.currency or ""
    if entitlement.capability == "registration.free_overage_price" and not currency:
        currency = "EUR"
    return ("value", unit, currency), value


def _numeric_entitlement_diff(
    ent: TierEntitlement,
    earlier: TierEntitlement | None,
    quantity_display: str,
) -> tuple[Decimal | None, bool]:
    signature, value = feature_comparison_key(ent)
    earlier_signature, earlier_value = (
        feature_comparison_key(earlier) if earlier else (None, None)
    )
    multiplier = None
    exception = False
    if earlier:
        comparable = (
            signature == earlier_signature
            and isinstance(value, (int, Decimal))
            and isinstance(earlier_value, (int, Decimal))
        )
        capability = ent.capability_def
        if (
            comparable
            and capability
            and capability.value_type == CapabilityValueType.INTEGER
        ):
            exception = value < earlier_value
            if quantity_display != PlanQuantityDisplay.EXACT and earlier_value > 0:
                ratio = Decimal(value) / earlier_value
                if ratio >= Decimal("0.01") and ratio != 1:
                    multiplier = ratio
        elif comparable and ent.capability in (
            "commerce.platform_fee_percent",
            "registration.free_overage_price",
        ):
            exception = value > earlier_value
        else:
            exception = True
    return multiplier, exception


def compare_plan_features(
    entitlements: list[TierEntitlement],
    previous_entitlements: list[TierEntitlement],
    quantity_display: str,
) -> list[PlanFeature]:
    previous = {ent.capability: ent for ent in previous_entitlements}
    features = []
    for ent in entitlements:
        earlier = previous.pop(ent.capability, None)
        signature, value = feature_comparison_key(ent)
        earlier_signature, earlier_value = (
            feature_comparison_key(earlier) if earlier else (None, None)
        )
        if (signature, value) == (earlier_signature, earlier_value):
            continue
        if ent.is_boolean:
            if ent.is_enabled:
                features.append(PlanFeature(ent))
            elif earlier and earlier.is_enabled:
                features.append(PlanFeature(ent, _("Not included"), exception=True))
            continue

        multiplier, exception = _numeric_entitlement_diff(
            ent, earlier, quantity_display
        )
        value_label = ent.formatted_display_value
        if multiplier is not None and quantity_display == PlanQuantityDisplay.RELATIVE:
            value_label = ""
        features.append(PlanFeature(ent, value_label, multiplier, exception))

    # An omitted setting can fall back to a platform default. Avoid promising inheritance.
    features.extend(
        PlanFeature(ent, _("Standard settings apply"), exception=True)
        for ent in previous.values()
        if not ent.is_boolean or ent.is_enabled
    )
    return features


def public_tier_offers(comparison: dict) -> list[dict]:
    """Return latest published versions in platform order, with card features."""
    versions = TierVersion.objects.filter(published_at__isnull=False).order_by(
        "-version"
    )[:1]
    prices = TierPrice.objects.filter(active=True).order_by(
        "billing_interval", "amount", "id"
    )
    tiers = (
        Tier.objects.filter(status=TierStatus.PUBLISHED, is_public=True)
        .order_by("display_order", "id")
        .prefetch_related(
            Prefetch(
                "versions",
                queryset=versions.prefetch_related(
                    Prefetch("prices", queryset=prices), "entitlements"
                ),
                to_attr="published_versions",
            )
        )
    )
    offers = []
    previous_tier = None
    previous_entitlements = []
    for tier in tiers:
        if not tier.published_versions:
            continue
        version = tier.published_versions[0]
        entitlements = [
            ent
            for ent in version.entitlements.all()
            if comparison["show_developer_features"]
            or ent.capability_audience != "developer"
        ]
        features = compare_plan_features(
            entitlements,
            previous_entitlements,
            comparison["quantity_display"],
        )
        offers.append(
            {
                "tier": tier,
                "version": version,
                "prices": list(version.prices.all()),
                "organizer_features": [
                    row
                    for row in features
                    if row.entitlement.capability_audience != "developer"
                ],
                "developer_features": [
                    row
                    for row in features
                    if row.entitlement.capability_audience == "developer"
                ],
                "previous_tier": previous_tier,
                "has_exceptions": any(row.exception for row in features),
            }
        )
        if comparison["compare_plans"]:
            previous_tier = tier
            previous_entitlements = entitlements
    return offers


CATEGORY_ICONS = {
    "Video": "fa-video-camera",
    "Email": "fa-envelope-o",
    "Organisation": "fa-users",
    "Developer & API": "fa-code",
    "Commerce": "fa-credit-card",
    "Registration": "fa-ticket",
    "Support": "fa-life-ring",
}


def default_pricing_categories() -> list[str]:
    categories: list[str] = []
    for cap in default_registry.all():
        if cap.category not in categories:
            categories.append(cap.category)
    return categories


def pricing_category_order() -> list[str]:
    defaults = default_pricing_categories()
    raw = (
        GlobalSettingsObject().settings.get(
            PRICING_CATEGORY_ORDER_SETTING, as_type=str, default=""
        )
        or ""
    )
    saved = [item.strip() for item in raw.split(",") if item.strip()]
    if not saved:
        return defaults
    ordered = [cat for cat in saved if cat in defaults]
    for cat in defaults:
        if cat not in ordered:
            ordered.append(cat)
    return ordered


def pricing_category_items() -> list[dict[str, str]]:
    return [
        {"name": category, "icon": CATEGORY_ICONS.get(category, "fa-sliders")}
        for category in pricing_category_order()
    ]


def build_plan_comparison_matrix(offers: list[dict], comparison: dict) -> list[dict]:
    """Build category-grouped feature comparison rows across all offered tiers."""
    if not offers:
        return []

    show_dev = comparison.get("show_developer_features", True)
    quantity_display = comparison.get("quantity_display", PlanQuantityDisplay.EXACT)

    tier_entitlements = []
    seen_caps: dict[str, TierEntitlement] = {}
    for offer in offers:
        by_cap = {}
        for ent in offer["version"].entitlements.all():
            if not show_dev and ent.capability_audience == "developer":
                continue
            by_cap[ent.capability] = ent
            seen_caps.setdefault(ent.capability, ent)
        tier_entitlements.append(by_cap)

    if not seen_caps:
        return []

    ordered_caps: list[str] = [
        cap.name for cap in default_registry.all() if cap.name in seen_caps
    ]
    extra_caps = sorted(
        (name for name in seen_caps if name not in ordered_caps),
        key=lambda name: (
            (
                seen_caps[name].capability_def.category
                if seen_caps[name].capability_def
                else "General"
            ),
            str(seen_caps[name].capability_label),
            name,
        ),
    )
    ordered_caps.extend(extra_caps)

    categories: dict[str, list[dict]] = {}
    for cap_name in ordered_caps:
        sample = seen_caps[cap_name]
        cap_def = sample.capability_def
        category = cap_def.category if cap_def else _("General")
        cells = []
        for idx, offer in enumerate(offers):
            ent = tier_entitlements[idx].get(cap_name)
            earlier = tier_entitlements[idx - 1].get(cap_name) if idx > 0 else None
            prev_name = offers[idx - 1]["tier"].name if idx > 0 else None
            if ent is None:
                cells.append(
                    {
                        "kind": "excluded",
                        "value": "",
                        "multiplier": None,
                        "previous_tier_name": prev_name,
                        "exception": False,
                    }
                )
            elif ent.is_boolean:
                cells.append(
                    {
                        "kind": "included" if ent.is_enabled else "excluded",
                        "value": "",
                        "multiplier": None,
                        "previous_tier_name": prev_name,
                        "exception": False,
                    }
                )
            else:
                multiplier, exception = _numeric_entitlement_diff(
                    ent, earlier, quantity_display
                )
                value_label = ent.formatted_display_value
                if (
                    multiplier is not None
                    and quantity_display == PlanQuantityDisplay.RELATIVE
                ):
                    value_label = ""
                cells.append(
                    {
                        "kind": "value",
                        "value": value_label,
                        "multiplier": multiplier,
                        "previous_tier_name": prev_name,
                        "exception": exception,
                    }
                )

        categories.setdefault(category, []).append(
            {
                "capability": cap_name,
                "label": sample.capability_label,
                "description": sample.capability_description,
                "cells": cells,
            }
        )

    saved_order = pricing_category_order()
    order_index = {name: idx for idx, name in enumerate(saved_order)}
    ordered_categories = sorted(
        categories.items(),
        key=lambda item: (order_index.get(item[0], len(saved_order)), item[0]),
    )

    return [
        {
            "name": category,
            "icon": CATEGORY_ICONS.get(category, "fa-sliders"),
            "rows": rows,
        }
        for category, rows in ordered_categories
    ]


def offer_billing_intervals(offers: list[dict]) -> list[tuple[str, str]]:
    available = {
        price.billing_interval
        for offer in offers
        for price in offer["prices"]
        if price.amount > 0
    }
    return [
        (value, label) for value, label in BillingInterval.choices if value in available
    ]


def is_platform_admin(request: HttpRequest) -> bool:
    user = request.user
    return user.is_authenticated and (user.is_staff or user.is_administrator)


def can_view_pricing_page(request: HttpRequest) -> bool:
    """Platform administrators can always view the page, to review it before release."""
    visibility = pricing_page_visibility()
    if visibility == PricingPageVisibility.EVERYONE or is_platform_admin(request):
        return True
    return (
        visibility == PricingPageVisibility.SIGNED_IN and request.user.is_authenticated
    )


def plan_purchase_links(request: HttpRequest) -> list[dict]:
    """Return the plan upgrade pages of the organizers the signed-in user can buy for."""
    if not request.user.is_authenticated:
        return []
    # Without the request, admin mode does not widen this to every organizer.
    organizers = request.user.get_organizers_with_permission(
        "can_change_organizer_settings"
    ).order_by("name")
    return [
        {
            "organizer": organizer,
            "url": reverse(
                "plugins:eventyay_business:organizer.plan.upgrade",
                kwargs={"organizer": organizer.slug},
            ),
        }
        for organizer in organizers
    ]


class BusinessPricingView(TemplateView):
    template_name = "eventyay_business/pricing/pricing.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        page = pricing_page_settings()
        context["page"] = page
        comparison = plan_comparison_settings()
        comparison["show_developer_features"] = page["show_developer_features"]
        tier_list = public_tier_offers(comparison) if page["show_tiers"] else []
        for item in tier_list:
            item["paid_prices"] = [
                price for price in item["prices"] if price.amount > 0
            ]
        context["comparison"] = comparison
        context["tier_list"] = tier_list
        context["comparison_matrix"] = (
            build_plan_comparison_matrix(tier_list, comparison)
            if page["show_features"]
            else []
        )
        intervals = offer_billing_intervals(tier_list)
        context["billing_intervals"] = intervals
        context["default_billing_interval"] = intervals[0][0] if intervals else None
        context["addons"] = (
            AddonDefinition.objects.filter(active=True, public=True).order_by(
                "assignment_scope", "name"
            )
            if page["show_addons"]
            else []
        )
        context["visibility"] = pricing_page_visibility()
        # Only in admin mode, so administrators browsing normally see the page as
        # other signed-in users do.
        context["show_visibility_notice"] = context[
            "visibility"
        ] != PricingPageVisibility.EVERYONE and is_admin_mode_active(self.request)
        context["purchase_links"] = plan_purchase_links(self.request)
        # Same page chrome as core's system pages.
        context["staff_session"] = is_admin_mode_active(self.request)
        context["nav_items"] = (
            get_global_navigation(self.request)
            if self.request.user.is_authenticated
            else []
        )
        context["show_link_in_header_for_all_pages"] = Page.objects.filter(
            link_in_system=True, link_in_header=True
        )
        context["show_link_in_footer_for_all_pages"] = Page.objects.filter(
            link_in_system=True, link_in_footer=True
        )
        return context


class PricingPageView(View):
    """Serve /pricing/ to the audience chosen in Business settings.

    Visitors outside that audience get a 404, as does everyone while the plugin is
    globally disabled.
    """

    def dispatch(self, request, *args, **kwargs) -> HttpResponse:
        plugin_enabled = __package__ not in GlobalPluginConfig.get_disabled_modules()
        if plugin_enabled and can_view_pricing_page(request):
            return BusinessPricingView.as_view()(request, *args, **kwargs)
        raise Http404()
