from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('activities', '0060_course_notebook_exemplar_source_pages')]

    operations = [
        migrations.AddField(
            model_name='coursenotebookassessment',
            name='distributed_result',
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
