import pytest
from django.template.loader import render_to_string

from eventyay_business.capabilities import (
    STANDARD_CAPABILITIES,
    Capability,
    CapabilityRegistry,
    CapabilityValueType,
    get_all_capabilities,
    get_capability,
    get_capability_choices,
    register_capability,
)
from eventyay_business.forms import TierEntitlementForm
from eventyay_business.models import TierEntitlement
from eventyay_business.pricing import PlanQuantityDisplay, compare_plan_features


@pytest.mark.parametrize(
    "name",
    [
        "video.jitsi.concurrent_rooms",
        "support.priority",
    ],
)
def test_beta_entitlements_are_marked_in_admin_choices_and_pricing(name):
    cap = get_capability(name)
    entitlement = TierEntitlement(
        capability=name,
        value="true" if cap.value_type == CapabilityValueType.BOOLEAN else "1",
    )

    assert "(Beta)" in entitlement.capability_label
    assert "(Beta)" in cap.to_dict()["label"]
    form = TierEntitlementForm()
    choices = {
        key: label
        for category, items in form.fields["capability"].widget.choices
        if isinstance(items, (list, tuple))
        for key, label in items
    }
    assert "(Beta)" in choices[name]
    html = render_to_string(
        "eventyay_business/pricing/_tier_features.html",
        {
            "item": {
                "organizer_features": compare_plan_features(
                    [entitlement], [], PlanQuantityDisplay.EXACT
                ),
                "developer_features": [],
            },
            "comparison": {"show_feature_descriptions": True},
        },
    )
    assert str(cap.label) in html
    assert "not yet" in str(cap.description)


@pytest.mark.parametrize(
    "name",
    [
        "email.bulk.monthly",
        "organizer.full_admins",
        "commerce.platform_fee_percent",
        "video.youtube",
        "video.jitsi",
        "video.loungemesh",
        "api.read",
        "api.write",
        "api.webhooks",
        "registration.free_allowance_per_event",
        "registration.free_overage_price",
    ],
)
def test_wired_entitlements_are_not_marked_beta(name):
    assert "Beta" not in str(get_capability(name).label)


def test_standard_capabilities_catalogue():
    """Verify all 13 standard capabilities required by Issue #6 are present in default_registry."""
    expected_capabilities = {
        "video.youtube": CapabilityValueType.BOOLEAN,
        "video.jitsi": CapabilityValueType.BOOLEAN,
        "video.jitsi.concurrent_rooms": CapabilityValueType.INTEGER,
        "video.loungemesh": CapabilityValueType.BOOLEAN,
        "email.bulk.monthly": CapabilityValueType.INTEGER,
        "organizer.full_admins": CapabilityValueType.INTEGER,
        "api.read": CapabilityValueType.BOOLEAN,
        "api.write": CapabilityValueType.BOOLEAN,
        "api.webhooks": CapabilityValueType.BOOLEAN,
        "commerce.platform_fee_percent": CapabilityValueType.DECIMAL,
        "registration.free_allowance_per_event": CapabilityValueType.INTEGER,
        "registration.free_overage_price": CapabilityValueType.MONEY,
        "support.priority": CapabilityValueType.BOOLEAN,
    }

    assert len(STANDARD_CAPABILITIES) == 13
    for name, expected_type in expected_capabilities.items():
        cap = get_capability(name)
        assert cap is not None, f"Capability {name} should be in default_registry"
        assert cap.value_type == expected_type


def test_capability_to_dict():
    cap = Capability(
        name="video.test",
        label="Test Video",
        description="A test capability",
        value_type=CapabilityValueType.INTEGER,
        category="Testing",
        unit="streams",
        default_value=5,
        metadata={"internal": True},
    )
    serialized = cap.to_dict()
    assert serialized == {
        "name": "video.test",
        "label": "Test Video",
        "description": "A test capability",
        "value_type": "integer",
        "category": "Testing",
        "unit": "streams",
        "default_value": 5,
        "metadata": {"internal": True},
    }


def test_custom_registry_operations():
    registry = CapabilityRegistry()
    cap1 = Capability(
        name="feature.alpha",
        label="Alpha",
        category="Features",
        value_type=CapabilityValueType.BOOLEAN,
    )
    cap2 = Capability(
        name="feature.beta",
        label="Beta",
        category="Features",
        value_type=CapabilityValueType.INTEGER,
    )

    registry.register(cap1)
    registry.register(cap2)

    assert registry.get("feature.alpha") == cap1
    assert registry.get("feature.beta") == cap2
    assert len(registry.all()) == 2

    # Category grouping
    grouped = registry.by_category()
    assert "Features" in grouped
    assert len(grouped["Features"]) == 2

    # Duplicate registration raises ValueError unless override=True
    with pytest.raises(ValueError):
        registry.register(cap1)

    cap1_updated = Capability(name="feature.alpha", label="Alpha Updated")
    registry.register(cap1_updated, override=True)
    assert registry.get("feature.alpha").label == "Alpha Updated"

    # Unregister
    registry.unregister("feature.beta")
    assert registry.get("feature.beta") is None

    # Choices
    choices = registry.choices()
    assert choices == [("feature.alpha", "feature.alpha (Alpha Updated)")]


def test_global_register_capability_hook():
    custom_cap = Capability(
        name="custom.hubspot_sync",
        label="HubSpot Sync",
        category="Integrations",
        value_type=CapabilityValueType.BOOLEAN,
    )
    register_capability(custom_cap, override=True)

    retrieved = get_capability("custom.hubspot_sync")
    assert retrieved is not None
    assert retrieved.name == "custom.hubspot_sync"

    all_caps = get_all_capabilities()
    assert custom_cap in all_caps

    choices = dict(get_capability_choices())
    assert "custom.hubspot_sync" in choices


