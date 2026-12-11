import random

import pytest
from astrbot_plugin_meme_manager.backend.meme_parser import MemeParser


@pytest.mark.parametrize("chunk_size", [1, 2, 7, 1000])
@pytest.mark.parametrize("categories", [(), ("happy",)])
def test_final_filter_strips_unknown_and_protected_tags(categories, chunk_size):
    text = (
        "Hello &&happy&& [unknown] (unknown) :unknown: `&&unknown&&` meme:abcdef123456"
    )
    parser = MemeParser(categories, filter_all=True)
    visible = (
        "".join(
            parser.feed(text[index : index + chunk_size])
            for index in range(0, len(text), chunk_size)
        )
        + parser.finish()
    )
    assert visible == "Hello     `` "
    assert parser.selections == (["happy"] if categories else [])


def test_final_filter_does_not_leak_after_line_limit():
    text = "x" * (MemeParser.MAX_LINE + 1) + " &&unknown&&"
    assert MemeParser.parse(text, filter_all=True).text == text.split(" ")[0] + " "


@pytest.mark.parametrize(
    ("text", "visible", "selected"),
    [
        ("好的 &&happy&&！", "好的 ！", ["happy"]),
        (r"你好。\n&&happy&&", "你好。\n", ["happy"]),
        (r"你好。\r\n&&happy&&", "你好。\n", ["happy"]),
        ("你好。\n&&happy&&", "你好。\n", ["happy"]),
        (r"你好。\n&&unknown&&", r"你好。\n&&unknown&&", []),
        (r"你好。\\n&&happy&&", r"你好。\\n", ["happy"]),
        (r"前文\\r\n&&happy&&后文", "前文\\\\r\n后文", ["happy"]),
        (r"前文\r\\n&&happy&&后文", r"前文\r\\n后文", ["happy"]),
        (r"前文\\\n&&happy&&后文", "前文\\\\\n后文", ["happy"]),
        (r"前文\n&&happy&&中段\r\n&&sad&&后文", "前文\n中段\n后文", ["happy", "sad"]),
        (r"前文\n 后文", r"前文\n 后文", []),
        (r"前文\n &&happy&&后文", r"前文\n 后文", ["happy"]),
        (r"前文\n [happy] 后文", r"前文\n  后文", ["happy"]),
        (r"路径 C:\n&&happy&& 后文", r"路径 C:\n 后文", ["happy"]),
        (r"路径：C:\work\r\n&&happy&& 后文", r"路径：C:\work\r\n 后文", ["happy"]),
        pytest.param(
            r"路径：C:\work\报表，终稿\n&&happy&& 后文",
            r"路径：C:\work\报表，终稿\n 后文",
            ["happy"],
            id="windows-drive-path-with-cjk-punctuation",
        ),
        pytest.param(
            r"路径：\\server\share\报表；终稿\r\n&&happy&& 后文",
            r"路径：\\server\share\报表；终稿\r\n 后文",
            ["happy"],
            id="windows-unc-path-with-cjk-punctuation",
        ),
        pytest.param(
            r"常量 K:\n&&happy&& 后文",
            "常量 K:\n 后文",
            ["happy"],
            id="non-ascii-drive-letter-is-prose",
        ),
        pytest.param(
            r"普通正文，接着\n&&happy&& 后文",
            "普通正文，接着\n 后文",
            ["happy"],
            id="cjk-punctuation-without-path",
        ),
        (
            r"路径 \\server\share\n&&happy&& 后文",
            r"路径 \\server\share\n 后文",
            ["happy"],
        ),
        (r"路径:C:\work\report(1)\n&&happy&&", r"路径:C:\work\report(1)\n", ["happy"]),
        (r"路径 C:\R&D\[draft]\n&&happy&&", r"路径 C:\R&D\[draft]\n", ["happy"]),
        (r"路径：\\?\C:\work\n&&happy&&", r"路径：\\?\C:\work\n", ["happy"]),
        (
            r"路径：\\?\UNC\server\share\r\n&&happy&&",
            r"路径：\\?\UNC\server\share\r\n",
            ["happy"],
        ),
        (
            r"路径：\\?\Volume{12345678-1234-1234-1234-123456789abc}\n&&happy&&",
            r"路径：\\?\Volume{12345678-1234-1234-1234-123456789abc}\n",
            ["happy"],
        ),
        (
            r'文件 "C:\Program Files\news\n&&happy&&"',
            r'文件 "C:\Program Files\news\n"',
            ["happy"],
        ),
        (
            r'文件 "\\server\shared folder\r\n&&happy&&"',
            r'文件 "\\server\shared folder\r\n"',
            ["happy"],
        ),
        (
            r'文件 "C:\Program Files\news"\n&&happy&&后文',
            '文件 "C:\\Program Files\\news"\n后文',
            ["happy"],
        ),
        (r'"普通 文本\n&&happy&&"', '"普通 文本\n"', ["happy"]),
        (
            r'先看 \"C:\Program Files 提示\n&&happy&&后文"',
            '先看 \\"C:\\Program Files 提示\n后文"',
            ["happy"],
        ),
        (
            r'先看 "C:\Program Files\notes <!--示例-->正文\r\n&&happy&&后文"',
            '先看 "C:\\Program Files\\notes <!--示例-->正文\n后文"',
            ["happy"],
        ),
        (
            r'先看 "C:\Program Files\notes | 正文\n&&happy&&后文"',
            '先看 "C:\\Program Files\\notes | 正文\n后文"',
            ["happy"],
        ),
        (
            r'先看 "\\?\C:\Program Files\n&&happy&&\"',
            r'先看 "\\?\C:\Program Files\n\"',
            ["happy"],
        ),
        (
            r'先看 "\\?\UNC\server\shared folder\r\n&&happy&&"',
            r'先看 "\\?\UNC\server\shared folder\r\n"',
            ["happy"],
        ),
        (
            r'先看 "C:\Program Files\report[final[1]]\n&&happy&&"',
            r'先看 "C:\Program Files\report[final[1]]\n"',
            ["happy"],
        ),
        (
            r'先看 `"C:\例子`正文\n&&happy&&结束"',
            '先看 `"C:\\例子`正文\n结束"',
            ["happy"],
        ),
        (
            r'先看 <!--"C:\说明-->正文\r\n&&happy&&结束"',
            '先看 <!--"C:\\说明-->正文\n结束"',
            ["happy"],
        ),
        (
            r'先看 "C:\Program Files\说明 正文\n&&happy&&结束 `"`',
            '先看 "C:\\Program Files\\说明 正文\n结束 `"`',
            ["happy"],
        ),
        (
            "先看 `跨行\n" + r'"C:\示例`正文\n&&happy&&结束"',
            '先看 `跨行\n"C:\\示例`正文\n结束"',
            ["happy"],
        ),
        (
            r'先看 `"`，文件 "C:\Program Files\news\n&&happy&&"，回复\n&&sad&&结束',
            r'先看 `"`，文件 "C:\Program Files\news\n"，回复' + "\n结束",
            ["happy", "sad"],
        ),
        (
            r'先看 ["文档](help)，文件 "C:\Program Files\news\n&&happy&&"',
            r'先看 ["文档](help)，文件 "C:\Program Files\news\n"',
            ["happy"],
        ),
        (
            r'先看 <!--"-->，文件 "\\server\shared folder\r\n&&happy&&"',
            r'先看 <!--"-->，文件 "\\server\shared folder\r\n"',
            ["happy"],
        ),
        (
            r'先看 \"，文件 "C:\Program Files\news\n&&happy&&"',
            r'先看 \"，文件 "C:\Program Files\news\n"',
            ["happy"],
        ),
        (r"确认?\n&&happy&&后文", "确认?\n后文", ["happy"]),
        (r"[文档](C:\docs)\n&&happy&&后文", "[文档](C:\\docs)\n后文", ["happy"]),
        (
            r"[文档](\\server\share)已就绪\r\n&&happy&&后文",
            "[文档](\\\\server\\share)已就绪\n后文",
            ["happy"],
        ),
        (
            "[文档](target(\n" + r"C:\docs))\n&&happy&&后文",
            "[文档](target(\nC:\\docs))\n后文",
            ["happy"],
        ),
        (
            r"路径 C:\work!draft\n&&happy&&",
            r"路径 C:\work!draft\n",
            ["happy"],
        ),
        (
            r"路径 C:\work\report[final[1]]\n&&happy&&",
            r"路径 C:\work\report[final[1]]\n",
            ["happy"],
        ),
        (
            r"路径 \\server\share\report(1)\r\n&&happy&&",
            r"路径 \\server\share\report(1)\r\n",
            ["happy"],
        ),
        (
            r"路径 C:\n&&happy&&正文\n&&sad&&末尾",
            "路径 C:\\n正文\n末尾",
            ["happy", "sad"],
        ),
        (r"`末尾\n`&&happy&&后文", r"`末尾\n`后文", ["happy"]),
        (r"`代码`\n&&happy&&后文", "`代码`\n后文", ["happy"]),
        (r"代码：`\n&&happy&&`", r"代码：`\n&&happy&&`", []),
        ("[sad] &&happy&& (sad)", "  ", ["sad", "happy"]),
        ("&&happy&&&&sad&&", "", ["happy", "sad"]),
        ("&&自定义&&", "", ["自定义"]),
        (":happy:", "", ["happy"]),
        ("&&unknown&&", "", []),
        ("&& unknown &&", "", []),
        ("& & unknown & &", "", []),
        ("x &&unknown&& z", "x &&unknown&& z", []),
        ("x && y && z", "x && y && z", []),
        ("x & & unknown & & z", "x & & unknown & & z", []),
        ("x && happy && z", "x  z", ["happy"]),
        ("& & happy & &", "", ["happy"]),
        ("x & & happy & & z", "x  z", ["happy"]),
        ("&&未闭合", "&&未闭合", []),
        ("&&&&", "&&&&", []),
        (r"\&&happy&&", r"\&&happy&&", []),
        ("`&&happy&&`", "`&&happy&&`", []),
        ("``a ` &&happy&&``", "``a ` &&happy&&``", []),
        ("`a\n&&happy&&\nb`", "`a\n&&happy&&\nb`", []),
        ("```python\n&&happy&&\n```\n&&sad&&", "```python\n&&happy&&\n```\n", ["sad"]),
        ("~~~\n&&happy&&\n~~~", "~~~\n&&happy&&\n~~~", []),
        ("    &&happy&&", "    &&happy&&", []),
        ("[happy](https://example.com)", "[happy](https://example.com)", []),
        ("[&&happy&&](https://example.com)", "[&&happy&&](https://example.com)", []),
        ("https://example.com/&&happy&&", "https://example.com/&&happy&&", []),
        (
            "<thinking>\n&&happy&&\n</thinking>\n&&sad&&",
            "<thinking>\n&&happy&&\n</thinking>\n",
            ["sad"],
        ),
        ("I am happy today.", "I am happy today.", []),
        ("sad\nhappy", "\n", ["sad", "happy"]),
        ("happyhappy", "", ["happy"]),
        ("`happyhappy`\nhappyhappy", "`happyhappy`\n", ["happy"]),
        ("[happy][ref]", "[happy][ref]", []),
        ("[happy]: https://example.com", "[happy]: https://example.com", []),
        ("[nested [happy]](target(x))", "[nested [happy]](target(x))", []),
        (
            "[label\n&&happy&&](target)\n&&sad&&",
            "[label\n&&happy&&](target)\n",
            ["sad"],
        ),
        (
            "[link](target(\n&&happy&&))\n&&sad&&",
            "[link](target(\n&&happy&&))\n",
            ["sad"],
        ),
        ("<!--\n&&happy&&\n--> &&sad&&", "<!--\n&&happy&&\n--> ", ["sad"]),
        (
            "<think><analysis>&&happy&&</analysis>&&sad&&</think>",
            "<think><analysis>&&happy&&</analysis>&&sad&&</think>",
            [],
        ),
        ("f(happy)", "f(happy)", []),
        ("I feel (happy) today", "I feel (happy) today", []),
    ],
)
def test_batch_and_every_chunk_boundary_are_equivalent(text, visible, selected):
    configurations = [[text], list(text)]
    configurations.extend([text[:i], text[i:]] for i in range(len(text) + 1))
    for chunks in configurations:
        parser = MemeParser(
            {"happy", "sad", "自定义"}, alternative=True, loose=True, repeated=True
        )
        actual = "".join(parser.feed(chunk) for chunk in chunks) + parser.finish()
        assert actual == visible, chunks
        assert parser.selections == selected, chunks
        assert parser.finish() == ""
        for token in parser.tokens:
            assert text[token.start : token.end] == token.raw


