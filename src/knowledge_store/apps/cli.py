"""knowledge-store: the command line for every step and the ontology lifecycle.

    knowledge-store run                          the full sweep (what the triggers run)
    knowledge-store ingest | refine | extract | project
    knowledge-store embed [--embedding-model amazon.titan-embed-text-v2:0]   vectors for passage search without a Knowledge Base
    knowledge-store facts [--limit N --redo]                                  open facts (schema-free triples) from every passage
    knowledge-store walk [--embedding-model ... --threshold 0.8]             the walk over the open facts, for related_passages
    knowledge-store discover [--sample 20 --resamples 2]
    knowledge-store ontology versions | active
    knowledge-store ontology pull <draft-id|version> <dir>   copy a draft or version into git to curate
    knowledge-store ontology diff <dir>                      what publishing <dir> would change, and the bump it needs
    knowledge-store ontology publish <dir> [--activate]      publish a curated version (immutable)
    knowledge-store ontology activate <version>
    knowledge-store ontology render <dir> <out>              the renditions a release of <dir> would ship
    knowledge-store candidates [--min-docs 2] [--propose]    the register, and a draft revision from it
    knowledge-store status
    knowledge-store layers [--doc <id>]                      what each layer holds and what stopped, or one document through them
    knowledge-store check                                    read back what gold holds and what is served (exit 1 when a check fails)
    knowledge-store withdraw <id>... --reason "..."          stop using documents; bronze keeps them
    knowledge-store restore <id>...
    knowledge-store corpus status | approve --by <name>      what is waiting for approval (corpus_approval), and approve it
    knowledge-store rerun <stage> <id>... [--yes]            run one stage again for chosen documents; without --yes, the plan only
    knowledge-store remap-citations [--apply]                point stored facts at the passages silver holds now
    knowledge-store link-gaps                                documents that others link to and the collection does not hold
    knowledge-store describe-documents [--apply]             read front matter and links again, without cutting passages again
    knowledge-store regraph [--names words --synonyms f.json] [--apply]   what a naming rule merges, and move stored graphs to the configured one
    knowledge-store link-mentions [--apply | --remove]       tie entities to passages that name them, with no model call
    knowledge-store cancel                                   ask the collection's running sweep to stop

--lake is s3://bucket or a local directory; it defaults
to $LAKE_URI. -c names the collection (default: default); knowledge-store collections lists
them. Model calls use $LLM_PROVIDER (bedrock or anthropic) and
$EXTRACTION_MODEL_ID.
"""

from __future__ import annotations

from knowledge_store.extraction import mapped_doc_ids

import argparse
import json
import logging
import os
import sys
from pathlib import Path

from knowledge_store.platform_services.domain import layout
from knowledge_store.platform_services.adapters import ledger
from knowledge_store.platform_services.slices.config import load_profile, load_sources
from knowledge_store.platform_services.adapters.store import store_from_uri

DEFAULT_MODEL = "us.anthropic.claude-sonnet-5"


def _client():
    from knowledge_store.platform_services.adapters.llm import runtime_client
    return runtime_client(read_timeout=600)


