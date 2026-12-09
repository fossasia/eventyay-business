from typing import Optional

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.timezone import now
from eventyay.base.models.choices import PriceModeChoices
from eventyay.base.models.organizer import OrganizerBillingModel

from .invoice_collection import process_business_payment_intent
from .invoicing_service import finalize_business_invoice, generate_invoice_number
from .models import (
    AddonDefinition,
    AddonPricingMode,
    AddonStatus,
    BillingInterval,
    BusinessInvoice,
    BusinessInvoiceLine,
    BusinessInvoiceStatus,
    EventAddon,
    InvoiceLineType,
    OrganizerAddon,
    Subscription,
    SubscriptionStatus,
    TierPrice,
    TierVersion,
    VoucherDiscountDuration,
)
from .platform_fee_ledger import organizer_consolidated_billing_enabled
from .services import invalidate_entitlement_cache, log_addon_lifecycle_action
from .signals import (
    addon_canceled,
    addon_purchased,
    record_automatic_collection_authorization,
    subscription_canceled,
    subscription_past_due,
    subscription_purchased,
    subscription_recovered,
)
from .stripe_objects import stripe_object_to_dict
from .vouchers import (
    CHECKOUT_SESSION_EXPIRY,
    VoucherQuote,
    attach_checkout_session,
    record_checkout_redemption,
    release_checkout_reservation,
    release_reservation,
    reserve_checkout_voucher,
)

logger = logging.getLogger(__name__)

try:
    from django_scopes import scopes_disabled
except ModuleNotFoundError as err:
    if err.name != "django_scopes":
        raise
    from contextlib import nullcontext as scopes_disabled

try:
    import stripe
except ImportError:
    stripe = None


def is_stripe_configured() -> bool:
    """Return True if Stripe secret key is available in Eventyay configuration."""
    if stripe is None:
        return False
    return bool(get_stripe_secret_key_safe())


def get_stripe_secret_key_safe() -> Optional[str]:
    """Return configured secret key, or None if not configured."""
    try:
        from eventyay.helpers.stripe_utils import get_stripe_secret_key

        return get_stripe_secret_key()
    except Exception:
        return None


def get_or_create_stripe_customer(organizer, user=None) -> Optional[str]:
    """
    Return the organizer's canonical Stripe customer from Core billing settings.

    Customer creation belongs to Core's organizer billing flow. This function keeps
    legacy subscription references synchronized but never creates a second customer.
    """
    secret_key = get_stripe_secret_key_safe()
    if not secret_key or stripe is None:
        return None

    stripe.api_key = secret_key

    billing = OrganizerBillingModel.objects.filter(organizer=organizer).first()
    if not billing or not billing.stripe_customer_id:
        raise ValidationError(
            "Complete the organizer billing settings in Core before checkout."
        )

    organizer.subscriptions.exclude(
        stripe_customer_id=billing.stripe_customer_id
    ).update(stripe_customer_id=billing.stripe_customer_id)
    return billing.stripe_customer_id


def sync_tier_price_to_stripe(tier_price: TierPrice) -> Optional[str]:
    """
    Ensure the Tier and TierPrice exist in Stripe as Product and Price.
    Returns the stripe_price_id.
    """
    secret_key = get_stripe_secret_key_safe()
    if not secret_key or stripe is None or not tier_price:
        return getattr(tier_price, "stripe_price_id", None)

    stripe.api_key = secret_key
    tier_version = tier_price.tier_version
    tier = tier_version.tier

    # 1. Product
    product_id = getattr(tier, "stripe_product_id", None)
    if not product_id:
        try:
            prod_kwargs = {
                "name": f"{tier.name} (v{tier_version.version})",
                "metadata": {
                    "tier_slug": tier.slug,
                    "tier_version": str(tier_version.version),
                },
            }
            if tier.description:
                prod_kwargs["description"] = tier.description
            prod = stripe.Product.create(**prod_kwargs)
            product_id = prod.id
            if hasattr(tier, "stripe_product_id"):
                tier.stripe_product_id = product_id
                tier.save(update_fields=["stripe_product_id", "updated_at"])
        except Exception as exc:
            logger.warning(
                "Failed to create Stripe product for tier %s: %s", tier.slug, exc
            )
            return getattr(tier_price, "stripe_price_id", None)

    # 2. Price
    if getattr(tier_price, "stripe_price_id", None):
        return tier_price.stripe_price_id

    amount_val = getattr(tier_price, "amount", None)
    if amount_val is None:
        amount_val = getattr(tier_price, "price", Decimal("0.00"))
    unit_amount = int(Decimal(str(amount_val)) * 100)
    interval_val = getattr(tier_price, "billing_interval", None) or getattr(
        tier_price, "interval", BillingInterval.MONTHLY
    )
    interval = (
        "month"
        if interval_val in ("month", "monthly", BillingInterval.MONTHLY)
        else "year"
    )

    try:
        price = stripe.Price.create(
            product=product_id,
            unit_amount=unit_amount,
            currency=(tier_price.currency or "usd").lower(),
            recurring={"interval": interval},
            metadata={
                "tier_price_id": str(tier_price.id),
                "tier_slug": tier.slug,
            },
        )
        tier_price.stripe_price_id = price.id
        tier_price.save(update_fields=["stripe_price_id"])
        return price.id
    except Exception as exc:
        logger.warning(
            "Failed to create Stripe price for tier price %s: %s", tier_price.id, exc
        )
        return None


def sync_addon_to_stripe(addon: AddonDefinition) -> Optional[str]:
    """
    Ensure the AddonDefinition exists in Stripe as Product and Price.
    Returns the stripe_price_id.
    """
    secret_key = get_stripe_secret_key_safe()
    if (
        not secret_key
        or stripe is None
        or not addon
        or not addon.price
        or addon.price <= 0
    ):
        return getattr(addon, "stripe_price_id", None)

    stripe.api_key = secret_key

    # 1. Product
    product_id = getattr(addon, "stripe_product_id", None)
    if not product_id:
        try:
            prod_kwargs = {
                "name": addon.name,
                "metadata": {
                    "addon_slug": addon.slug,
                    "capability": addon.capability,
                    "assignment_scope": addon.assignment_scope,
                },
            }
            if addon.description:
                prod_kwargs["description"] = addon.description
            prod = stripe.Product.create(**prod_kwargs)
            product_id = prod.id
            addon.stripe_product_id = product_id
            addon.save(update_fields=["stripe_product_id", "updated_at"])
        except Exception as exc:
            logger.warning(
                "Failed to create Stripe product for addon %s: %s", addon.slug, exc
            )
            return getattr(addon, "stripe_price_id", None)

    # 2. Price
    if getattr(addon, "stripe_price_id", None):
        return addon.stripe_price_id

    unit_amount = int(Decimal(str(addon.price)) * 100)
    price_kwargs = {
        "product": product_id,
        "unit_amount": unit_amount,
        "currency": (addon.currency or "usd").lower(),
        "metadata": {
            "addon_id": str(addon.id),
            "addon_slug": addon.slug,
        },
    }
    if addon.pricing_mode == AddonPricingMode.RECURRING:
        price_kwargs["recurring"] = {"interval": "month"}

    try:
        price = stripe.Price.create(**price_kwargs)
        addon.stripe_price_id = price.id
        addon.save(update_fields=["stripe_price_id", "updated_at"])
        return price.id
    except Exception as exc:
        logger.warning(
            "Failed to create Stripe price for addon %s: %s", addon.slug, exc
        )
        return None


def create_voucher_coupon(
    quote: VoucherQuote, currency: str, interval_months: int | None
) -> str:
    """Create a single-use Stripe coupon carrying a voucher discount.

    ``interval_months`` is the length of one billing period, or ``None`` for one-time payments.
    """
    voucher = quote.voucher
    params = {
        "name": f"Voucher {voucher.code}"[:40],
        "max_redemptions": 1,
        "metadata": {"invoice_voucher_id": str(voucher.pk)},
    }
    full_percent_discount = (
        voucher.price_mode == PriceModeChoices.PERCENT
        and quote.discount
        == (quote.amount * voucher.value / Decimal("100")).quantize(Decimal("0.01"))
    )
    if full_percent_discount:
        params["percent_off"] = float(voucher.value)
    else:
        params["amount_off"] = int(quote.discount * 100)
        params["currency"] = currency.lower()

    duration = quote.targets.duration
    # Stripe renews coupons without knowing the voucher budget, so a budgeted voucher only
    # discounts the first period.
    if (
        interval_months is None
        or duration == VoucherDiscountDuration.ONCE
        or voucher.budget is not None
    ):
        params["duration"] = "once"
    elif duration == VoucherDiscountDuration.REPEATING:
        params["duration"] = "repeating"
        params["duration_in_months"] = quote.targets.period_limit * interval_months
    else:
        params["duration"] = "forever"
    return stripe.Coupon.create(**params).id


