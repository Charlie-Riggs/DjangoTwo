from django.db import migrations


def backfill(apps, schema_editor):
    payment = apps.get_model("payments", "Payment")
    refund = apps.get_model("payments", "Refund")
    alias = schema_editor.connection.alias
    for item in payment.objects.using(alias).all().iterator():
        cents = int(item.amount * 100)
        payment.objects.using(alias).filter(pk=item.pk).update(amount_cents=cents)
        refund.objects.using(alias).filter(payment_id=item.pk).update(amount_cents=cents)


class Migration(migrations.Migration):
    dependencies = [("payments", "0002_payment_amount_cents_refund_amount_cents_and_more")]
    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
