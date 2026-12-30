# Changelog

## Unreleased

- Fixed: on Windows, every tool that needs today's date failed, because Windows
  has no time zone data of its own.
- Rewrote the README.

## 0.4.0 (2026-12-29)

Fixed:

- `assignments` left out work that was assigned before its three-week window, so
  long projects and exams could be missing from "what's due".
- `grade_breakdown` was wrong for total-points classes and for assignments with
  a multiplier.
- A page the school doesn't let you see was reported as an expired session, and
  set off a login.
- `assignment_detail` never returned the score, and rubric results had no names.
- `activity_feed` returned its first page again instead of the next one.

Added:

- `grade_projection`, `recent_grades`, `report_card`, `class_page`, `topic`,
  `class_roster` and `download_file`.
- `schedule` covers up to 31 days, `attendance` can list each mark, and
  `assignments_in_range` can search.

Removed:

| Removed | Use instead |
|---|---|
| `daily_announcement` | `schedule` |
| `report_card_templates`, `transcript_templates` | `report_card` |
| `grade_levels` | `school_years` |
| `assignment_status_labels` | `status` is now a word |
| `official_note_types`, `assignment_options`, `calendar_actions`, `directory_info`, `directory_facets` | `api_request` |

Changed:

- Dates look like `Tue 2027-01-05 1:10 PM`, and fields that are empty or false
  are left out.
- In `grade_breakdown`, `weight_raw` and `weight_pct` became `weight` and
  `counts_now_pct`.
