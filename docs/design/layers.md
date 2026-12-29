# Governing the layers

A document moves through bronze (the file as it came), silver (its text and passages), gold (the facts taken from it at an ontology version) and what is served (the projection, the graph and the passage index). The sweep moves it without anyone asking. This note covers what a person can see of that movement and what they can do about it. Every command below takes `-c <collection>`.

## See

`knowledge-store layers` counts what each layer holds and lists every document that stopped, with the layer and the reason. `knowledge-store layers --doc <id>` follows one document through the layers, with the runs that touched it. An id can be shortened to its first 12 characters.

The state is read from the lake each time. Nothing keeps a second record of it that could disagree.

## Withdraw and restore

`knowledge-store withdraw <id> --reason "..."` stops a document being used. Bronze, silver and gold keep it, so a restore needs no model call. What happens when:

| When | What |
|---|---|
| At once | The passages of the document are no longer read from silver, and its download link is refused |
| At the next sweep, before any extraction | The projection, the graph, the passage index and the candidate register leave it out |

`knowledge-store restore <id>` reverses it. Each action is logged with who did it and why. A mapped table cannot be withdrawn this way: take it out of the ontology's mapping.

## Approve the corpus

With `governance.corpus_approval = "required"` on a collection, ingest still copies everything to bronze, and a new or changed document waits there. `knowledge-store corpus status` lists what differs from the approved snapshot, and `knowledge-store corpus approve` approves the collection as it stands. A source made private never waits, because closing access should not need a second person. A source made public does.

The setting is `off` by default, when everything goes through as it arrives.

## Check

`knowledge-store check` reads back what is stored and served, and exits 1 when a check fails:

| Check | Passes when |
|---|---|
| Conformance | Each extracted graph conforms to the core shapes and the version's own |
| Vocabulary | Every served relationship and attribute is declared by the ontology |
| Provenance | Every served fact names its model run, its passages and a source version |
| Scope | Nothing is served as public that its source keeps private |

The first three look at a bounded number of documents, and say how many when that is fewer than there are.

## Run a stage again

`knowledge-store rerun <stage> <id>...` prints what it would do and an estimate of the tokens from earlier extractions. It runs only with `--yes`.

| Stage | What runs |
|---|---|
| `reparse` | The documents are parsed and split again. Stored facts move to the new passages that hold the same text, with no model call. A document whose facts cannot all follow is extracted again |
| `extract` | The documents are extracted again, in full. If that fails, the facts they had stay |
| `retry_rejected` | Only those whose extraction was rejected |
| `reproject` | What is served is built again, with no model call |

`knowledge-store remap-citations` reports facts that cite passages silver no longer holds, and moves them with `--apply`.

## Locks and stopping

Each collection has its own lock, so different collections can be swept at once and one collection never is twice. `knowledge-store cancel` asks the run that holds the lock to stop: documents already started finish, what was extracted is served, and the next run does the rest. While a sweep from an earlier release holds the old lock on the whole lake, no new sweep starts.

A model that cannot be reached stops the run instead of marking each document rejected, so nothing needs retrying once it is back.

## Sweeps on request

`python -m knowledge_store.apps.ingestion_worker` takes sweep jobs from an SQS queue, for a system that needs to ask for a sweep and know that it ran. A job names an allowed collection and the ontology version it expects, and nothing else. A DynamoDB table makes a job that is delivered twice run once. The module's docstring lists the settings. The Terraform here makes neither the queue nor the table, and the upload and schedule triggers work without them.
