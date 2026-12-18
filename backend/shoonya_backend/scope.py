"""Who may see and change what: organisation scope, project membership, ownership.

Every rule lives here so views do not re-implement it (and cannot forget it):

* superuser            everything (a Django superuser is the platform operator).
* organisation owner / Admin role
                       every project of their own organisation.
* workspace manager    projects of the workspaces they manage, plus projects they are a member of.
* annotator, reviewer, super checker
                       projects they were added to (annotators, annotation_reviewers, review_supercheckers).
* nobody               anything in another organisation.

Roles are never global: the ADMIN *role* is an organisation-level role, only ``is_superuser`` is global, and
``is_superuser`` is never derived from a role.

Use ``visible_*`` helpers to scope a queryset (out-of-scope objects then simply do not exist, which gives a 404),
and ``require_*`` helpers inside views that fetch objects by id themselves.
"""
from django.db.models import Q
from rest_framework.exceptions import NotFound, PermissionDenied

from users.models import User

ORG_WIDE_ROLES = (User.ORGANIZATION_OWNER, User.ADMIN)
MANAGER_ROLES = (User.ORGANIZATION_OWNER, User.ADMIN, User.WORKSPACE_MANAGER)


def is_org_wide(user):
    return user.is_superuser or user.role in ORG_WIDE_ROLES


def same_organization(user, organization_id):
    """True for a superuser, or when the user belongs to that organisation (id or instance)."""
    if user.is_superuser:
        return True
    organization_id = getattr(organization_id, "pk", organization_id)
    return user.organization_id is not None and user.organization_id == organization_id


def visible_users(user):
    """Users the caller may list or read: their own organisation (everyone for a superuser)."""
    if user.is_superuser:
        return User.objects.all()
    return User.objects.filter(organization_id=user.organization_id)


def visible_projects(user):
    """Projects the caller may read (queryset)."""
    from projects.models import Project

    if user.is_superuser:
        return Project.objects.all()
    if user.organization_id is None:
        return Project.objects.none()
    in_org = Project.objects.filter(organization_id=user.organization_id)
    if user.role in ORG_WIDE_ROLES:
        return in_org
    member = (
        Q(annotators=user) | Q(annotation_reviewers=user) | Q(review_supercheckers=user)
    )
    if user.role == User.WORKSPACE_MANAGER:
        member |= Q(workspace_id__managers=user)
    return in_org.filter(member).distinct()


def editable_projects(user):
    """Projects the caller may change or delete, and whose tasks they may manage."""
    from projects.models import Project

    if user.is_superuser:
        return Project.objects.all()
    if user.organization_id is None:
        return Project.objects.none()
    in_org = Project.objects.filter(organization_id=user.organization_id)
    if user.role in ORG_WIDE_ROLES:
        return in_org
    if user.role == User.WORKSPACE_MANAGER:
        return in_org.filter(workspace_id__managers=user).distinct()
    return Project.objects.none()


def visible_tasks(user):
    from tasks.models import Task

    return Task.objects.filter(project_id__in=visible_projects(user))


def visible_annotations(user):
    from tasks.models import Annotation

    return Annotation.objects.filter(task__project_id__in=visible_projects(user))


def visible_predictions(user):
    from tasks.models import Prediction

    return Prediction.objects.filter(task__project_id__in=visible_projects(user))


def can_view_project(user, project):
    return visible_projects(user).filter(pk=project.pk).exists()


def can_edit_project(user, project):
    return editable_projects(user).filter(pk=project.pk).exists()


def require_project_view(user, project):
    """404 (not 403) so ids of other organisations' projects are not confirmed to exist."""
    if not can_view_project(user, project):
        raise NotFound("Not found.")


def require_project_edit(user, project):
    if not can_view_project(user, project):
        raise NotFound("Not found.")
    if not can_edit_project(user, project):
        raise PermissionDenied("You do not have enough permissions to access this!")


def require_org_manager(user, organization_id):
    """Organisation owner / Admin / workspace manager of that organisation (or a superuser)."""
    if user.is_superuser:
        return
    if user.role not in MANAGER_ROLES or not same_organization(user, organization_id):
        raise PermissionDenied("You do not have enough permissions to access this!")


def require_org_owner(user, organization_id):
    """Organisation owner / Admin of that organisation (or a superuser)."""
    if user.is_superuser:
        return
    if user.role not in ORG_WIDE_ROLES or not same_organization(user, organization_id):
        raise PermissionDenied("You do not have enough permissions to access this!")


def max_assignable_role(user):
    """Highest role the caller may give to someone: never above their own, and only a superuser can
    create Admins."""
    if user.is_superuser:
        return User.ADMIN
    return min(user.role, User.ORGANIZATION_OWNER)


def require_superuser(user):
    """Platform operations (Celery control, queue inspection) are for superusers only."""
    if not user.is_superuser:
        raise PermissionDenied("You do not have enough permissions to access this!")


class WorkspaceOrgGuardMixin:
    """For ViewSets routed by workspace id: a workspace of another organisation does not exist for the
    caller. The per-action manager decorators still decide what a member of the organisation may do.
    """

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        pk = self.kwargs.get("pk")
        if pk is not None and str(pk).isascii() and str(pk).isdigit():
            from workspaces.models import Workspace

            workspace = Workspace.objects.filter(pk=int(pk)).first()
            if workspace is not None and not same_organization(
                request.user, workspace.organization_id
            ):
                raise NotFound("Not found.")
