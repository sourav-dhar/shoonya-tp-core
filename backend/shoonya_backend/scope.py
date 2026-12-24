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
import re

from django.core.exceptions import ImproperlyConfigured
from django.db.models import Q
from rest_framework.exceptions import NotFound, PermissionDenied

from users.models import User

#: URL id format of every ViewSet. ``[0-9]`` and not ``\d``: in Python ``\d`` also matches other scripts'
#: digits, and ``int()`` accepts ``+5``, `` 5`` and full-width digits, which used to slip past the guards.
PLAIN_ID_REGEX = "[0-9]+"
_PLAIN_ID = re.compile(PLAIN_ID_REGEX)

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
    """Highest role the caller may give to someone: never above their own, only a superuser can create
    Admins, and only a superuser or an organisation owner can create organisation owners (the Admin role
    stops at workspace manager)."""
    if user.is_superuser:
        return User.ADMIN
    if user.role == User.ADMIN:
        return User.WORKSPACE_MANAGER
    return user.role


def max_editable_role(user):
    """Highest role a person may have for the caller to edit their record: never above the caller's own
    role, and only a superuser edits the Admin role. Not the same as what the caller may hand out: the Admin
    role edits organisation owners but does not make them."""
    if user.is_superuser:
        return User.ADMIN
    return min(user.role, User.ORGANIZATION_OWNER)


def may_change_standing(caller, target):
    """Whether the caller may change ``target``'s role or active flag (given that they may edit the record at all):
    an Organisation Owner is demoted, deactivated or reactivated only by an owner or a superuser."""
    return (
        caller.is_superuser
        or target.role != User.ORGANIZATION_OWNER
        or caller.role == User.ORGANIZATION_OWNER
    )


def require_superuser(user):
    """Platform operations (Celery control, queue inspection) are for superusers only."""
    if not user.is_superuser:
        raise PermissionDenied("You do not have enough permissions to access this!")


def parse_plain_id(value):
    """The integer for an id written with plain ASCII digits only; None for anything else
    (``+5``, `` 5``, full-width digits, ``5.0``, ``-5``, empty, absurdly long)."""
    text = value if isinstance(value, str) else str(value)
    if len(text) > 18 or not _PLAIN_ID.fullmatch(text):
        return None
    return int(text)


#: Largest id list / id range the bulk-delete routes accept (review 4, Minor: ``range(1, 10**12)`` allocated a list
#: the size of the range and ``id__in`` with it).
MAX_ID_LIST = 100000
MAX_ID_RANGE = 1000000


def bounded_id_filter(ids=None, start=None, end=None):
    """Queryset filter kwargs (``id__in`` / ``id__gte``+``id__lte``) for a bulk action, or ValueError.

    ``ids`` is a list of ids; otherwise ``start`` and ``end`` give an inclusive range. Ids must be plain
    ASCII-digit integers, a list may hold at most MAX_ID_LIST of them and a range may span at most MAX_ID_RANGE
    ids. A range is never expanded into a list."""
    if ids is not None:
        if not isinstance(ids, (list, tuple)) or not ids:
            raise ValueError("Please enter valid values")
        if len(ids) > MAX_ID_LIST:
            raise ValueError("At most %d ids at a time" % MAX_ID_LIST)
        parsed = [parse_plain_id(i) if not isinstance(i, bool) else None for i in ids]
        if any(i is None for i in parsed):
            raise ValueError("Please enter valid values")
        return {"id__in": parsed}
    first = parse_plain_id(start) if not isinstance(start, bool) and start is not None else None
    last = parse_plain_id(end) if not isinstance(end, bool) and end is not None else None
    if first is None or last is None or last < first:
        raise ValueError("Please enter valid values")
    if last - first + 1 > MAX_ID_RANGE:
        raise ValueError("The range may span at most %d ids" % MAX_ID_RANGE)
    return {"id__gte": first, "id__lte": last}


