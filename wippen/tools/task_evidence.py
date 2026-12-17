"""Check owner evidence with the lead's current read-only tool admission."""

from dataclasses import replace

from ..core.file_versions import FileTracking
from ..core.messages import ToolCall


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def gaps_for(evidence, context):
    gaps = []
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
        return gaps + ["Artifact list missing."]
    for index, artifact in enumerate(artifacts, 1):
        if (not isinstance(artifact, dict) or not _text(artifact.get("path"))
                or not _text(artifact.get("sha256"))):
            gaps.append(f"Artifact {index} lacks a path or digest.")
            continue
        # Exercise policy, hooks and canonical path binding. Never treat this
        # private verification as a model-visible read that authorizes an edit.
        seen = []
        check = replace(context, file_tracking=FileTracking({}, seen.append))
        read = ToolCall(f"verify-{index}", "read_file", {"path": artifact["path"]})
        if (context.registry is None or not context.registry.is_read_only("read_file")
                or context.registry.execute(read, context=check).is_error or not seen):
            gaps.append(f"Artifact {index} unreadable under current grants.")
        elif seen[0].sha256 != artifact["sha256"]:
            gaps.append(f"Artifact {index} digest mismatch.")
    return gaps
