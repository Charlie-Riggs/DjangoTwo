from django.contrib.auth.hashers import make_password
from django.db import migrations
from django.db.models import F


def backfill(apps, schema_editor):
    competition = apps.get_model("MainApp", "Competition")
    rows = competition.objects.using(schema_editor.connection.alias)
    rows.exclude(status="draft").update(published_at=F("updated_at"))
    for entry in rows.exclude(invite_code="").iterator():
        rows.filter(pk=entry.pk).update(invite_code=make_password(entry.invite_code))


class Migration(migrations.Migration):
    dependencies = [("MainApp", "0006_competition_published_at_and_more")]
    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
