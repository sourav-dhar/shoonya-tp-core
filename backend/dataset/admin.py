import resource
from django.contrib import admin
from import_export.admin import ImportExportActionModelAdmin
from .resources import *
from .models import *


class DatasetInstanceAdmin(ImportExportActionModelAdmin):
    resource_class = DatasetInstanceResource


admin.site.register(DatasetInstance, DatasetInstanceAdmin)

### Dataset types ###


# TODO: Find a clean generic way to do this:
class SentenceTextAdmin(ImportExportActionModelAdmin):
    resource_class = SentenceTextResource


class TranslationPairAdmin(ImportExportActionModelAdmin):
    resource_class = TranslationPairResource


class QuestionAnswerAdmin(ImportExportActionModelAdmin):
    resource_class = QuestionAnswerResource


class SummarizationAdmin(ImportExportActionModelAdmin):
    resource_class = SummarizationResource


class TextAuditAdmin(ImportExportActionModelAdmin):
    resource_class = TextAuditResource


class OCRDocumentAdmin(ImportExportActionModelAdmin):
    resource_class = OCRResource


class BlockTextAdmin(ImportExportActionModelAdmin):
    resource_class = BlockTextResource


class ConversationAdmin(ImportExportActionModelAdmin):
    resource_class = ConversationResource


class SpeechConversationAdmin(ImportExportActionModelAdmin):
    resource_class = SpeechConversationResource


class DocumentRecordAdmin(admin.ModelAdmin):
    """Records are written by uploads, the copy job and (later) imports; the admin lists them and a superuser may
    delete them (the delete page of a dataset or a record refuses to run unless the admin may delete the records
    it would take along). Nobody adds or changes one here."""

    list_display = ("id", "instance_id", "language", "external_id", "withdrawn_at")
    list_filter = ("instance_id", "language")
    search_fields = ("external_id", "content_hash")
    list_select_related = ("instance_id",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return request.user.is_active and request.user.is_superuser


admin.site.register(SentenceText, SentenceTextAdmin)
admin.site.register(TranslationPair, TranslationPairAdmin)
admin.site.register(QuestionAnswer, QuestionAnswerAdmin)
admin.site.register(Summarization, SummarizationAdmin)
admin.site.register(TextAudit, TextAuditAdmin)
admin.site.register(OCRDocument, OCRDocumentAdmin)
admin.site.register(BlockText, BlockTextAdmin)
admin.site.register(Conversation, ConversationAdmin)
admin.site.register(SpeechConversation, SpeechConversationAdmin)
admin.site.register(DocumentRecord, DocumentRecordAdmin)
