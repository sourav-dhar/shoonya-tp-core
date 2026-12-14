#!/usr/bin/env python3
"""Convert a Hugging Face (or local) dataset into a file Shoonya can import, and optionally upload it.

Shoonya imports CSV/TSV/JSON/YAML/XLSX files whose column names match the dataset model's fields:
  TranslationPair -> input_language, input_text, output_language, output_text
  SentenceText    -> language, text
  QuestionAnswer  -> language, question, answer, context
  Summarization   -> language, text, summary
  TextAudit       -> language, text   (auto_flags are computed by Shoonya on import)

Examples
  # Kokborok->English pairs in a 2-column CSV (columns "source" = Kokborok, "target" = English)
  hf_to_shoonya.py --repo doeltripura/english_kokborok --file train.csv \
      --type TranslationPair --src-col source --tgt-col target --src-lang Kokborok --tgt-lang English

  # JSON where each row has a list of translations ("trgs"): one output row per element
  hf_to_shoonya.py --repo sdmy/kokborok --file gatitos_en_trp.json \
      --type TranslationPair --src-col src --tgt-col trgs --src-lang English --tgt-lang Kokborok

  # Question-answer pairs ("User: ..." / "Assistant: ..." prefixes removed), for a QuestionAnswerEditing project
  hf_to_shoonya.py --repo agnivamaiti/kokborok-qa --file data/train-00000-of-00001.parquet \
      --type QuestionAnswer --question-col prompt --answer-col completion --lang Kokborok \
      --strip-prefix "User:" --strip-prefix "Assistant:"

  # Paragraphs to audit for mixed languages / digits / junk (a TextAuditing project)
  hf_to_shoonya.py --file paragraphs.csv --type TextAudit --text-col paragraph --lang Kokborok

  # Passages with draft summaries, for a SummarizationEditing project (--summary-col is optional)
  hf_to_shoonya.py --file passages.csv --type Summarization --text-col passage --summary-col summary --lang Bengali

  # Monolingual Kokborok sentences for a SentenceText dataset
  hf_to_shoonya.py --file sentences.csv --type SentenceText --text-col text --lang Kokborok

Add --upload to push the result to a running Shoonya (token from $SHOONYA_TOKEN, never a CLI argument):
  SHOONYA_TOKEN=... hf_to_shoonya.py ... --upload --base-url http://localhost:8001 \
      --create-instance "Kokborok-English (HF)" --organisation-id 1 --user-id 1
Check the dataset's licence on its Hugging Face page before importing or redistributing it.
"""
import argparse
import csv
import io
import json
import os
import sys
import urllib.request
import uuid

HF_URL = "https://huggingface.co/datasets/{repo}/resolve/main/{file}"
COLUMNS = {
    "TranslationPair": ["input_language", "input_text", "output_language", "output_text"],
    "SentenceText": ["language", "text"],
    "QuestionAnswer": ["language", "question", "answer", "context"],
    "Summarization": ["language", "text", "summary"],
    "TextAudit": ["language", "text"],
}


def read_rows(path):
    """Return a list of dict rows from a csv/tsv/json/jsonl/parquet file."""
    ext = path.rsplit(".", 1)[-1].lower()
    if ext in ("csv", "tsv"):
        with open(path, newline="", encoding="utf-8-sig") as f:
            return list(csv.DictReader(f, delimiter="\t" if ext == "tsv" else ","))
    if ext == "json":
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else [data]
    if ext == "jsonl":
        with open(path, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]
    if ext == "parquet":
        try:
            import pandas as pd
        except ImportError:
            sys.exit("Reading parquet needs pandas + pyarrow: pip install pandas pyarrow")
        return pd.read_parquet(path).to_dict("records")
    sys.exit(f"Unsupported input type: .{ext}")


def as_list(value):
    return value if isinstance(value, list) else [value]


def clean(value, strip_prefixes=()):
    text = " ".join(str(value).split()) if value is not None else ""
    for prefix in strip_prefixes:
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
            break
    return text


def convert(rows, args):
    out, skipped = [], 0
    for row in rows:
        if args.type in ("SentenceText", "TextAudit"):
            for text in as_list(row.get(args.text_col)):
                if clean(text):
                    out.append({"language": args.lang, "text": clean(text)})
                else:
                    skipped += 1
            continue
        if args.type == "QuestionAnswer":
            question = clean(row.get(args.question_col), args.strip_prefix)
            answer = clean(row.get(args.answer_col), args.strip_prefix) if args.answer_col else ""
            context = clean(row.get(args.context_col)) if args.context_col else ""
            if question:
                out.append({"language": args.lang, "question": question, "answer": answer, "context": context})
            else:
                skipped += 1
            continue
        if args.type == "Summarization":
            text = clean(row.get(args.text_col))
            summary = clean(row.get(args.summary_col)) if args.summary_col else ""
            if text:
                out.append({"language": args.lang, "text": text, "summary": summary})
            else:
                skipped += 1
            continue
        srcs, tgts = as_list(row.get(args.src_col)), as_list(row.get(args.tgt_col))
        for s in srcs:
            for t in tgts:
                if clean(s) and clean(t):
                    out.append({
                        "input_language": args.src_lang, "input_text": clean(s),
                        "output_language": args.tgt_lang, "output_text": clean(t),
                    })
                else:
                    skipped += 1
    return out, skipped


