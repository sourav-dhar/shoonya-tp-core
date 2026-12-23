from rest_framework import permissions
from users.models import User
from .models import DatasetBase

#: the actions of the two dataset ViewSets that only read, which is what the Admin role may do with the datasets of
#: their organisation: they import from Hugging Face (``/hub/imports/``, with its own rule, owner decision D6), so they
#: open the datasets and their items. Everything that changes a dataset, or takes its data out as a file, stays with the
#: owner. A new action is not for an Admin until it is named here.
ADMIN_ACTIONS = frozenset(
    {
        "list",
        "retrieve",
        "users",
        "columns",
        "projects",
        "upload_history",
        "get_async_task_results",
        "project_analytics",
        "dataset_types",
        "accepted_filetypes",
        "get_data_items",
    }
)


def admin_reads(request, view):
    """Whether this is a caller of the Admin role asking to read. Which datasets they read is the scope check's job
    (``visible_datasets``: those of their organisation)."""
    return request.user.role == User.ADMIN and view.action in ADMIN_ACTIONS


class DatasetInstancePermission(permissions.BasePermission):
    """
    Permission Class for the Dataset Instance Viewset
    """

    # Permissions for the list() and create() views
    def has_permission(self, request, view):
        # Any method for managers, org owners and superusers, reading for Admins. The filtering logic is in the views
        return request.user.is_authenticated and (
            request.user.role == User.WORKSPACE_MANAGER
            or request.user.role == User.ORGANIZATION_OWNER
            or request.user.is_superuser
            or admin_reads(request, view)
        )

    # Permissions for the retrieve(), update(), partial_update(), destroy(), download(), upload() and projects() views
    def has_object_permission(self, request, view, obj):
        # A data item is judged by the dataset it sits in (it used to crash: items have no `users`).
        if isinstance(obj, DatasetBase):
            obj = obj.instance_id
        # Check if user is present in list of instance users, if user is org owner or superuser

        bool_check = request.user.is_authenticated and (
            request.user in obj.users.all()
            or (
                request.user.role == User.ORGANIZATION_OWNER
                and request.user.organization == obj.organisation_id
            )
            or request.user.is_superuser
        )

        # Read-Only access is given to all datasets that are public to managers as well as prev condition
        if request.method in permissions.SAFE_METHODS:
            return bool_check or (
                (
                    admin_reads(request, view)
                    or (
                        request.user.role == User.WORKSPACE_MANAGER
                        and obj.public_to_managers
                    )
                )
                and request.user.organization == obj.organisation_id
            )
        # Write access is given only for users satisfying bool_check
        return bool_check
