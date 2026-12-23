from django import forms
from django.contrib import admin

from projects.annotation_schema.results import SUBMITTED_STATUSES, ResultRefused
from projects.label_config_source import is_custom_project_type, lock_answers
from tasks.models import Task, Annotation, Prediction
from tasks.result_checks import checked_result

# Register your models here.


class AnnotationAdminForm(forms.ModelForm):
    """The result of a custom project is checked here as it is by the API (tasks.result_checks). The admin shows the
    whole stored result, so what is taken out there goes; what is submitted and the check would drop is kept.
    """

    def clean(self):
        cleaned = super().clean()
        task = cleaned.get("task")
        if (
            task is None
            or "result" not in cleaned
            or not is_custom_project_type(task.project_id.project_type)
        ):
            return cleaned
        # the admin saves in the transaction this is checked in
        lock_answers(task.project_id, task.pk)
        try:
            cleaned["result"] = checked_result(
                task,
                cleaned["result"],
                cleaned.get("annotation_status") in SUBMITTED_STATUSES,
                keep=[cleaned["result"]],
            )
        except ResultRefused as refused:
            self.add_error("result", refused.message)
        return cleaned


class AnnotationAdmin(admin.ModelAdmin):
    form = AnnotationAdminForm


admin.site.register(Task)
admin.site.register(Annotation, AnnotationAdmin)
admin.site.register(Prediction)
