"""Bengali dialects as first-class languages: the five offered values are accepted wherever a language is
stored, migrations match the models, and the text audit expects Bengali script for them. Mymensingh and Dhakaiya are
no longer offered, but what is stored with them stays valid."""
import io
import unicodedata

from django.apps import apps
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase

from dataset.models import DatasetInstance, SentenceText, TextAudit
from dataset.serializers import SentenceTextSerializer, TextAuditSerializer
from dataset.text_audit import EXPECTED_SCRIPTS, audit_text
from hub import payload
from projects.models import Project
from projects.serializers import ProjectSerializer
from users.models import User
from users.serializers import SelfProfileUpdateSerializer
from utils.constants import LANG_CHOICES, OFFERED_LANG_CHOICES

from .helpers import TenantTestCase

DIALECTS = [
    "Khas Bangla",
    "Sylheti",
    "Noakhali",
    "Chittagonian",
    "Cumilla",
]
RETIRED = ["Mymensingh", "Dhakaiya"]
# A short Bengali-script sentence ("ami bhat khai") and a Devanagari one, written out in the source
BENGALI_TEXT = "আমি ভাত খাই"
DEVANAGARI_TEXT = "आमी भात"
EXISTING = ["English", "Bengali", "Kokborok", "Halam", "Bishnupriya", "Uchai", "Hindi", "Urdu"]


def language_fields():
    """Every (model, field) that stores a language from LANG_CHOICES, in every app."""
    found = []
    for model in apps.get_models():
        for field in model._meta.get_fields():
            if getattr(field, "choices", None) and list(field.choices) == list(LANG_CHOICES):
                found.append((model, field))
            base = getattr(field, "base_field", None)  # ArrayField(CharField(choices=...))
            if base is not None and getattr(base, "choices", None) and list(base.choices) == list(LANG_CHOICES):
                found.append((model, field))
    return found


class ChoicesTests(TestCase):
    def test_every_dialect_is_a_choice_with_the_same_label(self):
        choices = dict(LANG_CHOICES)
        for name in DIALECTS:
            with self.subTest(language=name):
                self.assertEqual(choices.get(name), name)

    def test_each_dialect_is_listed_once_and_nothing_else_was_lost(self):
        values = [value for value, _ in LANG_CHOICES]
        self.assertEqual(len(values), len(set(values)))
        for name in EXISTING:
            with self.subTest(language=name):
                self.assertIn(name, values)

    def test_values_fit_the_narrowest_language_column(self):
        for model, field in language_fields():
            base = getattr(field, "base_field", field)
            for name in DIALECTS:
                with self.subTest(model=model.__name__, field=field.name, language=name):
                    self.assertLessEqual(len(name), base.max_length)

    def test_every_language_column_was_found(self):
        names = {(m.__name__, f.name) for m, f in language_fields()}
        for expected in [
            ("SentenceText", "language"),
            ("TranslationPair", "input_language"),
            ("TextAudit", "language"),
            ("QuestionAnswer", "language"),
            ("Summarization", "language"),
            ("Project", "src_language"),
            ("Project", "tgt_language"),
            ("User", "languages"),
        ]:
            self.assertIn(expected, names)

    def test_every_language_column_accepts_every_dialect_and_rejects_a_stranger(self):
        for model, field in language_fields():
            base = getattr(field, "base_field", field)
            for name in DIALECTS:
                with self.subTest(model=model.__name__, field=field.name, language=name):
                    self.assertEqual(base.clean(name, None), name)
            with self.subTest(model=model.__name__, field=field.name, language="stranger"):
                with self.assertRaises(ValidationError):
                    base.clean("Klingon", None)


