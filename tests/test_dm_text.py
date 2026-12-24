"""`code_only` keeps the code of a DM text and drops comments and string contents."""

from __future__ import annotations

import pytest

from oracle.dm_text import code_only


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("a() // b()\nc()", "a() \nc()"),
        ("a() // b()", "a() "),
        ("a() /* b()\n/* c() */ d()\n*/ e()", "a() \n\n e()"),
        ("a() /* b()", "a() "),
        ('say("b() // c()", d)', 'say( "", d)'),
        ('say("x [b(c[1])] y", d)', 'say( b(c[1])  "", d)'),
        ('say("x [b("in [c]")]")', 'say( b( c  "")  "")'),
        (r'say("a \" b()", d)', 'say( "", d)'),
        ('say("a \\\n b()", d)', 'say(\n "", d)'),
        ('say({"a "b" \n c()"}, d)', 'say(\n "", d)'),
        ('say("never closed\nb()', "say(\nb()"),
        ("icon('icons/a.dmi', d)", 'icon( "", d)'),
        ("list[1] = a", "list[1] = a"),
    ],
    ids=[
        "line comment",
        "line comment at the end",
        "nested block comment",
        "block comment never closed",
        "string",
        "embedded code",
        "string in embedded code",
        "escaped quote",
        "string over two lines",
        "long string",
        "string never closed",
        "file",
        "index",
    ],
)
def test_only_code_is_left(text: str, code: str) -> None:
    assert code_only(text) == code