def create_checkout_session(
    session_kwargs: dict,
    organizer,
    voucher_quote: VoucherQuote | None,
    currency: str,
    interval_months: int | None,
):
    """Create a Stripe Checkout session, reserving the voucher it is discounted with."""
    if voucher_quote is None:
        return stripe.checkout.Session.create(**session_kwargs)

    # Reserving locks the voucher and re-checks it, so concurrent checkouts cannot use it
    # more often than its redemption limit allows.
    reservation = reserve_checkout_voucher(voucher_quote, organizer)
    # The metadata dict is shared with subscription_data and payment_intent_data.
    session_kwargs["metadata"]["invoice_voucher_id"] = str(voucher_quote.voucher.pk)
    session_kwargs["metadata"]["voucher_reservation_id"] = str(reservation.pk)
    session_kwargs["expires_at"] = int((now() + CHECKOUT_SESSION_EXPIRY).timestamp())
    try:
        session_kwargs["discounts"] = [
            {"coupon": create_voucher_coupon(voucher_quote, currency, interval_months)}
        ]
        session = stripe.checkout.Session.create(**session_kwargs)
    except stripe.StripeError:
        release_reservation(reservation.pk)
        raise
    attach_checkout_session(reservation, session.id)
    return session


def create_addon_checkout_session(
    organizer,
    addon: AddonDefinition,
    user,
    quantity: int = 1,
    event=None,
    success_url: str = "",
    cancel_url: str = "",
    assignment=None,
    voucher_quote: VoucherQuote | None = None,
) -> Optional[str]:
    """
    Create a Stripe Checkout Session for an add-on purchase and return the session URL.
    """
    if organizer_consolidated_billing_enabled(organizer):
        raise ValidationError(
            "Legacy Stripe add-on checkout is disabled after billing cutover."
        )

    secret_key = get_stripe_secret_key_safe()
    if not secret_key or stripe is None:
        raise ValidationError("Stripe is not configured.")

    stripe.api_key = secret_key
    customer_id = get_or_create_stripe_customer(organizer, user=user)

    unit_amount = int(Decimal(str(addon.price)) * 100)
    currency = (addon.currency or "usd").lower()

    metadata = {
        "type": "addon_purchase",
        "scope": addon.assignment_scope,
        "organizer_slug": organizer.slug,
        "event_slug": event.slug if event else "",
        "addon_id": str(addon.pk),
        "quantity": str(quantity),
        "user_id": str(user.pk) if user else "",
        "assignment_id": str(assignment.pk) if assignment else "",
    }

    mode = (
        "subscription"
        if addon.pricing_mode == AddonPricingMode.RECURRING
        else "payment"
    )

    price_id = addon.stripe_price_id or sync_addon_to_stripe(addon)
    if price_id:
        line_items = [{"price": price_id, "quantity": quantity}]
    else:
        price_data = {
            "currency": currency,
            "unit_amount": unit_amount,
            "product_data": {"name": f"{addon.name} (Add-on)"},
        }
        if mode == "subscription":
            price_data["recurring"] = {"interval": "month"}
        line_items = [{"price_data": price_data, "quantity": quantity}]

    if success_url and "{CHECKOUT_SESSION_ID}" not in success_url:
        sep = "&" if "?" in success_url else "?"
        success_url = f"{success_url}{sep}session_id={{CHECKOUT_SESSION_ID}}"

    session_kwargs = {
        "line_items": line_items,
        "mode": mode,
        "success_url": success_url,
        "cancel_url": cancel_url,
        "metadata": metadata,
    }
    if customer_id:
        session_kwargs["customer"] = customer_id

    if mode == "subscription":
        session_kwargs["subscription_data"] = {
            "metadata": metadata,
        }
    else:
        session_kwargs["payment_intent_data"] = {
            "metadata": metadata,
            "setup_future_usage": "off_session",
        }

    session = create_checkout_session(
        session_kwargs,
        organizer,
        voucher_quote,
        currency,
        interval_months=1 if mode == "subscription" else None,
    )
    return session.url


def _stripe_object_value(obj, key):
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)


def _stripe_object_id(obj) -> str:
    if isinstance(obj, str):
        return obj
    return _stripe_object_value(obj, "id") or ""


# Stripe API 2025-03-31 (basil) removed Invoice.payment_intent in favour of
# Invoice.payments, and moved Subscription.current_period_* onto the items.
INVOICE_PAYMENTS_API_VERSION = "2025-03-31"


def _api_version_uses_invoice_payments(version: Optional[str]) -> bool:
    """Return True if ``version`` no longer exposes Invoice.payment_intent."""
    if not version:
        # No explicit version: the SDK falls back to its own default.
        version = getattr(
            getattr(getattr(stripe, "_api_version", None), "_ApiVersion", None),
            "CURRENT",
            "",
        )
    return bool(version) and version[:10] >= INVOICE_PAYMENTS_API_VERSION


def subscription_period_timestamps(subscription):
    """Return ``(start, end)`` unix timestamps of a Stripe subscription.

    Older API versions expose the period on the subscription itself, newer
    ones only on its items. Works for dicts and StripeObjects.
    """
    start = _stripe_object_value(subscription, "current_period_start")
    end = _stripe_object_value(subscription, "current_period_end")
    if not (start and end):
        items = _stripe_object_value(subscription, "items")
        data = _stripe_object_value(items, "data") or []
        if data:
            start = start or _stripe_object_value(data[0], "current_period_start")
            end = end or _stripe_object_value(data[0], "current_period_end")
    return start, end


def _invoice_payments_method_id(stripe_client, invoice_id: str) -> str:
    """Find the payment method used for an invoice on newer API versions."""
    if not invoice_id:
        return ""
    payments = stripe_client.invoice_payments.list(
        {
            "invoice": invoice_id,
            "expand": ["data.payment.payment_intent.payment_method"],
        }
    )
    for invoice_payment in _stripe_object_value(payments, "data") or []:
        payment = _stripe_object_value(invoice_payment, "payment")
        intent = _stripe_object_value(payment, "payment_intent")
        method_id = _stripe_object_id(_stripe_object_value(intent, "payment_method"))
        if method_id:
            return method_id
    return ""


