from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("catalog", "0029_drop_retail_not_below_cost"),
    ]

    operations = [
        migrations.AddField(
            model_name="spudetail",
            name="important_info_tables",
            field=models.JSONField(blank=True, default=list),
        ),
    ]
