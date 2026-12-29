"""Ingestion domain: chunking by structure (chunk@3)."""

from knowledge_store.ingestion.domain.chunk_structure import STRUCTURE_CHUNKER, _TABLE_RULE, chunk_structure

DOC = "d" * 64


def texts(text, **kw):
    kw.setdefault("min_chars", 0)
    return [p.text for p in chunk_structure(text, DOC, **kw)]


def test_the_chunker_has_a_version():
    assert STRUCTURE_CHUNKER == "chunk@3"


def test_table_rules_keep_alignment_and_optional_outer_pipes():
    for line in ("---", "| --- | :---: | ---: |", "--- | ---", "\t|\u2003:---:\t|  ---: |\t"):
        assert _TABLE_RULE.match(line)
    for line in ("| -- | --- |", "| --- || --- |", "| --- | ---! |"):
        assert _TABLE_RULE.match(line) is None


def test_a_malformed_table_rule_with_long_whitespace_is_rejected():
    assert _TABLE_RULE.match("|---" + " " * 100_000 + "!") is None
    assert _TABLE_RULE.match(" " * 100_000 + "|--!") is None


def test_an_empty_or_blank_text_has_no_passages():
    assert chunk_structure("", DOC) == []
    assert chunk_structure("\n\n   \n\n", DOC) == []


def test_each_heading_starts_a_passage_and_is_its_first_line():
    assert texts("# A\n\nfirst\n\n## B\n\nsecond\n\n### C\n\nthird") == ["# A\n\nfirst", "## B\n\nsecond", "### C\n\nthird"]


def test_a_heading_with_no_text_of_its_own_stays_with_the_section_below():
    assert texts("# Parent\n\n## Child\n\ntext\n\n## Next\n\nmore") == ["# Parent\n\n## Child\n\ntext", "## Next\n\nmore"]
    assert texts("# A\n\n## B\n\n### C\n\ntext") == ["# A\n\n## B\n\n### C\n\ntext"]


def test_a_heading_at_the_end_with_nothing_after_it_is_its_own_passage():
    assert texts("# A\n\ntext\n\n# End") == ["# A\n\ntext", "# End"]


def test_text_before_the_first_heading_is_its_own_passage():
    assert texts("Preamble line.\n\n# A\n\nbody") == ["Preamble line.", "# A\n\nbody"]


def test_front_matter_stays_with_the_first_section():
    doc = "---\nid: a-1\ntitle: \"T\"\n---\n## T\n\nbody\n\n## U\n\nmore"
    assert texts(doc) == ["---\nid: a-1\ntitle: \"T\"\n---\n## T\n\nbody", "## U\n\nmore"]


def test_hash_lines_in_a_code_block_and_hashtags_are_not_headings():
    doc = "# A\n\n```\n# not a heading\n\nstill code\n```\n\n#hashtag text"
    assert texts(doc) == [doc]


def test_a_short_rule_after_a_table_section_gets_its_own_passage():
    fees = "| Fee | Requirement |\n| --- | --- |\n" + "\n".join(f"| type {i} | rule {i} |" for i in range(20))
    doc = f"## Fees and charges\n\n{fees}\n\n## Late payment adjustments\n\nThe minimum amount may be used."
    ps = texts(doc)
    assert ps[-1] == "## Late payment adjustments\n\nThe minimum amount may be used."
    assert "minimum amount" not in ps[0]


def test_a_table_stays_whole_under_its_heading_when_it_fits():
    table = "| a | b |\n| --- | --- |\n| 1 | 2 |\n| 3 | 4 |"
    assert texts(f"## Limits\n\n{table}") == [f"## Limits\n\n{table}"]


def test_a_long_section_splits_at_paragraphs_and_later_pieces_repeat_the_heading():
    paras = [f"paragraph {i} " + "word " * 60 for i in range(8)]
    ps = chunk_structure("## Topic\n\n" + "\n\n".join(paras), DOC, target=700, max_chars=900)
    assert len(ps) > 1
    assert all(p.text.startswith("## Topic") for p in ps)
    assert all(len(p.text) <= 900 + len("## Topic\n\n") for p in ps)
    assert [w for p in ps for w in p.text.split() if w.startswith("paragraph")] == [f"paragraph" for _ in range(8)]


def test_a_long_table_splits_at_rows_and_every_later_piece_repeats_the_header():
    rows = [f"| row {i} | {'v' * 40} |" for i in range(40)]
    table = "| Name | Value |\n| --- | --- |\n" + "\n".join(rows)
    ps = chunk_structure(f"## Rules\n\n{table}", DOC, target=500, max_chars=700)
    assert len(ps) > 2
    for p in ps[1:]:
        assert p.text.startswith("## Rules\n\n| Name | Value |\n| --- | --- |\n| row ")
    body = [line for p in ps for line in p.text.splitlines() if line.startswith("| row ")]
    assert body == rows


def test_a_single_row_longer_than_the_limit_is_split_and_nothing_is_lost():
    cell = " ".join(["token"] * 400)
    table = f"| Req | Detail |\n| --- | --- |\n| a | {cell} |"
    ps = chunk_structure(table, DOC, target=300, max_chars=500)
    assert len(ps) > 1
    assert "".join(p.text for p in ps).count("token") >= 400


def test_a_long_table_row_is_cut_at_its_bold_labels_so_a_rule_gets_its_own_passage():
    row = "| **Type** | **Collection**  " + "must be disclosed. " * 30 + "  **Late payment adjustments**  The minimum amount may be used. |"
    short = "\n".join(f"| type {i} | rule {i} |" for i in range(30))
    table = f"| Fee | Requirement |\n| --- | --- |\n{short}\n{row}"
    ps = texts(f"## Fees\n\n{table}", target=400, max_chars=1000)
    assert ps[-1] == "## Fees\n\n| Fee | Requirement |\n| --- | --- |\n**Late payment adjustments**  The minimum amount may be used. |"
    assert "**Collection**" in ps[-2] and "minimum amount" not in ps[-2]
    assert "must be disclosed" not in ps[-1]


