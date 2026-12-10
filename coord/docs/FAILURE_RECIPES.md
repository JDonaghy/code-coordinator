# Failure recipes (#4356)

A persisted, append-only cache of known failure signatures for
`coord.failure_recipes`/`coord.failure_triage`. Each entry below lets the
triage classifier (`coord.failure_triage.triage_failure`) recognise a
failure shape it has already diagnosed once — a test name or error
signature this fleet has seen before, anywhere — and short-circuit straight
to a `mechanical` verdict with a ready-made diagnosis and fix template,
skipping even the cheap-model classification call for that occurrence.

This file is prose, not code: a future triage or mechanic leg appends a new
`##` entry here (via `coord.failure_recipes.append_recipe`) after resolving
a genuinely novel `mechanical`-bucket failure, the same way a human operator
would jot the diagnosis down for next time. Keep each entry in the shape
below — the heading's backtick token is the literal substring this module
matches against the failure's extracted error text.

## `every_scenario_is_registered_or_excluded_in_every_runner` (conformance_registration.rs)
**Signature:** test name match, any repo using the shared `ConformanceDriver` pattern.
**Diagnosis:** a new conformance scenario was added without registering it in one of the
driver runner lists this test enumerates.
**Fix template:** grep the diff for the new scenario's id/name; add it to the runner list(s)
missing it (check which driver(s) — TUI/GTK/mac/win — the branch's diff didn't already cover).
**Verify:** `cargo test -p <crate> --test conformance_registration` specifically, not just the
narrower test set a prior fix round may have used.
**First seen:** quadracalc#115, 2026-12-10.