class SerializerTests(TenantTestCase):
    def test_dataset_serializers_accept_the_dialects(self):
        for name in DIALECTS:
            with self.subTest(language=name):
                self.assertEqual(SentenceTextSerializer().fields["language"].run_validation(name), name)
                self.assertEqual(TextAuditSerializer().fields["language"].run_validation(name), name)

    def test_user_profile_accepts_the_dialects(self):
        serializer = SelfProfileUpdateSerializer(self.annotator, data={"languages": DIALECTS}, partial=True)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        serializer.save()
        self.annotator.refresh_from_db()
        self.assertEqual(self.annotator.languages, DIALECTS)

    def test_user_profile_still_rejects_a_stranger(self):
        serializer = SelfProfileUpdateSerializer(self.annotator, data={"languages": ["Klingon"]}, partial=True)
        self.assertFalse(serializer.is_valid())

    def test_the_language_endpoints_list_the_dialects(self):
        client = self.client_for(self.owner)
        listed = client.get("/users/languages/fetch/").json()["language"]
        for name in DIALECTS:
            self.assertIn(name, listed)
        choices = client.get("/projects/language_choices/")
        self.assertEqual(choices.status_code, 200)
        listed = [row[0] for row in choices.json()]
        for name in DIALECTS:
            self.assertIn(name, listed)

    def test_projects_and_datasets_store_the_dialects(self):
        dataset = DatasetInstance.objects.create(
            instance_name="Dialects", dataset_type="SentenceText", organisation_id=self.org
        )
        for name in DIALECTS:
            with self.subTest(language=name):
                project = Project.objects.create(
                    title=f"{name} project",
                    organization_id=self.org,
                    workspace_id=self.ws_a,
                    created_by=self.owner,
                    src_language="Bengali",
                    tgt_language=name,
                )
                project.refresh_from_db()
                self.assertEqual(project.tgt_language, name)
                row = SentenceText.objects.create(instance_id=dataset, language=name, text=BENGALI_TEXT)
                row.refresh_from_db()
                self.assertEqual(row.language, name)
        self.assertEqual(SentenceText.objects.filter(language="Khas Bangla").count(), 1)

    def test_a_text_audit_row_is_screened_with_the_dialect_rules(self):
        dataset = DatasetInstance.objects.create(
            instance_name="Audit", dataset_type="TextAudit", organisation_id=self.org
        )
        for name in DIALECTS:
            with self.subTest(language=name):
                good = TextAudit.objects.create(instance_id=dataset, language=name, text=BENGALI_TEXT)
                self.assertEqual(good.auto_flags, "OK")
                bad = TextAudit.objects.create(instance_id=dataset, language=name, text="hello " + BENGALI_TEXT)
                self.assertIn("Other script: Latin", bad.auto_flags)


class MigrationTests(TestCase):
    def test_no_model_change_is_missing_a_migration(self):
        out = io.StringIO()
        # --check exits non-zero (SystemExit) when a migration is missing
        call_command("makemigrations", check=True, dry_run=True, stdout=out, stderr=out)

    def test_migrated_database_state_has_the_dialects(self):
        """The state built by replaying every migration (what a fresh database gets) offers the dialects."""
        state = MigrationExecutor(connection).loader.project_state(
            MigrationExecutor(connection).loader.graph.leaf_nodes()
        )
        expected = list(LANG_CHOICES)
        checked = 0
        for model, field in language_fields():
            migrated = state.apps.get_model(model._meta.app_label, model.__name__)._meta.get_field(field.name)
            migrated_choices = getattr(migrated, "base_field", migrated).choices
            with self.subTest(model=model.__name__, field=field.name):
                self.assertEqual(list(migrated_choices), expected)
            checked += 1
        self.assertGreaterEqual(checked, 13)


