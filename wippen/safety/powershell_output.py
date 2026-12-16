"""Turn Windows PowerShell's serialized error stream back into the text a person would read.

When its error output is redirected, Windows PowerShell writes error records as CLIXML:

    #< CLIXML
    <Objs Version="1.1.0.1" xmlns="..."><S S="Error">Get-Item : Cannot find path ..._x000D__x000A_</S>...</Objs>

The strings are extracted with a regular expression rather than an XML parser: the text comes from an approved command,
and only the <S> strings are needed. Other bytes on the stream, such as a native program's own messages, are kept.
"""

import html
import re

_HEADER = re.compile(rb"#< CLIXML\r?\n")
_OBJECTS = re.compile(rb"<Objs\b[^>]*>(.*?)</Objs>", re.DOTALL)
_STRING = re.compile(rb'<S S="[A-Za-z]+">(.*?)</S>', re.DOTALL)
_ESCAPE = re.compile(r"_x([0-9A-Fa-f]{4})_")


def _string(raw: bytes) -> str:
    text = html.unescape(raw.decode("utf-8", errors="replace"))
    return _ESCAPE.sub(lambda match: chr(int(match[1], 16)), text)


def plain_text(stream: bytes) -> bytes:
    """Replace each serialized block with its strings, in order, and leave everything else as it was."""
    stream = _HEADER.sub(b"", stream)

    def readable(block: re.Match) -> bytes:
        return "".join(_string(item) for item in _STRING.findall(block[1])).encode("utf-8")

    return _OBJECTS.sub(readable, stream)