def sync_checkout_payment_method(organizer, session_data: dict) -> Optional[str]:
    """Persist the reusable payment method collected by a completed checkout."""
    customer_id = _stripe_object_id(session_data.get("customer"))
    billing = OrganizerBillingModel.objects.filter(
        organizer=organizer,
        stripe_customer_id=customer_id,
    ).first()
    if not billing:
        return None

    payment_intent = session_data.get("payment_intent")
    subscription = session_data.get("subscription")
    payment_method_id = _stripe_object_id(
        _stripe_object_value(payment_intent, "payment_method")
    ) or _stripe_object_id(_stripe_object_value(subscription, "default_payment_method"))

    if not payment_method_id:
        secret_key = get_stripe_secret_key_safe()
        if not secret_key or stripe is None:
            return None
        # StripeClient ignores the global stripe.api_version, and newer API
        # versions drop Invoice.payment_intent, which is expanded below.
        stripe_client = stripe.StripeClient(
            secret_key, stripe_version=stripe.api_version
        )
        try:
            if payment_intent:
                payment_intent = stripe_client.payment_intents.retrieve(
                    _stripe_object_id(payment_intent)
                )
                payment_method_id = _stripe_object_id(
                    _stripe_object_value(payment_intent, "payment_method")
                )
            elif subscription:
                uses_invoice_payments = _api_version_uses_invoice_payments(
                    stripe.api_version
                )
                subscription = stripe_client.subscriptions.retrieve(
                    _stripe_object_id(subscription),
                    {
                        "expand": (
                            ["latest_invoice"]
                            if uses_invoice_payments
                            else ["latest_invoice.payment_intent.payment_method"]
                        )
                    },
                )
                payment_method_id = _stripe_object_id(
                    _stripe_object_value(subscription, "default_payment_method")
                )
                latest_invoice = _stripe_object_value(subscription, "latest_invoice")
                if uses_invoice_payments:
                    if not payment_method_id:
                        payment_method_id = _invoice_payments_method_id(
                            stripe_client, _stripe_object_id(latest_invoice)
                        )
                else:
                    if not payment_method_id and isinstance(latest_invoice, str):
                        latest_invoice = stripe_client.invoices.retrieve(
                            latest_invoice,
                            {"expand": ["payment_intent.payment_method"]},
                        )
                    invoice_payment_intent = _stripe_object_value(
                        latest_invoice, "payment_intent"
                    )
                    if not payment_method_id and isinstance(
                        invoice_payment_intent, str
                    ):
                        invoice_payment_intent = stripe_client.payment_intents.retrieve(
                            invoice_payment_intent
                        )
                    if not payment_method_id:
                        payment_method_id = _stripe_object_id(
                            _stripe_object_value(
                                invoice_payment_intent, "payment_method"
                            )
                        )
            if not payment_method_id:
                customer = stripe_client.customers.retrieve(customer_id)
                invoice_settings = _stripe_object_value(customer, "invoice_settings")
                payment_method_id = _stripe_object_id(
                    _stripe_object_value(invoice_settings, "default_payment_method")
                )
        except stripe.StripeError as exc:
            logger.warning(
                "Could not sync the saved payment method for organizer %s: %s",
                organizer.pk,
                exc,
            )
            return None

    if payment_method_id and billing.stripe_payment_method_id != payment_method_id:
        billing.stripe_payment_method_id = payment_method_id
        billing.save(update_fields=["stripe_payment_method_id"])
    return payment_method_id or None


def cancel_legacy_subscription_after_cutover(stripe_subscription_id: str) -> None:
    """Cancel a legacy subscription that completed after organizer cutover."""
    secret_key = get_stripe_secret_key_safe()
    if not secret_key or stripe is None:
        raise ValidationError(
            "Stripe must be configured to cancel a post-cutover subscription."
        )
    stripe.api_key = secret_key
    stripe.Subscription.cancel(stripe_subscription_id)


def create_subscription_checkout_session(
    organizer,
    tier_price: TierPrice,
    user,
    success_url: str = "",
    cancel_url: str = "",
    voucher_quote: VoucherQuote | None = None,
) -> Optional[str]:
    """
    Create a Stripe Checkout Session for a Tier subscription and return the session URL.
    """
    if organizer_consolidated_billing_enabled(organizer):
        raise ValidationError(
            "Legacy Stripe subscription checkout is disabled after billing cutover."
        )

    secret_key = get_stripe_secret_key_safe()
    if not secret_key or stripe is None:
        raise ValidationError("Stripe is not configured.")

    stripe.api_key = secret_key
    customer_id = get_or_create_stripe_customer(organizer, user=user)
    billing = OrganizerBillingModel.objects.filter(organizer=organizer).first()
    if billing and billing.stripe_payment_method_id and billing.stripe_setup_intent_id:
        # SetupIntents save this method for off-session use, but Stripe Checkout
        # only displays saved methods marked as reusable in checkout flows.
        # Match the current method to the completed SetupIntent to distinguish
        # billing-settings consent from methods collected by Checkout.
        try:
            setup_intent = stripe.SetupIntent.retrieve(billing.stripe_setup_intent_id)
            setup_intent_payment_method_id = _stripe_object_id(
                _stripe_object_value(setup_intent, "payment_method")
            )
            if (
                _stripe_object_value(setup_intent, "status") == "succeeded"
                and setup_intent_payment_method_id == billing.stripe_payment_method_id
            ):
                stripe.PaymentMethod.modify(
                    billing.stripe_payment_method_id,
                    allow_redisplay="always",
                )
        except stripe.StripeError as exc:
            logger.warning(
                "Could not prepare the saved payment method for Checkout for organizer %s: %s",
                organizer.pk,
                exc,
            )

    amount_val = getattr(tier_price, "amount", None)
    if amount_val is None:
        amount_val = getattr(tier_price, "price", Decimal("0.00"))
    unit_amount = int(Decimal(str(amount_val)) * 100)
    currency = (tier_price.currency or "usd").lower()
    interval_val = getattr(tier_price, "billing_interval", None) or getattr(
        tier_price, "interval", BillingInterval.MONTHLY
    )
    interval = (
        "month"
        if interval_val in ("month", "monthly", BillingInterval.MONTHLY)
        else "year"
    )

    metadata = {
        "type": "subscription",
        "scope": "organizer",
        "organizer_slug": organizer.slug,
        "tier_price_id": str(tier_price.pk),
        "tier_version_id": str(tier_price.tier_version.pk),
        "user_id": str(user.pk) if user else "",
    }

    price_id = tier_price.stripe_price_id or sync_tier_price_to_stripe(tier_price)
    if price_id:
        line_items = [{"price": price_id, "quantity": 1}]
    else:
        price_data = {
            "currency": currency,
            "unit_amount": unit_amount,
            "product_data": {"name": f"{tier_price.tier_version.tier.name} Plan"},
            "recurring": {"interval": interval},
        }
        line_items = [{"price_data": price_data, "quantity": 1}]

    if success_url and "{CHECKOUT_SESSION_ID}" not in success_url:
        sep = "&" if "?" in success_url else "?"
        success_url = f"{success_url}{sep}session_id={{CHECKOUT_SESSION_ID}}"

    session_kwargs = {
        "line_items": line_items,
        "mode": "subscription",
        "success_url": success_url,
        "cancel_url": cancel_url,
        "metadata": metadata,
        "subscription_data": {
            "metadata": metadata,
        },
    }
    if customer_id:
        session_kwargs["customer"] = customer_id

    session = create_checkout_session(
        session_kwargs,
        organizer,
        voucher_quote,
        currency,
        interval_months=1 if interval == "month" else 12,
    )
    return session.url


def process_webhook_event(event_type: str, data_object: dict):
    """
    Process incoming verified Stripe webhook event.
    """
    data_object = stripe_object_to_dict(data_object)
    if event_type == "checkout.session.completed":
        return process_checkout_session_completed(data_object)
    elif event_type == "checkout.session.expired":
        return release_checkout_reservation(data_object)
    elif event_type in (
        "payment_intent.succeeded",
        "payment_intent.processing",
        "payment_intent.payment_failed",
        "payment_intent.requires_action",
        "payment_intent.canceled",
    ):
        return process_business_payment_intent(data_object)
    elif event_type in (
        "customer.subscription.updated",
        "customer.subscription.deleted",
    ):
        return process_subscription_change(event_type, data_object)
    elif event_type == "invoice.payment_failed":
        return process_invoice_payment_failed(data_object)
    elif event_type == "invoice.paid":
        return process_invoice_paid(data_object)
    return None


def process_checkout_session_completed(session_data: dict):
    """
    Handle checkout.session.completed for add-on purchases and subscriptions.
    """
    metadata = session_data.get("metadata", {})
    item_type = metadata.get("type")

    if item_type == "addon_purchase":
        purchase = process_addon_checkout_completed(session_data)
    elif item_type == "subscription":
        purchase = process_subscription_checkout_completed(session_data)
    else:
        return None
    record_checkout_redemption(session_data, purchase)
    return purchase


