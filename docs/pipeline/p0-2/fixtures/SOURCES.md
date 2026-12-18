# Sources of the recorded responses (card P0-2, recorded 2026-12-18)

Every file is a public, anonymous response (no token, no cookie) of the Hugging Face Hub or its dataset viewer, kept as
`{"status", "headers" (content-type, location, x-repo-commit, x-linked-size, ratelimit, ratelimit-policy, link only), "body"}`.
Names follow `<endpoint>__<dataset>__<params>.json`. Bodies of row responses are cut to 5 rows. The repository copy
contains **no web text**: the `text` and `url` cells of every row are synthetic placeholders (the original length is
in the placeholder), `file_path` is redacted, and lists are cut to 20 entries (the original length is recorded next to the
list as `<key>__trimmed_from`); the structure, keys, headers, status codes, ids and numbers are the real ones. The untrimmed
copy (texts cut to 2,000 characters) is kept outside the repository. Signed query strings of redirect addresses are replaced by
`<query redacted: signed address>`. (`.gitignore` ignores `*.json`; `!docs/pipeline/p0-2/fixtures/*.json` re-includes these. P4-2's
`hubio/tests/fixtures/**/*.json` needs the same negation.)
They move into `hubio/tests/fixtures/2026-12/` in card P4-2.

| Files | Source | Licence (as stated on the dataset card at the time) | Notes |
|---|---|---|---|
| `*__HuggingFaceFW_fineweb-2__*`, `resolve_head__trp_Latn_train__`, `resolve_head__README__` | dataset id `HuggingFaceFW/fineweb-2`, revision (commit sha) `af9c13333eb981300149d5ca60a8e9d659b276b9`, configs `trp_Latn` (text excerpts) and `ben_Beng` (error and status responses only) | `odc-by` (ODC-By 1.0) | Web-crawled data from Common Crawl: use is also subject to Common Crawl's Terms of Use, and source documents keep their own rights. Attribution to the FineWeb project (Hugging Face). The repository copy holds no crawled text (synthetic placeholders), only protocol structure; do not add real excerpts, they may contain personal data from the open web. |
| `rows_revision__HuggingFaceFW_fineweb-2__trp_Latn_older_sha` | dataset id `HuggingFaceFW/fineweb-2`, request with `revision=<an older commit>` (the viewer ignored the parameter) | `odc-by` | |
| `*__fka_prompts.chat__*` | `fka/prompts.chat` (small CSV) | `cc0-1.0` | metadata and 5 rows |
| `*__bigcode_the-stack__no_token`, `*__ILSVRC_imagenet-1k__no_token`, `resolve_head__gated_the-stack_data_file__` | `bigcode/the-stack`, `ILSVRC/imagenet-1k` (both gated, `gated: "auto"`) | `other` | status codes, error bodies and public repository metadata only; no data of these datasets was requested or stored |
| `rows__HuggingFaceFW_fineweb-2__ben_Beng_429` | a rate-limit answer of the viewer (HTML page, body cut to 300 characters) | n/a | |
