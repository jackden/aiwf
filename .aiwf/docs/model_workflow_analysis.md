# Model Workflow Analysis Guide

Dataset v3 and Experiment v0.2 expose a per-event `actor_identity_evidence`
list. Read the supplied values and sources in `actor_identity.observations`.
Use the `model_attribution` summary to identify events with model claims.

| Model status | Evidence available for the event |
| --- | --- |
| `unknown` | No usable observation contains a model |
| `self_reported` | The actor reports a model |
| `declared_observation` | The host or runtime reports a model |
| `conflicting` | Observations contain different model values |

`declared_sources` lists only the sources of model-bearing observations. It can
include an actor and a host when both claim the same model. These source labels
are declarations. An execution-specific analysis also needs evidence about how
the caller collected and bound each observation to the event.

## Model comparisons, failure rates, and compliance

With a host observation containing only `agent: codex` and an actor supplying
`model: X`, the model attribution remains `self_reported`. If both report
different models, the model status is `conflicting`. A disagreement about a
different field, such as the agent label, leaves model attribution intact.

Keep historical `legacy_configured_context` out of execution-model
comparisons, failure rates, and compliance measurements. A configured model
can differ from the model that performed an action. Label actor self-reports
as such in exploratory analysis. Keep unknown and conflicting claims visible
and report the evidence collection limits.

A task can contain events from several actors. Use per-event observations
and their sources wherever the analysis depends on model identity. Report
sample counts, exclusions, collection method, protocol and event schema
versions, work type, and validation environment alongside model comparisons.

## Historical and mixed datasets

Original historical event bytes and finalized task artifacts remain primary
evidence. Earlier Dataset v2 exports used `execution_attribution` as an
identity-level summary. Use their underlying observation rows to attribute
any individual model claim, or regenerate the derived export in v3 where the
raw events are available. Evaluate model evidence and workflow closure using
their respective evidence.

See [Reporting Guide](reporting.md), [Runtime Configuration](metadata.md), and
[Workflow Protocol](workflow_protocol.md).
