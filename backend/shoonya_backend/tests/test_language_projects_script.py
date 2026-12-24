"""scripts/create_language_projects.py builds project payloads the backend accepts and that pick up the right rows.

For datasets whose rows are tagged with the language (SentenceText, TextAudit, QuestionAnswer, Summarization) the
filter is `language=<language>`. For written-Bengali to dialect translation projects the rows are not tagged with
the dialect as `language`: TranslationPair has `input_language`/`output_language`, SentenceText holds the Bengali
source, and the dialect is the project's target language (`tgt_language`, `variable_parameters`)."""
import importlib.util
from argparse import Namespace
from pathlib import Path

from dataset.models import DatasetInstance, SentenceText, TranslationPair
from projects.registry_helper import ProjectRegistry
from projects.tasks import check_filter_string, filter_data_items
from utils.constants import LANG_CHOICES, OFFERED_LANG_CHOICES

from .helpers import TenantTestCase

# <repo>/backend/shoonya_backend/tests/this file -> <repo>/scripts (in the test container: /usr/src/scripts)
SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "create_language_projects.py"
spec = importlib.util.spec_from_file_location("create_language_projects", SCRIPT)
script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script)

DIALECTS = script.BENGALI_DIALECTS
TAGGED_TYPES = ["QuestionAnswerEditing", "SummarizationEditing", "TextAuditing", "ContextualSentenceVerification"]
PAIR_TYPES = ["TranslationEditing", "ContextualTranslationEditing", "SemanticTextualSimilarity_Scale5"]
SENTENCE_TRANSLATION = "MonolingualTranslation"


def args_for(project_type, **extra):
    base = dict(
        project_type=project_type, dataset_id=[1], user_id=1, workspace_id=1, organisation_id=1,
        title=None, description=None, sample=None, annotators_per_task=1, src_language="Bengali",
    )
    base.update(extra)
    return Namespace(**base)


class PayloadTests(TenantTestCase):
    def test_the_dialect_list_matches_the_backend_choices(self):
        values = [value for value, _ in OFFERED_LANG_CHOICES]
        self.assertEqual(len(DIALECTS), 5)
        for name in DIALECTS:
            self.assertIn(name, values)

    def test_every_filter_passes_the_backends_own_check(self):
        for project_type in TAGGED_TYPES + PAIR_TYPES + [SENTENCE_TRANSLATION]:
            for name in DIALECTS:
                with self.subTest(project_type=project_type, language=name):
                    payload = script.build_payload(args_for(project_type), name)
                    check_filter_string(project_type, payload["filter_string"])  # raises LookupRefused

    def test_the_registry_agrees_with_the_scripts_idea_of_translation_projects(self):
        types = ProjectRegistry.get_instance().project_types
        from_pairs = {t for t, i in types.items() if i.get("input_dataset", {}).get("class") == "TranslationPair"}
        self.assertEqual(from_pairs, set(script.TRANSLATION_FROM_PAIRS))
        from_sentences = {
            t for t, i in types.items()
            if i.get("input_dataset", {}).get("class") == "SentenceText"
            and "output_language" in i.get("output_dataset", {}).get("fields", {}).get("variable_parameters", [])
        }
        self.assertEqual(from_sentences, set(script.TRANSLATION_FROM_SENTENCES))
        self.assertIn(SENTENCE_TRANSLATION, from_sentences)

    def test_tagged_datasets_keep_the_language_filter_and_set_no_pair(self):
        for project_type in TAGGED_TYPES:
            for name in DIALECTS:
                with self.subTest(project_type=project_type, language=name):
                    payload = script.build_payload(args_for(project_type), name)
                    self.assertEqual(payload["filter_string"], f"language={name}")
                    self.assertNotIn("src_language", payload)
                    self.assertNotIn("tgt_language", payload)
                    self.assertEqual(payload["variable_parameters"], {})

    def test_translation_projects_target_the_dialect_from_written_bengali(self):
        for project_type in PAIR_TYPES + [SENTENCE_TRANSLATION]:
            for name in DIALECTS:
                with self.subTest(project_type=project_type, language=name):
                    payload = script.build_payload(args_for(project_type), name)
                    self.assertEqual(payload["src_language"], "Bengali")
                    self.assertEqual(payload["tgt_language"], name)
                    self.assertIn(payload["src_language"], dict(LANG_CHOICES))
                    self.assertIn(payload["tgt_language"], dict(LANG_CHOICES))

    def test_the_source_language_can_be_changed(self):
        payload = script.build_payload(args_for("TranslationEditing", src_language="English"), "Sylheti")
        self.assertEqual(payload["src_language"], "English")
        self.assertIn("input_language=English", payload["filter_string"])

    def test_variable_parameters_cover_what_task_creation_reads(self):
        registry = ProjectRegistry.get_instance()
        for project_type in TAGGED_TYPES + PAIR_TYPES + [SENTENCE_TRANSLATION]:
            needed = registry.get_output_dataset_and_fields(project_type)["fields"].get("variable_parameters", [])
            for name in DIALECTS:
                with self.subTest(project_type=project_type, language=name):
                    given = script.build_payload(args_for(project_type), name)["variable_parameters"]
                    for key in needed:  # tasks.py reads variable_parameters[key]; a missing one is a KeyError
                        self.assertIn(key, given)
                    if SENTENCE_TRANSLATION == project_type:
                        self.assertEqual(given, {"output_language": name})

    def test_titles_name_the_pair(self):
        payload = script.build_payload(args_for("TranslationEditing"), "Sylheti")
        self.assertEqual(payload["title"], "Bengali to Sylheti translation editing")
        payload = script.build_payload(args_for("TextAuditing"), "Sylheti")
        self.assertEqual(payload["title"], "Sylheti text audit")