@pytest.mark.parametrize("filter_all", [False, True])
def test_source_edits_include_replacements_without_changing_semantic_tokens(filter_all):
    text = "标题\n" + r"前文\r\n&&meme:abcdef123456&&后文"
    marker = "&&meme:abcdef123456&&"
    marker_start = text.index(marker)
    marker_end = marker_start + len(marker)
    for split in range(len(text) + 1):
        parser = MemeParser(
            semantic=True, filter_all=filter_all, record_source_edits=True
        )
        visible = (
            parser.feed(text[:split]) + parser.feed(text[split:]) + parser.finish()
        )
        assert visible == "标题\n前文\n后文"
        assert parser.selections == ["meme:abcdef123456"]
        assert parser.source_edits == [(text.index(r"\r\n"), marker_end, "\n")]
        (token,) = parser.tokens
        assert (token.start, token.end, token.raw) == (marker_start, marker_end, marker)


def test_invalid_inline_strict_marker_is_not_consumed():
    result = MemeParser.parse("x && y && z", strip_references=True)
    assert result.text == "x && y && z"
    assert result.tokens == ()


def test_semantic_markers_share_protection_and_streaming_rules():
    text = "`&&meme:123456789abc&&`\n&&meme:abcdef123456&&\n&&happy&&"
    parser = MemeParser(semantic=True)
    visible = "".join(parser.feed(char) for char in text) + parser.finish()
    assert visible == "`&&meme:123456789abc&&`\n\n"
    assert parser.selections == ["meme:abcdef123456"]


