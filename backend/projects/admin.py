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
    """Schema versions are immutable (design spec B.5): the admin only lists them."""

    list_display = ("project", "version", "schema_sha256", "preset_id", "created_by", "created_at")
    list_filter = ("project",)
    search_fields = ("schema_sha256", "project__title")
    ordering = ("project", "version")


admin.site.register(ProjectSchemaVersion, ProjectSchemaVersionAdmin)