def _record_checkout_invoice_for_subscription(
    organizer,
    subscription: Subscription,
    tier_version: TierVersion,
    tier_price: Optional[TierPrice],
    session_data: dict,
    user=None,
) -> Optional[BusinessInvoice]:
    """
    Creates a BusinessInvoice and BusinessInvoiceLine (status=PAID)
    for a completed subscription checkout session. Idempotent.
    """
    currency = (
        session_data.get("currency")
        or (tier_price.currency if tier_price else None)
        or subscription.currency
        or "USD"
    ).upper()

    amount_total = session_data.get("amount_total")
    if "recovered_invoice" in session_data:
        invoice = session_data["recovered_invoice"]
        if not invoice:
            return None
        currency = invoice["currency"].upper()
        total = Decimal(invoice["amount_paid"]).scaleb(
            -settings.CURRENCY_PLACES.get(currency, 2)
        )
    elif amount_total is not None:
        try:
            total = (Decimal(str(amount_total)) / Decimal("100")).quantize(
                Decimal("0.01")
            )
        except Exception:
            total = getattr(tier_price, "amount", Decimal("0.00"))
    elif tier_price and tier_price.amount is not None:
        total = tier_price.amount
    else:
        total = Decimal("0.00")

    if total <= Decimal("0.00") and "recovered_invoice" not in session_data:
        return None

    stripe_sub_id = session_data.get("subscription")
    stripe_pi_id = session_data.get("payment_intent")
    stripe_invoice_id = session_data.get("invoice")

    if hasattr(stripe_invoice_id, "id"):
        stripe_invoice_id = stripe_invoice_id.id
    if hasattr(stripe_pi_id, "id"):
        stripe_pi_id = stripe_pi_id.id

    if not stripe_invoice_id and stripe_sub_id and stripe:
        try:
            secret_key = get_stripe_secret_key_safe()
            if secret_key:
                stripe.api_key = secret_key
                s_sub = stripe.Subscription.retrieve(stripe_sub_id)
                latest_inv = getattr(s_sub, "latest_invoice", None)
                if hasattr(latest_inv, "id"):
                    stripe_invoice_id = latest_inv.id
                elif isinstance(latest_inv, str):
                    stripe_invoice_id = latest_inv
        except Exception:
            pass

    if stripe_invoice_id:
        existing = BusinessInvoice.objects.filter(
            stripe_invoice_id=stripe_invoice_id
        ).first()
        if existing:
            return existing

    if stripe_pi_id:
        existing = BusinessInvoice.objects.filter(
            stripe_payment_intent_id=stripe_pi_id
        ).first()
        if existing:
            return existing

    # A recovered Stripe period describes the paid invoice even when the stored
    # subscription period is newer and was left untouched.
    start_date = session_data.get("period_start") or subscription.starts_at or now()
    end_date = (
        session_data.get("period_end")
        or subscription.ends_at
        or (start_date + timedelta(days=30))
    )

    existing_period = BusinessInvoice.objects.filter(
        organizer=organizer,
        billing_period_start=start_date,
        billing_period_end=end_date,
    ).first()
    if existing_period:
        if stripe_invoice_id and not existing_period.stripe_invoice_id:
            existing_period.stripe_invoice_id = stripe_invoice_id
            existing_period.save(update_fields=["stripe_invoice_id"])
        if stripe_pi_id and not existing_period.stripe_payment_intent_id:
            existing_period.stripe_payment_intent_id = stripe_pi_id
            existing_period.save(update_fields=["stripe_payment_intent_id"])
        return existing_period

    invoice_num = generate_invoice_number(organizer, start_date)
    invoice = BusinessInvoice.objects.create(
        organizer=organizer,
        invoice_number=invoice_num,
        billing_period_start=start_date,
        billing_period_end=end_date,
        currency=currency,
        status=BusinessInvoiceStatus.PAID,
        subtotal=total,
        tax=Decimal("0.00"),
        total=total,
        stripe_payment_intent_id=stripe_pi_id,
        stripe_invoice_id=stripe_invoice_id,
    )

    interval_disp = (
        subscription.get_billing_interval_display()
        if hasattr(subscription, "get_billing_interval_display")
        else subscription.billing_interval
    )
    desc = f"Plan Subscription: {tier_version.tier.name} ({interval_disp})"
    BusinessInvoiceLine.objects.create(
        invoice=invoice,
        line_type=InvoiceLineType.SUBSCRIPTION,
        description=desc,
        quantity=Decimal("1.00"),
        unit_price=total,
        amount=total,
        service_period_start=start_date,
        service_period_end=end_date,
        tier_version=tier_version,
        usage_reference=f"subscription_{subscription.pk}",
        calculation_metadata={
            "subscription_id": subscription.pk,
            "tier_slug": tier_version.tier.slug,
            "tier_name": tier_version.tier.name,
            "tier_version": tier_version.version,
            "billing_interval": str(subscription.billing_interval),
            "stripe_subscription_id": stripe_sub_id,
            "stripe_checkout_session_id": session_data.get("id"),
        },
    )
    logger.info(
        "Created BusinessInvoice %s (%s %s) for subscription %s",
        invoice_num,
        total,
        currency,
        subscription.pk,
    )
    return finalize_business_invoice(invoice)


def _record_checkout_invoice_for_addon(
    organizer,
    assignment,
    addon: AddonDefinition,
    quantity: int,
    session_data: dict,
    event=None,
    user=None,
) -> Optional[BusinessInvoice]:
    """
    Creates a BusinessInvoice and BusinessInvoiceLine (status=PAID)
    for a completed add-on checkout session. Idempotent.
    """
    amount_total = session_data.get("amount_total")
    if amount_total is not None:
        try:
            total = (Decimal(str(amount_total)) / Decimal("100")).quantize(
                Decimal("0.01")
            )
        except Exception:
            total = (Decimal(str(addon.price)) * Decimal(quantity)).quantize(
                Decimal("0.01")
            )
    elif assignment.price is not None:
        total = (Decimal(str(assignment.price)) * Decimal(quantity)).quantize(
            Decimal("0.01")
        )
    elif addon.price is not None:
        total = (Decimal(str(addon.price)) * Decimal(quantity)).quantize(
            Decimal("0.01")
        )
    else:
        total = Decimal("0.00")

    if total <= Decimal("0.00"):
        return None

    currency = (
        session_data.get("currency") or assignment.currency or addon.currency or "USD"
    ).upper()

    stripe_pi_id = session_data.get("payment_intent")
    stripe_sub_id = session_data.get("subscription")
    stripe_invoice_id = session_data.get("invoice")

    if hasattr(stripe_invoice_id, "id"):
        stripe_invoice_id = stripe_invoice_id.id
    if hasattr(stripe_pi_id, "id"):
        stripe_pi_id = stripe_pi_id.id

    if stripe_invoice_id:
        existing = BusinessInvoice.objects.filter(
            stripe_invoice_id=stripe_invoice_id
        ).first()
        if existing:
            return existing

    if stripe_pi_id:
        existing = BusinessInvoice.objects.filter(
            stripe_payment_intent_id=stripe_pi_id
        ).first()
        if existing:
            return existing

    start_date = assignment.starts_at or now()
    end_date = assignment.ends_at or (start_date + timedelta(days=30))

    existing_period = BusinessInvoice.objects.filter(
        organizer=organizer,
        billing_period_start=start_date,
        billing_period_end=end_date,
    ).first()
    if existing_period:
        if stripe_invoice_id and not existing_period.stripe_invoice_id:
            existing_period.stripe_invoice_id = stripe_invoice_id
            existing_period.save(update_fields=["stripe_invoice_id"])
        if stripe_pi_id and not existing_period.stripe_payment_intent_id:
            existing_period.stripe_payment_intent_id = stripe_pi_id
            existing_period.save(update_fields=["stripe_payment_intent_id"])
        return existing_period

    invoice_num = generate_invoice_number(organizer, start_date)
    invoice = BusinessInvoice.objects.create(
        organizer=organizer,
        invoice_number=invoice_num,
        billing_period_start=start_date,
        billing_period_end=end_date,
        currency=currency,
        status=BusinessInvoiceStatus.PAID,
        subtotal=total,
        tax=Decimal("0.00"),
        total=total,
        stripe_payment_intent_id=stripe_pi_id,
        stripe_invoice_id=stripe_invoice_id,
    )

    unit_price = (total / Decimal(quantity)).quantize(Decimal("0.01"))
    BusinessInvoiceLine.objects.create(
        invoice=invoice,
        event=event,
        line_type=InvoiceLineType.ADDON,
        description=f"Add-on: {addon.name} (x{quantity})",
        quantity=Decimal(str(quantity)),
        unit_price=unit_price,
        amount=total,
        service_period_start=start_date,
        service_period_end=end_date,
        addon=addon,
        usage_reference=f"addon_assignment_{assignment.pk}",
        calculation_metadata={
            "assignment_id": assignment.pk,
            "addon_id": addon.pk,
            "addon_slug": addon.slug,
            "addon_name": addon.name,
            "quantity": int(quantity),
            "stripe_subscription_id": stripe_sub_id,
            "stripe_payment_intent_id": stripe_pi_id,
            "stripe_checkout_session_id": session_data.get("id"),
        },
    )
    logger.info(
        "Created BusinessInvoice %s (%s %s) for add-on %s",
        invoice_num,
        total,
        currency,
        addon.slug,
    )
    return finalize_business_invoice(invoice)


