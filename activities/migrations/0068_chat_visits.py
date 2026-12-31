from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('activities', '0067_student_chat_read')]
    operations = [
        migrations.AddField('activitychatroom', name, models.DateTimeField(null=True, blank=True))
        for name in ('student_opened_at', 'teacher_visited_at')
    ]
