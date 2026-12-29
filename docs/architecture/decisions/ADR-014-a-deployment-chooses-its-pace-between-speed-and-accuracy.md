---
kind: decision-record
id: ADR-014
title: "ADR-014 A deployment chooses its pace between speed and accuracy"
version: 1.0.0
status: active
created: 2026-12-29
last_modified: 2026-12-29
owner: "Patternode (Dermot O'Brien)"
lifecycle_state: baseline
y_statement: "In the context of uses that differ in how long they can wait, facing the choice between one thorough answer for all, a faster agent for all, and a pace each deployment picks, we decided for three named paces (fast, progressive and thorough) over one set of checks, and against dropping the checks to go faster, to achieve an answer in time where time matters and a complete one where completeness does, accepting that a fast answer looks at less and is less often right, and that progressive costs one more model call a question."
decision_drivers: ["An answer in time matters as much as a complete one in some uses", "Verifiability (ADR-002)", "A deployment can measure the trade before it chooses"]
considered_options:
  - "One thorough answer for every use"
  - "Lower limits on the one agent, to make it faster everywhere"
  - "Named paces, with every claim checked at each"
  - "Named paces, with the fast answer shown unchecked"
decision_outcome: "Named paces, with every claim checked at each"
consequences:
  positive:
    - "A use picks its place between speed and accuracy with one setting"
    - "ADR-002 holds at every pace, so a reader can check a fast answer as they check a full one"
    - "An evaluation measures both ends on the same questions"
  negative:
    - "A fast answer can miss a condition, a second document or the answer itself"
    - "At the progressive pace a reader may act on the first answer before the full one corrects it"
    - "The progressive pace costs one more model call a question"
change_type: introduce
affects_artefacts: [BC-005, ABB-014]
resolves: []
provenance:
  origin: ai-generated
  review_state: ai-raw
---

# ADR-014 A deployment chooses its pace between speed and accuracy

Status: active, made on 29 December 2026 under WI-078. It changes a premise the store was built on and leaves the rule of [ADR-002](ADR-002-nothing-is-shown-unchecked-claims-with-citations-verified-by-code.md) as it is.

## Context

The store was built on the premise that accuracy matters most, so every question went to an agent that plans, searches, reads and repairs before it answers. Experiments showed that in some uses a fast answer is just as important. There is a spectrum, from very fast and less accurate to slow and more accurate, and different uses sit at different points on it.

## Decision

In the context of uses that differ in how long they can wait, facing the choice between one thorough answer for all, a faster agent for all, and a pace each deployment picks, we decided for three named paces (fast, progressive and thorough) over one set of checks, and against dropping the checks to go faster, to achieve an answer in time where time matters and a complete one where completeness does, accepting that a fast answer looks at less and is less often right, and that progressive costs one more model call a question.

`ANSWER_PACE` (`valves.answer_pace`) names the pace. `thorough` is the default, so a deployment changes only when it chooses to.

## Options considered

- One thorough answer for every use: leaves out the uses that cannot wait.
- Lower limits on the one agent, to make it faster everywhere: takes accuracy from the uses that need it, and an agent with few calls still plans before it answers.
- Named paces, with every claim checked at each: chosen.
- Named paces, with the fast answer shown unchecked: the quote check reads the cited passages back and compares text. It needs no model, so leaving it out would save almost nothing and lose what makes an answer checkable.

## Consequences

Positive: A use picks its place between speed and accuracy with one setting; ADR-002 holds at every pace, so a reader can check a fast answer as they check a full one; An evaluation measures both ends on the same questions.

Negative: A fast answer can miss a condition, a second document or the answer itself; At the progressive pace a reader may act on the first answer before the full one corrects it; The progressive pace costs one more model call a question.

The pace is set per deployment. Choosing it per collection or per question changes the chat API's contract, so it is left for a change of its own.

## Affects

BC-005, ABB-014.
