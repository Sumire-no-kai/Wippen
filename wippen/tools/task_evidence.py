"""Check owner evidence with the lead's current read-only tool admission."""

from dataclasses import replace

from ..core.file_versions import FileTracking
from ..core.messages import ToolCall
from ..core.sessions import ResumeError
from ..core.task_effects import reported_digests


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def verify(evidence, context, owner_log, task_id, generation):
    """Return what is missing and the files whose digest still matches."""
    gaps, verified = [], []
    for key in ("covered", "observations", "next"):
        if not _text(evidence.get(key)):
            gaps.append(f"Missing {key}.")
    if not isinstance(evidence.get("effects"), list):
        gaps.append("Outstanding effects not stated.")
    checks = evidence.get("checks")
    if not isinstance(checks, list) or not checks:
        gaps.append("No checks reported.")
    else:
        for index, check in enumerate(checks, 1):
            if (not isinstance(check, dict) or check.get("status") not in ("passed", "failed", "unchecked")
                    or not all(_text(check.get(field)) for field in ("criterion", "conditions", "reason"))):
                gaps.append(f"Check {index} is incomplete.")
            elif check["status"] != "passed":
                gaps.append(f"Check {index} {check['status']}.")
    artifacts = evidence.get("artifacts")
    if not isinstance(artifacts, list):
        return gaps + ["Artifact list missing."], verified
    try:
        recorded = reported_digests(owner_log, task_id, generation, evidence) if artifacts else {}
    except (OSError, ResumeError, KeyError, TypeError):
        # Every artifact without its own digest then becomes a visible gap.
        recorded = {}
    for index, artifact in enumerate(artifacts, 1):
        if not isinstance(artifact, dict) or not _text(artifact.get("path")):
            gaps.append(f"Artifact {index} lacks a path.")
            continue
        # Exercise policy, hooks and canonical path binding. Never treat this
        # private verification as a model-visible read that authorizes an edit.
        seen = []
        check = replace(context, file_tracking=FileTracking({}, seen.append))
        read = ToolCall(f"verify-{index}", "read_file", {"path": artifact["path"]})
        if (context.registry is None or not context.registry.is_read_only("read_file")
                or context.registry.execute(read, context=check).is_error or not seen):
            gaps.append(f"Artifact {index} unreadable under current grants.")
            continue
        # A read-only owner has no tool that computes a digest, so fall back to
        # the one its own journal holds for the version it had seen by then.
        expected = artifact.get("sha256") or recorded.get(seen[0].path)
        if not expected:
            gaps.append(f"Artifact {index} has no digest, and the owner's journal has no read of it before the report.")
        elif seen[0].sha256 != expected:
            gaps.append(f"Artifact {index} digest mismatch.")
        else:
            verified.append({"path": artifact["path"], "sha256": expected})
    return gaps, verified