def process_addon_checkout_completed(session_data: dict):
    from eventyay.base.models import Event, Organizer, User

    metadata = session_data.get("metadata", {})
    organizer_slug = metadata.get("organizer_slug")
    event_slug = metadata.get("event_slug")
    addon_id = metadata.get("addon_id")
    assignment_id = metadata.get("assignment_id")
    quantity = int(metadata.get("quantity", 1))
    user_id = metadata.get("user_id")

    stripe_sub_id = session_data.get("subscription")
    stripe_pi_id = session_data.get("payment_intent")

    with scopes_disabled():
        try:
            organizer = Organizer.objects.get(slug=organizer_slug)
        except Organizer.DoesNotExist:
            logger.error("Organizer %s not found for checkout session", organizer_slug)
            return None

        event = None
        if event_slug:
            try:
                event = Event.objects.get(organizer=organizer, slug=event_slug)
            except Event.DoesNotExist:
                logger.error("Event %s not found for checkout session", event_slug)
                return None

        try:
            addon = AddonDefinition.objects.get(pk=addon_id)
        except AddonDefinition.DoesNotExist:
            logger.error("Addon %s not found for checkout session", addon_id)
            return None

        user = None
        if user_id:
            user = User.objects.filter(pk=user_id).first()

        current_time = now()
        ends_at = (
            current_time + timedelta(days=30)
            if addon.pricing_mode == AddonPricingMode.RECURRING
            else None
        )

        with transaction.atomic():
            organizer = Organizer.objects.select_for_update().get(pk=organizer.pk)
            consolidated_billing = organizer_consolidated_billing_enabled(organizer)
            if stripe_sub_id and consolidated_billing:
                cancel_legacy_subscription_after_cutover(stripe_sub_id)
                if assignment_id:
                    model_cls = EventAddon if event else OrganizerAddon
                    model_cls.objects.filter(
                        pk=assignment_id, status=AddonStatus.PENDING
                    ).delete()
                logger.warning(
                    "Canceled post-cutover legacy add-on subscription %s for organizer %s",
                    stripe_sub_id,
                    organizer.pk,
                )
                return None

            model_cls = EventAddon if event else OrganizerAddon
            processed_assignment = None
            if assignment_id:
                processed_assignment = (
                    model_cls.objects.filter(
                        pk=assignment_id,
                    )
                    .exclude(status=AddonStatus.PENDING)
                    .first()
                )
            if not processed_assignment and (stripe_sub_id or stripe_pi_id):
                processed_assignments = model_cls.objects.filter(
                    addon=addon,
                    **({"event": event} if event else {"organizer": organizer}),
                ).exclude(status=AddonStatus.PENDING)
                if stripe_sub_id:
                    processed_assignments = processed_assignments.filter(
                        stripe_subscription_id=stripe_sub_id
                    )
                else:
                    processed_assignments = processed_assignments.filter(
                        stripe_payment_intent_id=stripe_pi_id
                    )
                processed_assignment = processed_assignments.first()
            if processed_assignment:
                _record_checkout_invoice_for_addon(
                    organizer=organizer,
                    assignment=processed_assignment,
                    addon=addon,
                    quantity=quantity,
                    session_data=session_data,
                    event=event,
                    user=user,
                )
                return processed_assignment

            if not consolidated_billing:
                payment_method_id = sync_checkout_payment_method(
                    organizer, session_data
                )
                if payment_method_id:
                    record_automatic_collection_authorization(
                        organizer=organizer,
                        user=user,
                        stripe_customer_id=session_data.get("customer", ""),
                    )

            if assignment_id:
                # Update existing pending assignment
                assignment = (
                    model_cls.objects.select_for_update()
                    .filter(pk=assignment_id)
                    .first()
                )
                if assignment:
                    if assignment.status == AddonStatus.ACTIVE:
                        # Idempotent: already activated
                        _record_checkout_invoice_for_addon(
                            organizer=organizer,
                            assignment=assignment,
                            addon=addon,
                            quantity=quantity,
                            session_data=session_data,
                            event=event,
                            user=user,
                        )
                        return assignment
                    assignment.status = AddonStatus.ACTIVE
                    assignment.starts_at = current_time
                    assignment.ends_at = ends_at
                    assignment.stripe_subscription_id = stripe_sub_id
                    assignment.stripe_payment_intent_id = stripe_pi_id
                    assignment.save()
                    log_addon_lifecycle_action(
                        assignment,
                        "purchased_via_stripe",
                        user=user,
                        data=metadata,
                    )
                    invalidate_entitlement_cache(organizer=organizer, event=event)
                    addon_purchased.send(sender=model_cls, instance=assignment)
                    _record_checkout_invoice_for_addon(
                        organizer=organizer,
                        assignment=assignment,
                        addon=addon,
                        quantity=quantity,
                        session_data=session_data,
                        event=event,
                        user=user,
                    )
                    return assignment

            # Idempotency check by stripe IDs
            if event:
                existing = EventAddon.objects.filter(
                    event=event,
                    addon=addon,
                    status=AddonStatus.ACTIVE,
                )
                if stripe_sub_id:
                    existing = existing.filter(stripe_subscription_id=stripe_sub_id)
                elif stripe_pi_id:
                    existing = existing.filter(stripe_payment_intent_id=stripe_pi_id)
                if existing.exists():
                    assignment = existing.first()
                    _record_checkout_invoice_for_addon(
                        organizer=organizer,
                        assignment=assignment,
                        addon=addon,
                        quantity=quantity,
                        session_data=session_data,
                        event=event,
                        user=user,
                    )
                    return assignment

                assignment = EventAddon.objects.create(
                    event=event,
                    addon=addon,
                    quantity=quantity,
                    capability=addon.capability,
                    entitlement_value=addon.entitlement_value,
                    price=addon.price,
                    currency=addon.currency,
                    starts_at=current_time,
                    ends_at=ends_at,
                    status=AddonStatus.ACTIVE,
                    stripe_subscription_id=stripe_sub_id,
                    stripe_payment_intent_id=stripe_pi_id,
                )
                log_addon_lifecycle_action(
                    assignment,
                    "purchased_via_stripe",
                    user=user,
                    data=metadata,
                )
                invalidate_entitlement_cache(organizer=organizer, event=event)
                addon_purchased.send(sender=EventAddon, instance=assignment)
                _record_checkout_invoice_for_addon(
                    organizer=organizer,
                    assignment=assignment,
                    addon=addon,
                    quantity=quantity,
                    session_data=session_data,
                    event=event,
                    user=user,
                )
                return assignment
            else:
                existing = OrganizerAddon.objects.filter(
                    organizer=organizer,
                    addon=addon,
                    status=AddonStatus.ACTIVE,
                )
                if stripe_sub_id:
                    existing = existing.filter(stripe_subscription_id=stripe_sub_id)
                elif stripe_pi_id:
                    existing = existing.filter(stripe_payment_intent_id=stripe_pi_id)
                if existing.exists():
                    assignment = existing.first()
                    _record_checkout_invoice_for_addon(
                        organizer=organizer,
                        assignment=assignment,
                        addon=addon,
                        quantity=quantity,
                        session_data=session_data,
                        event=event,
                        user=user,
                    )
                    return assignment

                assignment = OrganizerAddon.objects.create(
                    organizer=organizer,
                    addon=addon,
                    quantity=quantity,
                    capability=addon.capability,
                    entitlement_value=addon.entitlement_value,
                    price=addon.price,
                    currency=addon.currency,
                    starts_at=current_time,
                    ends_at=ends_at,
                    status=AddonStatus.ACTIVE,
                    stripe_subscription_id=stripe_sub_id,
                    stripe_payment_intent_id=stripe_pi_id,
                )
                log_addon_lifecycle_action(
                    assignment,
                    "purchased_via_stripe",
                    user=user,
                    data=metadata,
                )
                invalidate_entitlement_cache(organizer=organizer)
                addon_purchased.send(sender=OrganizerAddon, instance=assignment)
                _record_checkout_invoice_for_addon(
                    organizer=organizer,
                    assignment=assignment,
                    addon=addon,
                    quantity=quantity,
                    session_data=session_data,
                    event=event,
                    user=user,
                )
                return assignment


