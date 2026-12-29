"""Ingestion domain: HTML to Markdown."""

import time

from knowledge_store.ingestion.domain.html_markdown import html_title_and_markdown


def md(raw: str) -> str:
    return html_title_and_markdown(raw)[1]


def test_title_is_collapsed_and_kept_out_of_the_text():
    title, text = html_title_and_markdown("<html><head><title>  Annual\n report </title></head><body>Body</body></html>")
    assert title == "Annual report" and text == "Body"


def test_a_missing_or_blank_title_is_none():
    assert html_title_and_markdown("<p>x</p>")[0] is None
    assert html_title_and_markdown("<title> </title><p>x</p>")[0] is None


def test_the_first_title_wins():
    assert html_title_and_markdown("<title>One</title><title>Two</title>")[0] == "One"


def test_a_title_in_the_body_is_not_repeated_in_the_text():
    assert md("<body><title>T</title><p>Text</p></body>") == "Text"


def test_scripts_styles_comments_and_head_are_dropped():
    raw = "<head><meta charset=x></head><style>p{}</style><!-- note --><script>x=1</script><noscript>no</noscript><p>Visible</p>"
    assert md(raw) == "Visible"


def test_headings_keep_their_level():
    assert md("<h1>One</h1><h2>Two</h2><h3>Three</h3><p>Body</p>") == "# One\n\n## Two\n\n### Three\n\nBody"


def test_paragraphs_are_separated_by_a_blank_line():
    assert md("<p>One</p><p>Two</p>") == "One\n\nTwo"


def test_emphasis_and_links_survive():
    assert md('<p>A <b>bold</b> <em>word</em> and <a href="http://x.y/z">a link</a></p>') == (
        "A **bold** *word* and [a link](http://x.y/z)")


def test_nested_lists_keep_their_nesting_and_numbering():
    assert md("<ul><li>one</li><li>two<ul><li>nested</li></ul></li></ul><ol><li>a</li><li>b</li></ol>") == (
        "- one\n- two\n  - nested\n\n1. a\n2. b")


def test_an_image_becomes_its_alt_text_not_its_source():
    assert md('<img src="data:image/png;base64,AAAA" alt="A chart">') == "A chart"
    assert md('<img src="x.png">') == ""


def test_underscores_and_asterisks_in_text_are_not_escaped():
    assert md("<p>snake_case and 5*3</p>") == "snake_case and 5*3"


def test_non_breaking_spaces_become_spaces():
    assert md("<p>A&amp;B&nbsp;C</p>") == "A&B C"


def test_a_table_is_one_line_per_row_under_a_header():
    out = md("<table><tr><th>Item</th><th>Revenue</th></tr><tr><td>Fees</td><td>12</td></tr></table>")
    assert out == "| Item | Revenue |\n| --- | --- |\n| Fees | 12 |"


def test_empty_cells_keep_their_column():
    out = md("<table><thead><tr><th>A</th><th>B</th><th>C</th></tr></thead><tr><td>x</td><td></td><td>z</td></tr></table>")
    assert out.splitlines()[-1] == "| x |  | z |"


def test_currency_percent_and_bracket_cells_are_joined_to_their_numbers():
    out = md("<table><tr><th>Item</th><th>Value</th></tr>"
             "<tr><td>Margin</td><td>$</td><td>5</td><td>3</td><td>%</td></tr>"
             "<tr><td>Loss</td><td>(</td><td>4</td><td>)</td></tr></table>")
    assert "| Margin | $5 | 3% |" in out and "| Loss | (4) |" in out


def test_a_stray_end_tag_does_not_lose_the_text_after_it():
    assert md("</script><p>Still here</p>") == "Still here"
    assert md("<!DOCTYPE html></div><p>x</p>") == "x"
    assert md("<p>a</p></html><p>b</p>") == "a\n\nb"
    assert md("<html><body><p>a</p></body></html><p>tail</p>") == "a\n\ntail"


def test_an_unclosed_head_or_title_does_not_swallow_the_body():
    assert html_title_and_markdown("<head><title>T</title><p>Body")[1] == "Body"
    assert html_title_and_markdown("<title>T<p>Body</p>") == ("T", "Body")


