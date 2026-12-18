#!/usr/bin/env python3
"""Create one Shoonya project per language from a single mixed-language dataset.

Works for project types whose input dataset has a `language` field and needs no extra parameters:
QuestionAnswerEditing, SummarizationEditing, SentenceSplitting, ContextualSentenceVerification, ...
Each project gets the filter `language=<Language>`, so it only picks up that language's rows.

Translation project types are different: their rows are not tagged with the target language as `language`, so the
payload is built for "--src-language (default Bengali) to <Language>": it sets the project's `src_language` and
`tgt_language`, and
  * TranslationEditing, ContextualTranslationEditing, SemanticTextualSimilarity_Scale5 (TranslationPair rows) filter on
    `input_language=<src>&output_language=<Language>`;
  * MonolingualTranslation (SentenceText source rows, new TranslationPair rows) filters on `language=<src>` and passes
    `variable_parameters={"output_language": <Language>}`, which task creation needs.

Only create a project for a language once rows for it exist in the dataset; an empty selection
produces a project with no tasks.

Example
  SHOONYA_TOKEN=... create_language_projects.py --project-type QuestionAnswerEditing \
      --dataset-id 3 --languages Kokborok Chakma Mog --workspace-id 1 --organisation-id 1 --user-id 1 \
      --base-url http://localhost:8001
  # --tripura expands to every Tripura language configured in this fork; --dialects to the seven Bengali dialects
  # (e.g. TranslationEditing or MonolingualTranslation projects from written Bengali to each dialect, or
  # TextAuditing projects on rows tagged with the dialect); --dry-run prints the payloads.

The JWT access token is read from $SHOONYA_TOKEN (never a CLI argument).
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request

TRIPURA_LANGUAGES = [
    "Kokborok", "Bengali", "Chakma", "Mog", "Mizo", "Garo", "Bishnupriya", "Halam", "Reang",
    "Jamatia", "Noatia", "Darlong", "Kuki", "Orang", "Uchai", "Manipuri", "Hindi",
]

# Bengali dialects (all written in Bengali script), for written-Bengali to dialect datasets.
BENGALI_DIALECTS = [
    "Khas Bangla", "Sylheti", "Noakhali", "Chittagonian", "Cumilla", "Mymensingh", "Dhakaiya",
]

# Translation project types (see the docstring): rows are selected by input/output language, not by `language`.
TRANSLATION_FROM_PAIRS = ("TranslationEditing", "ContextualTranslationEditing", "SemanticTextualSimilarity_Scale5")
TRANSLATION_FROM_SENTENCES = ("MonolingualTranslation",)

# Readable names for the default title, e.g. "Kokborok question-answer review".
TITLE_NAMES = {
    "TranslationEditing": "translation editing",
    "ContextualTranslationEditing": "contextual translation editing",
    "SemanticTextualSimilarity_Scale5": "similarity rating",
    "MonolingualTranslation": "translation",
    "QuestionAnswerEditing": "question-answer review",
    "SummarizationEditing": "summarization editing",
    "TextAuditing": "text audit",
}


def build_payload(args, language):
    name = TITLE_NAMES.get(args.project_type, args.project_type)
    sampling = {"count": args.sample} if args.sample else {}
    src = args.src_language
    is_translation = args.project_type in TRANSLATION_FROM_PAIRS + TRANSLATION_FROM_SENTENCES
    if args.project_type in TRANSLATION_FROM_PAIRS:
        filter_string = f"input_language={src}&output_language={language}"
    elif args.project_type in TRANSLATION_FROM_SENTENCES:
        filter_string = f"language={src}"
    else:
        filter_string = f"language={language}"
    pair = f"{src} to {language}" if is_translation else language
    payload = {
        "title": args.title or f"{pair} {name}",
        "description": args.description or f"{name} for {pair}",
        "created_by": args.user_id,
        "is_archived": False,
        "is_published": False,
        "users": [args.user_id],
        "workspace_id": args.workspace_id,
        "organization_id": args.organisation_id,
        "filter_string": filter_string,
        "sampling_mode": "r" if args.sample else "f",
        "sampling_parameters_json": sampling,
        "project_type": args.project_type,
        "dataset_id": args.dataset_id,
        "label_config": "string",
        "variable_parameters": {},
        "project_mode": "Annotation",
        "required_annotators_per_task": args.annotators_per_task,
        "project_stage": 1,
    }
    if is_translation:
        payload["src_language"] = src
        payload["tgt_language"] = language
    if args.project_type in TRANSLATION_FROM_SENTENCES:
        payload["variable_parameters"] = {"output_language": language}
    return payload


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--project-type", required=True)
    p.add_argument("--dataset-id", type=int, nargs="+", required=True)
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--languages", nargs="+")
    group.add_argument("--tripura", action="store_true", help="Use the default list of Tripura languages")
    group.add_argument("--dialects", action="store_true", help="Use the seven Bengali dialects")
    p.add_argument("--src-language", default="Bengali", help="Source language of translation project types (default Bengali)")
    p.add_argument("--workspace-id", type=int, required=True)
    p.add_argument("--organisation-id", type=int, required=True)
    p.add_argument("--user-id", type=int, required=True)
    p.add_argument("--base-url", default="http://localhost:8000")
    p.add_argument("--title", help="Override the title (only sensible with a single language)")
    p.add_argument("--description")
    p.add_argument("--sample", type=int, help="Randomly sample this many items instead of using all")
    p.add_argument("--annotators-per-task", type=int, default=1)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()

    languages = TRIPURA_LANGUAGES if args.tripura else BENGALI_DIALECTS if args.dialects else args.languages
    token = os.environ.get("SHOONYA_TOKEN")
    if not token and not args.dry_run:
        sys.exit("Set SHOONYA_TOKEN (a JWT access token).")

    for language in languages:
        payload = build_payload(args, language)
        if args.dry_run:
            print(json.dumps(payload, ensure_ascii=False))
            continue
        req = urllib.request.Request(
            f"{args.base_url.rstrip('/')}/projects/", data=json.dumps(payload).encode(), method="POST",
            headers={"Content-Type": "application/json", "Authorization": f"JWT {token}"},
        )
        try:
            with urllib.request.urlopen(req) as resp:
                print(f"{language}: created project {json.loads(resp.read()).get('id')}")
        except urllib.error.HTTPError as err:
            print(f"{language}: FAILED {err.code} {err.read().decode()[:200]}")


if __name__ == "__main__":
    main()
