"""Publish a private session fork with every blob referenced by its retained prefix."""

import json
import os
import shutil
import sys
from contextlib import contextmanager
from itertools import islice
from pathlib import Path

from .attachments import AttachmentStore, TextBlock
from .events import LOG_VERSION, EventLog, block_locations, event_log_version
from .file_checkpoints import FileCopyStore
from .input_draft import InputDraft
from .messages import UserMessage, content_fields
from .saved_outputs import SavedOutput
from .sessions import ResumeError, _records


def _output_references(event: str, data: dict):
    """Visit Wippen's result records without interpreting opaque provider payloads."""
    if event == "tool.finished":
        results = (data,)
    elif event == "tool.result_replaced":
        results = (data["result"],)
    elif event == "tool.batch_recovered":
        results = data["results"]
    elif event == "context.compacted":
        results = (result for message in (data.get("window") or {}).get("messages", ())
                   if message["role"] == "tool" for result in message["results"])
    else:
        return
    for result in results:
        if "saved_output" in result:
            yield SavedOutput.from_record(result["saved_output"])


@contextmanager
def _publish_log(path: Path):
    """Keep staging and publication anchored to the one private directory."""
    temporary = "." + path.stem + ".pending"
    if sys.platform == "win32":
        from ..safety.windows_paths import open_directory

        with open_directory(path.parent) as directory, directory.stage(temporary) as (stream, publish):
            yield stream
            stream.flush()
            os.fsync(stream.fileno())
            publish(path.name, replace=False)
        return

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(path.parent, flags)
    try:
        fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                yield stream
                stream.flush()
                os.fsync(stream.fileno())
            if not os.path.samestat(os.fstat(parent), path.parent.stat()):
                raise OSError("The private session directory changed while branching.")
            os.link(temporary, path.name, src_dir_fd=parent, dst_dir_fd=parent)
            os.fsync(parent)
        finally:
            os.unlink(temporary, dir_fd=parent)
    finally:
        os.close(parent)


def fork_session(source: EventLog, sequence: int, draft: InputDraft, unread: tuple[str, ...] = ()) -> Path:
    """Retain the exact request history before the input and publish the log last."""
    branch = EventLog(source.path.parent)
    old_media = source.attachments
    old_copies, new_copies = FileCopyStore(source.path), FileCopyStore(branch.path)
    media, copies, outputs = set(), set(), set()
    version = LOG_VERSION
    published = False
    try:
        with _publish_log(branch.path) as destination, source.path.open("rb") as original:
            for row in _records(islice(original, max(1, sequence - 1))):
                data, event = row["data"], row["event"]
                if row["sequence"] == 1:
                    if sequence == 1:
                        for key in ("task_blocks", "typed", "draft_attachment_count", "container_trusted"):
                            data.pop(key, None)
                        data.update(task=None, interactive=True)
                    fields = {}
                    if draft.text is not None:
                        fields.update(typed=draft.text, draft_attachment_count=len(draft.attachments))
                    if draft.attachments:
                        message = UserMessage.from_blocks((TextBlock(draft.text or ""), *draft.attachments))
                        fields.update(text=message.text, **content_fields(message, branch.attachments))
                        media.update(block["sha256"] for block in fields["content_blocks"] if block["type"] != "text")
                    data.update(forked_from_session_id=source.session_id, forked_from_sequence=sequence, forked_input=fields)
                    # Replace any list this start record inherited from an earlier branch.
                    data.pop("forked_unread_files", None)
                    if unread:
                        data["forked_unread_files"] = list(unread)
                locations = tuple(block_locations(event, data))
                for owner, field, _ in locations:
                    for reference in owner[field]:
                        if reference["type"] != "text" and reference["sha256"] not in media:
                            branch.attachments.write(old_media.read(reference))
                            media.add(reference["sha256"])
                if event == "file.before_write" and data["state"] == "copied" and data["sha256"] not in copies:
                    digest = data["sha256"]
                    if new_copies.put(old_copies.get(digest, data["size_bytes"])) is None:
                        raise ResumeError("The retained file copies exceed the branch archive limit.")
                    copies.add(digest)
                for output in _output_references(event, data):
                    if output.id not in outputs:
                        branch.output_store.copy_from(source.output_store, output)
                        outputs.add(output.id)
                version = event_log_version(version, event, bool(locations), data)
                row.update(session_id=branch.session_id, version=version, time=row["time"].isoformat())
                destination.write((json.dumps(row, allow_nan=False) + "\n").encode("utf-8"))
        published = True
        return branch.path
    finally:
        if not published and not branch.path.exists():
            for suffix in (AttachmentStore.suffix, FileCopyStore.suffix, branch.output_store.suffix):
                directory = branch.path.with_suffix(suffix)
                if directory.exists():
                    shutil.rmtree(directory)
