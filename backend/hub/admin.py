from django.contrib import admin

from .models import (
    ConsentAttestation,
    ContributionExclusion,
    HubExportJob,
    HubExportPublication,
    HubImportJob,
)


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

    # a staff member who is not a superuser sees and adds for their own organisation only

    def get_queryset(self, request):
        found = super().get_queryset(request)
        if request.user.is_superuser:
            return found
        return found.filter(organization_id=request.user.organization_id)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if not request.user.is_superuser:
            related = db_field.related_model.objects
            own = "pk" if db_field.name == "organization" else "organization_id"
            kwargs["queryset"] = related.filter(**{own: request.user.organization_id})
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        if not change:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)


class ConsentAttestationInline(admin.StackedInline):
    model = ConsentAttestation
    fields = ("text_version", "text", "attested_by", "attested_by_user_id", "attested_at")
    readonly_fields = fields
    extra = 0
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False


class PublicationInline(admin.TabularInline):
    model = HubExportPublication
    fields = (
        "visibility",
        "license",
        "state",
        "requested_by",
        "requested_by_user_id",
        "requested_at",
        "sent_at",
        "finished_at",
        "error_message",
        "may_be_public",
        "statement_version",
        "statement",
    )
    readonly_fields = fields
    extra = 0
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(HubExportJob)
class HubExportJobAdmin(admin.ModelAdmin):
    """For looking, not for changing (card P5-1b): an export, what it counted and who confirmed consent. Not the
    repository's secret, the job key, internal record ids or the private copy."""

    list_display = ("id", "state", "repository", "organization", "project", "created_by", "created_at")
    list_filter = ("state",)
    fields = readonly_fields = (
        "state",
        "repository",
        "organization",
        "project",
        "created_by",
        "created_at",
        "started_at",
        "finished_at",
        "options_json",
        "report_json",
        "manifest_json",
        "error_message",
        "version",
        "push_requested_by",
        "push_requested_at",
        "push_attempt",
        "commit_sha",
        "pushed_files",
        "pushed_at",
        "may_be_on_hub",
        "scrub_acknowledged_by",
        "scrub_acknowledged_at",
    )
    inlines = [ConsentAttestationInline, PublicationInline]

    def repository(self, job):
        return job.target.repo_id

    def get_queryset(self, request):
        found = super().get_queryset(request).select_related("target")
        if request.user.is_superuser:
            return found
        return found.filter(organization_id=request.user.organization_id)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    # an export is the record of what was published and who confirmed consent for it
    def has_delete_permission(self, request, obj=None):
        return False