@pytest.mark.parametrize(
    "text",
    [
        "meme:abcdef123456",
        "你好 meme:abcdef123456 正文",
        "MEME:ABCDEF123456\n&&meme:abcdef123456&&",
        "`meme:abcdef123456`\nmeme:123456789abc",
    ],
)
def test_semantic_bare_ids_are_identical_at_every_split(text):
    baseline = MemeParser.parse(text, semantic=True)
    for position in range(len(text) + 1):
        parser = MemeParser(semantic=True)
        visible = (
            parser.feed(text[:position])
            + parser.feed(text[position:])
            + parser.finish()
        )
        assert visible == baseline.text
        assert tuple(parser.tokens) == baseline.tokens


@pytest.mark.parametrize("filter_all", [False, True])
@pytest.mark.parametrize("ending", ["", "\n", "\r\n"])
@pytest.mark.parametrize("padding", ["", " ", "   "])
@pytest.mark.parametrize("identifier", ["meme:addb64526374", "MEME:" + "A" * 64])
def test_unterminated_semantic_line_preserves_offsets_at_every_split(
    filter_all, ending, padding, identifier
):
    marker = f"&&{identifier}"
    text = f"正文\n\n{padding}{marker} \t{ending}"
    expected = f"正文\n\n{padding} \t{ending}"
    baseline = MemeParser.parse(text, semantic=True, filter_all=filter_all)
    assert baseline.text == expected
    assert baseline.selections == (identifier.lower(),)
    assert len(baseline.tokens) == 1
    token = baseline.tokens[0]
    assert token.raw == marker
    assert text[token.start : token.end] == marker
    configurations = [list(text)]
    configurations.extend([text[:i], text[i:]] for i in range(len(text) + 1))
    for chunks in configurations:
        parser = MemeParser(semantic=True, filter_all=filter_all)
        visible = "".join(parser.feed(chunk) for chunk in chunks) + parser.finish()
        assert visible == expected, chunks
        assert tuple(parser.tokens) == baseline.tokens, chunks


