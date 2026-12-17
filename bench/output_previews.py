"""Probe bounded structure and exact read-back on synthetic, redacted MCP text."""

from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from mcp.types import CallToolResult, TextContent

from wippen.core.events import EventLog
from wippen.core.messages import ToolResult, result_record
from wippen.core.saved_outputs import OUTPUT_LIMIT, OutputStore
from wippen.tools.mcp_tools import _result_content
from wippen.tools.recall import archived_excerpt
from wippen.tools.saved_output import read_range
from wippen.tools.workspace import TEXT_LIMIT

CASES = ("complete", "cap-before", "cap-inside", "cap-after", "unavailable", "invalid")
BUDGET = 2048


def outline(text, output, hit):
    """Only advertise an offset returned by a verified archive search."""
    size = len(text.encode())
    if output is None:
        status = "Archive unavailable. No read-back."
    else:
        status = f"Saved {output.id}, bytes [0,{output.size_bytes})."
        if output.capped:
            status += f" Partial archive, bytes [{output.size_bytes},{size}) unavailable."
        if hit is not None:
            status += f" Read error excerpt at byte {hit[0]}."
    header = f"Incomplete preview ({size} source bytes). {status}\n"
    errors, lines = [], []

    def visit(value, path):
        if isinstance(value, dict):
            lines.append(f"{path}: {len(value)} keys")
            for key, item in value.items():
                child = f"{path}[{json.dumps(key)}]"
                if key.casefold() in {"error", "errors", "exception"}:
                    summary = json.dumps(item, ensure_ascii=False)
                    errors.append(f"{child}: {summary[:80]}" + (" [summary cut]" if len(summary) > 80 else ""))
                visit(item, child)
        elif isinstance(value, list):
            lines.append(f"{path}: {len(value)} items, values omitted [0,{len(value)})")
            # Inspect interior containers even when their rows will not fit.
            for index, item in enumerate(value):
                if isinstance(item, (list, dict)):
                    visit(item, f"{path}[{index}]")
        elif isinstance(value, str):
            lines.append(f"{path}: {len(value)} characters omitted")
        else:
            lines.append(f"{path}: value omitted")

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        prefix = text.encode()[:512].decode("utf-8", "ignore")
        return header + f"Invalid JSON. Text after byte {len(prefix.encode())} omitted.\n" + prefix
    visit(parsed, "$")
    preview = header
    for line in errors + lines:
        if len((preview + line).encode()) + 64 > BUDGET:
            return preview + "[Additional paths or summaries omitted]"
        preview += line + "\n"
    return preview


def fixture(case):
    filler = ["ordinary row " + str(i) + " · " + "x" * 90 for i in range(120)]
    diagnostic = "Record mismatch at the import boundary. " + "detail " * 10 + "specific marker 731"
    rows = [*filler, {"details": {"error": diagnostic}}, *filler]
    text = json.dumps({"batch": {"rows": rows}, "count": len(rows)}, ensure_ascii=False, indent=2)
    if case == "invalid":
        text = text[:-1]
    return text


def measure(case):
    text = fixture(case)
    raw = text.encode()
    line, = [row for row in raw.splitlines() if b'"error"' in row]
    start = raw.index(line)
    limit = {"cap-before": start, "cap-inside": start + len(line) // 2,
             "cap-after": start + len(line) + 1, "unavailable": 0}.get(case, OUTPUT_LIMIT)
    with TemporaryDirectory() as tmp, EventLog(Path(tmp)) as log:
        store, refs = OutputStore(log.path), []
        result = CallToolResult(content=[TextContent(type="text", text=text)])
        with patch("wippen.core.saved_outputs.OUTPUT_LIMIT", limit), store.capture() as capture:
            current = _result_content(result, capture=capture, report_output=refs.append)
        output = refs[0] if refs else None
        log.append("tool.finished", **result_record(ToolResult("fixture", current, saved_output=output)))
        hit = archived_excerpt(store, output, '"error"') if output else None
        restored = None
        if hit:
            page = read_range(store, {"id": output.id, "offset": hit[0], "length": 512})
            payload = page.split("\n", 1)[1].encode()
            if output.capped and b"\n" not in payload:
                # A keyword hit in the last fragment cannot substantiate a whole line.
                hit = None
            else:
                restored = payload.splitlines()[0]
                assert restored == line
        candidate = outline(text, output, hit)
        assert len(candidate.encode()) <= BUDGET
        return dict(case=case, source=len(raw), current=len(current.encode()), candidate=len(candidate.encode()),
                    stored=output.size_bytes if output else 0, offset=hit[0] if hit else None,
                    digest=sha256(restored).hexdigest() if restored else None), current, candidate


if __name__ == "__main__":
    for scenario in CASES:
        print(json.dumps(measure(scenario)[0]))
