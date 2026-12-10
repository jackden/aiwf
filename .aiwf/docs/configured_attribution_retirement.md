# Configured Attribution Retirement

AIWF records model identity only when it receives optional evidence for an
event. Configuration continues to control event logging and workflow labels.
Identity evidence has no role in validation, review authority, or finalize.
This decision follows the original [Actor Identity Evidence design](actor_identity_evidence_design.md).

## Producer and consumer census

| Surface | Retirement decision |
| --- | --- |
| Runtime configuration | Retire `AIWF_AGENT_TOOL`, `AIWF_MODEL_PROVIDER`, `AIWF_MODEL_NAME`, `AIWF_MODEL_CLASS`, `AIWF_REASONING_EFFORT`, `AIWF_METADATA_SOURCE`, and `AIWF_METADATA_CONFIDENCE` as active inputs. Preserve `AIWF_EVENT_LOG`, `AIWF_WORKFLOW_MODE`, and `AIWF_ACTOR` with their existing precedence. |
| Metadata and profiles | `metadata show`, `status`, and `validate` cover runtime options. `init` and `allowed-values` return retirement notices. Profiles still supply logging, show stored legacy values as inactive, and support explicit cleanup of the original six profile keys. |
| Command and evidence writers | Both emit Event v0.5 with optional `actor_identity`. The event envelopes retain their workflow fields. An explicit business `payload.model` stays in the payload. |
| Workflow diagnostics and closure | Historical Event v0.1–v0.4 and unversioned events remain readable. Diagnostics classify v0.5 alongside historical versions. Authority, task state, and finalize still use their existing evidence fields. |
| Metadata report and Dataset | Interpret model claims from the rows that actually contain a model value. Preserve conflicting values and their declared sources. Keep historical settings in an explicitly qualified view. |
| Experiment export | Summarize workflow mode from recorded events. Model claims and historical settings remain per-event. An empty event stream has unknown workflow mode and no attribution. |
| Package Records | Keep the manifest and source event handling. Include the revised Dataset view, subject to the existing package selection and redaction policies. |
| Install and upgrade | Install runtime assets and general documentation. Preserve project-owned profiles, overrides, old events, finalized artifacts, and correction history during upgrade. Private research stays at the source. |
| MCP | The installed Core decides what to record. Adapter 0.3.2 and its v1 contracts continue to work with the new Core and supported older Cores. |

## Version decisions

| Contract | Candidate version | Reason |
| --- | --- | --- |
| Core tool and source release | `1.7.18` | The change retires live CLI configuration and changes analytical output contracts. |
| Workflow Protocol | `1.7.11` | Event identity and historical evidence interpretation change. |
| Command and evidence Event | `aiwf-event-v0.5` | Both writers remove the configured-attribution envelope. Readers retain earlier formats. |
| Experiment export | `aiwf-experiment-v0.2` | The task context summarizes event workflow mode. Identity evidence stays per-event. |
| Dataset | `3` | `model_attribution` uses only model-bearing observations. The former aggregate `execution_attribution` field is retired. |
| Task Metadata, MCP Query and Mutation, Package Records | `ai-workflow-v1.7`, v1, v1 | Existing task fields, governance operations, and the package envelope already support the change. |

## Evidence interpretation

`actor_identity.status` summarizes all supplied identity fields. An actor's
model claim stays self-reported when a host supplies only an agent label.
Disagreement about an agent can coexist with agreement about a model.
`model_attribution` summarizes only model-bearing rows and retains their declared
sources. The underlying observations retain the supplied values, including
conflicts. Source labels are assertions by the supplier and carry no
authentication or confidence score.

Historical configured fields remain available for analysis as unverified
context. A matching model name across events carries no equivalence between a
configured hint, a self-report, and a declared host or runtime observation.
Reports and exports derive their views without updating the source events.

`AIWF_ACTOR_IDENTITY` is intended for a single event-producing invocation.
Processes inherit environment variables, so a persistent shell export or a
long-lived host can pass stale observations to later commands. The evidence
format supplies no session binding or mechanism to detect that reuse. An
unavailable identity is normal. A malformed optional input yields a warning and
unknown identity. Neither creates a workflow blocker.
