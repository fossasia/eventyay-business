from django.db import migrations
from django.utils.timezone import now


def backfill_free_plan(apps, schema_editor):
    Organizer = apps.get_model("base", "Organizer")
    Tier = apps.get_model("eventyay_business", "Tier")
    TierVersion = apps.get_model("eventyay_business", "TierVersion")
    Subscription = apps.get_model("eventyay_business", "Subscription")

    free_tier = Tier.objects.filter(slug="free").first()
    version = (
        TierVersion.objects.filter(tier=free_tier, published_at__isnull=False)
        .order_by("-version")
        .first()
        if free_tier
        else None
    )
    if version is None:
        free_tier, _created = Tier.objects.get_or_create(
            slug="free",
            defaults={
                "name": "Free",
                "description": "Default free tier",
                "is_public": True,
                "status": "published",
            },
        )
        version, _created = TierVersion.objects.get_or_create(
            tier=free_tier, version=1, defaults={"published_at": now()}
        )
        if version.published_at is None:
            version.published_at = now()
            version.save(update_fields=["published_at"])

    # Past-due plans still in their grace period keep that plan, so organizers with
    # any current subscription row are left to the lifecycle task and on-read healing.
    held_ids = Subscription.objects.filter(
        status__in=["active", "pending", "past_due"]
    ).values_list("organizer_id", flat=True)
    Subscription.objects.bulk_create(
        [
            Subscription(
                organizer=organizer,
                tier_version=version,
                status="active",
                starts_at=now(),
            )
            for organizer in Organizer.objects.exclude(pk__in=held_ids)
        ]
    )


class Migration(migrations.Migration):
    dependencies = [
        ("eventyay_business", "0028_voucherredemption_status"),
    ]

    operations = [
        migrations.RunPython(
            backfill_free_plan, reverse_code=migrations.RunPython.noop
        ),
    ]
