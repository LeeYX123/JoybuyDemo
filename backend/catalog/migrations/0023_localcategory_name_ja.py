from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("catalog", "0022_spu_public_id_restore_uuid"),
    ]

    operations = [
        migrations.AddField(
            model_name="localcategory",
            name="name_ja",
            field=models.CharField(blank=True, default="", max_length=160),
        ),
    ]