@pytest.mark.parametrize("filter_all", [False, True])
@pytest.mark.parametrize(
    "text",
    [
        "正文 &&meme:addb64526374",
        "&&meme:addb64526374 正文",
        "&&meme:addb64526374&",
        "&&meme:addb64526374。",
        "&&&meme:addb64526374",
        "&&meme:" + "a" * 11,
        "&&meme:" + "a" * 65,
        "&&meme:addb6452637g",
        "&&happy",
        r"\&&meme:addb64526374",
        "`&&meme:addb64526374`",
        "`code\n&&meme:addb64526374\ncode`",
        "```text\n&&meme:addb64526374\n```",
        "~~~\n&&meme:addb64526374\n~~~",
        "    &&meme:addb64526374",
        "\t&&meme:addb64526374",
        "  \t&&meme:addb64526374",
        "<!--\n&&meme:addb64526374\n-->",
        "<think>\n&&meme:addb64526374\n</think>",
        "[link\n&&meme:addb64526374](target)",
        "[link](target(\n&&meme:addb64526374))",
    ],
)
def test_unterminated_semantic_line_keeps_ambiguous_and_protected_text(
    text, filter_all
):
    # Final filtering may already remove ordinary link labels or parentheses.
    expected = MemeParser.parse(text, filter_all=filter_all).text
    assert "&&" in expected
    baseline = MemeParser.parse(text, semantic=True, filter_all=filter_all)
    assert baseline.text == expected
    assert baseline.selections == ()
    for position in range(len(text) + 1):
        parser = MemeParser(semantic=True, filter_all=filter_all)
        visible = (
            parser.feed(text[:position])
            + parser.feed(text[position:])
            + parser.finish()
        )
        assert visible == expected, position
        assert parser.tokens == []


