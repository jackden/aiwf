# AIWF Runtime Configuration and Identity Evidence

## Effective runtime options

| Option | Purpose | Precedence from lowest to highest |
| --- | --- | --- |
| `AIWF_EVENT_LOG` | Optional command event logging. Set to `1` to enable or `0` to disable. | Built-in default `0`, active profile, repo `.env`, shell |
| `AIWF_WORKFLOW_MODE` | Label recorded on events | Built-in default `unknown`, repo `.env`, shell |
| `AIWF_ACTOR` | Event actor label and default for review `recorded_by` | Built-in default `tool`, repo `.env`, shell. `--recorded-by` takes precedence for review evidence. |

`./aiwf metadata show` lists effective options. `metadata status` also shows the
active profile and each option's source. `metadata validate` checks logging
values and the selected profile. The actor and mode labels are free text.

`metadata init` and `metadata allowed-values` return a retirement notice.
AIWF ignores the seven retired identity variables in profiles, the former
local override, repo `.env`, and the shell. Existing files can stay in place.
[Retirement decision and field list](configured_attribution_retirement.md)

## Logging profiles

`./aiwf metadata profile create <name>` writes
`.aiwf/metadata_profiles/<name>.env` with `AIWF_EVENT_LOG=1`.
`metadata profile list` lists profiles, `metadata profile use <name>` updates
`.aiwf/metadata.current`, and `metadata profile current` shows the selection.
`metadata profile show [name]` displays runtime settings and labels stored
legacy identity fields as inactive.

## Event-Level Actor Identity Evidence

An event carries
`actor_identity` with an `observations` list and a derived `status`:
`unknown`, `self_reported`, `observed`, or `conflicting`. No observations produces
`unknown`. Conflicting observations are preserved; AIWF does not choose a winner.

An observation uses `source` and `method` to declare provenance:

| Source | Method | Meaning |
|---|---|---|
| `runtime` or `host` | `runtime_observation` | Execution context reported by the runtime or host |
| `actor` | `self_report` | Identity asserted by the actor |

Optional fields include `agent`, `provider`, and `model`. `reasoning_effort` belongs
only in runtime/host observations of execution configuration; actor self-reports
do not require it. Source and method describe the supplier's declaration. The
whole-event status does not authenticate a source or establish which model ran.

Integrations can attach optional observations directly to an event. For a
single CLI invocation, supply transient JSON through the process environment.

```bash
AIWF_ACTOR_IDENTITY='{"observations":[{"source":"actor","method":"self_report","agent":"codex","provider":"openai","model":"example-model"}]}' \
  ./aiwf record --path <task-path> --kind validation --result pass \
  --command "pytest" --summary "Tests passed"
```

The input comes from the event or its live process. A persistent environment
setting can pass stale observations to future invocations. With no identity
input, AIWF records `unknown`. Malformed optional input also emits a warning.
Validation, review authority, and finalize use their usual workflow evidence.

## Optional profile migration

Profiles work after upgrade with their existing event logging settings.
Use migration when you want to remove legacy assignments from a single
profile. Omitting the name selects the active profile.

```bash
./aiwf profile migrate --dry-run
./aiwf profile migrate
./aiwf metadata profile migrate <name> --dry-run
```

Migration removes the original six profile attribution keys
`AIWF_AGENT_TOOL`, `AIWF_MODEL_PROVIDER`, `AIWF_MODEL_NAME`,
`AIWF_REASONING_EFFORT`, `AIWF_METADATA_SOURCE`, and
`AIWF_METADATA_CONFIDENCE`. It accepts syntactically valid retired values
without checking historical value lists. `AIWF_MODEL_CLASS` was a repo or
shell setting and remains outside the profile migration allowlist.

Migration checks repository paths, preserves `AIWF_EVENT_LOG` and standalone
comments byte-for-byte, and reports each planned action. An unknown key,
duplicate assignment, malformed syntax, or invalid logging value aborts the
operation before writing. Dry-run and repeated migrations of an already clean
profile leave the files intact.
