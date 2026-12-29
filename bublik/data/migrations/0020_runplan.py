from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('data', '0019_alter_taskexecution_status'),
    ]

    operations = [
        migrations.CreateModel(
            name='RunPlan',
            fields=[
                ('run', models.OneToOneField(help_text='The run.', on_delete=django.db.models.deletion.CASCADE, primary_key=True, related_name='run_plan', serialize=False, to='data.testiterationresult')),
                ('plan', models.JSONField(help_text='The execution plan, as the Tester logged it.')),
                ('groups', models.JSONField(default=dict, help_text='Result IDs of the packages and sessions started, by plan ID.')),
                ('last_plan_id', models.IntegerField(default=-1, help_text='The highest plan ID started so far.')),
            ],
            options={
                'db_table': 'bublik_runplan',
            },
        ),
    ]
