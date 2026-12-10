# AIWF Reporting Guide

## Commands
```bash
./aiwf report --path .aiwf/records --format json
./aiwf report --path .aiwf/records --format markdown
```

## Package Records

For a single-task handoff, run `./aiwf list` in the installed project. Copy
the complete dated directory for the task you intend to share.

```bash
read -r -p 'Paste the task directory to package: ' TASK
```

```bash
./aiwf package records --task "$TASK" --output records.zip
```

Without a task, date or other selection filter, the command includes all tasks
it discovers in the selected records scope. Check the reported task count.
The ZIP includes selected task documents, events, inventories, a manifest,
redaction metadata and, by default, derived dataset output.

The manifest also records the paths and exclusion reasons of other tasks
found during discovery. Their dates, IDs and names can be visible even in
a single-task ZIP with the `safe` profile. The terminal displays how many
excluded paths are listed. Inspect `aiwf-records-package/package_manifest.json`,
especially `excluded_tasks` and the repository metadata. If those names are
confidential to the recipient, withhold the ZIP and hand off only individually
reviewed files that the recipient may see.

Before sharing, open `aiwf-records-package/artifact_inventory.tsv` in the ZIP,
review the selected documents and inspect
`aiwf-records-package/integrity/redaction_report.json`. A passing built-in
privacy check covers the scanner's configured rules. A customer name or
confidential project decision can remain in ordinary task prose. Use the
contents and the recipient's authorization to decide what to share.

## Metrics
- `task_count`: total discovered tasks
- `event_backed_task_count`: tasks with readable event evidence
- `finalized_count`: finalized tasks
- `draft_count`: draft tasks
- `review_count`: tasks currently in review status/phase buckets
- `total_event_count`: total parsed events across tasks
- `malformed_event_count`: event rows that cannot be normalized
- `blocked_event_count`: count of events whose normalized `result.status == blocked`
- `post_finalize_event_count`: events detected after closure boundary
- `derived_status_counts`: counts of deterministic evidence-derived task states
- `derived_diagnostic_count`: non-blocking derived warning count
- `derived_diagnostic_task_count`: tasks with at least one derived warning
- `diagnostic_code_ranking`: frequency ranking of diagnostics found in report scope

Each task entry also contains `derived_status`, `derived_evidence`, and
`derived_diagnostic_codes`. The evidence view includes validation pass/fail
counts, review correction-loop counts, review freshness, final-review authority
consistency, metadata/latest-review status consistency, local/global event
projection consistency, known/unknown event schema compatibility, and last
activity timestamp/age.

Authority consistency uses the same structured-evidence validator as closure
checks, including the event's required-authority snapshot. Projection equality
compares complete parsed JSON events, preserving schema, provenance, result
details and extension fields; only object key order and JSON whitespace are
ignored.

## Caveats
- `blocked_event_count` is MVP-defined as events with normalized `result.status == blocked`.
- `blocked_event_count` is not equal to all diagnostic blockers.
- `diagnostic_code_ranking` may include legacy tasks and mixed schema generations.
- `AIWF-FINALIZED-001` in rankings is a post-finalize mtime warning; it is not a finalize blocker by itself.
- Compare records by workflow version, event schema version, and whether tasks are event-backed.
- Event logs are evidence records, not tamper-proof audit logs.
- Report output is for analysis and triage, not workflow source of truth.
- Derived warnings are observational only. They do not block
  `check --finalize-ready` or `finalize`, add a workflow phase, classify a
  validation failure disposition, or form a reliability score.
- Task-local events are the task evidence stream; `.aiwf/events/events.jsonl`
  is the global projection. Projection discrepancies are reported without
  historical rewrite.

Workflow source of truth remains:
- `task.md` metadata
- deterministic diagnostics (`check`/`doctor`)
- `finalize` closure semantics

## Recommended Analysis Splits
When analyzing output, split data by:
- legacy task
- non-event-backed task
- event-backed task
- `aiwf-event-v0.1`
- `aiwf-event-v0.2`
- `aiwf-event-v0.3`
- `aiwf-event-v0.4`
- `aiwf-event-v0.5`
- actor identity evidence class (separate from configured model names)
- domain automation work
- workflow tooling work

## Related References
- Diagnostic catalog: [diagnostics.md](diagnostics.md)
- Release baseline: [releases/v1.7.15.md](releases/v1.7.15.md)
- Package Records release preparation: [releases/package_records_release_preparation.md](releases/package_records_release_preparation.md)

## Actor identity reports and exports

```bash
./aiwf metadata report
./aiwf dataset export --output artifacts/workflow_dataset.json
./aiwf export-experiment --path <task-path>
```

Dataset v3 and Experiment v0.2 retain `actor_identity_evidence` for each
event. `actor_identity.status` summarizes all identity claims. The
`model_attribution` status and declared sources use only model-bearing
observations. `legacy_configured_context` carries unverified settings found in
historical events. A conflict retains its underlying claims.

`metadata report` counts task-local events. Under `actor_identity_evidence`,
the identity and model status distributions count each event once. Class and
declared source counts can include several entries for the same event. Model
source counts include claims in conflicting events. The separate
`legacy_configured_context` group counts historical settings, including how
often a model hint was recorded.

Experiment v0.2 summarizes the recorded workflow mode at task level. If no
events are present, the mode is `unknown`, the source is `no_events`, and
`consistent` is null. Package Records includes the Dataset v3 view and
applies the existing event selection and redaction policy.
[Model Workflow Analysis Guide](model_workflow_analysis.md)