def require_org_owner_to_change(user, instance, data, fields):
    """403 when a caller who is not an organisation owner / Admin / superuser changes one of ``fields`` of
    ``instance`` to a different value (review 4, Minor: a workspace manager could set ``public_analytics`` and
    ``is_archived`` by PATCH although the archive routes are owner-only). A value equal to the stored one is
    allowed, because the frontend sends the whole form back on every save."""
    if is_org_wide(user):
        return
    from rest_framework.fields import BooleanField

    for field in fields:
        if field not in data:
            continue
        try:
            wanted = BooleanField().to_internal_value(data.get(field))
        except Exception:
            wanted = object()  # not a valid boolean: not the stored value either
        if wanted != getattr(instance, field):
            raise PermissionDenied("Only an organisation owner can change %s." % field)


def visible_organizations(user):
    from organizations.models import Organization

    if user.is_superuser:
        return Organization.objects.all()
    return Organization.objects.filter(pk=user.organization_id)


def visible_workspaces(user):
    """Workspaces of the caller's own organisation (everything for a superuser). What a member of the
    organisation may then do with one is decided per action (see workspaces/decorators.py)."""
    from workspaces.models import Workspace

    if user.is_superuser:
        return Workspace.objects.all()
    if user.organization_id is None:
        return Workspace.objects.none()
    return Workspace.objects.filter(organization_id=user.organization_id)


def managed_workspaces(user):
    """Workspaces the caller runs: all of their organisation for owner/Admin, the ones they manage
    for a workspace manager, none for anybody else."""
    from workspaces.models import Workspace

    if user.is_superuser:
        return Workspace.objects.all()
    if user.organization_id is None:
        return Workspace.objects.none()
    in_org = Workspace.objects.filter(organization_id=user.organization_id)
    if user.role in ORG_WIDE_ROLES:
        return in_org
    if user.role == User.WORKSPACE_MANAGER:
        return in_org.filter(managers=user)
    return Workspace.objects.none()


def require_workspace_manage(user, workspace_id):
    """404 for a workspace outside the caller's organisation, 403 for one in it that they do not run."""
    workspace = visible_workspaces(user).filter(pk=workspace_id).first()
    if workspace is None:
        raise NotFound("Not found.")
    if not managed_workspaces(user).filter(pk=workspace.pk).exists():
        raise PermissionDenied("You do not have enough permissions to access this!")
    return workspace


def visible_datasets(user):
    """Dataset instances the caller may read: every dataset of their organisation for the owner,
    the ones they were added to or that are public to managers for a workspace manager; nothing for
    annotators and reviewers (they never use datasets directly)."""
    from dataset.models import DatasetInstance

    if user.is_superuser:
        return DatasetInstance.objects.all()
    if user.organization_id is None:
        return DatasetInstance.objects.none()
    in_org = DatasetInstance.objects.filter(organisation_id=user.organization_id)
    if user.role in ORG_WIDE_ROLES:
        return in_org
    if user.role == User.WORKSPACE_MANAGER:
        return in_org.filter(Q(public_to_managers=True) | Q(users=user)).distinct()
    return in_org.filter(users=user).distinct()


def dataset_ids_in_scope(user, ids):
    """The dataset instances among ``ids`` that the caller may use (silently drops the others)."""
    clean = [parse_plain_id(i) for i in (ids if isinstance(ids, (list, tuple)) else [ids])]
    return list(
        visible_datasets(user)
        .filter(pk__in=[i for i in clean if i is not None])
        .values_list("pk", flat=True)
    )


def require_dataset_access(user, dataset_id):
    """404 unless ``dataset_id`` is a dataset instance of the caller's organisation they may use."""
    dataset_id = parse_plain_id(dataset_id)
    if dataset_id is None or not visible_datasets(user).filter(pk=dataset_id).exists():
        raise NotFound("Not found.")
    return dataset_id


def users_in_organization(user, ids):
    """The users among ``ids`` who belong to the caller's organisation (everyone for a superuser).
    Used wherever a request names other people (assign, add members, invite): ids of people from
    another organisation are not found."""
    clean = [parse_plain_id(i) for i in (ids if isinstance(ids, (list, tuple, set)) else [ids])]
    return visible_users(user).filter(pk__in=[i for i in clean if i is not None])


