# Reading documents

Refine turns a file into text and cuts the text into passages, the units an answer cites. How well a passage reads on its own decides much of how well a question finds it. This note covers the choices a collection has, all under its `documents` setting. The defaults read documents as before.

## Splitting

| `splitting` | How passages are cut | Suits |
|---|---|---|
| `standard` | At headings, then by paragraphs up to about 1,800 characters. HTML becomes plain text with one line for each table row | Reports, articles and other prose |
| `structure` | As below. HTML becomes Markdown, so lists, links and table headers survive | Policies, procedures and reference pages: many short rules, and tables that carry them |

With `structure`:

- A heading with no text of its own leads the section below it.
- A section under 300 characters joins its neighbour, when the two fit in one passage.
- A table stays whole under its heading while it fits in 3,000 characters.
- A longer section or table is split at paragraphs or rows, and each later piece repeats the heading and the table's header rows.
- A table row longer than a passage is cut before the bold labels inside it.

It applies to Markdown and HTML. Plain text, CSV, JSON and PDF are cut the standard way, because they have no headings to follow.

The setting applies to documents refined after it changes. `knowledge-store refine --reparse` applies it to the rest, and stored facts follow their passages ([Governing the layers](layers.md)).

## What a document states about itself

With `front_matter = true`, the block of `key: value` lines between `---` lines at the top of a text is kept as metadata, and its `title` becomes the document's title. Values take the same form as the text, so `14 July 2023` is `2023-07-14`. A date that could be read two ways, such as `03-04-2024`, stays as written and is listed in the document's `checks`.

With a `link_pattern`, each document also records the documents it links to. The pattern is a regular expression whose one group is the identifier in the link's address: `/articles/([a-z0-9-]+)` reads `returns-policy` from `https://example.org/articles/returns-policy`. `knowledge-store link-gaps` then lists the documents that others link to and the collection lacks, the most linked first. The document's own identifier is the front matter value named by `id_field`, or its file name. Links are read from Markdown, and from HTML only with `splitting = "structure"`.

`knowledge-store describe-documents --apply` reads front matter and links again for documents already refined. It cuts no passages and calls no model.
