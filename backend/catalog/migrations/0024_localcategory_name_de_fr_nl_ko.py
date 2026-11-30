from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("catalog", "0023_localcategory_name_ja"),
    ]

    operations = [
        migrations.AddField(
            model_name="localcategory",
            name="name_ko",
            field=models.CharField(blank=True, default="", max_length=160),
        ),
        migrations.AddField(
            model_name="localcategory",
            name="name_de",
            field=models.CharField(blank=True, default="", max_length=160),
        ),
        migrations.AddField(
            model_name="localcategory",
            name="name_fr",
            field=models.CharField(blank=True, default="", max_length=160),
        ),
        migrations.AddField(
            model_name="localcategory",
            name="name_nl",
            field=models.CharField(blank=True, default="", max_length=160),
        ),
    ]
