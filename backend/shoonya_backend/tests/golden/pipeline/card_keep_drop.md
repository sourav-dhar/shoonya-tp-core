---
license:
- cc-by-4.0
- odc-by
language:
- ben
- trp
pretty_name: "Keep or drop (web text quality)"
task_categories:
- text-classification
size_categories:
- n<1K
source_datasets:
- HuggingFaceFW/fineweb-2
tags:
- shoonya
configs:
- config_name: default
  data_files:
  - split: train
    path: data/train-*.parquet
---

# Keep or drop \(web text quality\)

4 records with labels and answers added by people in Shoonya, an annotation tool. Exported on 2026\-01\-02, with version 1 of the form.

## Access

This repository is created private, and its owner decides who else may open it.

## Languages

| Language | Code | Records |
|---|---|---|
| Bengali | `ben` | 1 |
| Kokborok | `trp` | 3 |

The `language` column of each row holds the name in the first column.

## What a row holds

Columns: `record_id`, `language`, `schema_version`, `stage`, `fields`, `answers`, `source`.

`fields` holds the values of the record at the time of the export. They may differ from what the labeller saw, if the record was changed after the task was made.

| Field | Title | Description |
|---|---|---|
| `text` | Document |  |
| `url` | Source address |  |
| `language_score` | Language score |  |

`answers` holds one entry per question below, empty when the question was not answered.

## Questions and answer counts

### Keep this document? (`decision`)

One choice. Answered in 4 of 4 records.

| Code | Label | Records |
|---|---|---|
| `keep` | Keep | 2 |
| `drop` | Drop | 2 |

- `keep`: Readable text in the stated language

### Why drop it? (`drop_reasons`)

Any number of choices. Answered in 2 of 4 records. Asked only when `decision` is `drop`.

| Code | Label | Records |
|---|---|---|
| `spam_ads` | Spam or advertising | 1 |
| `boilerplate` | Menus, cookie notices, boilerplate | 1 |
| `machine_generated` | Machine\-generated or machine\-translated | 0 |
| `wrong_language` | Wrong language | 1 |
| `mixed_language` | Mixed languages | 0 |
| `adult` | Adult content | 0 |
| `hate_or_toxic` | Hateful or toxic | 0 |
| `personal_data` | Personal data | 0 |
| `garbled` | Garbled or truncated | 0 |
| `other` | Other | 0 |

### Content quality (`quality`)

Rating. Answered in 3 of 4 records.

| Rating | Meaning | Records |
|---|---|---|
| 1 | Very poor | 1 |
| 2 | Poor | 0 |
| 3 | Acceptable | 0 |
| 4 | Good | 1 |
| 5 | Excellent | 1 |

## Guidelines given to annotators

> Keep documents that are real, readable text in the stated language\. Drop spam, boilerplate, machine\-generated text, text in the wrong language and anything unreadable\. Rate the content quality of every document, and add a short comment only when something needs explaining\.

## How the data was made

People labelled the records in Shoonya with the questions above. Each row holds one final answer to each question, taken from the last stage the record passed: 4 from annotation.

Agreement between annotators is not reported for this export.

## Sources

| Source dataset | Subset, split, commit | Licence, records |
|---|---|---|
| [HuggingFaceFW/fineweb\-2](https://huggingface.co/datasets/HuggingFaceFW/fineweb-2) | trp\_Latn, train, commit [cccccccccccc](https://huggingface.co/datasets/HuggingFaceFW/fineweb-2/tree/cccccccccccccccccccccccccccccccccccccccc) | odc\-by, 4 records |

## Personal data

The export adds no name, e-mail address or account id of the people who labelled the records.

Before the export a filter looked for e-mail addresses and phone numbers and put &lt;EMAIL&gt; and &lt;PHONE&gt; in their place: 2 e-mail addresses and 1 phone number were replaced.

It is a filter, not a guarantee. It does not find:

- numbers or addresses spelled out in words, in any language
- digits replaced by look\-alikes, such as the letter O for zero
- phone numbers without an area code \(a local number of six to eight digits\)
- a number of another country written without \+ or 00
- addresses written as 'name at site dot com' without brackets, unless the site is a large mail provider
- a person's name, a postal address, a date of birth, an identity or account number
- a social media handle or a web address that identifies a person
- anything inside a linked image, file or web page
- a contact split across two fields or two lines
- phone numbers written in unusual groups, such as 98 765 43210
- payment ids whose handle is not one of the common ones
- addresses in a script other than Latin, Bengali and Devanagari
- encoded forms other than %40, %20, %2B and &amp;\#64;
- numbers with words or unexpected characters between the digits, or with a comma and a space

Apart from that, the texts, the written answers and the words of the form are as they were written. A name, a postal address or a social media handle in them is still there.

## Consent

The person who made this export, the owner of the organisation or an administrator of the platform, confirmed on 2026\-01\-02 that the people whose answers are in it agreed to its release (statement version 1).

## Licence and attribution

**Labels and written answers** added in Shoonya: [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).

**Source text** is not relicensed. What stands in `fields` and `shown_fields`, and the words that marks and corrected texts copy from it, keeps the terms of its source; the licence above does not cover it.

A source's own dataset card can set further terms of use: read it before you use that text.

The card of [HuggingFaceFW/fineweb\-2](https://huggingface.co/datasets/HuggingFaceFW/fineweb-2) says that the use of its data is also subject to [CommonCrawl's Terms of Use](https://commoncrawl.org/terms-of-use).

The text from [HuggingFaceFW/fineweb\-2](https://huggingface.co/datasets/HuggingFaceFW/fineweb-2) is published there under the [Open Data Commons Attribution licence (ODC-BY 1.0)](https://opendatacommons.org/licenses/by/1-0/). If you share it, or a database made from it, keep the attribution: say that it comes from [HuggingFaceFW/fineweb\-2](https://huggingface.co/datasets/HuggingFaceFW/fineweb-2).

## Known limitations

- The labels and answers are the judgements of people and can be wrong. No agreement figure comes with them.
- The language of a row is that of its record. A written answer can be in another dialect or script.
- Contact removal is a filter and misses things: see Personal data.

## Asking for something to be removed

To ask for that, open a discussion on this repository, without putting personal details in it, or ask the organisation that made the data. Later versions can leave it out. Earlier versions stay in the history of the repository until its owner removes them there, and copies already downloaded cannot be called back.

## Citation

Give the title above, the address of this repository and the commit you used, and credit the source datasets.