def process_subscription_checkout_completed(session_data: dict):
    from eventyay.base.models import Organizer, User

    metadata = session_data.get("metadata", {})
    organizer_slug = metadata.get("organizer_slug")
    tier_price_id = metadata.get("tier_price_id")
    tier_version_id = metadata.get("tier_version_id")
    user_id = metadata.get("user_id")

    stripe_customer_id = session_data.get("customer")
    stripe_sub_id = session_data.get("subscription")

    with scopes_disabled():
        try:
            organizer = Organizer.objects.get(slug=organizer_slug)
        except Organizer.DoesNotExist:
            logger.error(
                "Organizer %s not found for subscription checkout",
                organizer_slug,
            )
            return None

        tier_price = TierPrice.objects.filter(pk=tier_price_id).first()
        tier_version = (
            TierVersion.objects.filter(pk=tier_version_id).first()
            if tier_version_id
            else (tier_price.tier_version if tier_price else None)
        )
        if not tier_version:
            logger.error("TierVersion not found for checkout session")
            return None

        user = None
        if user_id:
            user = User.objects.filter(pk=user_id).first()

        current_time = session_data.get("period_start") or now()
        interval_val = (
            getattr(tier_price, "billing_interval", None)
            or getattr(tier_price, "interval", None)
            or BillingInterval.MONTHLY
        )
        ends_at = session_data.get("period_end") or current_time + (
            timedelta(days=365)
            if interval_val in ("year", "annual", BillingInterval.ANNUAL)
            else timedelta(days=30)
        )

        with transaction.atomic():
            organizer = Organizer.objects.select_for_update().get(pk=organizer.pk)
            if organizer_consolidated_billing_enabled(organizer):
                if stripe_sub_id:
                    cancel_legacy_subscription_after_cutover(stripe_sub_id)
                    logger.warning(
                        "Canceled post-cutover legacy plan subscription %s for organizer %s",
                        stripe_sub_id,
                        organizer.pk,
                    )
                return None

            processed_sub = None
            if stripe_sub_id:
                processed_sub = (
                    Subscription.objects.select_for_update()
                    .filter(
                        organizer=organizer,
                        stripe_subscription_id=stripe_sub_id,
                    )
                    .exclude(status=SubscriptionStatus.PENDING)
                    .first()
                )
            if processed_sub:
                # Recovered periods apply to any matching local status (e.g.
                # PAST_DUE/EXPIRED). Stripe's period replaces a checkout-time
                # estimate, which is usually later than Stripe's real end.
                if "period_start" in session_data:
                    processed_sub.starts_at = current_time
                    processed_sub.ends_at = ends_at
                    processed_sub.save(update_fields=["starts_at", "ends_at"])
                _record_checkout_invoice_for_subscription(
                    organizer=organizer,
                    subscription=processed_sub,
                    tier_version=tier_version,
                    tier_price=tier_price,
                    session_data=session_data,
                    user=user,
                )
                return processed_sub

            # Check existing subscription
            sub = (
                Subscription.objects.select_for_update()
                .filter(
                    organizer=organizer,
                    status__in=[
                        SubscriptionStatus.ACTIVE,
                        SubscriptionStatus.PENDING,
                    ],
                )
                .first()
            )

            if sub:
                if (
                    sub.stripe_subscription_id == stripe_sub_id
                    and sub.status == SubscriptionStatus.ACTIVE
                ):
                    # Idempotent: subscription already active, ensure invoice is recorded
                    _record_checkout_invoice_for_subscription(
                        organizer=organizer,
                        subscription=sub,
                        tier_version=tier_version,
                        tier_price=tier_price,
                        session_data=session_data,
                        user=user,
                    )
                    return sub

            payment_method_id = sync_checkout_payment_method(organizer, session_data)
            if payment_method_id:
                record_automatic_collection_authorization(
                    organizer=organizer,
                    user=user,
                    stripe_customer_id=stripe_customer_id or "",
                )

            if sub:
                old_stripe_sub_id = sub.stripe_subscription_id
                if (
                    old_stripe_sub_id
                    and stripe_sub_id
                    and old_stripe_sub_id != stripe_sub_id
                ):
                    try:
                        import stripe

                        secret_key = get_stripe_secret_key_safe()
                        if secret_key:
                            stripe.api_key = secret_key
                            stripe.Subscription.cancel(old_stripe_sub_id)
                    except Exception as exc:
                        logger.warning(
                            "Failed to cancel old Stripe subscription %s: %s",
                            old_stripe_sub_id,
                            exc,
                        )
                        snapshot = dict(sub.configuration_snapshot or {})
                        failed_cancellations = set(
                            snapshot.get("uncanceled_stripe_subscription_ids", [])
                        )
                        failed_cancellations.add(old_stripe_sub_id)
                        snapshot["uncanceled_stripe_subscription_ids"] = sorted(
                            failed_cancellations
                        )
                        sub.configuration_snapshot = snapshot

                sub.tier_version = tier_version
                sub.status = SubscriptionStatus.ACTIVE
                sub.billing_interval = interval_val
                sub.currency = tier_price.currency if tier_price else "USD"
                sub.starts_at = current_time
                sub.ends_at = ends_at
                sub.stripe_customer_id = stripe_customer_id or sub.stripe_customer_id
                sub.stripe_subscription_id = stripe_sub_id or sub.stripe_subscription_id
                sub.pending_tier_version = None
                sub.pending_billing_interval = None
                sub.pending_change_at = None
                sub.past_due_since = None
                sub.save()
            else:
                sub = Subscription.objects.create(
                    organizer=organizer,
                    tier_version=tier_version,
                    status=SubscriptionStatus.ACTIVE,
                    billing_interval=interval_val,
                    currency=tier_price.currency if tier_price else "USD",
                    starts_at=current_time,
                    ends_at=ends_at,
                    stripe_customer_id=stripe_customer_id,
                    stripe_subscription_id=stripe_sub_id,
                )

            invalidate_entitlement_cache(organizer=organizer)
            subscription_purchased.send(sender=Subscription, instance=sub, user=user)
            _record_checkout_invoice_for_subscription(
                organizer=organizer,
                subscription=sub,
                tier_version=tier_version,
                tier_price=tier_price,
                session_data=session_data,
                user=user,
            )
            return sub


