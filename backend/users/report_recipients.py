"""Who may still receive a scheduled report (review 5, I6).

A schedule is created by a manager, owner or Admin and then runs for months. The people and roles change
meanwhile, so the task re-checks the recipient every time it runs, and the schedules of a person who is
demoted or deactivated are deleted at once (``users.models.drop_report_schedules_on_demotion``)."""
from users.models import CustomPeriodicTask, User

ORG_WIDE = (User.ORGANIZATION_OWNER, User.ADMIN)
MANAGER_LEVEL = ORG_WIDE + (User.WORKSPACE_MANAGER,)


def may_receive_org_report(user, organization_id):
    if not user.is_active:
        return False
    if user.is_superuser:
        return True
    return user.organization_id == organization_id and user.role in ORG_WIDE


def may_receive_workspace_report(user, workspace):
    if not user.is_active:
        return False
    if user.is_superuser:
        return True
    if user.organization_id != workspace.organization_id:
        return False
    if user.role in ORG_WIDE:
        return True
    return (
        user.role == User.WORKSPACE_MANAGER
        and workspace.managers.filter(pk=user.pk).exists()
    )


def drop_schedules(user, organization_id=None, workspace_id=None):
    """Delete the schedules of ``user`` for that organisation / workspace (and the celery beat rows)."""
    query = CustomPeriodicTask.objects.filter(user=user)
    if organization_id is not None:
        query = query.filter(organization_id=organization_id)
    if workspace_id is not None:
        query = query.filter(workspace_id=workspace_id)
    for schedule in query:
        schedule.delete()
