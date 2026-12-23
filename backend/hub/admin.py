from django.contrib import admin

from .models import ContributionExclusion, HubImportJob


@admin.register(HubImportJob)
class HubImportJobAdmin(admin.ModelAdmin):
    """For looking, not for changing: a job's state belongs to the routes and to hub-io's messages."""

    list_display = (
        "id",
        "kind",
        "state",
        "repo_id",
        "organization",
        "dataset_instance",
        "rows_accepted",
        "created_at",
    )
    list_filter = ("kind", "state")
    search_fields = ("repo_id",)
    raw_id_fields = ("organization", "dataset_instance", "created_by")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(ContributionExclusion)
class ContributionExclusionAdmin(admin.ModelAdmin):
    """The people whose work is never exported (card P5-1a)."""

    list_display = ("id", "organization", "user", "created_by", "created_at")
    raw_id_fields = ("organization", "user")
    exclude = ("created_by",)

    def save_model(self, request, obj, form, change):
        if not change:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)
