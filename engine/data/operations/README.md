# Operations data

This directory contains the committed operational files: the board registry, run
and tier state, observations, hand verifications, generated seeds and page-reader
outputs. Who writes which file: `engine/core/file_owners.py`.
`pagereader_rows.json` is a processing/compatibility output, not a second
opportunity lake. The canonical lake is in S3, one shard per category;
`../lake/` holds uncommitted local working copies.

## Hand-verified programme records
`*_programme_verifications.json` records that carry `recheck_after` are hand-verified
(`verified_by: "manual"`). Every asserted fact (status, dates, funding, eligibility,
programme dates) needs `official_evidence.<key> = {quote, url}`. On each run
`recheck_official_urls` re-fetches `official_url` (404/410, or with `recheck_quote`
no evidence quote on the page, flags it). A flagged record, or one past
`recheck_after` whose pages and quotes were not all reconfirmed in that run,
becomes `programme_status: needs_confirmation` with `verification_flag` set.
