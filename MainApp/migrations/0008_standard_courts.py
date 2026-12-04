from django.db import migrations


def add_standard_courts(apps, schema_editor):
    facility_model = apps.get_model("MainApp", "Facility")
    court_model = apps.get_model("MainApp", "Court")
    alias = schema_editor.connection.alias
    facility, _ = facility_model.objects.using(alias).get_or_create(name="Waco Regional")
    for number in range(1, 9):
        court_model.objects.using(alias).get_or_create(facility=facility, name=f"Court {number}")


class Migration(migrations.Migration):
    dependencies = [("MainApp", "0007_backfill_publication_and_hash_codes")]
    operations = [migrations.RunPython(add_standard_courts, migrations.RunPython.noop)]