class TextAuditScriptTests(TestCase):
    def test_the_dialects_expect_bengali_script_only(self):
        for name in DIALECTS:
            with self.subTest(language=name):
                self.assertEqual(EXPECTED_SCRIPTS.get(name), {"BENGALI"})

    def test_bengali_script_is_accepted(self):
        for name in DIALECTS:
            with self.subTest(language=name):
                self.assertEqual(audit_text(BENGALI_TEXT, name), "OK")

    def test_latin_is_flagged(self):
        for name in DIALECTS:
            with self.subTest(language=name):
                self.assertIn("Other script: Latin x5", audit_text("hello " + BENGALI_TEXT, name))

    def test_devanagari_is_flagged(self):
        for name in DIALECTS:
            with self.subTest(language=name):
                self.assertIn("Other script: Devanagari", audit_text(DEVANAGARI_TEXT, name))

    def test_digits_are_flagged_in_any_script(self):
        bengali_digits = "".join(chr(0x09E6 + n) for n in (1, 2, 3))
        for name in DIALECTS:
            with self.subTest(language=name):
                self.assertEqual(audit_text(BENGALI_TEXT + " 123", name), "Digits: 3")
                self.assertEqual(audit_text(BENGALI_TEXT + " " + bengali_digits, name), "Digits: 3")

    def test_junk_is_flagged(self):
        for name in DIALECTS:
            with self.subTest(language=name):
                self.assertIn("replacement character", audit_text(BENGALI_TEXT + "�", name))
                self.assertIn("invisible character (U+200B)", audit_text(BENGALI_TEXT + "​", name))
                self.assertIn("garbled encoding", audit_text("à¦¬" + BENGALI_TEXT, name))
                self.assertIn("Repeated symbol run", audit_text(BENGALI_TEXT + " ?????", name))

    def test_empty_text_is_reported(self):
        for name in DIALECTS:
            self.assertEqual(audit_text("  ", name), "Empty text")

    def test_expected_scripts_are_real_unicode_script_names(self):
        for name in DIALECTS:
            for script in EXPECTED_SCRIPTS[name]:
                self.assertTrue(unicodedata.name(BENGALI_TEXT[0]).startswith(script))


class RetiredLanguageTests(TenantTestCase):
    """Mymensingh and Dhakaiya were taken off every list of the app. A row, project or profile that already holds one
    must still be read, saved and exported."""

    def test_they_are_not_offered(self):
        offered = [value for value, _ in OFFERED_LANG_CHOICES]
        client = self.client_for(self.owner)
        profile_list = client.get("/users/languages/fetch/").json()["language"]
        project_list = [row[0] for row in client.get("/projects/language_choices/").json()]
        self.assertEqual(profile_list, offered)
        self.assertEqual(project_list, offered)
        for name in RETIRED:
            with self.subTest(language=name):
                self.assertNotIn(name, offered)
                self.assertNotIn(name, payload.LANGUAGES)

    def test_nothing_else_was_taken_off_the_offered_list(self):
        stored = [value for value, _ in LANG_CHOICES]
        offered = [value for value, _ in OFFERED_LANG_CHOICES]
        self.assertEqual(offered, [value for value in stored if value not in RETIRED])

    def test_every_language_column_still_accepts_a_stored_value(self):
        for model, field in language_fields():
            base = getattr(field, "base_field", field)
            for name in RETIRED:
                with self.subTest(model=model.__name__, field=field.name, language=name):
                    self.assertEqual(base.clean(name, None), name)

    def test_a_profile_that_holds_one_can_be_saved_again(self):
        self.annotator.languages = ["Dhakaiya", "Sylheti"]
        self.annotator.save(update_fields=["languages"])
        serializer = SelfProfileUpdateSerializer(
            self.annotator, data={"languages": ["Dhakaiya", "Sylheti", "Bengali"]}, partial=True
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_a_project_and_a_row_that_hold_one_can_be_saved_again(self):
        dataset = DatasetInstance.objects.create(
            instance_name="Old", dataset_type="SentenceText", organisation_id=self.org
        )
        for name in RETIRED:
            with self.subTest(language=name):
                project = Project.objects.create(
                    title=f"{name} project",
                    organization_id=self.org,
                    workspace_id=self.ws_a,
                    created_by=self.owner,
                    src_language="Bengali",
                    tgt_language=name,
                )
                update = ProjectSerializer(project, data={"tgt_language": name}, partial=True)
                self.assertTrue(update.is_valid(), update.errors)
                row = SentenceText.objects.create(instance_id=dataset, language=name, text=BENGALI_TEXT)
                row.full_clean()  # what a re-upload of the dataset file runs on the row
                edit = SentenceTextSerializer(row, data={"language": name}, partial=True)
                self.assertTrue(edit.is_valid(), edit.errors)
                self.assertEqual(row.get_language_display(), name)

    def test_the_text_audit_still_screens_them(self):
        for name in RETIRED:
            with self.subTest(language=name):
                self.assertEqual(audit_text(BENGALI_TEXT, name), "OK")
                self.assertIn("Other script: Latin", audit_text("hello " + BENGALI_TEXT, name))