def process_subscription_change(event_type: str, sub_data: dict):
    """
    Handle customer.subscription.updated and customer.subscription.deleted.
    """
    stripe_sub_id = sub_data.get("id")
    if not stripe_sub_id:
        return

    stripe_status = sub_data.get("status")  # active, past_due, canceled, unpaid
    period_end_ts = subscription_period_timestamps(sub_data)[1]
    period_end = (
        datetime.fromtimestamp(period_end_ts, tz=timezone.utc)
        if period_end_ts
        else None
    )

    with scopes_disabled():
        with transaction.atomic():
            # 1. Check subscriptions
            sub = (
                Subscription.objects.select_for_update()
                .filter(stripe_subscription_id=stripe_sub_id)
                .first()
            )
            if sub:
                previous_status = sub.status
                is_downgrading = False
                if (
                    event_type == "customer.subscription.deleted"
                    or stripe_status == "canceled"
                ):
                    pending_version = sub.pending_tier_version
                    pending_is_free = bool(
                        pending_version
                        and (
                            pending_version.tier.slug.lower() == "free"
                            or not pending_version.prices.filter(
                                active=True,
                                amount__gt=0,
                            ).exists()
                        )
                    )
                    if pending_is_free:
                        sub.tier_version = pending_version
                        if sub.pending_billing_interval:
                            sub.billing_interval = sub.pending_billing_interval
                        sub.status = SubscriptionStatus.ACTIVE
                        sub.starts_at = sub.pending_change_at or now()
                        sub.ends_at = None
                        sub.cancel_at = None
                        sub.stripe_subscription_id = None
                        sub.pending_tier_version = None
                        sub.pending_billing_interval = None
                        sub.pending_change_at = None
                        is_downgrading = True
                    else:
                        sub.status = SubscriptionStatus.CANCELED
                        sub.cancel_at = now()
                elif stripe_status in ("past_due", "unpaid"):
                    sub.status = SubscriptionStatus.PAST_DUE
                    if not sub.past_due_since:
                        sub.past_due_since = now()
                elif stripe_status == "active":
                    sub.status = SubscriptionStatus.ACTIVE
                    sub.past_due_since = None
                    if period_end:
                        sub.ends_at = period_end
                    if sub.pending_tier_version and (
                        not sub.pending_change_at or sub.pending_change_at <= now()
                    ):
                        sub.tier_version = sub.pending_tier_version
                        if sub.pending_billing_interval:
                            sub.billing_interval = sub.pending_billing_interval
                        sub.pending_tier_version = None
                        sub.pending_billing_interval = None
                        sub.pending_change_at = None
                        is_downgrading = True
                sub.save()
                if is_downgrading:
                    from .signals import subscription_downgraded

                    subscription_downgraded.send(sender=Subscription, instance=sub)
                elif (
                    sub.status == SubscriptionStatus.CANCELED
                    and previous_status != sub.status
                ):
                    subscription_canceled.send(sender=Subscription, instance=sub)
                elif (
                    sub.status == SubscriptionStatus.PAST_DUE
                    and previous_status != sub.status
                ):
                    subscription_past_due.send(sender=Subscription, instance=sub)
                elif (
                    sub.status == SubscriptionStatus.ACTIVE
                    and previous_status == SubscriptionStatus.PAST_DUE
                ):
                    subscription_recovered.send(
                        sender=Subscription,
                        instance=sub,
                        recovery_marker=stripe_sub_id,
                    )
                invalidate_entitlement_cache(organizer=sub.organizer)

            # 2. Check OrganizerAddon
            org_addon = (
                OrganizerAddon.objects.select_for_update()
                .filter(stripe_subscription_id=stripe_sub_id)
                .first()
            )
            if org_addon:
                previous_status = org_addon.status
                if (
                    event_type == "customer.subscription.deleted"
                    or stripe_status == "canceled"
                ):
                    org_addon.status = AddonStatus.CANCELED
                    org_addon.cancel_at = now()
                    org_addon.canceled_at = now()
                elif stripe_status == "active":
                    org_addon.status = AddonStatus.ACTIVE
                    if period_end:
                        org_addon.ends_at = period_end
                org_addon.save()
                if (
                    org_addon.status == AddonStatus.CANCELED
                    and previous_status != org_addon.status
                ):
                    addon_canceled.send(
                        sender=OrganizerAddon, instance=org_addon, immediate=False
                    )
                invalidate_entitlement_cache(organizer=org_addon.organizer)

            # 3. Check EventAddon
            event_addon = (
                EventAddon.objects.select_for_update()
                .filter(stripe_subscription_id=stripe_sub_id)
                .first()
            )
            if event_addon:
                previous_status = event_addon.status
                if (
                    event_type == "customer.subscription.deleted"
                    or stripe_status == "canceled"
                ):
                    event_addon.status = AddonStatus.CANCELED
                    event_addon.cancel_at = now()
                    event_addon.canceled_at = now()
                elif stripe_status == "active":
                    event_addon.status = AddonStatus.ACTIVE
                    if period_end:
                        event_addon.ends_at = period_end
                event_addon.save()
                if (
                    event_addon.status == AddonStatus.CANCELED
                    and previous_status != event_addon.status
                ):
                    addon_canceled.send(
                        sender=EventAddon, instance=event_addon, immediate=False
                    )
                invalidate_entitlement_cache(
                    organizer=event_addon.event.organizer,
                    event=event_addon.event,
                )


def process_invoice_payment_failed(invoice_data: dict):
    stripe_sub_id = invoice_data.get("subscription")
    if not stripe_sub_id:
        parent = invoice_data.get("parent") or {}
        if parent.get("type") == "subscription_details":
            stripe_sub_id = parent.get("subscription_details", {}).get("subscription")
    if not stripe_sub_id:
        return
    with scopes_disabled():
        with transaction.atomic():
            sub = (
                Subscription.objects.select_for_update()
                .filter(stripe_subscription_id=stripe_sub_id)
                .first()
            )
            if sub:
                was_past_due = sub.status == SubscriptionStatus.PAST_DUE
                sub.status = SubscriptionStatus.PAST_DUE
                if not sub.past_due_since:
                    sub.past_due_since = now()
                sub.save(update_fields=["status", "past_due_since", "updated_at"])
                invalidate_entitlement_cache(organizer=sub.organizer)
                if not was_past_due:
                    subscription_past_due.send(sender=Subscription, instance=sub)

            # Also mark linked recurring add-ons past due
            org_addons = OrganizerAddon.objects.select_for_update().filter(
                stripe_subscription_id=stripe_sub_id,
                status=AddonStatus.ACTIVE,
            )
            for oa in org_addons:
                oa.status = AddonStatus.PAST_DUE
                oa.save(update_fields=["status", "updated_at"])
                invalidate_entitlement_cache(organizer=oa.organizer)

            event_addons = EventAddon.objects.select_for_update().filter(
                stripe_subscription_id=stripe_sub_id,
                status=AddonStatus.ACTIVE,
            )
            for ea in event_addons:
                ea.status = AddonStatus.PAST_DUE
                ea.save(update_fields=["status", "updated_at"])
                invalidate_entitlement_cache(
                    organizer=ea.event.organizer, event=ea.event
                )


def process_invoice_paid(invoice_data: dict):
    stripe_sub_id = invoice_data.get("subscription")
    if not stripe_sub_id:
        parent = invoice_data.get("parent") or {}
        if parent.get("type") == "subscription_details":
            stripe_sub_id = parent.get("subscription_details", {}).get("subscription")
    if not stripe_sub_id:
        return
    with scopes_disabled():
        with transaction.atomic():
            sub = (
                Subscription.objects.select_for_update()
                .filter(stripe_subscription_id=stripe_sub_id)
                .first()
            )
            if sub and sub.status == SubscriptionStatus.PAST_DUE:
                recovery_marker = invoice_data.get("id") or stripe_sub_id
                sub.status = SubscriptionStatus.ACTIVE
                sub.past_due_since = None
                sub.save(update_fields=["status", "past_due_since", "updated_at"])
                invalidate_entitlement_cache(organizer=sub.organizer)
                subscription_recovered.send(
                    sender=Subscription,
                    instance=sub,
                    recovery_marker=recovery_marker,
                )

            if sub:
                stripe_inv_id = invoice_data.get("id")
                if (
                    stripe_inv_id
                    and not BusinessInvoice.objects.filter(
                        stripe_invoice_id=stripe_inv_id
                    ).exists()
                ):
                    amount_paid = invoice_data.get("amount_paid")
                    if amount_paid is not None:
                        try:
                            total = (
                                Decimal(str(amount_paid)) / Decimal("100")
                            ).quantize(Decimal("0.01"))
                        except Exception:
                            total = Decimal("0.00")
                    else:
                        total = Decimal("0.00")

                    if total > Decimal("0.00"):
                        p_start_ts = invoice_data.get("period_start")
                        p_end_ts = invoice_data.get("period_end")
                        p_start = (
                            datetime.fromtimestamp(p_start_ts, tz=timezone.utc)
                            if p_start_ts
                            else (sub.starts_at or now())
                        )
                        p_end = (
                            datetime.fromtimestamp(p_end_ts, tz=timezone.utc)
                            if p_end_ts
                            else (sub.ends_at or (p_start + timedelta(days=30)))
                        )
                        inv_currency = (
                            invoice_data.get("currency") or sub.currency or "USD"
                        ).upper()

                        if not BusinessInvoice.objects.filter(
                            organizer=sub.organizer,
                            billing_period_start=p_start,
                            billing_period_end=p_end,
                        ).exists():
                            inv_num = generate_invoice_number(sub.organizer, p_start)
                            rec_inv = BusinessInvoice.objects.create(
                                organizer=sub.organizer,
                                invoice_number=inv_num,
                                billing_period_start=p_start,
                                billing_period_end=p_end,
                                currency=inv_currency,
                                status=BusinessInvoiceStatus.PAID,
                                subtotal=total,
                                tax=Decimal("0.00"),
                                total=total,
                                stripe_payment_intent_id=invoice_data.get(
                                    "payment_intent"
                                ),
                                stripe_invoice_id=stripe_inv_id,
                            )
                            tier_name = (
                                sub.tier_version.tier.name
                                if sub.tier_version
                                else "Subscription"
                            )
                            interval_disp = (
                                sub.get_billing_interval_display()
                                if hasattr(sub, "get_billing_interval_display")
                                else sub.billing_interval
                            )
                            BusinessInvoiceLine.objects.create(
                                invoice=rec_inv,
                                line_type=InvoiceLineType.SUBSCRIPTION,
                                description=f"Plan Subscription: {tier_name} ({interval_disp})",
                                quantity=Decimal("1.00"),
                                unit_price=total,
                                amount=total,
                                service_period_start=p_start,
                                service_period_end=p_end,
                                tier_version=sub.tier_version,
                                usage_reference=f"subscription_{sub.pk}",
                                calculation_metadata={
                                    "subscription_id": sub.pk,
                                    "stripe_subscription_id": stripe_sub_id,
                                    "stripe_invoice_id": stripe_inv_id,
                                    "billing_reason": invoice_data.get(
                                        "billing_reason", ""
                                    ),
                                },
                            )
                            finalize_business_invoice(rec_inv)

            # Also restore linked recurring add-ons back to ACTIVE
            org_addons = OrganizerAddon.objects.select_for_update().filter(
                stripe_subscription_id=stripe_sub_id,
                status=AddonStatus.PAST_DUE,
            )
            for oa in org_addons:
                oa.status = AddonStatus.ACTIVE
                oa.save(update_fields=["status", "updated_at"])
                invalidate_entitlement_cache(organizer=oa.organizer)

            event_addons = EventAddon.objects.select_for_update().filter(
                stripe_subscription_id=stripe_sub_id,
                status=AddonStatus.PAST_DUE,
            )
            for ea in event_addons:
                ea.status = AddonStatus.ACTIVE
                ea.save(update_fields=["status", "updated_at"])
                invalidate_entitlement_cache(
                    organizer=ea.event.organizer, event=ea.event
                )


