"""Match the approved command forms for per-invocation human approval."""

from pathlib import PurePosixPath, PureWindowsPath
from shlex import split


def _segments(command: str, powershell: bool):
    """Split only obvious compound separators outside strings and comments."""
    quote = None
    escaped = False
    comment = False
    start = 0
    escape = chr(96) if powershell else "\\"
    for index, char in enumerate(command):
        if comment:
            if char == "\n":
                start = index + 1
                comment = False
            continue
        if escaped:
            escaped = False
        elif char == escape and quote != "'":
            escaped = True
        elif quote is not None:
            if char == quote:
                quote = None
        elif char in ("'", '"'):
            quote = char
        elif char == "#" and (index == start or command[index - 1].isspace()):
            yield command[start:index]
            comment = True
        elif char in ";&|\n()":
            yield command[start:index]
            start = index + 1
    if quote is not None or escaped:
        raise ValueError("Unclosed shell word.")
    if not comment:
        yield command[start:]


def _name(word: str, powershell: bool) -> str:
    if powershell:
        return PureWindowsPath(word).name.casefold().removesuffix(".exe")
    return PurePosixPath(word).name


def _skip_options(words, value_flags, simple_flags=None):
    """Skip known wrapper/global options and keep the first command operand."""
    index = 0
    while index < len(words):
        word = words[index]
        if word == "--":
            return words[index + 1:]
        if not word.startswith("-") or word == "-":
            break
        key, assign, _ = word.partition("=")
        if key in value_flags:
            index += 1 if assign else 2
        elif any(len(flag) == 2 and word.startswith(flag) and len(word) > 2 for flag in value_flags):
            index += 1
        elif simple_flags is None or key in simple_flags:
            index += 1
        else:
            return []
    return words[index:]


def _assignment(word: str) -> bool:
    name, equal, _ = word.partition("=")
    return bool(equal and name.isidentifier())


def _unwrap(words, powershell):
    while words:
        word = _name(words[0], powershell)
        if _assignment(words[0]) or powershell and word == "&":
            words = words[1:]
        elif word == "sudo":
            words = _skip_options(
                words[1:], {"-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T", "--user", "--group",
                            "--host", "--prompt", "--close-from", "--chdir", "--chroot", "--command-timeout"},
                {"-n", "-E", "-H", "-S", "-k", "-b", "--non-interactive", "--preserve-env", "--background"},
            )
        elif word == "env":
            words = _skip_options(words[1:], {"-u", "-C", "--unset", "--chdir"},
                                  {"-", "-i", "--ignore-environment"})
        else:
            return words
    return []


def _force(arguments, long_options=frozenset({"--force"})) -> bool:
    for word in arguments:
        if word == "--":
            break
        if word.partition("=")[0] in long_options:
            return True
        if word.startswith("-") and not word.startswith("--") and "f" in word[1:]:
            return True
    return False



_PUSH_VALUES = frozenset({"-o", "--push-option", "--repo", "--receive-pack", "--exec"})


def _forced_refspec(arguments) -> bool:
    """Skip the remote name and values of known push options."""
    positionals = []
    has_repository_option = False
    tokens = iter(arguments)
    for token in tokens:
        if token == "--":
            positionals.extend(tokens)
            break
        option, equals, _ = token.partition("=")
        if option in _PUSH_VALUES:
            has_repository_option |= option == "--repo"
            if not equals:
                next(tokens, None)
        elif not token.startswith("-"):
            positionals.append(token)
    refspecs = positionals if has_repository_option else positionals[1:]
    return any(word.startswith("+") and len(word) > 1 for word in refspecs)

def _match(words, powershell):
    command, *arguments = words
    name = _name(command, powershell)
    if powershell and name in {"remove-item", "ri", "del", "erase", "rd", "rmdir", "rm"}:
        if any(word.casefold() in {"-force", "-force:$true"} for word in arguments):
            return "Remove-Item -Force"
    elif name == "rm" and _force(arguments):
        return "rm with force"
    if name == "git":
        words = _skip_options(
            arguments,
            {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix",
             "--attr-source"},
        )
        if words:
            subcommand, *args = words
            if subcommand == "reset" and "--hard" in (args[:args.index("--")] if "--" in args else args):
                return "git reset --hard"
            if subcommand == "clean" and _force(args):
                return "git clean with force"
            if subcommand == "push" and (
                _force(args, frozenset({"--force", "--force-with-lease"}))
                or _forced_refspec(args)
            ):
                return "git push with force"
    return None


def destructive_operation(command: str, *, powershell: bool = False) -> str | None:
    """Name the first matched operation. This check is deliberately lexical."""
    try:
        # Parse every segment before returning a match. Invalid or incomplete
        # commands follow the ordinary permission policy as a whole.
        segments = tuple(
            split(segment, posix=not powershell) for segment in _segments(command, powershell)
        )
    except ValueError:
        return None
    for segment in segments:
        if powershell:
            segment = [word[1:-1] if len(word) > 1 and word[0] in ("'", '"') and word[-1] == word[0]
                       else word for word in segment]
        words = _unwrap(segment, powershell)
        if words and (match := _match(words, powershell)) is not None:
            return match
    return None