def test_a_long_table_row_with_no_labels_is_cut_at_a_run_of_spaces_before_a_single_space():
    row = "| a | " + "Sentence number one is here.   " * 100 + "|"
    ps = chunk_structure(f"| H | V |\n| --- | --- |\n{row}", DOC, target=300, max_chars=500)
    assert len(ps) > 3
    assert all(p.text.rstrip().endswith("here.") for p in ps[1:-1])


def test_text_without_headings_packs_paragraphs_up_to_the_target():
    paras = ["word " * 30] * 10
    ps = chunk_structure("\n\n".join(paras), DOC, target=400, max_chars=1000)
    assert len(ps) > 1
    assert all(len(p.text) <= 1000 for p in ps)


def test_an_unprefixed_passage_is_the_slice_its_offsets_name():
    text = "# A\n\nfirst block.\n\n## B\n\nsecond block."
    for p in chunk_structure(text, DOC, min_chars=0):
        assert text[p.char_start:p.char_end].strip() == p.text


def test_every_character_of_the_text_is_inside_some_passage_slice():
    text = ("---\nkb: K\n---\n# Title\n\nIntro.\n\n## Contents\n\n* [a](#a)\n* [b](#b)\n\n# Rules\n\n"
            "| h | v |\n| --- | --- |\n" + "\n".join(f"| r{i} | {'x' * 60} |" for i in range(30))
            + "\n\n## After\n\n" + "sentence. " * 400 + "\n\n```\ncode\n```\n\n# Last")
    covered = bytearray(len(text))
    for p in chunk_structure(text, DOC, target=500, max_chars=800):
        covered[p.char_start:p.char_end] = b"\x01" * (p.char_end - p.char_start)
    assert all(covered[i] or text[i].isspace() for i in range(len(text)))


def test_sequences_count_up_from_zero_and_ids_carry_the_prefix_sequence_and_hash():
    ps = chunk_structure("# A\n\none\n\n# B\n\ntwo\n\n# C\n\nthree", DOC, min_chars=0)
    assert [p.seq for p in ps] == [0, 1, 2]
    prefix, seq, digest = ps[1].passage_id.split("-")
    assert prefix == DOC[:16] and seq == "p001" and digest == ps[1].content_hash[:10]


def test_the_same_text_gives_the_same_passages():
    text = "# A\n\none\n\n## B\n\ntwo"
    assert chunk_structure(text, DOC) == chunk_structure(text, DOC)


def test_the_content_hash_ignores_whitespace_differences():
    assert chunk_structure("# A\n\none  two", DOC)[0].content_hash == chunk_structure("# A\n\none two", DOC)[0].content_hash


def test_crlf_line_endings_do_not_change_the_split():
    text = "# A\r\n\r\none\r\n\r\n## B\r\n\r\ntwo"
    assert [p.text.split("\r")[0] for p in chunk_structure(text, DOC, min_chars=0)] == ["# A", "## B"]


BODY = "A sentence of ordinary policy text. " * 12


def test_a_short_section_is_folded_into_the_next_one_at_the_same_or_a_deeper_level():
    assert texts(f"## A\n\nshort\n\n## B\n\n{BODY}", min_chars=300) == [f"## A\n\nshort\n\n## B\n\n{BODY.strip()}"]
    assert len(texts(f"## A\n\nshort\n\n### B\n\n{BODY}", min_chars=300)) == 1


def test_a_short_section_does_not_fold_into_a_shallower_one_after_it_but_into_the_one_before():
    ps = texts(f"## A\n\n{BODY}\n\n### B\n\nshort\n\n# C\n\n{BODY}", min_chars=300)
    assert len(ps) == 2 and "short" in ps[0] and ps[1].startswith("# C")


def test_a_section_over_the_minimum_stays_on_its_own():
    ps = texts(f"## A\n\n{BODY}\n\n## B\n\n{BODY}", min_chars=300)
    assert len(ps) == 2


def test_sections_are_not_folded_past_the_target():
    ps = texts(f"## A\n\nshort\n\n## B\n\n{BODY}", min_chars=300, target=100, max_chars=3000)
    assert len(ps) == 2


def test_folding_is_on_by_default_and_a_minimum_of_zero_turns_it_off():
    text = f"## A\n\nshort\n\n## B\n\n{BODY}"
    assert len(chunk_structure(text, DOC)) == 1
    assert len(chunk_structure(text, DOC, min_chars=0)) == 2


def test_a_block_that_opens_like_front_matter_and_never_closes_is_text():
    assert texts("---\nid: a-1\n\nbody") == ["---\nid: a-1\n\nbody"]


def test_a_paragraph_of_many_lines_is_split_between_lines():
    lines = [f"line {i} " + "word " * 10 for i in range(20)]
    ps = chunk_structure("\n".join(lines), DOC, target=200, max_chars=300)
    assert len(ps) > 2 and all(p.text.startswith("line ") for p in ps)
    assert "\n".join(p.text for p in ps).split() == " ".join(lines).split()


def test_a_piece_that_is_only_space_is_no_passage():
    ps = chunk_structure("x" * 250 + " " * 700 + "\n" + "y" * 250, DOC, target=200, max_chars=300)
    assert [set(p.text) for p in ps] == [{"x"}, {"y"}]
