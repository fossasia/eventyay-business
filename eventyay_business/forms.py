from collections import OrderedDict
from decimal import Decimal
from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.forms import inlineformset_factory
from django.utils.translation import gettext_lazy as _
from eventyay.base.forms import SecretKeySettingsField, SettingsForm
from eventyay.base.forms.validators import PlaceholderValidator
from eventyay.base.models import Organizer
from eventyay.base.settings import GlobalSettingsObject
from eventyay.common.forms.fields import I18nEmailBodyFormField
from eventyay.control.forms import ExtFileField
from eventyay.control.forms.global_settings import StripeKeyValidator
from i18nfield.forms import I18nFormField, I18nTextInput
from i18nfield.strings import LazyI18nString

from .capabilities import (
    CapabilityValueType,
    get_capability,
    get_grouped_capability_choices,
)
from .invoice_presentation import DEFAULT_SECTION_LABELS, DEFAULT_SECTION_ORDER
from .models import (
    AddonDefinition,
    BillingNotificationEventType,
    CountryFeeSetting,
    EventAddon,
    OrganizerAddon,
    Subscription,
    SubscriptionStatus,
    Tier,
    TierEntitlement,
    TierPrice,
    TierStatus,
    TierVersion,
    VoucherBusinessTargets,
    VoucherDiscountDuration,
)
from .notifications import NOTIFICATION_PLACEHOLDERS
from .pricing import (
    PLAN_COMPARISON_SWITCHES,
    PLAN_QUANTITY_DISPLAY_SETTING,
    PRICING_PAGE_SWITCHES,
    PRICING_PAGE_VISIBILITY_SETTING,
    PlanQuantityDisplay,
    PricingPageVisibility,
    plan_quantity_display,
    pricing_page_visibility,
)
from .services import normalize_collection_retry_days, normalize_grace_reminder_days
from .vouchers import get_voucher_quote

try:
    from eventyay.base.forms.widgets import SplitDateTimePickerWidget
    from eventyay.control.forms import SplitDateTimeField
except ImportError:
    from django.forms import (
        SplitDateTimeField,
        SplitDateTimeWidget as SplitDateTimePickerWidget,
    )


SEARCHABLE_SELECT_CLASS = "form-control select2-static"


def make_searchable(form: forms.BaseForm, *field_names: str) -> None:
    """Make long dropdowns searchable; core's control JS turns these into select2 boxes."""
    for name in field_names:
        if name in form.fields:
            form.fields[name].widget.attrs["class"] = SEARCHABLE_SELECT_CLASS


class TierForm(forms.ModelForm):
    class Meta:
        model = Tier
        fields = ["name", "slug", "description", "is_public", "display_order"]


class TierVersionForm(forms.ModelForm):
    grace_period_days = forms.IntegerField(
        label=_("Grace period (days)"),
        required=False,
        min_value=0,
        help_text=_(
            "Override the grace period duration in days for subscriptions on this tier version. "
            "Leave empty to use global default."
        ),
    )

    class Meta:
        model = TierVersion
        fields = []  # No model fields editable directly on version in this form

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk and self.instance.configuration_snapshot:
            val = self.instance.configuration_snapshot.get("grace_period_days")
            if val is not None:
                self.fields["grace_period_days"].initial = val

    def save(self, commit=True):
        instance = super().save(commit=False)
        snapshot = dict(instance.configuration_snapshot or {})
        grace_days = self.cleaned_data.get("grace_period_days")
        if grace_days is not None:
            snapshot["grace_period_days"] = grace_days
        else:
            snapshot.pop("grace_period_days", None)
        instance.configuration_snapshot = snapshot
        if commit:
            instance.save()
            self.save_m2m()
        return instance


OVERAGE_FIELDS = ("overage_allowed", "overage_price", "currency", "overage_block_size")

NEGATIVE_VALUE_ERROR = forms.ValidationError(
    _("Value cannot be negative."), code="negative"
)

# Add-ons only change yes/no features and number limits; fees and prices ignore them.
ADDON_VALUE_TYPES = (CapabilityValueType.BOOLEAN, CapabilityValueType.INTEGER)


def addon_capability_choices():
    """Capability choices that an add-on can actually change."""
    result = []
    for category, items in get_grouped_capability_choices():
        allowed = [
            (name, label)
            for name, label in items
            if get_capability(name).value_type in ADDON_VALUE_TYPES
        ]
        if allowed:
            result.append((category, allowed))
    return result


