from django.contrib import admin

from .models import Project, ProjectSchemaVersion, ProjectTaskRequestLock

# Register your models here.
admin.site.register(Project)
admin.site.register(ProjectTaskRequestLock)


class ReadOnlyAdmin(admin.ModelAdmin):
    """Look, never touch: for tables only the server's own code may write."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class ProjectSchemaVersionAdmin(ReadOnlyAdmin):
    """Schema versions are immutable (design spec B.5): the admin only lists them.

    The one deletion it allows is the one that follows from deleting a project or a dataset: the delete page of the
    parent asks this admin whether it may delete each child it would take along. It answers yes, for a superuser,
    only while that parent's delete page is the page being served; a version's own delete page and the "delete
    selected" action stay refused."""

    PARENT_DELETE_PAGES = ("projects_project_delete",)

    def has_delete_permission(self, request, obj=None):
        match = getattr(request, "resolver_match", None)
        return bool(
            obj is not None
            and request.user.is_active
            and request.user.is_superuser
            and match is not None
            and match.url_name in self.PARENT_DELETE_PAGES
        )

    def get_actions(self, request):
        return {}

    list_display = ("project", "version", "schema_sha256", "preset_id", "created_by", "created_at")
    list_filter = ("project",)
    search_fields = ("schema_sha256", "project__title")
    ordering = ("project", "version")


admin.site.register(ProjectSchemaVersion, ProjectSchemaVersionAdmin)
