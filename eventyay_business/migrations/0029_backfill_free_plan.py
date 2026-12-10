from importlib import import_module

from django.db import migrations

backfill = import_module(
    "eventyay_business.migrations.0005_auto_assign_free_tier"
).auto_assign_free_tier


class Migration(migrations.Migration):
    dependencies = [
        ("eventyay_business", "0028_voucherredemption_status"),
    ]

    operations = [
        migrations.RunPython(backfill, reverse_code=migrations.RunPython.noop),
    ]