def can_view_user_activity(caller, target):
    """Activity of ``target`` (their projects, tasks, productivity): themselves, an owner/Admin of
    their organisation, or a workspace manager whose workspace they work in. Never another
    organisation, and never a colleague who has no business with the caller."""
    if caller.is_superuser or caller.pk == target.pk:
        return True
    if caller.organization_id is None or caller.organization_id != target.organization_id:
        return False
    if caller.role in ORG_WIDE_ROLES:
        return True
    if caller.role == User.WORKSPACE_MANAGER:
        from workspaces.models import Workspace

        managed = Workspace.objects.filter(
            organization_id=caller.organization_id, managers=caller
        )
        return (
            managed.filter(Q(members=target) | Q(managers=target)).exists()
            or visible_projects(caller)
            .filter(Q(annotators=target) | Q(annotation_reviewers=target) | Q(review_supercheckers=target))
            .exists()
        )
    return False


def can_view_contact_details(caller, target):
    """Phone, e-mail, pending e-mail, role and active flag of ``target``: themselves, a superuser, an owner/Admin of
    their organisation, or a workspace manager of a workspace they belong to (as member or manager) or of a
    project of such a workspace they work in. Stricter than ``can_view_user_activity``: a person who only works
    in a project of the manager's workspace as a plain member (or the manager as a plain member of someone else's
    project) gets nothing, and so does a colleague who has no business with the caller (review 6, I-A)."""
    if caller.is_superuser or caller.pk == target.pk:
        return True
    if caller.organization_id is None or caller.organization_id != target.organization_id:
        return False
    if caller.role in ORG_WIDE_ROLES:
        return True
    if caller.role == User.WORKSPACE_MANAGER:
        from workspaces.models import Workspace

        managed = Workspace.objects.filter(
            organization_id=caller.organization_id, managers=caller
        )
        return (
            managed.filter(Q(members=target) | Q(managers=target)).exists()
            or editable_projects(caller)
            .filter(Q(annotators=target) | Q(annotation_reviewers=target) | Q(review_supercheckers=target))
            .exists()
        )
    return False


class ScopedViewSetMixin:
    """Base for every ViewSet: an object that is not in the caller's scope does not exist for them.

    Unscoped queries are impossible by default:

    * the URL id must be plain ASCII digits (``lookup_value_regex``, and ``initial`` repeats the check
      for routes wired by hand), anything else answers 404 before a view method runs;
    * ``initial`` then looks the id up in ``scoped_objects()`` and answers 404 if it is not there, so
      no action of any ViewSet ever runs on an id outside the caller's scope (whether it uses
      ``get_object()``, ``Model.objects.get(pk=pk)`` or anything else);
    * ``get_queryset()`` of generic ViewSets is ``scoped_objects()`` too, so list, retrieve and
      update can only see scoped rows.

    A subclass with routes that carry an id must implement ``scoped_objects()``; forgetting is a hard
    error, not an open door. ``test_wave3_route_sweep`` fails the build for a ViewSet that does not use
    this mixin, or has id routes and no ``scoped_objects()``.
    """

    lookup_value_regex = PLAIN_ID_REGEX
    #: the URL kwarg that carries the id (``pk`` unless a view says otherwise); None for a ViewSet whose
    #: URL value is not an object id at all (invite code, junk placeholder of a public action)
    scoped_id_kwarg = "pk"

    def scoped_objects(self):
        raise ImproperlyConfigured(
            "%s must implement scoped_objects() (see shoonya_backend/scope.py)"
            % type(self).__name__
        )

    def scoped_id_objects(self):
        """What the id in the URL may refer to. The same as ``scoped_objects()`` except for the rare
        action whose id names another kind of object (e.g. ``/task/<project id>/delete_project_tasks/``)."""
        return self.scoped_objects()

    def get_queryset(self):
        user = getattr(getattr(self, "request", None), "user", None)
        base = getattr(self, "queryset", None)
        if user is None or not user.is_authenticated:
            if base is not None:
                return base.none()
            raise NotFound("Not found.")
        return self.scoped_objects()

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)  # authentication, permissions, throttles first
        if self.scoped_id_kwarg and self.scoped_id_kwarg in self.kwargs:
            pk = parse_plain_id(self.kwargs[self.scoped_id_kwarg])
            if pk is None or not self.scoped_id_objects().filter(pk=pk).exists():
                raise NotFound("Not found.")
