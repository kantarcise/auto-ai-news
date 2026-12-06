# Briefing JSON Contract (`schema_version: 1`)

`scripts/briefing_schema.py` defines the sanitized, versioned `briefing.json` intermediate contract shared between selection/enrichment stages and v2 presentation modules (Milestone: *v2 Briefing Redesign*, issue #57).

## Design Rules

- **No raw article bodies or credentials**: `evidence_stats` stores only numeric `word_count`, `provenance`, `completeness`, and `truncated` — never article body text or raw provider responses.
- **Timezone-aware UTC timestamps**: `generated_at` and story `published` timestamps must be timezone-aware ISO-8601 strings; `report_date` and history dates are `YYYY-MM-DD` UTC dates.
- **Strict URL validation**: Every URL (`url`, `canonical_url`, `alternate_coverage[*].url`, `catch_up[*].url`, `receipt_urls`) must use `http` or `https` with a non-empty host, and `canonical_url` must match `canonicalize_url(url)`.
- **Rules & fallback parity**: Rules-only (`selection: "rules"`) and fallback (`selection: "rules-fallback"`) runs emit the same `schema_version: 1` contract with `model: null`, `policy: null`, and `answers: null`.

## Top-Level Fields

| Field | Type | Description |
| --- | --- | --- |
| `schema_version` | `int` (`1`) | Contract version. |
| `generated_at` | `str` (ISO-8601 UTC) | Generation/capture timestamp (UTC offset required). |
| `report_date` | `str` (`YYYY-MM-DD`) | UTC report date. |
| `lookback_hours` | `int` (`>= 1`) | Coverage window in hours (default `72`). |
| `selection` | `str` | `"model-assisted"`, `"rules"`, or `"rules-fallback"`. |
| `model` | `str \| null` | Assessment model ID (required when `model-assisted`, `null` otherwise). |
| `policy` | `str \| null` | Assessment policy version (required when `model-assisted`, `null` otherwise). |
| `history_enabled` | `bool` | Whether cross-day publication history was supplied (`true` in daily runs, `false` in local historyless runs). |
| `stories` | `list[Story]` | Ranked selected stories (sequential `rank` `1..N`, unique `canonical_url` and `id`). |
| `catch_up` | `list[CatchUp]` | Deduplicated previously included URLs still within `lookback_hours`. |
| `previous_report_dates` | `list[str]` | Recent earlier daily release dates (`YYYY-MM-DD`). |
| `legacy_release_count` | `int` | Count of older releases without receipt comments. |
| `diagnostics` | `list[{source, message}]` | Freshness, selection-cap, and skipped-source diagnostics. |
| `receipt_urls` | `list[str]` | Canonical URLs recorded in the day's publication receipt. |

## Story Fields

Each entry in `stories` contains (exact key set enforced; unknown keys rejected):
- Identity & attribution: `id` (`int | null`), `rank` (`int >= 1`), `title`, `url`, `canonical_url`, `source`, `publisher`, `category` (`frontier_lab` | `research` | `engineering` | `commentary` | `other`), `published` (ISO-8601 UTC or `null`).
- Ranking & feed reading time: `rank_score`, `stars` (`1..5`), `word_count`, `read_minutes` (`int >= 1 | null`), `content_provenance` (`rss_content` | `atom_content` | `summary` | `article_body` | `extracted_body` | `partial_body` | `missing` | `unavailable`).
- Captured evidence metadata: `evidence_stats` (`{word_count, provenance, completeness, truncated}` or `null`, where `provenance` is one of `rss_content` | `atom_content` | `article_body` | `public_preview` | `feed_excerpt` | `feed_summary` | `title_only` | `unavailable` and `completeness` is `unknown` | `partial` | `full`).
- Model signals: `answers` (`{ai_subject, engineering_detail, article_type}` when `selection == "model-assisted"`, `null` otherwise).
- Grouping & enrichment: `alternate_coverage` (`[{source, url}]`), `clairic_detail` (`{text, english_rendering}` or `null`), `title_gloss` (`str | null`).

## Usage & Fixture

- Produce via CLI: pass `--briefing-output /tmp/briefing.json` to `python3 -m scripts.production_model_report`.
- Validate/load/write in Python: `scripts.briefing_schema.validate_briefing`, `load_briefing`, `write_briefing`.
- Frozen sample fixture for Wave 1 parallel development: `tests/fixtures/sample_briefing.json` (modeled on `daily-2026-12-04`).