def test_text_after_a_blockquote_and_inside_pre_keeps_its_shape():
    assert md("<blockquote><p>Quoted</p><p>Two</p></blockquote><p>After</p>") == "> Quoted\n>\n> Two\n\nAfter"
    assert md("<p>Run:</p><pre>a  b\n  c</pre>") == "Run:\n\n```\na  b\n  c\n```"


def test_paragraphs_inside_a_list_item_stay_on_its_line():
    assert md("<ul><li><p>One</p><p>More</p></li><li>Two</li></ul>") == "- One More\n- Two"


def test_a_table_without_header_cells_gets_an_empty_header_row_and_keeps_every_row():
    out = md("<table><tr><td>a</td><td>b</td></tr><tr><td>c</td><td>d</td></tr></table>")
    assert out == "|  |  |\n| --- | --- |\n| a | b |\n| c | d |"


def test_a_colspan_cell_keeps_the_columns_after_it_in_place():
    out = md("<table><tr><th>A</th><th>B</th><th>C</th></tr><tr><td colspan=2>wide</td><td>z</td></tr></table>")
    assert out.splitlines()[-1] == "| wide |  | z |"


def test_lists_nested_tables_and_pipes_inside_a_cell_read_as_one_line():
    out = md("<table><tr><th>H</th></tr><tr><td>a | b<ul><li>x</li><li>y</li></ul>"
             "<table><tr><td>n1</td><td>n2</td></tr></table></td></tr></table>")
    assert out.splitlines()[-1] == "| a \\| b - x - y n1 n2 |"


def test_anchor_and_script_links_keep_their_text_without_a_link():
    assert md('<a href="#top">Top</a> <a href="javascript:void(0)">Run</a> <a href="/x y">Go</a>') == "Top Run [Go](/x%20y)"


def test_empty_emphasis_is_dropped_and_unclosed_emphasis_is_closed():
    assert md("<p>a<b></b>b <i> </i>c</p>") == "ab c"
    assert md("<p><b>bold text") == "**bold text**"


def test_very_deep_or_unclosed_nesting_neither_recurses_nor_stalls():
    started = time.monotonic()
    assert md("<div>" * 100000 + "x") == "x"
    assert md("<ul>" + "<li>x" * 50000).count("- x") == 50000
    assert md("<b>" * 50000 + "x").startswith("**")
    assert time.monotonic() - started < 5


def test_broken_and_unusual_markup_still_reads():
    assert md("") == ""
    assert md("a<br>b") == "a\nb"
    assert md("<ul><li>a<br>b</li></ul>") == "- a b"
    assert md("<p>a</p><hr><p>b</p>") == "a\n\n---\n\nb"
    assert md("<li>alone</li>") == "- alone"
    assert md("<td>cell") .splitlines()[-1] == "| cell |"
    assert md("<tr><td>x</td></tr>").splitlines()[-1] == "| x |"
    assert md("<table></table>after") == "after"
    assert md("<table><tr><td>a</td><td>b</td></tr></table></td></tr></table>").splitlines()[-1] == "| a | b |"
    assert md("<table>x<td>loose</td></table>").splitlines()[-1] == "| loose |"
    assert md("<blockquote>never closed") == "> never closed"
    assert md("<blockquote></blockquote>x") == "x"
    assert md("<noscript><p>x</p><template>y</template></noscript>z") == "z"
    assert md("<table><tr><td><h2>In a cell</h2>text</td></tr></table>").splitlines()[-1] == "| In a cell text |"
    assert md("<pre>a<br>b</pre>") == "```\na\nb\n```"
    assert md("<head> loose text</head><p>b</p>").endswith("b")
    assert md("<img alt='A' src=x/>") == "A" and md("<br/>x") == "x"


def test_a_head_with_space_in_it_and_a_title_with_a_tag_in_it():
    assert html_title_and_markdown("<head> <title>A</title> <meta name=x> </head><p>b</p>") == ("A", "b")
    title, text = html_title_and_markdown("<title>One<b>x</b></title><p>Body</p>")
    assert title.startswith("One") and text.endswith("Body")
