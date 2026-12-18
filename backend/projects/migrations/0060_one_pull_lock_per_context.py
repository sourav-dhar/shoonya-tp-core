from django.db import migrations, models


def clear_locks(apps, schema_editor):
    # the rows are ephemeral (a few seconds); drop any left over, and any duplicates the old
    # check-then-create race may have produced, before the unique constraint is added
    apps.get_model("projects", "ProjectTaskRequestLock").objects.all().delete()


class Migration(migrations.Migration):

    dependencies = [
        ("projects", "0059_add_text_audit"),
    ]

    operations = [
        migrations.RunPython(clear_locks, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="projecttaskrequestlock",
            constraint=models.UniqueConstraint(
                fields=("project", "lock_context"), name="one_pull_lock_per_context"
            ),
        ),
    ]