def write_csv(rows, columns, path):
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def api(method, url, token, body=None, headers=None):
    req = urllib.request.Request(url, data=body, method=method)
    req.add_header("Authorization", f"JWT {token}")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read() or b"{}")


def upload(path, args):
    token = os.environ.get("SHOONYA_TOKEN")
    if not token:
        sys.exit("Set SHOONYA_TOKEN (a JWT access token) to upload.")
    base = args.base_url.rstrip("/")
    instance_id = args.instance_id
    if args.create_instance:
        payload = {
            "instance_name": args.create_instance, "instance_description": args.description or "",
            "organisation_id": args.organisation_id, "dataset_type": args.type,
            "users": [args.user_id],
        }
        created = api("POST", f"{base}/data/instances/", token, json.dumps(payload).encode(),
                      {"Content-Type": "application/json"})
        instance_id = created["instance_id"]
        print(f"Created dataset instance {instance_id}")
    if not instance_id:
        sys.exit("Pass --instance-id or --create-instance.")
    boundary = uuid.uuid4().hex
    with open(path, "rb") as f:
        file_bytes = f.read()
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="deduplicate"\r\n\r\ntrue\r\n'.encode(),
        (f'--{boundary}\r\nContent-Disposition: form-data; name="dataset"; '
         f'filename="{os.path.basename(path)}"\r\nContent-Type: text/csv\r\n\r\n').encode(),
        file_bytes, f"\r\n--{boundary}--\r\n".encode(),
    ]
    result = api("POST", f"{base}/data/instances/{instance_id}/upload/", token, b"".join(parts),
                 {"Content-Type": f"multipart/form-data; boundary={boundary}"})
    print(result.get("message", result))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--repo", help="Hugging Face dataset id, e.g. doeltripura/english_kokborok")
    p.add_argument("--file", required=True, help="File in the HF repo, or a local path when --repo is omitted")
    p.add_argument("--type", choices=COLUMNS, required=True, help="Shoonya dataset type to produce")
    p.add_argument("--src-col"), p.add_argument("--tgt-col"), p.add_argument("--text-col")
    p.add_argument("--question-col"), p.add_argument("--answer-col"), p.add_argument("--context-col")
    p.add_argument("--summary-col")
    p.add_argument("--strip-prefix", action="append", default=[], help="Prefix to remove from QA text (repeatable)")
    p.add_argument("--src-lang"), p.add_argument("--tgt-lang"), p.add_argument("--lang")
    p.add_argument("--out", default="shoonya_import.csv")
    p.add_argument("--upload", action="store_true")
    p.add_argument("--base-url", default="http://localhost:8000")
    p.add_argument("--instance-id", type=int)
    p.add_argument("--create-instance", metavar="NAME")
    p.add_argument("--description")
    p.add_argument("--organisation-id", type=int)
    p.add_argument("--user-id", type=int)
    args = p.parse_args()

    if args.type == "TranslationPair" and not all([args.src_col, args.tgt_col, args.src_lang, args.tgt_lang]):
        sys.exit("TranslationPair needs --src-col --tgt-col --src-lang --tgt-lang")
    if args.type in ("SentenceText", "Summarization", "TextAudit") and not all([args.text_col, args.lang]):
        sys.exit(f"{args.type} needs --text-col --lang")
    if args.type == "QuestionAnswer" and not all([args.question_col, args.lang]):
        sys.exit("QuestionAnswer needs --question-col --lang")

    src = args.file
    if args.repo:
        src = os.path.join(os.path.dirname(os.path.abspath(args.out)), os.path.basename(args.file))
        urllib.request.urlretrieve(HF_URL.format(repo=args.repo, file=args.file), src)
        print(f"Downloaded {args.repo}/{args.file}")

    rows, skipped = convert(read_rows(src), args)
    write_csv(rows, COLUMNS[args.type], args.out)
    print(f"Wrote {len(rows)} rows to {args.out} ({skipped} empty values skipped)")
    for r in rows[:3]:
        print("  ", r)
    if args.upload:
        upload(args.out, args)


if __name__ == "__main__":
    main()