@pytest.mark.parametrize("filter_all", [False, True])
def test_unterminated_semantic_line_is_disabled_in_category_mode(filter_all):
    text = "&&meme:addb64526374"
    result = MemeParser.parse(text, {"happy"}, filter_all=filter_all)
    assert result.text == text
    assert result.selections == ()


@pytest.mark.parametrize("suffix", ["a", " ordinary text"])
def test_unterminated_semantic_line_waits_for_line_end(suffix):
    parser = MemeParser(semantic=True)
    marker = "&&meme:addb64526374"
    assert parser.feed(marker) == ""
    assert parser.selections == []
    assert parser.feed(suffix) == ""
    assert parser.selections == []
    visible = parser.finish()
    if suffix == "a":
        assert visible == ""
        assert parser.selections == ["meme:addb64526374a"]
    else:
        assert visible == marker + suffix
        assert parser.selections == []


def test_ordinary_words_are_emitted_before_the_line_finishes():
    parser = MemeParser({"happy"})
    assert parser.feed("hello world ") == "hello world "
    assert parser.feed("&") == ""
    assert parser.feed("&happy&&") == ""
    assert parser.finish() == ""


def test_random_chunking_preserves_text_and_marker_offsets():
    randomizer = random.Random(42)
    text = "hello &&happy&&\n```\n&&sad&&\n```\n[happy](https://example.com)\n&&sad&&"
    baseline = MemeParser({"happy", "sad"}, alternative=True)
    expected = baseline.feed(text) + baseline.finish()
    for _ in range(100):
        parser = MemeParser({"happy", "sad"}, alternative=True)
        offset = 0
        output = []
        while offset < len(text):
            end = offset + randomizer.randint(1, 10)
            output.append(parser.feed(text[offset:end]))
            offset = end
        assert "".join(output) + parser.finish() == expected
        assert parser.tokens == baseline.tokens


def test_long_ambiguous_line_is_preserved_and_buffer_is_bounded():
    text = "[" + "x" * (MemeParser.MAX_LINE * 2) + "&&happy&&"
    for chunks in ([text], [text[i : i + 50] for i in range(0, len(text), 50)]):
        parser = MemeParser({"happy"})
        output = []
        for chunk in chunks:
            output.append(parser.feed(chunk))
            assert len(parser._line) <= parser.MAX_LINE
        assert "".join(output) + parser.finish() == text
        assert not parser.selections


