from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ('accounts', '0005_signature_metadata_refactor'),
    ]

    operations = [
        migrations.AddIndex(
            model_name='useractivitylog',
            index=models.Index(fields=['object_id', 'timestamp'], name='actlog_obj_time_idx'),
        ),
    ]
