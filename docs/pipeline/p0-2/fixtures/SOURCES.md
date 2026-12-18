# Sources of the recorded responses (card P0-2, recorded 2026-12-18)

Every file is a public, anonymous response (no token, no cookie) of the Hugging Face Hub or its dataset viewer, kept as
`{"status", "headers" (content-type, location, x-repo-commit, x-linked-size, ratelimit, ratelimit-policy, link only), "body"}`.
Names follow `<endpoint>__<dataset>__<params>.json`. Bodies of row responses are cut to 5 rows and 2,000 characters per
text; the repository copy is cut further (160 characters per text, lists to 20 entries, the cut is recorded next to the
list as `<key>__trimmed_from`). Signed query strings of redirect addresses are replaced by `<query redacted: signed address>`.
They move into `hubio/tests/fixtures/2026-12/` in card P4-2.

| Files | Source | Licence (as stated on the dataset card at the time) | Notes |
|---|---|---|---|
| `*__HuggingFaceFW_fineweb-2__*`, `resolve_head__trp_Latn_train__`, `resolve_head__README__` | `HuggingFaceFW/fineweb-2`, commit `af9c13333eb981300149d5ca60a8e9d659b276b9`, configs `trp_Latn` (text excerpts) and `ben_Beng` (error and status responses only) | `odc-by` (ODC-By 1.0) | Web-crawled text; attribution to the FineWeb project, source documents keep their own rights; excerpts only, kept for protocol tests, not as a data set. The text may contain personal data from the open web: do not extend the excerpts. |
| `rows_revision__HuggingFaceFW_fineweb-2__trp_Latn_older_sha` | same dataset, request with `revision=<an older commit>` (the viewer ignored the parameter) | `odc-by` | |
| `*__fka_prompts.chat__*` | `fka/prompts.chat` (small CSV) | `cc0-1.0` | metadata and 5 rows |
| `*__bigcode_the-stack__no_token`, `*__ILSVRC_imagenet-1k__no_token`, `resolve_head__gated_the-stack_data_file__` | `bigcode/the-stack`, `ILSVRC/imagenet-1k` (both gated, `gated: "auto"`) | `other` | status codes, error bodies and public repository metadata only; no data of these datasets was requested or stored |
| `rows__HuggingFaceFW_fineweb-2__ben_Beng_429` | a rate-limit answer of the viewer (HTML page, body cut to 300 characters) | n/a | |