def _embedder(model_id: str | None):
    from knowledge_store.knowledge_graph.adapters.embeddings import TitanEmbedder, DEFAULT_MODEL
    return TitanEmbedder(model_id or DEFAULT_MODEL)


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="knowledge-store", description=__doc__.split("\n\n")[0])
    ap.add_argument("--lake", default=os.environ.get("LAKE_URI"))
    ap.add_argument("--model", default=os.environ.get("EXTRACTION_MODEL_ID", DEFAULT_MODEL))
    ap.add_argument("-c", "--collection", default=os.environ.get("COLLECTION"),
                    help="the collection to work on (default: default; run sweeps them all unless one is given)")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("ingest")
    p = sub.add_parser("refine")
    p.add_argument("--reparse", action="store_true", help="parse again and move the stored facts' citations with the passages")
    p = sub.add_parser("extract")
    p.add_argument("--limit", type=int)
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--retry-rejected", action="store_true")
    p.add_argument("--all-delta", action="store_true")
    sub.add_parser("project")
    p = sub.add_parser("embed")
    p.add_argument("--embedding-model", default=os.environ.get("EMBEDDING_MODEL_ID"))
    p.add_argument("--workers", type=int, default=4)
    p = sub.add_parser("facts")
    p.add_argument("--limit", type=int)
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--redo", action="store_true")
    p = sub.add_parser("walk")
    p.add_argument("--embedding-model", default=os.environ.get("EMBEDDING_MODEL_ID"))
    p.add_argument("--threshold", type=float, default=0.8)
    p.add_argument("--workers", type=int, default=4)
    p = sub.add_parser("discover")
    p.add_argument("--sample", type=int, default=20)
    p.add_argument("--resamples", type=int, default=2)
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--target", type=int, default=15)
    o = sub.add_parser("ontology").add_subparsers(dest="ocmd", required=True)
    o.add_parser("versions")
    o.add_parser("active")
    p = o.add_parser("pull")
    p.add_argument("ref")
    p.add_argument("dir")
    p = o.add_parser("diff")
    p.add_argument("dir")
    p = o.add_parser("publish")
    p.add_argument("dir")
    p.add_argument("--activate", action="store_true")
    p.add_argument("--note", default="")
    p.add_argument("--by", default=os.environ.get("USER") or os.environ.get("USERNAME") or "")
    p.add_argument("--full", action="store_true", help="treat an additive change as needing full re-extraction")
    p = o.add_parser("activate")
    p.add_argument("version")
    p = o.add_parser("render")
    p.add_argument("dir")
    p.add_argument("out")
    p = sub.add_parser("candidates")
    p.add_argument("--min-docs", type=int, default=2)
    p.add_argument("--propose", action="store_true")
    sub.add_parser("status")
    p = sub.add_parser("layers")
    p.add_argument("--doc", help="a document id, or its first 12 or more characters")
    sub.add_parser("check")
    me = os.environ.get("USER") or os.environ.get("USERNAME") or ""
    for name in ("withdraw", "restore"):
        p = sub.add_parser(name)
        p.add_argument("documents", nargs="+")
        p.add_argument("--by", default=me)
        p.add_argument("--reason", default="", help="required to withdraw; kept in the log")
    c = sub.add_parser("corpus").add_subparsers(dest="ccmd", required=True)
    c.add_parser("status")
    p = c.add_parser("approve")
    p.add_argument("--by", default=me)
    p.add_argument("--note", default="")
    p = sub.add_parser("rerun")
    p.add_argument("stage", choices=["reparse", "extract", "retry_rejected", "reproject"])
    p.add_argument("documents", nargs="*")
    p.add_argument("--yes", action="store_true", help="run it; without this the plan is printed and nothing runs")
    p = sub.add_parser("remap-citations")
    p.add_argument("--apply", action="store_true")
    p = sub.add_parser("regraph")
    p.add_argument("--names", choices=["exact", "words"], help="try a naming rule instead of the collection's own")
    p.add_argument("--synonyms", help="try a synonyms file instead of the collection's own")
    p.add_argument("--apply", action="store_true", help="rewrite the stored graphs by the collection's own rule")
    p = sub.add_parser("link-mentions")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--remove", action="store_true", help="take every mention link out of the stored graphs")
    sub.add_parser("cancel")
    sub.add_parser("link-gaps")
    p = sub.add_parser("describe-documents")
    p.add_argument("--apply", action="store_true")
    sub.add_parser("collections")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    for noisy in ("botocore", "urllib3", "httpx", "rdflib", "pyshacl", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if not args.lake and not (args.cmd == "ontology" and args.ocmd == "render"):
        ap.error("--lake or LAKE_URI is required")
    root = store_from_uri(args.lake or ".")
    from knowledge_store.platform_services.slices import collections
    lake = collections.scoped(root, args.collection or collections.DEFAULT_ID)
    ledger.set_run(args.cmd, None)

    from knowledge_store.ontology.slices import candidates
    from knowledge_store.ontology.slices import discover
    from knowledge_store.ontology.domain import model
    from knowledge_store.ontology.slices import versions
    from knowledge_store.extraction.slices import extract
    from knowledge_store.ingestion.adapters.registry import ingest_source
    from knowledge_store.knowledge_graph.slices import project
    from knowledge_store.ingestion.slices import refine
    from knowledge_store.apps import sweep as run

    if args.cmd == "run":
        _print(run.run(root, _client, args.model, [args.collection] if args.collection else None))
    elif args.cmd == "ingest":
        out = {}
        for s in load_sources(lake):
            stats, _ = ingest_source(lake, s)
            out[s.name] = stats.as_dict()
        _print(out)
    elif args.cmd == "refine":
        from knowledge_store.extraction.slices import remap_citations
        from knowledge_store.ingestion.slices import snapshot
        given = {"mapped": mapped_doc_ids(lake), "approved": snapshot.gate(lake)}
        rows = remap_citations.reparse(lake, **given)[0] if args.reparse else refine.refine_all(lake, **given)
        _print({"refined": sum(r["status"] == "refined" for r in rows), "rows": rows[:50]})
    elif args.cmd == "extract":
        rows = extract.extract_all(lake, _client(), args.model, load_profile(lake), workers=args.workers,
                                   limit=args.limit, retry_rejected=args.retry_rejected, all_delta=args.all_delta)
        _print([{k: r.get(k) for k in ("doc_id", "status", "counts", "candidates", "repairs", "error", "reason")}
                for r in rows])
    elif args.cmd == "project":
        _print(project.project(lake))
    elif args.cmd == "embed":
        from knowledge_store.knowledge_graph.slices import embed
        _print(embed.embed_passages(lake, _embedder(args.embedding_model), workers=args.workers))
    elif args.cmd == "facts":
        from knowledge_store.extraction.slices import open_facts
        r = open_facts.extract_open_facts(lake, _client(), args.model, workers=args.workers, limit=args.limit, redo=args.redo)
        _print({**r, "rows": [{k: x.get(k) for k in ("doc_id", "status", "facts", "grounded", "dropped", "error")} for x in r["rows"][:50]]})
    elif args.cmd == "walk":
        from knowledge_store.knowledge_graph.slices import walk
        _print(walk.build_walk(lake, _embedder(args.embedding_model), threshold=args.threshold, workers=args.workers))
    elif args.cmd == "discover":
        r = discover.discover(_client(), args.model, lake, load_profile(lake), sample=args.sample,
                              resamples=args.resamples, seed=args.seed, target_classes=args.target)
        _print({k: r[k] for k in ("draft_id", "counts", "stability_jaccard", "usage")})
        print(f"\nCurate it: knowledge-store ontology pull {r['draft_id']} <dir>", file=sys.stderr)
    elif args.cmd == "ontology":
        if args.ocmd == "versions":
            _print([versions.manifest(lake, v) | {"active": v == versions.active_version(lake)}
                    for v in versions.published_versions(lake)])
        elif args.ocmd == "active":
            print(versions.active_version(lake) or "(none)")
        elif args.ocmd == "pull":
            d = Path(args.dir)
            d.mkdir(parents=True, exist_ok=True)
            pre = (f"{layout.ONTOLOGY_DRAFTS}/{args.ref}" if lake.exists(f"{layout.ONTOLOGY_DRAFTS}/{args.ref}/ontology.ttl")
                   else layout.ontology_version_prefix(args.ref))
            for name in ("ontology.ttl", "shapes.ttl", "report.json", "manifest.json"):
                if lake.exists(f"{pre}/{name}"):
                    (d / name).write_bytes(lake.get(f"{pre}/{name}"))
            print(f"wrote {d}")
        elif args.ocmd == "diff":
            new = model.load(Path(args.dir) / "ontology.ttl")
            active = versions.active_version(lake)
            if not active:
                _print({"kind": "initial", "version": new.version})
            else:
                old, _ = versions.load_version(lake, active)
                d = versions.diff(old, new)
                _print({"from": active, "to": new.version, **d.to_dict(), "required_bump": versions.required_bump(d.kind)})
        elif args.ocmd == "publish":
            _print(versions.publish(lake, args.dir, by=args.by, note=args.note, activate=args.activate,
                                    force_full=args.full))
        elif args.ocmd == "render":
            from knowledge_store.ontology.domain import renditions
            spec, ttl, shapes = renditions.read_master(args.dir)
            from knowledge_store.ontology.domain.mapping import load as load_mapping
            mapping = load_mapping(args.dir, spec)
            for path in renditions.write_local(renditions.render_all(spec, ttl, shapes, mapping), args.out):
                print(path)
        elif args.ocmd == "activate":
            versions.activate_version(lake, args.version)
            print(f"active: {args.version}")
    elif args.cmd == "candidates":
        if args.propose:
            _print(candidates.propose_revision(_client(), args.model, lake, load_profile(lake), min_docs=args.min_docs))
        else:
            v = versions.active_version(lake)
            if not v:
                ap.error("no active ontology")
            reg = candidates.build_register(lake, v)
            _print([{k: t.get(k) for k in ("kind", "term", "docs", "asked", "covered_by", "nearest")} for t in reg["terms"][:50]])
    elif args.cmd == "collections":
        _print([{"id": c, "status": (json.loads(collections.scoped(root, c).get(layout.STATUS))
                                     if collections.scoped(root, c).exists(layout.STATUS) else {"stage": "never_run"}).get("stage")}
                for c in collections.ids(root)])
    elif args.cmd == "status":
        _print(json.loads(lake.get(layout.STATUS)) if lake.exists(layout.STATUS) else {"stage": "never_run"})
    else:
        return _govern(args, root, lake)
    return 0


def _govern(args, root, lake) -> int:
    """The commands that show and steer what moves between the layers (docs/design/layers.md)."""
    from knowledge_store.apps import checks, layers, rerun
    from knowledge_store.apps import sweep as run
    from knowledge_store.extraction.slices import remap_citations
    from knowledge_store.ingestion.slices import snapshot
    from knowledge_store.platform_services.slices import withdrawals
    try:
        if args.cmd == "layers":
            _print(layers.document(lake, args.doc) if args.doc else layers.layers(lake))
        elif args.cmd == "check":
            found = checks.run(lake)
            _print(found)
            return 0 if found["ok"] else 1
        elif args.cmd in ("withdraw", "restore"):
            ids = [layers.find(lake, d) for d in args.documents]
            if args.cmd == "restore":
                done = withdrawals.restore(lake, ids, by=args.by, note=args.reason)
            else:
                tables = sorted(set(ids) & mapped_doc_ids(lake))
                if tables:
                    raise ValueError(f"{tables[0][:12]} is a mapped table: take it out of the ontology's mapping instead")
                done = withdrawals.withdraw(lake, ids, by=args.by, reason=args.reason)
            _print({"changed": done, "note": "the next run carries this to everything served"})
        elif args.cmd == "corpus":
            _print(snapshot.approve(lake, by=args.by, note=args.note) if args.ccmd == "approve"
                   else {**snapshot.status(lake), "required": snapshot.required(lake), "changes": snapshot.changes(lake)["rows"]})
        elif args.cmd == "rerun":
            ids = [layers.find(lake, d) for d in args.documents]
            if args.yes:
                redo = rerun.request(lake, args.stage, ids)
                _print(run.run(root, _client, args.model, [args.collection or "default"], redo=redo))
            else:
                _print(rerun.plan(lake, args.stage, ids))
                print("\nNothing ran. Add --yes to run it.", file=sys.stderr)
        elif args.cmd == "remap-citations":
            p = remap_citations.plan(lake)
            if args.apply:
                remap_citations.apply(lake, p)
            _print({**p.report(), "applied": args.apply})
        elif args.cmd == "regraph":
            _print(_regraph(args, lake))
        elif args.cmd == "link-mentions":
            from knowledge_store.extraction.slices import link_mentions
            p = link_mentions.plan(lake, per_entity=0 if args.remove else link_mentions.PER_ENTITY)
            if args.apply or args.remove:
                link_mentions.apply(lake, p)
            _print({**p.report(), "applied": args.apply or args.remove, "next": "knowledge-store rerun reproject --yes"})
        elif args.cmd == "cancel":
            _print({"asked": run.request_cancel(lake)})
        elif args.cmd == "link-gaps":
            from knowledge_store.ingestion.slices.link_gaps import link_gaps
            _print(link_gaps(lake))
        elif args.cmd == "describe-documents":
            from knowledge_store.ingestion.slices.refine import describe_documents
            _print(describe_documents(lake, apply=args.apply))
    except ValueError as e:
        print(f"knowledge-store: {e}", file=sys.stderr)
        return 2
    return 0


def _regraph(args, lake) -> dict:
    from knowledge_store.extraction.domain.naming import Naming
    from knowledge_store.extraction.slices import regraph
    from knowledge_store.extraction.slices.options import options_of
    from knowledge_store.kernel.synonyms import Synonyms
    own = options_of(lake).naming
    trial = Naming(args.names or own.rule, Synonyms(json.loads(Path(args.synonyms).read_text(encoding="utf-8")))
                   if args.synonyms else own.synonyms)
    if args.apply and trial != own:
        raise ValueError("--apply uses the collection's own rule: configure the new one first, so new documents follow it too")
    p = regraph.plan(lake, naming=trial)
    if args.apply:
        regraph.apply(lake, p)
    return {**p.report(), "applied": args.apply, "next": "knowledge-store rerun reproject --yes"}


if __name__ == "__main__":
    sys.exit(main())
