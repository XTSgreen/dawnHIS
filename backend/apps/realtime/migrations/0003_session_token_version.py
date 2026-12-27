from django.db import migrations, models
from django.utils import timezone


def revoke_unversioned_staff_sessions(apps, schema_editor):
    sessions = apps.get_model("realtime", "WorkstationSession")
    sessions.objects.using(schema_editor.connection.alias).filter(
        staff_id__isnull=False, revoked_at__isnull=True,
    ).update(revoked_at=timezone.now(), revoked_reason="IDENTITY_REBIND_REQUIRED")


class Migration(migrations.Migration):
    dependencies = [("realtime", "0002_harden_realtime")]

    operations = [
        migrations.AddField(
            model_name="workstationsession",
            name="department_id",
            field=models.UUIDField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="workstationsession",
            name="token_version",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.RunPython(revoke_unversioned_staff_sessions, migrations.RunPython.noop),
    ]
