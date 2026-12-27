from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("kernel", "0002_immutable_triggers")]

    operations = [
        migrations.AddField(
            model_name="department",
            name="is_active",
            field=models.BooleanField(default=True),
        ),
    ]
