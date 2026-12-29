# Entity identity

A graph is only as useful as its entities are whole. When one document says "Launch windows" and another "the launch window", a reader wants one entity with both documents' facts. When two things merely share a word, a reader wants two. This note covers how a collection decides, and how an entity reaches the passages that name it. The settings are under the collection's `extraction` and `synonyms_file`, and all of them are off by default.

## Which names are one entity

An entity's identifier is its root class and its name, so two documents that write the name the same way share one entity. `names` sets what "the same way" means.

| `names` | Two names are one entity when | Example |
|---|---|---|
| `exact` | Their letters and digits match, ignoring case and punctuation | "Agency Nova" and "agency nova" |
| `words` | They also match without plurals, articles, "&" for "and", and a bracket that abbreviates the words before it | "Service Level Agreements (SLAs)" and "the service level agreement" |

`words` stops at what one name shows by itself. "Level 5 (Outdoor)" and "Level 5" stay apart, and so do "Pass Level 3" and "Level 3 Pass", because joining them takes knowledge of what they mean.

## Synonyms

`synonyms_file` names a JSON file with two lists. They differ in how much harm a wrong entry does.

```json
{
  "expansions": { "SLA": ["Service Level Agreement"], "Cancel": ["Close"] },
  "equivalences": [
    { "class": "Contract", "term": "SLA", "prefer": "Service Level Agreement" }
  ]
}
```

- **Expansions** are other names for a term. The extractor sees the ones a document uses. A poor entry costs a little relevance.
- **Equivalences** make two names one entity, within one root class. A wrong entry merges two things, so list only pairs a person has checked.

## Changing the rule later

Identity is part of every stored graph, so changing `names` or the equivalences leaves old graphs and new ones naming the same thing differently until the old ones are moved. No model is called.

1. See what a rule would merge: `knowledge-store regraph --names words`, or `--synonyms file.json`. Nothing is written.
2. Configure it, and apply the deployment.
3. Move the stored graphs: `knowledge-store regraph --apply`.
4. Serve them: `knowledge-store rerun reproject --yes`.

Every fact keeps its passages. A document in which one entity would become two is left as it was and listed under `skipped`.

## Reusing what other documents hold

The model reads one document at a time, so it cannot know that another document already named the same thing in other words. With `reuse_entities = 40`, each document is shown up to 40 entities whose names it uses, and can refer to one in place of declaring its own. The cost is a longer prompt.

- The entities come from the last projection, so documents extracted in the same run do not see each other's.
- A public document is shown only the names public documents state, because its own facts then carry the name.

## Mention links

A passage can name an entity and state no fact about it, and then nothing in the graph leads there. With `link_mentions = true`, each run matches the names of entities against every passage and adds `ks:namedIn` links. No model is called.

- A link is not a fact. It sits in a graph of its own beside the document's, and no assertion cites it.
- An entity named in more than 250 passages is too common to link. The others keep their best 12 passages, and up to 12 public ones, with passages no fact cites first.
- A public passage is matched only against names that public documents state.

`knowledge-store link-mentions` shows what it would link, and `--apply` writes it. `--remove` takes every link out again, which is also the step to take after switching the setting off.

## Guidance to the model

`guidance = "detailed"` adds rules to the extraction prompt: short names for rules, a relation from each rule to what it governs, one record for each item of a list, and exceptions recorded as facts of their own. It suits policies and procedures. It applies to documents extracted after it changes. Each run's record keeps the choices made here when they are not the defaults.