def test_register_entitlements_signal_receiver():
    from eventyay_business.signals import register_capabilities_receiver

    result = register_capabilities_receiver(sender=None)
    assert isinstance(result, dict)
    assert "video.youtube" in result
    assert "email.bulk.monthly" in result
    assert result["video.youtube"]["value_type"] == "boolean"


def test_tier_entitlement_form_choices():
    form = TierEntitlementForm()

    def get_choice_keys(widget_choices):
        keys = set()
        for item in widget_choices:
            if isinstance(item[1], (list, tuple)):
                keys.update(sub[0] for sub in item[1])
            else:
                keys.add(item[0])
        return keys

    choices = get_choice_keys(form.fields["capability"].widget.choices)
    assert "video.youtube" in choices
    assert "organizer.full_admins" in choices

    # Test preserving non-standard capability on existing instance
    existing = TierEntitlement(capability="legacy.unregistered_feature")
    edit_form = TierEntitlementForm(instance=existing)
    edit_choices = get_choice_keys(edit_form.fields["capability"].widget.choices)
    assert "legacy.unregistered_feature" in edit_choices


def test_tier_entitlement_typed_value():
    from decimal import Decimal

    # Integer capability
    ent_int = TierEntitlement(capability="video.jitsi.concurrent_rooms", value="5")
    assert ent_int.get_typed_value() == 5

    # Decimal capability
    ent_dec = TierEntitlement(capability="commerce.platform_fee_percent", value="2.5")
    assert ent_dec.get_typed_value() == Decimal("2.5")

    # Money capability
    ent_money = TierEntitlement(
        capability="registration.free_overage_price", value="0.50"
    )
    assert ent_money.get_typed_value() == Decimal("0.50")

    # Boolean capability
    ent_bool_true = TierEntitlement(capability="video.youtube", value="true")
    assert ent_bool_true.get_typed_value() is True
    ent_bool_false = TierEntitlement(capability="video.youtube", value="false")
    assert ent_bool_false.get_typed_value() is False

    # Empty value
    ent_empty = TierEntitlement(capability="video.youtube", value="")
    assert ent_empty.get_typed_value() is None


def test_tier_entitlement_form_validation():
    # Valid decimal for commerce.platform_fee_percent
    form = TierEntitlementForm()
    form.cleaned_data = {"capability": "commerce.platform_fee_percent", "value": "2.5"}
    cleaned = form.clean()
    assert "value" not in form.errors
    assert cleaned["value"] == "2.5"

    # Invalid decimal for commerce.platform_fee_percent
    form_invalid = TierEntitlementForm()
    form_invalid.cleaned_data = {
        "capability": "commerce.platform_fee_percent",
        "value": "not-a-number",
    }
    form_invalid.clean()
    assert "value" in form_invalid.errors

    # Valid integer for organizer.full_admins
    form_int = TierEntitlementForm()
    form_int.cleaned_data = {"capability": "organizer.full_admins", "value": "4"}
    cleaned_int = form_int.clean()
    assert "value" not in form_int.errors
    assert cleaned_int["value"] == "4"

    # Invalid integer for organizer.full_admins
    form_int_invalid = TierEntitlementForm()
    form_int_invalid.cleaned_data = {
        "capability": "organizer.full_admins",
        "value": "2.5",
    }
    form_int_invalid.clean()
    assert "value" in form_int_invalid.errors


def test_capability_audience_metadata():
    """All standard capabilities must have an audience tag; API caps must be developer."""
    developer_caps = {"api.read", "api.write", "api.webhooks"}
    for cap in STANDARD_CAPABILITIES:
        audience = cap.metadata.get("audience")
        assert audience in (
            "organizer",
            "developer",
        ), f"{cap.name} missing valid audience tag"
        if cap.name in developer_caps:
            assert audience == "developer", f"{cap.name} should be developer audience"
        else:
            assert audience == "organizer", f"{cap.name} should be organizer audience"


def test_grouped_capability_choices():
    from eventyay_business.capabilities import get_grouped_capability_choices

    grouped = get_grouped_capability_choices()
    assert isinstance(grouped, list)
    categories = [g[0] for g in grouped]
    assert "Video" in categories
    assert "Developer & API" in categories

    video_group = next(g[1] for g in grouped if g[0] == "Video")
    video_caps = [c[0] for c in video_group]
    assert "video.youtube" in video_caps


def test_tier_entitlement_form_auto_unit_and_boolean_normalization():
    # 1. Boolean normalization
    form_bool = TierEntitlementForm()
    form_bool.cleaned_data = {"capability": "video.youtube", "value": "yes"}
    cleaned = form_bool.clean()
    assert cleaned["value"] == "true"
    assert cleaned["unit"] == ""
    assert cleaned["overage_allowed"] is False

    form_bool_off = TierEntitlementForm()
    form_bool_off.cleaned_data = {"capability": "video.youtube", "value": "disabled"}
    cleaned_off = form_bool_off.clean()
    assert cleaned_off["value"] == "false"

    # 2. Quota auto unit
    form_quota = TierEntitlementForm()
    form_quota.cleaned_data = {
        "capability": "video.jitsi.concurrent_rooms",
        "value": "3",
        "unit": "",
    }
    cleaned_quota = form_quota.clean()
    assert cleaned_quota["unit"] == "rooms"

    # 3. Percent auto unit
    form_pct = TierEntitlementForm()
    form_pct.cleaned_data = {
        "capability": "commerce.platform_fee_percent",
        "value": "2.5",
        "unit": "",
    }
    cleaned_pct = form_pct.clean()
    assert cleaned_pct["unit"] == "%"