class TierEntitlementForm(forms.ModelForm):
    class Meta:
        model = TierEntitlement
        fields = [
            "capability",
            "value",
            "unit",
            "overage_allowed",
            "overage_price",
            "currency",
            "overage_block_size",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        grouped_choices = get_grouped_capability_choices()
        choices = [("", "---------")] + grouped_choices
        if self.instance and self.instance.capability:
            all_caps = []
            for item in choices:
                if isinstance(item[1], (list, tuple)):
                    all_caps.extend(c[0] for c in item[1])
                else:
                    all_caps.append(item[0])
            if self.instance.capability not in all_caps:
                choices.append(
                    (
                        _("Custom / Other"),
                        [(self.instance.capability, self.instance.capability)],
                    )
                )
        self.fields["capability"].widget = forms.Select(
            choices=choices,
            attrs={"class": "form-control entitlement-capability-select"},
        )
        self.fields["value"].widget.attrs.update(
            {
                "class": "form-control entitlement-value-input",
                "placeholder": _("Value / Allowance"),
            }
        )
        self.fields["unit"].widget.attrs.update(
            {
                "class": "form-control entitlement-unit-input",
                "placeholder": _("Unit (e.g. rooms, %)"),
            }
        )
        self.fields["overage_allowed"].widget.attrs.update(
            {"class": "entitlement-overage-toggle"}
        )
        self.fields["currency"].widget.attrs.update(
            {
                "class": "form-control text-uppercase",
                "placeholder": "USD",
                "maxlength": "3",
                "list": "tier-common-currencies",
            }
        )
        self.fields["overage_price"].widget.attrs.update(
            {"class": "form-control", "placeholder": "0.00", "step": "0.01"}
        )
        self.fields["overage_block_size"].widget.attrs.update(
            {"class": "form-control", "placeholder": "1"}
        )

    def clean(self):
        cleaned_data = super().clean()
        capability_name = cleaned_data.get("capability")
        value = cleaned_data.get("value")

        if capability_name:
            cap = get_capability(capability_name)
            if cap:
                if cap.value_type == CapabilityValueType.INTEGER:
                    if value not in (None, ""):
                        try:
                            if int(value) < 0:
                                self.add_error("value", NEGATIVE_VALUE_ERROR)
                        except ValueError:
                            self.add_error(
                                "value",
                                forms.ValidationError(
                                    _("Value must be a valid whole number (integer).")
                                ),
                            )
                    # Auto-fill standard unit if not provided
                    if not cleaned_data.get("unit") and cap.unit:
                        cleaned_data["unit"] = cap.unit

                elif cap.value_type in (
                    CapabilityValueType.DECIMAL,
                    CapabilityValueType.MONEY,
                ):
                    if value not in (None, ""):
                        from decimal import Decimal, InvalidOperation

                        try:
                            val = Decimal(value)
                            if not val.is_finite():
                                raise InvalidOperation
                            if val < 0:
                                self.add_error("value", NEGATIVE_VALUE_ERROR)
                        except (InvalidOperation, TypeError):
                            self.add_error(
                                "value",
                                forms.ValidationError(
                                    _("Value must be a valid number or decimal.")
                                ),
                            )
                    if not cleaned_data.get("unit") and cap.unit:
                        cleaned_data["unit"] = cap.unit

                elif cap.value_type == CapabilityValueType.BOOLEAN:
                    if value not in (None, ""):
                        val_str = str(value).strip().lower()
                        if val_str in ("true", "1", "yes", "included", "enabled"):
                            cleaned_data["value"] = "true"
                        elif val_str in (
                            "false",
                            "0",
                            "no",
                            "not included",
                            "disabled",
                        ):
                            cleaned_data["value"] = "false"
                        else:
                            self.add_error(
                                "value",
                                forms.ValidationError(
                                    _(
                                        "Value must be a boolean (e.g. true, false, included, disabled)."
                                    )
                                ),
                            )
                    cleaned_data["unit"] = ""
                    cleaned_data["overage_allowed"] = False
                    cleaned_data["overage_price"] = None
                    cleaned_data["currency"] = ""
                    cleaned_data["overage_block_size"] = None

        if capability_name and get_capability(capability_name):
            # No standard capability bills generic overage: reaching a limit denies the
            # action, and free ticket overage uses its own price entitlement. The inputs
            # are hidden for these, so their errors must not block the save.
            cleaned_data["overage_allowed"] = False
            for field in OVERAGE_FIELDS:
                self.errors.pop(field, None)

        if not cleaned_data.get("overage_allowed"):
            cleaned_data["overage_price"] = None
            cleaned_data["currency"] = ""
            cleaned_data["overage_block_size"] = None

        return cleaned_data

    def clean_currency(self):
        currency = self.cleaned_data.get("currency")
        if currency:
            currency = currency.strip().upper()
            if not currency.isalpha() or len(currency) != 3:
                raise forms.ValidationError(
                    _("Please enter a valid 3-letter currency code (e.g. USD, EUR).")
                )
        return currency


class TierPriceForm(forms.ModelForm):
    class Meta:
        model = TierPrice
        fields = ["billing_interval", "currency", "amount", "stripe_price_id", "active"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["billing_interval"].widget.attrs.update({"class": "form-control"})
        self.fields["currency"].widget.attrs.update(
            {
                "class": "form-control text-uppercase",
                "placeholder": "USD",
                "maxlength": "3",
                "list": "tier-common-currencies",
            }
        )
        self.fields["amount"].widget.attrs.update(
            {"class": "form-control", "placeholder": "0.00", "step": "0.01"}
        )
        self.fields["stripe_price_id"].widget.attrs.update(
            {"class": "form-control", "placeholder": "price_1..."}
        )
        if not self.instance.pk and not self.initial.get("currency"):
            from django.conf import settings

            self.fields["currency"].initial = getattr(
                settings, "DEFAULT_CURRENCY", "USD"
            )

    def clean_currency(self):
        currency = (self.cleaned_data.get("currency") or "").strip().upper()
        if not currency.isalpha() or len(currency) != 3:
            raise forms.ValidationError(
                _("Please enter a valid 3-letter currency code (e.g. USD, EUR).")
            )
        return currency


TierPriceFormSet = inlineformset_factory(
    TierVersion,
    TierPrice,
    form=TierPriceForm,
    fields=["billing_interval", "currency", "amount", "stripe_price_id", "active"],
    extra=1,
    can_delete=True,
)


TierEntitlementFormSet = inlineformset_factory(
    TierVersion,
    TierEntitlement,
    form=TierEntitlementForm,
    fields=[
        "capability",
        "value",
        "unit",
        "overage_allowed",
        "overage_price",
        "currency",
        "overage_block_size",
    ],
    extra=1,
    can_delete=True,
)


class SubscriptionAdminForm(forms.ModelForm):
    grace_period_days = forms.IntegerField(
        label=_("Grace period (days)"),
        required=False,
        min_value=0,
        help_text=_(
            "Override the grace period duration in days for this subscription. "
            "Leave empty to use tier version or global default."
        ),
    )

    class Meta:
        model = Subscription
        fields = [
            "organizer",
            "tier_version",
            "status",
            "billing_interval",
            "currency",
            "starts_at",
            "ends_at",
            "cancel_at",
            "stripe_customer_id",
            "stripe_subscription_id",
        ]
        field_classes = {
            "starts_at": SplitDateTimeField,
            "ends_at": SplitDateTimeField,
            "cancel_at": SplitDateTimeField,
        }
        widgets = {
            "starts_at": SplitDateTimePickerWidget(),
            "ends_at": SplitDateTimePickerWidget(),
            "cancel_at": SplitDateTimePickerWidget(),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        make_searchable(self, "organizer", "tier_version")
        if self.instance and self.instance.pk and self.instance.configuration_snapshot:
            val = self.instance.configuration_snapshot.get("grace_period_days")
            if val is not None:
                self.fields["grace_period_days"].initial = val

    def clean(self):
        cleaned_data = super().clean()
        organizer = cleaned_data.get("organizer")
        status = cleaned_data.get("status")

        if organizer and status in [
            SubscriptionStatus.ACTIVE,
            SubscriptionStatus.PENDING,
        ]:
            qs = Subscription.objects.filter(
                organizer=organizer,
                status__in=[SubscriptionStatus.ACTIVE, SubscriptionStatus.PENDING],
            )
            if self.instance and self.instance.pk:
                qs = qs.exclude(pk=self.instance.pk)

            if qs.exists():
                raise forms.ValidationError(
                    _("This organizer already has an active or pending subscription.")
                )
        return cleaned_data

    def save(self, commit=True):
        instance = super().save(commit=False)
        snapshot = dict(instance.configuration_snapshot or {})
        grace_days = self.cleaned_data.get("grace_period_days")
        if grace_days is not None:
            snapshot["grace_period_days"] = grace_days
        else:
            snapshot.pop("grace_period_days", None)
        instance.configuration_snapshot = snapshot
        if commit:
            instance.save()
            self.save_m2m()
        return instance


class AddonDefinitionForm(forms.ModelForm):
    class Meta:
        model = AddonDefinition
        fields = [
            "name",
            "slug",
            "description",
            "assignment_scope",
            "pricing_mode",
            "currency",
            "price",
            "capability",
            "entitlement_value",
            "quantity",
            "active",
            "public",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        grouped_choices = addon_capability_choices()
        choices = [("", "---------")] + grouped_choices
        if self.instance and self.instance.capability:
            all_caps = []
            for item in choices:
                if isinstance(item[1], (list, tuple)):
                    all_caps.extend(c[0] for c in item[1])
                else:
                    all_caps.append(item[0])
            if self.instance.capability not in all_caps:
                choices.append(
                    (
                        _("Custom / Other"),
                        [(self.instance.capability, self.instance.capability)],
                    )
                )
        self.fields["capability"].widget = forms.Select(
            choices=choices,
            attrs={"class": "form-control addon-capability-select"},
        )
        self.fields["entitlement_value"].widget.attrs.update(
            {
                "class": "form-control addon-value-input",
                "placeholder": _("Value / Allowance"),
            }
        )
        self.fields["quantity"].label = _("Units per assignment")
        self.fields["quantity"].help_text = _(
            "For limits, each unit adds the value above, and the price is charged per unit. "
            "Yes/no features always use one unit."
        )
        self.fields["quantity"].widget.attrs.update(
            {"class": "form-control addon-quantity-input", "min": "1"}
        )
        self.fields["currency"].widget.attrs.update(
            {
                "class": "form-control text-uppercase",
                "placeholder": "USD",
                "maxlength": "3",
                "list": "tier-common-currencies",
            }
        )
        if not self.instance.pk and not self.initial.get("currency"):
            from django.conf import settings

            self.fields["currency"].initial = getattr(
                settings, "DEFAULT_CURRENCY", "USD"
            )

        if self.instance and self.instance.pk:
            from .models import AddonStatus, EventAddon, OrganizerAddon

            active_org_count = OrganizerAddon.objects.filter(
                addon=self.instance, status=AddonStatus.ACTIVE
            ).count()
            active_event_count = EventAddon.objects.filter(
                addon=self.instance, status=AddonStatus.ACTIVE
            ).count()
            total_active = active_org_count + active_event_count

            self.fields["update_existing_assignments"] = forms.BooleanField(
                required=False,
                label=_("Update all existing active assignments"),
                help_text=_(
                    "If checked, %(count)d active assignment(s) will be updated to match the new "
                    "capability, allowance, and price immediately. If unchecked, existing assignments "
                    "remain grandfathered."
                )
                % {"count": total_active},
            )

    def clean_currency(self):
        currency = self.cleaned_data.get("currency")
        if currency:
            currency = currency.strip().upper()
            if not currency.isalpha() or len(currency) != 3:
                raise forms.ValidationError(
                    _("Please enter a valid 3-letter currency code (e.g. USD, EUR).")
                )
        return currency

    def clean(self):
        cleaned_data = super().clean()
        capability_name = cleaned_data.get("capability")
        value = cleaned_data.get("entitlement_value")

        if capability_name:
            cap = get_capability(capability_name)
            is_existing_unchanged = (
                self.instance
                and self.instance.pk
                and self.instance.capability == capability_name
            )
            if not cap and not is_existing_unchanged:
                self.add_error(
                    "capability",
                    forms.ValidationError(
                        _("Unknown capability: %(name)s"),
                        params={"name": capability_name},
                    ),
                )
            elif (
                cap
                and cap.value_type not in ADDON_VALUE_TYPES
                and not is_existing_unchanged
            ):
                self.add_error(
                    "capability",
                    forms.ValidationError(
                        _(
                            "Add-ons can only enable features or raise limits. "
                            "%(label)s is not changed by add-ons."
                        ),
                        params={"label": cap.label},
                    ),
                )
            elif cap and value:
                if cap.value_type == CapabilityValueType.INTEGER:
                    try:
                        if int(value) < 0:
                            self.add_error("entitlement_value", NEGATIVE_VALUE_ERROR)
                    except ValueError:
                        self.add_error(
                            "entitlement_value",
                            forms.ValidationError(
                                _("Value must be a valid whole number (integer).")
                            ),
                        )
                elif cap.value_type in (
                    CapabilityValueType.DECIMAL,
                    CapabilityValueType.MONEY,
                ):
                    from decimal import Decimal, InvalidOperation

                    try:
                        val = Decimal(value)
                        if not val.is_finite():
                            raise InvalidOperation
                        if val < 0:
                            self.add_error("entitlement_value", NEGATIVE_VALUE_ERROR)
                    except (InvalidOperation, TypeError):
                        self.add_error(
                            "entitlement_value",
                            forms.ValidationError(
                                _("Value must be a valid number or decimal.")
                            ),
                        )
                elif cap.value_type == CapabilityValueType.BOOLEAN:
                    if value not in (None, ""):
                        val_str = str(value).strip().lower()
                        if val_str in ("true", "1", "yes", "included", "enabled"):
                            cleaned_data["entitlement_value"] = "true"
                        elif val_str in (
                            "false",
                            "0",
                            "no",
                            "not included",
                            "disabled",
                        ):
                            cleaned_data["entitlement_value"] = "false"
                        else:
                            self.add_error(
                                "entitlement_value",
                                forms.ValidationError(
                                    _(
                                        "Value must be a boolean (e.g. true, false, included, disabled)."
                                    )
                                ),
                            )
            if cap and cap.value_type == CapabilityValueType.BOOLEAN:
                cleaned_data["quantity"] = 1
        return cleaned_data


class OrganizerAddonForm(forms.ModelForm):
    class Meta:
        model = OrganizerAddon
        fields = ["organizer", "addon", "quantity", "starts_at", "ends_at", "status"]
        field_classes = {
            "starts_at": SplitDateTimeField,
            "ends_at": SplitDateTimeField,
        }
        widgets = {
            "starts_at": SplitDateTimePickerWidget(),
            "ends_at": SplitDateTimePickerWidget(),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from .models import AddonAssignmentScope, AddonDefinition

        qs = AddonDefinition.objects.filter(
            assignment_scope=AddonAssignmentScope.ORGANIZER
        )
        if self.instance and self.instance.pk and self.instance.addon_id:
            qs = qs | AddonDefinition.objects.filter(pk=self.instance.addon_id)
        self.fields["addon"].queryset = qs.distinct()
        make_searchable(self, "organizer", "addon")


class EventAddonForm(forms.ModelForm):
    class Meta:
        model = EventAddon
        fields = ["event", "addon", "quantity", "starts_at", "ends_at", "status"]
        field_classes = {
            "starts_at": SplitDateTimeField,
            "ends_at": SplitDateTimeField,
        }
        widgets = {
            "starts_at": SplitDateTimePickerWidget(),
            "ends_at": SplitDateTimePickerWidget(),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from .models import AddonAssignmentScope, AddonDefinition

        qs = AddonDefinition.objects.filter(assignment_scope=AddonAssignmentScope.EVENT)
        if self.instance and self.instance.pk and self.instance.addon_id:
            qs = qs | AddonDefinition.objects.filter(pk=self.instance.addon_id)
        self.fields["addon"].queryset = qs.distinct()
        make_searchable(self, "event", "addon")


def clean_addon_voucher(form, organizer, event):
    """Validate the voucher code on an add-on purchase form and return its quote."""
    code = form.cleaned_data.get("voucher_code")
    if not code or organizer is None:
        return None
    quantity = form.cleaned_data.get("quantity") or 1
    try:
        return get_voucher_quote(
            code,
            organizer,
            amount=(form.addon.price * quantity).quantize(Decimal("0.01")),
            addon=form.addon,
            event=event,
        )
    except ValidationError as exc:
        form.add_error("voucher_code", exc)
        return None


class VoucherBusinessTargetsForm(forms.Form):
    """Plans and add-ons a platform fee voucher discounts, shown on the admin voucher form."""

    tiers = forms.ModelMultipleChoiceField(
        queryset=Tier.objects.none(),
        required=False,
        label=_("Plans"),
        help_text=_(
            "Organisers can enter the voucher when switching to one of these plans."
        ),
        widget=forms.CheckboxSelectMultiple,
    )
    addons = forms.ModelMultipleChoiceField(
        queryset=AddonDefinition.objects.none(),
        required=False,
        label=_("Add-ons"),
        help_text=_(
            "Organisers can enter the voucher when buying one of these add-ons."
        ),
        widget=forms.CheckboxSelectMultiple,
    )
    duration = forms.ChoiceField(
        choices=VoucherDiscountDuration.choices,
        initial=VoucherDiscountDuration.ONCE,
        required=False,
        label=_("Discount duration"),
        help_text=_(
            "How long a recurring plan or add-on stays discounted after the voucher is "
            "redeemed. One-time add-ons are discounted once."
        ),
    )
    duration_periods = forms.IntegerField(
        min_value=1,
        required=False,
        label=_("Number of billing periods"),
        help_text=_("Used when the discount lasts a set number of billing periods."),
    )

    def __init__(self, *args, voucher=None, **kwargs):
        kwargs.setdefault("prefix", "business")
        super().__init__(*args, **kwargs)
        self.fields["tiers"].queryset = Tier.objects.exclude(
            status=TierStatus.ARCHIVED
        ).order_by("display_order", "name")
        self.fields["addons"].queryset = AddonDefinition.objects.filter(
            active=True
        ).order_by("name")
        targets = (
            VoucherBusinessTargets.objects.filter(voucher=voucher).first()
            if voucher
            else None
        )
        if targets and not self.is_bound:
            self.initial.update(
                {
                    "tiers": list(targets.tiers.all()),
                    "addons": list(targets.addons.all()),
                    "duration": targets.duration,
                    "duration_periods": targets.duration_periods,
                }
            )

    def clean(self):
        cleaned_data = super().clean()
        cleaned_data["duration"] = (
            cleaned_data.get("duration") or VoucherDiscountDuration.ONCE
        )
        if cleaned_data.get(
            "duration"
        ) == VoucherDiscountDuration.REPEATING and not cleaned_data.get(
            "duration_periods"
        ):
            self.add_error(
                "duration_periods",
                _("Enter how many billing periods the discount lasts."),
            )
        return cleaned_data

    def has_targets(self) -> bool:
        return bool(self.cleaned_data.get("tiers") or self.cleaned_data.get("addons"))

    def save(self, voucher) -> VoucherBusinessTargets | None:
        targets = VoucherBusinessTargets.objects.filter(voucher=voucher).first()
        if targets is None and not self.has_targets():
            return None
        duration = self.cleaned_data["duration"]
        targets, _created = VoucherBusinessTargets.objects.update_or_create(
            voucher=voucher,
            defaults={
                "duration": duration,
                "duration_periods": (
                    self.cleaned_data.get("duration_periods")
                    if duration == VoucherDiscountDuration.REPEATING
                    else None
                ),
            },
        )
        targets.tiers.set(self.cleaned_data["tiers"])
        targets.addons.set(self.cleaned_data["addons"])
        return targets


class OrganizerAddonPurchaseForm(forms.Form):
    quantity = forms.IntegerField(
        min_value=1,
        initial=1,
        label=_("Quantity"),
        help_text=_("Number of units to activate."),
    )
    event = forms.ModelChoiceField(
        queryset=None,
        required=False,
        label=_("Target Event"),
        help_text=_("Select which event this add-on applies to."),
    )
    voucher_code = forms.CharField(
        required=False,
        max_length=255,
        label=_("Voucher code"),
        help_text=_("If you have a voucher for this add-on, enter it here."),
        widget=forms.TextInput(attrs={"autocomplete": "off"}),
    )

    def __init__(self, *args, organizer=None, addon=None, **kwargs):
        self.organizer = organizer
        self.addon = addon
        self.voucher_quote = None
        super().__init__(*args, **kwargs)
        if not self.addon or not self.addon.price:
            del self.fields["voucher_code"]

        if self.addon:
            if self.addon.quantity:
                self.fields["quantity"].initial = self.addon.quantity

            from .models import AddonAssignmentScope

            cap = get_capability(self.addon.capability)
            if cap and cap.value_type == CapabilityValueType.BOOLEAN:
                self.fields["quantity"].initial = 1
                self.fields["quantity"].widget = forms.HiddenInput()

            if self.addon.assignment_scope == AddonAssignmentScope.EVENT:
                self.fields["event"].required = True
                if self.organizer:
                    self.fields["event"].queryset = self.organizer.events.filter(
                        live=True
                    ).order_by("name")
                else:
                    from eventyay.base.models import Event

                    self.fields["event"].queryset = Event.objects.none()
            else:
                self.fields["event"].widget = forms.HiddenInput()
                self.fields["event"].required = False

    def clean(self):
        cleaned_data = super().clean()
        from .models import (
            AddonAssignmentScope,
            AddonStatus,
            EventAddon,
            OrganizerAddon,
        )

        if not self.addon or not self.addon.active or not self.addon.public:
            raise forms.ValidationError(
                _("This add-on is currently unavailable for purchase.")
            )

        cap = get_capability(self.addon.capability)

        if self.addon.assignment_scope == AddonAssignmentScope.EVENT:
            event = cleaned_data.get("event")
            if not event:
                raise forms.ValidationError(
                    _("Please select an event for this add-on.")
                )
            if self.organizer and event.organizer_id != self.organizer.id:
                raise forms.ValidationError(_("Invalid event selected."))

            # Prevent duplicate active boolean add-on for the same event
            is_boolean = (cap and cap.value_type == CapabilityValueType.BOOLEAN) or (
                self.addon.entitlement_value
                and str(self.addon.entitlement_value).lower() in ("true", "1")
            )
            if is_boolean:
                if EventAddon.objects.filter(
                    event=event,
                    capability=self.addon.capability,
                    status=AddonStatus.ACTIVE,
                ).exists():
                    raise forms.ValidationError(
                        _("This add-on capability is already active for %(event)s.")
                        % {"event": event.name}
                    )
        else:
            is_boolean = (cap and cap.value_type == CapabilityValueType.BOOLEAN) or (
                self.addon.entitlement_value
                and str(self.addon.entitlement_value).lower() in ("true", "1")
            )
            if is_boolean:
                if OrganizerAddon.objects.filter(
                    organizer=self.organizer,
                    capability=self.addon.capability,
                    status=AddonStatus.ACTIVE,
                ).exists():
                    raise forms.ValidationError(
                        _(
                            "This add-on capability is already active for your organisation."
                        )
                    )

        self.voucher_quote = clean_addon_voucher(
            self, self.organizer, cleaned_data.get("event")
        )
        return cleaned_data

    def save(self, commit=True, status=None):
        from django.utils.timezone import now

        from .models import (
            AddonAssignmentScope,
            AddonStatus,
            EventAddon,
            OrganizerAddon,
        )

        if status is None:
            status = AddonStatus.ACTIVE
        qty = self.cleaned_data.get("quantity") or 1

        if self.addon.assignment_scope == AddonAssignmentScope.EVENT:
            event = self.cleaned_data["event"]
            assignment = EventAddon(
                event=event,
                addon=self.addon,
                quantity=qty,
                status=status,
                starts_at=now(),
            )
        else:
            assignment = OrganizerAddon(
                organizer=self.organizer,
                addon=self.addon,
                quantity=qty,
                status=status,
                starts_at=now(),
            )
        if commit:
            assignment.save()
        return assignment


class EventAddonPurchaseForm(forms.Form):
    quantity = forms.IntegerField(
        min_value=1,
        initial=1,
        label=_("Quantity"),
        widget=forms.NumberInput(attrs={"class": "form-control", "min": 1}),
    )
    voucher_code = forms.CharField(
        required=False,
        max_length=255,
        label=_("Voucher code"),
        help_text=_("If you have a voucher for this add-on, enter it here."),
        widget=forms.TextInput(attrs={"autocomplete": "off"}),
    )

    def __init__(self, *args, event=None, addon=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.event = event
        self.addon = addon
        self.voucher_quote = None
        if not self.addon or not self.addon.price:
            del self.fields["voucher_code"]

        if self.addon:
            if self.addon.quantity:
                self.fields["quantity"].initial = self.addon.quantity

            cap = get_capability(self.addon.capability)
            if cap and cap.value_type == CapabilityValueType.BOOLEAN:
                self.fields["quantity"].initial = 1
                self.fields["quantity"].widget = forms.HiddenInput()

    def clean(self):
        cleaned_data = super().clean()
        from .models import AddonAssignmentScope, AddonStatus, EventAddon

        if (
            not self.addon
            or not self.addon.active
            or not self.addon.public
            or self.addon.assignment_scope != AddonAssignmentScope.EVENT
        ):
            raise forms.ValidationError(
                _("This add-on is currently unavailable for this event.")
            )

        cap = get_capability(self.addon.capability)
        is_boolean = (cap and cap.value_type == CapabilityValueType.BOOLEAN) or (
            self.addon.entitlement_value
            and str(self.addon.entitlement_value).lower() in ("true", "1")
        )
        if is_boolean:
            if EventAddon.objects.filter(
                event=self.event,
                capability=self.addon.capability,
                status=AddonStatus.ACTIVE,
            ).exists():
                raise forms.ValidationError(
                    _("This add-on capability is already active for %(event)s.")
                    % {"event": self.event.name}
                )

        self.voucher_quote = clean_addon_voucher(
            self, self.event.organizer if self.event else None, self.event
        )
        return cleaned_data

    def save(self, commit=True, status=None):
        from django.utils.timezone import now

        from .models import AddonStatus, EventAddon

        if status is None:
            status = AddonStatus.ACTIVE
        qty = self.cleaned_data.get("quantity") or 1
        assignment = EventAddon(
            event=self.event,
            addon=self.addon,
            quantity=qty,
            status=status,
            starts_at=now(),
        )
        if commit:
            assignment.save()
        return assignment


class CountryFeeSettingForm(forms.ModelForm):
    class Meta:
        model = CountryFeeSetting
        fields = ["country", "currency", "service_fee_percent", "maximum_fee"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from django.conf import settings

        self.fields["country"].widget.attrs.update({"class": SEARCHABLE_SELECT_CLASS})
        if hasattr(settings, "CURRENCIES") and settings.CURRENCIES:
            currency_choices = [("", "---------")] + [
                (c.alpha_3, f"{c.alpha_3} - {c.name}") for c in settings.CURRENCIES
            ]
            self.fields["currency"].widget = forms.Select(
                choices=currency_choices, attrs={"class": SEARCHABLE_SELECT_CLASS}
            )
        else:
            self.fields["currency"].widget = forms.TextInput(
                attrs={"class": "form-control", "maxlength": "3"}
            )

        self.fields["service_fee_percent"].widget.attrs.update(
            {"class": "form-control", "step": "0.01", "min": "0", "max": "100"}
        )
        self.fields["maximum_fee"].widget.attrs.update(
            {"class": "form-control", "step": "0.01", "min": "0"}
        )

    def clean_currency(self):
        currency = (self.cleaned_data.get("currency") or "").strip().upper()
        if not currency.isalpha() or len(currency) != 3:
            raise forms.ValidationError(
                _("Please enter a valid 3-letter currency code (e.g. USD, EUR).")
            )
        return currency


class GlobalBusinessSettingsForm(SettingsForm):
    def __init__(self, *args, **kwargs):
        self.obj = GlobalSettingsObject()
        super().__init__(*args, obj=self.obj, **kwargs)

        self.fields.update(
            OrderedDict(
                [
                    # Stripe for Organizer Billing
                    (
                        "payment_stripe_publishable_key",
                        forms.CharField(
                            label=_("Publishable key (Live)"),
                            required=False,
                            validators=(StripeKeyValidator("pk_live_"),),
                            help_text=_(
                                "Live publishable key for organizer billing and platform fees."
                            ),
                        ),
                    ),
                    (
                        "payment_stripe_secret_key",
                        SecretKeySettingsField(
                            label=_("Secret key (Live)"),
                            required=False,
                            validators=(StripeKeyValidator(["sk_live_", "rk_live_"]),),
                            help_text=_(
                                "Live secret key for organizer billing and platform fees."
                            ),
                        ),
                    ),
                    (
                        "payment_stripe_test_publishable_key",
                        forms.CharField(
                            label=_("Publishable key (Test)"),
                            required=False,
                            validators=(StripeKeyValidator("pk_test_"),),
                            help_text=_(
                                "Test publishable key for organizer billing and platform fees."
                            ),
                        ),
                    ),
                    (
                        "payment_stripe_test_secret_key",
                        SecretKeySettingsField(
                            label=_("Secret key (Test)"),
                            required=False,
                            validators=(StripeKeyValidator(["sk_test_", "rk_test_"]),),
                            help_text=_(
                                "Test secret key for organizer billing and platform fees."
                            ),
                        ),
                    ),
                    (
                        "stripe_webhook_secret_key",
                        SecretKeySettingsField(
                            label=_("Webhook secret key"),
                            required=False,
                            help_text=_(
                                "Configure this endpoint in your Stripe dashboard to receive billing events."
                            ),
                        ),
                    ),
                    (
                        "billing_validation",
                        forms.BooleanField(
                            required=False,
                            label=_("Billing validation"),
                            help_text=_(
                                "Billing validation lets you require organizers to set up a billing method before they can create events. "
                                "When this option is enabled, no new event can be created until a valid billing method has been added."
                            ),
                        ),
                    ),
                    (
                        "business_grace_period_days",
                        forms.IntegerField(
                            label=_("Business subscription grace period (days)"),
                            required=False,
                            min_value=0,
                            initial=7,
                            help_text=_(
                                "Number of days past-due subscriptions remain active before being expired."
                            ),
                        ),
                    ),
                    (
                        "business_collection_retry_days",
                        forms.CharField(
                            label=_("Invoice collection retry days"),
                            required=False,
                            initial="1, 3, 5",
                            help_text=_(
                                "Comma-separated days after a failed charge to retry, for example 1, 3, 5. "
                                "Use up to 10 ascending values between 1 and 365."
                            ),
                        ),
                    ),
                    (
                        "business_grace_reminder_days",
                        forms.CharField(
                            label=_("Grace-period reminder days"),
                            required=False,
                            initial="3, 1",
                            help_text=_(
                                "Comma-separated days before paid access expires when reminders are sent."
                            ),
                        ),
                    ),
                    (
                        "business_renewal_reminder_days",
                        forms.IntegerField(
                            label=_("Renewal reminder lead time (days)"),
                            required=False,
                            min_value=1,
                            max_value=365,
                            initial=7,
                        ),
                    ),
                    (
                        "business_email_sender",
                        forms.EmailField(
                            label=_("Billing notification sender"),
                            required=False,
                            help_text=_(
                                "Optional sender address for Business billing notifications. "
                                "Leave empty to use the system default."
                            ),
                        ),
                    ),
                    (
                        "business_email_reply_to",
                        forms.EmailField(
                            label=_("Billing notification reply-to"),
                            required=False,
                            help_text=_(
                                "Optional address that receives organizer replies."
                            ),
                        ),
                    ),
                    (
                        "business_email_support_contact",
                        forms.EmailField(
                            label=_("Billing support contact"),
                            required=False,
                            help_text=_(
                                "Support address displayed in billing notification templates."
                            ),
                        ),
                    ),
                    (
                        PRICING_PAGE_VISIBILITY_SETTING,
                        forms.ChoiceField(
                            choices=PricingPageVisibility.choices,
                            required=False,
                            widget=forms.RadioSelect,
                            label=_("Who can see the pricing page"),
                            help_text=_(
                                "The page is at /pricing/. Platform administrators can "
                                "always view it."
                            ),
                        ),
                    ),
                    (
                        "business_pricing_title",
                        forms.CharField(
                            required=False,
                            max_length=200,
                            label=_("Page title"),
                            help_text=_("Leave empty to use “Pricing”."),
                        ),
                    ),
                    (
                        "business_pricing_intro",
                        forms.CharField(
                            required=False,
                            widget=forms.Textarea(attrs={"rows": 3}),
                            label=_("Introduction"),
                            help_text=_(
                                "Shown below the title. Leave empty to use the default "
                                "introduction."
                            ),
                        ),
                    ),
                    (
                        "business_pricing_show_tiers",
                        forms.BooleanField(
                            required=False,
                            label=_("Show plans"),
                            help_text=_(
                                "Lists published plans marked public in Business → Tiers."
                            ),
                        ),
                    ),
                    (
                        "business_pricing_show_features",
                        forms.BooleanField(
                            required=False,
                            label=_("Show plan features"),
                            help_text=_("Lists the limits and features of each plan."),
                        ),
                    ),
                    (
                        "business_pricing_show_developer_features",
                        forms.BooleanField(
                            required=False,
                            label=_("Show developer features"),
                            help_text=_(
                                "Includes API and webhook features in each plan."
                            ),
                        ),
                    ),
                    (
                        "business_pricing_compare_plans",
                        forms.BooleanField(
                            required=False,
                            label=_("Compare each plan with the previous plan"),
                            help_text=_(
                                "On both pricing pages, show only what changes from the previous public plan in tier display order."
                            ),
                        ),
                    ),
                    (
                        PLAN_QUANTITY_DISPLAY_SETTING,
                        forms.ChoiceField(
                            required=False,
                            choices=PlanQuantityDisplay.choices,
                            label=_("Plan allowance display"),
                            help_text=_(
                                "Applies to both pricing pages. Multipliers compare allowances with the "
                                "previous plan. Exact values appear when a multiplier is unavailable."
                            ),
                        ),
                    ),
                    (
                        "business_pricing_allow_quantity_switching",
                        forms.BooleanField(
                            required=False,
                            label=_("Let visitors switch the allowance display"),
                            help_text=_(
                                "Visitors can choose exact allowances, multipliers, or both where comparisons are available."
                            ),
                        ),
                    ),
                    (
                        "business_pricing_show_feature_descriptions",
                        forms.BooleanField(
                            required=False,
                            label=_("Show feature descriptions"),
                            help_text=_(
                                "Shows explanatory text below features on both pricing pages."
                            ),
                        ),
                    ),
                    (
                        "business_pricing_show_addons",
                        forms.BooleanField(
                            required=False,
                            label=_("Show add-ons"),
                            help_text=_(
                                "Lists active add-ons marked public in Business → Add-ons."
                            ),
                        ),
                    ),
                    (
                        "business_pricing_show_signup_button",
                        forms.BooleanField(
                            required=False,
                            label=_("Show sign-up button"),
                            help_text=_("Adds a button to each plan."),
                        ),
                    ),
                    (
                        "business_pricing_signup_label",
                        forms.CharField(
                            required=False,
                            max_length=100,
                            label=_("Sign-up button text"),
                            help_text=_("Leave empty to use “Get started”."),
                        ),
                    ),
                    (
                        "business_pricing_signup_url",
                        forms.CharField(
                            required=False,
                            max_length=500,
                            label=_("Sign-up button link"),
                            help_text=_(
                                "A path such as /common/ or a full https:// address. "
                                "Leave empty to link to the Eventyay dashboard."
                            ),
                        ),
                    ),
                    (
                        "business_pricing_footer_note",
                        forms.CharField(
                            required=False,
                            widget=forms.Textarea(attrs={"rows": 2}),
                            label=_("Note below the plans"),
                            help_text=_("For example: “Prices exclude VAT.”"),
                        ),
                    ),
                ]
            )
        )
        self.initial[PRICING_PAGE_VISIBILITY_SETTING] = pricing_page_visibility()
        self.initial[PLAN_QUANTITY_DISPLAY_SETTING] = plan_quantity_display()
        for key, default in (PRICING_PAGE_SWITCHES | PLAN_COMPARISON_SWITCHES).items():
            self.initial[key] = self.obj.settings.get(
                key, as_type=bool, default=default
            )

        if (
            "billing_validation" not in self.initial
            or self.initial["billing_validation"] is None
        ):
            self.initial["billing_validation"] = self.obj.settings.get(
                "billing_validation", as_type=bool, default=True
            )
        grace_days = self.obj.settings.get(
            "business_grace_period_days", as_type=int, default=7
        )
        if grace_days is not None:
            self.initial["business_grace_period_days"] = int(grace_days)
        retry_days = self.obj.settings.get(
            "business_collection_retry_days", as_type=str, default="1, 3, 5"
        )
        self.initial["business_collection_retry_days"] = retry_days or "1, 3, 5"
        reminder_days = self.obj.settings.get(
            "business_grace_reminder_days", as_type=str, default="3, 1"
        )
        self.initial["business_grace_reminder_days"] = reminder_days or "3, 1"
        renewal_days = self.obj.settings.get(
            "business_renewal_reminder_days", as_type=int, default=7
        )
        self.initial["business_renewal_reminder_days"] = renewal_days or 7

        self.field_groups = [
            (
                "organizer_billing",
                _("Organizer Billing"),
                [
                    "payment_stripe_publishable_key",
                    "payment_stripe_secret_key",
                    "payment_stripe_test_publishable_key",
                    "payment_stripe_test_secret_key",
                    "stripe_webhook_secret_key",
                    "business_grace_period_days",
                    "business_collection_retry_days",
                ],
            ),
            (
                "billing_validation",
                _("Billing Validation"),
                [
                    "billing_validation",
                ],
            ),
            (
                "email_notifications",
                _("Email Notifications"),
                [
                    "business_email_sender",
                    "business_email_reply_to",
                    "business_email_support_contact",
                    "business_grace_reminder_days",
                    "business_renewal_reminder_days",
                ],
            ),
            (
                "pricing_page",
                _("Pricing Page"),
                [
                    PRICING_PAGE_VISIBILITY_SETTING,
                    "business_pricing_title",
                    "business_pricing_intro",
                    *PRICING_PAGE_SWITCHES,
                    *PLAN_COMPARISON_SWITCHES,
                    PLAN_QUANTITY_DISPLAY_SETTING,
                    "business_pricing_signup_label",
                    "business_pricing_signup_url",
                    "business_pricing_footer_note",
                ],
            ),
        ]

    def clean_business_pricing_page_visibility(self):
        return (
            self.cleaned_data.get(PRICING_PAGE_VISIBILITY_SETTING)
            or PricingPageVisibility.ADMINS
        )

    def clean_business_pricing_signup_url(self):
        url = (self.cleaned_data.get("business_pricing_signup_url") or "").strip()
        if url and not (
            (url.startswith("/") and not url.startswith("//"))
            or url.startswith("https://")
            or url.startswith("http://")
        ):
            raise forms.ValidationError(
                _("Enter a path starting with / or a full http(s):// address.")
            )
        return url

    def clean_business_collection_retry_days(self):
        value = self.cleaned_data.get("business_collection_retry_days") or "1, 3, 5"
        try:
            days = normalize_collection_retry_days(value)
        except ValueError as exc:
            raise forms.ValidationError(str(exc)) from exc
        return ", ".join(str(day) for day in days)

    def clean_business_grace_reminder_days(self):
        value = self.cleaned_data.get("business_grace_reminder_days") or "3, 1"
        try:
            days = normalize_grace_reminder_days(value)
        except ValueError as exc:
            raise forms.ValidationError(str(exc)) from exc
        return ", ".join(str(day) for day in days)


class BillingNotificationTestForm(forms.Form):
    organizer = forms.ModelChoiceField(
        queryset=Organizer.objects.order_by("name", "slug"),
        label=_("Organizer"),
    )
    event_type = forms.ChoiceField(
        choices=BillingNotificationEventType.choices,
        label=_("Notification type"),
    )
    recipient = forms.EmailField(label=_("Test recipient"))
    locale = forms.ChoiceField(
        choices=settings.LANGUAGES,
        initial=settings.LANGUAGE_CODE,
        label=_("Language"),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        make_searchable(self, "organizer", "event_type", "locale")


class BillingNotificationTemplateForm(forms.Form):
    active_locales = forms.CharField(
        required=False,
        widget=forms.HiddenInput(attrs={"id": "mail-active-locales"}),
    )
    selected_locale = forms.CharField(
        required=False,
        widget=forms.HiddenInput(attrs={"id": "mail-selected-locale"}),
    )
    subject = I18nFormField(
        label=_("Subject"),
        locales=[code for code, _label in settings.LANGUAGES],
        max_length=255,
        widget=I18nTextInput,
    )
    message = I18nEmailBodyFormField(
        label=_("Message"),
        locales=[code for code, _label in settings.LANGUAGES],
        max_length=20000,
        placeholders=tuple(NOTIFICATION_PLACEHOLDERS),
        help_text=_(
            "Use the placeholder menu to insert values such as {organizer_name}."
        ),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        allowed = [f"{{{name}}}" for name in NOTIFICATION_PLACEHOLDERS]
        validator = PlaceholderValidator(allowed)
        self.fields["subject"].validators.append(validator)
        self.fields["message"].validators.append(validator)

    def clean(self):
        cleaned_data = super().clean()
        sample_context = {name: name for name in NOTIFICATION_PLACEHOLDERS}
        for field_name in ("subject", "message"):
            value = cleaned_data.get(field_name)
            if not value:
                continue
            translations = value.data if isinstance(value, LazyI18nString) else {}
            for translation in translations.values():
                try:
                    translation.format_map(sample_context)
                except (KeyError, ValueError) as exc:
                    self.add_error(
                        field_name,
                        _("Invalid placeholder syntax: %(error)s")
                        % {"error": str(exc)},
                    )
                    break
        return cleaned_data

    def clean_subject(self):
        subjects = self.cleaned_data["subject"]
        translations = subjects.data if isinstance(subjects, LazyI18nString) else {}
        if any("\r" in subject or "\n" in subject for subject in translations.values()):
            raise forms.ValidationError(_("The subject must be a single line."))
        return subjects

    def clean_active_locales(self):
        valid_locales = {code for code, _label in settings.LANGUAGES}
        active_locales = {
            locale.strip()
            for locale in self.cleaned_data["active_locales"].split(",")
            if locale.strip()
        }
        if not active_locales.issubset(valid_locales):
            raise forms.ValidationError(_("Select only supported languages."))
        active_locales.add(settings.LANGUAGE_CODE)
        return active_locales

    def clean_selected_locale(self):
        selected_locale = self.cleaned_data["selected_locale"].strip()
        valid_locales = {code for code, _label in settings.LANGUAGES}
        if selected_locale not in valid_locales:
            return settings.LANGUAGE_CODE
        return selected_locale


class InvoicePresentationSettingsForm(SettingsForm):
    business_invoice_issuer_legal_name = forms.CharField(
        label=_("Issuer legal name"), required=True
    )
    business_invoice_issuer_address = forms.CharField(
        label=_("Issuer address"),
        required=False,
        widget=forms.Textarea(attrs={"rows": 4}),
    )
    business_invoice_issuer_tax_registration = forms.CharField(
        label=_("Issuer tax registration"), required=False
    )
    business_invoice_support_email = forms.EmailField(
        label=_("Support email"), required=False
    )
    business_invoice_payment_instructions = forms.CharField(
        label=_("Payment instructions"),
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    business_invoice_due_date_text = forms.CharField(
        label=_("Due-date text"), required=False
    )
    business_invoice_footer = forms.CharField(
        label=_("Invoice footer"),
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    business_invoice_terms = forms.CharField(
        label=_("Invoice terms"),
        required=False,
        widget=forms.Textarea(attrs={"rows": 4}),
    )
    business_invoice_logo = ExtFileField(
        label=_("Invoice logo"),
        ext_whitelist=(".png", ".jpg", ".jpeg"),
        max_size=2 * 1024 * 1024,
        required=False,
        help_text=_(
            "Use a wide or square logo with a transparent or white background. "
            "The invoice keeps its aspect ratio within a 48 × 22 mm area."
        ),
    )
    business_invoice_section_order = forms.CharField(
        label=_("Section order"),
        required=True,
        help_text=_(
            "Enter each section key exactly once, separated by commas: "
            "plans, addons, ticket_fees, adjustments, taxes."
        ),
    )
    business_invoice_section_label_plans = forms.CharField(
        label=_("Plans section label"), required=True
    )
    business_invoice_section_label_addons = forms.CharField(
        label=_("Add-ons section label"), required=True
    )
    business_invoice_section_label_ticket_fees = forms.CharField(
        label=_("Ticket fees section label"), required=True
    )
    business_invoice_section_label_adjustments = forms.CharField(
        label=_("Adjustments section label"), required=True
    )
    business_invoice_section_label_taxes = forms.CharField(
        label=_("Taxes section label"), required=True
    )
    business_invoice_show_zero_value_sections = forms.BooleanField(
        label=_("Show zero-value sections"), required=False
    )

    def __init__(self, *args, **kwargs):
        self.obj = GlobalSettingsObject()
        super().__init__(*args, obj=self.obj, **kwargs)
        defaults = {
            "business_invoice_issuer_legal_name": "Eventyay",
            "business_invoice_due_date_text": (
                "Payment is collected automatically on the due date."
            ),
            "business_invoice_section_order": ",".join(DEFAULT_SECTION_ORDER),
            **{
                f"business_invoice_section_label_{key}": label
                for key, label in DEFAULT_SECTION_LABELS.items()
            },
        }
        for key, value in defaults.items():
            if not self.initial.get(key):
                self.initial[key] = value

    def clean_business_invoice_section_order(self) -> str:
        value = self.cleaned_data["business_invoice_section_order"]
        keys = tuple(part.strip() for part in value.split(",") if part.strip())
        if len(keys) != len(DEFAULT_SECTION_ORDER) or set(keys) != set(
            DEFAULT_SECTION_ORDER
        ):
            raise forms.ValidationError(
                _("Use every supported section key exactly once.")
            )
        return ",".join(keys)
