from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("portal", "0026_alter_attendancefacecapture_location_status"),
    ]

    operations = [
        migrations.AddField(
            model_name="attendancefacecapture",
            name="accuracy_meters",
            field=models.DecimalField(blank=True, decimal_places=1, max_digits=10, null=True),
        ),
    ]