class SelectionTests(TenantTestCase):
    """The filters select the right rows through the backend's own filter_data_items."""

    def select(self, project_type, dataset, name):
        payload = script.build_payload(args_for(project_type), name)
        return filter_data_items(project_type, [dataset.pk], payload["filter_string"])

    def test_pairs_are_selected_by_output_language(self):
        dataset = DatasetInstance.objects.create(
            instance_name="Pairs", dataset_type="TranslationPair", organisation_id=self.org
        )
        for target in ["Sylheti", "Sylheti", "Chittagonian"]:
            TranslationPair.objects.create(
                instance_id=dataset, input_language="Bengali", output_language=target,
                input_text="x", output_text="y", machine_translation="z",
            )
        TranslationPair.objects.create(  # English source is not written Bengali
            instance_id=dataset, input_language="English", output_language="Sylheti", input_text="x", output_text="y",
        )
        for project_type in PAIR_TYPES:
            with self.subTest(project_type=project_type):
                self.assertEqual(len(self.select(project_type, dataset, "Sylheti")), 2)
                self.assertEqual(len(self.select(project_type, dataset, "Chittagonian")), 1)
                self.assertEqual(len(self.select(project_type, dataset, "Cumilla")), 0)

    def test_monolingual_translation_takes_the_bengali_sentences(self):
        dataset = DatasetInstance.objects.create(
            instance_name="Sentences", dataset_type="SentenceText", organisation_id=self.org
        )
        for _ in range(3):
            SentenceText.objects.create(instance_id=dataset, language="Bengali", text="t")
        SentenceText.objects.create(instance_id=dataset, language="English", text="t")
        for name in DIALECTS:
            with self.subTest(language=name):
                self.assertEqual(len(self.select(SENTENCE_TRANSLATION, dataset, name)), 3)

    def test_tagged_rows_are_selected_by_the_dialect(self):
        dataset = DatasetInstance.objects.create(
            instance_name="Tagged", dataset_type="SentenceText", organisation_id=self.org
        )
        SentenceText.objects.create(instance_id=dataset, language="Sylheti", text="t")
        SentenceText.objects.create(instance_id=dataset, language="Sylheti", text="t")
        SentenceText.objects.create(instance_id=dataset, language="Chittagonian", text="t")
        self.assertEqual(len(self.select("ContextualSentenceVerification", dataset, "Sylheti")), 2)
        self.assertEqual(len(self.select("ContextualSentenceVerification", dataset, "Chittagonian")), 1)
