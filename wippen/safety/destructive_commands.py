"""Match the approved command forms for per-invocation human approval.

The check is deliberately lexical. It finds plainly written commands, also
inside shell control flow, `sh -c` scripts, trap actions, `xargs` and
`find -exec`, but a script file, a variable, an alias, a function or `eval`
can still hide a command. The sandbox is the guarantee; this check only puts
a human in front of the plain forms.

Codex's matcher was the reference (openai/codex b787c57). It recurses into
shell scripts, `sudo`, `env` and trap actions
(https://github.com/openai/codex/blob/b787c57d574c8883788c3b72be7dc5850ad4352c/codex-rs/shell-command/src/command_safety/is_dangerous_command.rs#L64-L203)
and splits PowerShell blocks before it looks for `Remove-Item -Force`
(https://github.com/openai/codex/blob/b787c57d574c8883788c3b72be7dc5850ad4352c/codex-rs/shell-command/src/command_safety/windows_dangerous_commands.rs#L291-L355).
"""

from pathlib import PurePosixPath, PureWindowsPath
from shlex import split
from typing import NamedTuple


class DestructiveCommand(NamedTuple):
    """A matched command family and the command segment it was found in."""

    operation: str
    segment: str


def _segments(command: str, powershell: bool):
    """Split only obvious compound separators outside strings and comments.

    In PowerShell `{` and `}` also end a segment, so the command inside a
    script block such as `if (...) { ... }` or `ForEach-Object { ... }` stands
    on its own.
    """
    quote = None
    escaped = False
    comment = False
    start = 0
    escape = chr(96) if powershell else "\\"
    separators = ";&|\n(){}" if powershell else ";&|\n()"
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
        elif char in separators:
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


# Reserved words that can come before a command in a compound command. The
# words that close one (`fi`, `done`, `esac`, `}`) follow a separator, so they
# form a segment of their own and match nothing.
_RESERVED = frozenset({"if", "then", "else", "elif", "while", "until", "do", "!", "{", "time"})

# xargs options that take a separate value, in GNU or BSD xargs.
_XARGS_VALUES = frozenset({
    "-a", "-d", "-E", "-I", "-J", "-L", "-n", "-P", "-R", "-S", "-s", "--arg-file", "--delimiter",
    "--max-args", "--max-chars", "--max-lines", "--max-procs", "--process-slot-var",
})


def _unwrap(words, powershell):
    while words and words[0] in _RESERVED:
        words = words[2:] if words[0] == "time" and words[1:2] == ["-p"] else words[1:]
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
        elif word == "command":
            # `command -v` and `-V` only describe a command, so they end the search.
            words = _skip_options(words[1:], set(), {"-p"})
        elif word == "xargs":
            words = _skip_options(words[1:], _XARGS_VALUES)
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


def _powershell_force(arguments) -> bool:
    """PowerShell binds any unambiguous prefix of a parameter name.

    `-f` is ambiguous between `-Filter` and `-Force`, so `-fo` is the shortest
    spelling of `-Force`. A switch written `-Force:$false` is off.
    """
    for word in arguments:
        name, _, value = word.casefold().partition(":")
        if name in ("-fo", "-for", "-forc", "-force") and value != "$false":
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


def _shell_script(arguments) -> str | None:
    """Return the script that `sh -c script` runs, skipping the shell's other options."""
    reads_script = False
    tokens = iter(arguments)
    for word in tokens:
        if word in ("-o", "+o", "-O", "+O", "--rcfile", "--init-file"):
            next(tokens, None)
            continue
        if word == "--":
            word = next(tokens, None)
        elif word.startswith(("-", "+")):
            reads_script |= word.startswith("-") and not word.startswith("--") and "c" in word
            continue
        return word if reads_script else None
    return None


def _command(words, powershell, segment) -> DestructiveCommand | None:
    words = _unwrap(words, powershell)
    if not words:
        return None
    command, *arguments = words
    name = _name(command, powershell)
    if powershell and name in {"remove-item", "ri", "del", "erase", "rd", "rmdir", "rm"}:
        if _powershell_force(arguments):
            return DestructiveCommand("Remove-Item -Force", segment)
    elif name == "rm" and _force(arguments):
        return DestructiveCommand("rm with force", segment)
    if name in ("sh", "bash", "zsh", "dash"):
        script = _shell_script(arguments)
        return destructive_command(script) if script is not None else None
    if name == "trap" and not powershell:
        # The action is shell source in the first operand. `trap -p` and `trap - EXIT` have none.
        operands = arguments[1:] if arguments[:1] == ["--"] else arguments
        return destructive_command(operands[0]) if operands and not operands[0].startswith("-") else None
    if name == "find":
        # Each -exec, -execdir, -ok or -okdir runs the words up to `;` or `+`.
        for index, word in enumerate(arguments):
            if word in ("-exec", "-execdir", "-ok", "-okdir"):
                end = next((i for i in range(index + 1, len(arguments)) if arguments[i] in (";", "+")),
                           len(arguments))
                if (match := _command(arguments[index + 1:end], powershell, segment)) is not None:
                    return match
    if name == "git":
        words = _skip_options(
            arguments,
            {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix",
             "--attr-source"},
        )
        if words:
            subcommand, *args = words
            if subcommand == "reset" and "--hard" in (args[:args.index("--")] if "--" in args else args):
                return DestructiveCommand("git reset --hard", segment)
            if subcommand == "clean" and _force(args):
                return DestructiveCommand("git clean with force", segment)
            if subcommand == "push" and (
                _force(args, frozenset({"--force", "--force-with-lease"}))
                or _forced_refspec(args)
            ):
                return DestructiveCommand("git push with force", segment)
    return None


def _scan(command: str, powershell: bool) -> DestructiveCommand | None:
    # Parse every segment before matching, so a word left open anywhere sends
    # the whole command to the line-by-line check below.
    segments = tuple(
        (text.strip(), split(text, posix=not powershell)) for text in _segments(command, powershell)
    )
    for text, words in segments:
        if powershell:
            words = [word[1:-1] if len(word) > 1 and word[0] in ("'", '"') and word[-1] == word[0]
                     else word for word in words]
        if (match := _command(words, powershell, text)) is not None:
            return match
    return None


def destructive_command(command: str, *, powershell: bool = False) -> DestructiveCommand | None:
    """Name the first matched operation and the command segment that contains it."""
    try:
        return _scan(command, powershell)
    except ValueError:
        pass
    # A shell runs each complete command before it reaches a syntax error, and
    # a heredoc body, such as prose with an apostrophe, need not parse as
    # shell. Check each line on its own; a line that does not parse matches
    # nothing.
    for line in command.splitlines():
        try:
            match = _scan(line, powershell)
        except ValueError:
            continue
        if match is not None:
            return match
    return None