def test_resource_limit_keeps_remaining_context_literal():
    text = "```" + "x" * MemeParser.MAX_LINE + "\n&&happy&&\n```\n&&sad&&"
    result = MemeParser.parse(text, {"happy", "sad"})
    assert result.text == text
    assert result.diagnostics == ("line_limit_exceeded",)
    assert not result.tokens
    parser = MemeParser({"happy", "sad"})
    actual = "".join(parser.feed(text[i : i + 99]) for i in range(0, len(text), 99))
    assert actual + parser.finish() == result.text
    assert tuple(parser.diagnostics) == result.diagnostics


def test_chinese_text_streams_without_waiting_for_spaces():
    parser = MemeParser({"happy"})
    assert parser.feed("我觉得") == "我觉得"
    assert parser.feed("这样很好") == "这样很好"


@pytest.mark.parametrize(
    "text, visible",
    [
        ("[image ref 1]: https://example.com/a.png\n正文", "正文"),
        ("file:///tmp/plugin_data/meme_manager/happy/a.png\n正文", "正文"),
        (
            "```\n[image ref 1]: https://example.com/a.png\n```",
            "```\n[image ref 1]: https://example.com/a.png\n```",
        ),
    ],
)
def test_internal_references_are_removed_before_stream_delivery(text, visible):
    parser = MemeParser(strip_references=True)
    actual = "".join(parser.feed(char) for char in text) + parser.finish()
    assert actual == visible


def test_lifecycle_rejects_deltas_after_finish():
    parser = MemeParser()
    parser.finish()
    with pytest.raises(RuntimeError):
        parser.feed("late")


def test_excessive_reasoning_nesting_is_preserved_without_unbounded_stack():
    text = "<think>\n" * 100 + "&&happy&&\n" + "</think>\n" * 100
    parser = MemeParser({"happy"})
    visible = "".join(parser.feed(char) for char in text) + parser.finish()
    assert visible == text
    assert parser.diagnostics == ["context_limit_exceeded"]
    assert len(parser._context.reasoning) == 64


def test_generated_malformed_inputs_preserve_batch_stream_equivalence():
    randomizer = random.Random(123)
    fragments = [
        "happy",
        "sad",
        "&&",
        "[",
        "]",
        "(",
        ")",
        "`",
        "\\",
        " ",
        "\r\n",
        "<think>",
        "</think>",
        "你好",
        "meme:abcdef123456",
    ]
    for _ in range(300):
        text = "".join(randomizer.choice(fragments) for _ in range(20))
        options = {
            "alternative": True,
            "loose": True,
            "repeated": True,
            "semantic": randomizer.choice([True, False]),
        }
        result = MemeParser.parse(text, {"happy", "sad"}, **options)
        parser = MemeParser({"happy", "sad"}, **options)
        actual = "".join(parser.feed(char) for char in text) + parser.finish()
        assert actual == result.text, text
        assert tuple(parser.tokens) == result.tokens, text
        for token in result.tokens:
            assert text[token.start : token.end] == token.raw


def test_nested_brackets_do_not_rescan_each_inner_label(monkeypatch):
    from astrbot_plugin_meme_manager.backend.meme_parser import context

    calls = 0
    original = context.is_escaped

    def counted(text, position):
        nonlocal calls
        calls += 1
        return original(text, position)

    monkeypatch.setattr(context, "is_escaped", counted)
    text = "[" * 500 + "happy" + "]" * 500
    result = MemeParser.parse(text, {"happy"}, alternative=True)
    assert result.text == text
    assert calls < len(text) * 4


@pytest.mark.parametrize(
    ("text", "expected_text"),
    [
        ("```code``` &&happy&&", "```code``` "),
        ("<!--\n    --> &&happy&&", "<!--\n    --> "),
        ("\\\\&&happy&&", "\\\\"),
        ("//&&happy&&", "//"),
        ("开心/激动&&happy&&", "开心/激动"),
    ],
)
def test_parser_does_not_swallow_tags_after_inline_code_comment_or_slash_prose(
    text, expected_text
):
    result = MemeParser.parse(text, {"happy"})
    assert result.selections == ("happy",)
    assert result.text == expected_text