def fulfill_checkout_session_by_id(session_id: str):
    """
    Retrieve checkout session directly from Stripe and fulfill it synchronously.
    Handles subscription plan upgrades, add-on purchases, and invoice generation.
    Safe and idempotent.
    """
    secret_key = get_stripe_secret_key_safe()
    if not secret_key or stripe is None or not session_id:
        return None

    stripe.api_key = secret_key
    try:
        session = stripe.checkout.Session.retrieve(session_id)
        if not session:
            return None

        payment_status = getattr(session, "payment_status", None)
        if payment_status not in ("paid", "no_payment_required"):
            logger.info(
                "Checkout session %s payment_status is %s; skipping synchronous fulfillment",
                session_id,
                payment_status,
            )
            return None

        return process_checkout_session_completed(stripe_object_to_dict(session))
    except Exception as exc:
        logger.exception(
            "Error fulfilling Stripe checkout session %s: %s", session_id, exc
        )
        return None


def _matching_tier_price_id(tier_version_id, price: dict) -> Optional[str]:
    """Return the tier price matching a Stripe price's billing interval and currency."""
    interval = (price.get("recurring") or {}).get("interval")
    billing_interval = {
        "month": BillingInterval.MONTHLY,
        "year": BillingInterval.ANNUAL,
    }.get(interval)
    currency = price.get("currency")
    if not billing_interval or not currency:
        return None
    tier_price = TierPrice.objects.filter(
        tier_version_id=tier_version_id,
        billing_interval=billing_interval,
        currency__iexact=currency,
    ).first()
    return str(tier_price.pk) if tier_price else None


def sync_organizer_from_stripe(organizer) -> Optional[Subscription]:
    """
    Query Stripe for any active subscriptions belonging to this organizer
    and synchronize Eventyay state. Acts as a self-healing fallback if
    webhooks were delayed or missed.
    """
    secret_key = get_stripe_secret_key_safe()
    if not secret_key or stripe is None or not organizer:
        return None

    stripe.api_key = secret_key

    # 1. Find stripe_customer_id
    customer_id = None
    sub = organizer.subscriptions.first()
    if sub and sub.stripe_customer_id:
        customer_id = sub.stripe_customer_id

    if not customer_id:
        try:
            from eventyay.base.models.organizer import OrganizerBillingModel

            billing = OrganizerBillingModel.objects.filter(
                organizer_id=organizer.id
            ).first()
            if billing and billing.stripe_customer_id:
                customer_id = billing.stripe_customer_id
        except Exception:
            pass

    if not customer_id:
        try:
            customers = stripe.Customer.search(
                query=f"metadata['organizer_slug']:'{organizer.slug}'"
            )
            if customers and getattr(customers, "data", None):
                customer_id = customers.data[0].id
        except Exception:
            pass

    if not customer_id:
        return None

    # 2. List active subscriptions in Stripe
    try:
        stripe_subs = stripe.Subscription.list(
            customer=customer_id,
            status="active",
            limit=5,
            expand=["data.latest_invoice"],
        )
        for s_sub in getattr(stripe_subs, "data", []):
            s_dict = stripe_object_to_dict(s_sub)
            meta = s_dict.get("metadata", {})
            tier_version_id = meta.get("tier_version_id")
            tier_price_id = meta.get("tier_price_id")

            items_data = (s_dict.get("items") or {}).get("data", [])
            if not tier_version_id and items_data:
                first_item = items_data[0]
                price_obj = first_item.get("price") or {}
                price_meta = price_obj.get("metadata", {})
                tier_price_id = tier_price_id or price_meta.get("tier_price_id")

                prod_id = price_obj.get("product")
                if prod_id and not tier_version_id:
                    try:
                        prod = stripe.Product.retrieve(prod_id)
                        prod_meta = stripe_object_to_dict(
                            getattr(prod, "metadata", None)
                        )
                        tier_slug = prod_meta.get("tier_slug")
                        t_ver_str = prod_meta.get("tier_version")
                        if tier_slug and t_ver_str:
                            t_ver = TierVersion.objects.filter(
                                tier__slug=tier_slug, version=int(t_ver_str)
                            ).first()
                            if t_ver:
                                tier_version_id = str(t_ver.pk)
                    except Exception:
                        pass

                if tier_version_id and not tier_price_id:
                    tier_price_id = _matching_tier_price_id(tier_version_id, price_obj)

            if tier_version_id or tier_price_id:
                tier_price = (
                    TierPrice.objects.filter(pk=tier_price_id).first()
                    if tier_price_id
                    else None
                )
                tier_version = (
                    TierVersion.objects.filter(pk=tier_version_id).first()
                    if tier_version_id
                    else (tier_price.tier_version if tier_price else None)
                )
                if tier_version and not tier_price:
                    logger.warning(
                        "No tier price matches Stripe subscription %s for organizer %s; "
                        "skipping sync",
                        s_sub.id,
                        organizer.slug,
                    )
                elif tier_version:
                    start, end = subscription_period_timestamps(s_dict)
                    if not start or not end:
                        logger.warning(
                            "Missing billing period for Stripe subscription %s",
                            s_sub.id,
                        )
                        continue
                    invoice = s_dict.get("latest_invoice")
                    if not isinstance(invoice, dict) or invoice.get("status") != "paid":
                        invoice = None
                    session_mock = {
                        "period_start": datetime.fromtimestamp(start, tz=timezone.utc),
                        "period_end": datetime.fromtimestamp(end, tz=timezone.utc),
                        "recovered_invoice": invoice,
                        "metadata": {
                            "type": "subscription",
                            "organizer_slug": organizer.slug,
                            "tier_price_id": str(tier_price.pk),
                            "tier_version_id": str(tier_version.pk),
                        },
                        "customer": customer_id,
                        "subscription": s_sub.id,
                        "invoice": invoice["id"] if invoice else None,
                    }
                    return process_subscription_checkout_completed(session_mock)
    except Exception as exc:
        logger.exception(
            "Error syncing subscriptions from Stripe for %s: %s",
            organizer.slug,
            exc,
        )

    return None
