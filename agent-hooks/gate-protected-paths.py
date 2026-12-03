#!/usr/bin/env python
"""pre_tool_call shell hook: block protected identity files and terminal writes outside the project.

Hermes' built-in write denylist only guards the file tools (write_file/patch)
and does NOT cover the terminal tool, which runs as the same OS user. This
hook closes two gaps. Neither is an OS boundary.

1. Identity and credential paths that steer git/SSH behavior:

       ~/.gitconfig , ~/.gitconfig.d/   (git identity + url.insteadOf SSH routing)
       ~/.ssh/                          (SSH keys and config)
       ~/.githooks/                     (shared hooks: secret scan, push confirm)

   Also blocks terminal commands that substitute another credential for an SSH
   key passphrase: printing a gh token, installing a git credential helper,
   GIT_ASKPASS, Authorization headers, or an HTTPS git push.
   A public HTTPS clone or fetch is allowed: it needs no passphrase.

2. Terminal commands that create, overwrite, copy, move, or link a file
   outside the project. The root is cwd, or tool_input.workdir when that is
   set. Destinations are resolved (~, $HOME, %USERPROFILE%, Git-Bash /c/...,
   C:\\...) and compared to that root. Inside is allowed. Outside is blocked,
   including the parent of the project, the user home, AppData, Program Files,
   other drives, and any other absolute path. This is not a special case for
   one folder or one filename.

   Write forms this recognizes: >, >>, tee, cp, mv, install, ln, mklink,
   Copy-Item, Move-Item, New-Item, Set-Content, Out-File, Add-Content, and
   cat or a heredoc redirected at a path. A `cd` (or `pushd`) before one of
   those changes where a relative destination lands. Other programs that can
   create files — interpreters, curl -o, sed -i, git clone — are not covered.
   git clone / git fetch stay allowed, including when the clone directory is
   outside the project. A redirect to the null device (`/dev/null`, `NUL`)
   is not a file write.

Wire contract (agent/shell_hooks.py):
  stdin : {"hook_event_name","tool_name","tool_input":{...},"session_id","cwd","extra"}
  terminal -> tool_input.command and tool_input.workdir if set
  write_file/patch -> tool_input.path
  block : exit code 2, plus canonical {"action":"block","message":...} on stdout
  allow : print "{}" and exit 0
  unparseable payload: allow

This stops the common, direct case. A process can still build the path from
pieces, use a program this check does not treat as a write, or disable the hook.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import NoReturn

# Substring markers (matched case-insensitively). Each protected directory is a
# dotfile, so the leading dot keeps ordinary words from false-positiving:
# ".ssh" never matches `ssh -T ...` or `ssh-keygen`, only a `.ssh` path.
PROTECTED_TOKENS = (
    ".gitconfig",   # also covers ~/.gitconfig.d/
    ".githooks",
    ".ssh",
)

# Terminal-only. These are how an agent pushes without the SSH key passphrase
# by using a token gh already stored. Matched case-insensitively.
BYPASS_TOKENS = (
    "gh auth token",
    "auth git-credential",
    "gh auth setup-git",
    "git_askpass",
    "credential.helper",
    "extraheader",
    "x-access-token",
    "gh_token",
    "github_token",
)

# Only these tools carry a filesystem target worth inspecting. The matcher in
# config.yaml should already scope the hook to them; this is belt-and-suspenders.
TERMINAL_TOOLS = {"terminal"}
FILE_TOOLS = {"write_file", "patch"}

# Command names whose destination is a write. Matched on the command basename,
# not as a substring, so `scp` and `npx supabase start` are not copies.
_COPY_LIKE = {"cp", "mv", "install", "ln"}
_TEE = {"tee"}
_MKLINK = {"mklink"}
_PS_COPY = {"copy-item", "move-item"}
_PS_PATH_FIRST = {"new-item", "set-content", "out-file", "add-content"}
_PS_SWITCHES = {
    "append",
    "confirm",
    "container",
    "debug",
    "force",
    "nonewline",
    "noclobber",
    "nooverwrite",
    "passthru",
    "recurse",
    "verbose",
    "whatif",
}
_PS_DEST_PARAMS = {
    "copy-item": {"destination"},
    "move-item": {"destination"},
    "new-item": {"path", "literalpath"},
    "set-content": {"path", "literalpath"},
    "add-content": {"path", "literalpath"},
    "out-file": {"filepath", "literalpath", "path"},
}
_WRAPPERS = {"sudo", "command", "exec", "nohup", "time", "nice", "winpty"}
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=", re.ASCII)
_HOME_VAR = re.compile(
    r"\$(?:env:)?(?:USERPROFILE|HOME)\b|\$\{(?:env:)?(?:USERPROFILE|HOME)\}|%USERPROFILE%",
    re.IGNORECASE,
)
_GIT_BASH_DRIVE = re.compile(r"^/([A-Za-z])(?:/(.*))?$")
_SEQ_OPS = {";", "&&", "||", "\n"}


def allow() -> NoReturn:
    print("{}")
    sys.exit(0)


def block(reason: str) -> NoReturn:
    sys.stdout.write(json.dumps({"action": "block", "message": reason}))
    sys.stdout.flush()
    sys.stderr.write(reason + "\n")
    sys.exit(2)


def subject_for(tool_name: str, tool_input: dict) -> str:
    """Return the text to scan for a protected path, or '' when nothing applies."""
    if tool_name in TERMINAL_TOOLS:
        parts: list[str] = []
        command = tool_input.get("command")
        if isinstance(command, str):
            parts.append(command)
        workdir = tool_input.get("workdir")
        if isinstance(workdir, str) and workdir.strip():
            parts.append(workdir)
        return "\n".join(parts)
    if tool_name in FILE_TOOLS:
        value = tool_input.get("path")
        return value if isinstance(value, str) else ""
    return ""


def protected_hit(subject: str, tool_name: str = "") -> str:
    """Return the first blocked token found in *subject*, or '' when clean."""
    haystack = subject.replace("\\", "/").lower()
    tokens = PROTECTED_TOKENS
    if tool_name in TERMINAL_TOOLS:
        tokens = PROTECTED_TOKENS + BYPASS_TOKENS
    for token in tokens:
        if token in haystack:
            return token
    # Public clone/fetch over HTTPS needs no passphrase. Push must not switch
    # to HTTPS to avoid the SSH prompt.
    push = "git " + "push"
    if tool_name in TERMINAL_TOOLS and push in haystack and "https://github.com" in haystack:
        return "https github push"
    return ""


def _home_dir() -> str:
    return os.environ.get("USERPROFILE") or os.environ.get("HOME") or os.path.expanduser("~")


def _expand_user(text: str) -> str:
    """Resolve the home spellings the contract names. Not a general shell eval."""
    home = _home_dir()
    text = _HOME_VAR.sub(lambda _m: home, text)
    if text == "~" or text.startswith("~/") or text.startswith("~\\"):
        text = home + text[1:]
    return text


def _convert_git_bash(text: str) -> str:
    """Map /c/Users/... to C:\\Users\\.... Leave /tmp and other POSIX paths alone."""
    normalized = text.replace("\\", "/")
    match = _GIT_BASH_DRIVE.match(normalized)
    if not match:
        return text
    rest = (match.group(2) or "").replace("/", "\\")
    drive = match.group(1).upper()
    return f"{drive}:\\{rest}" if rest else f"{drive}:\\"


def _is_absolute_text(text: str) -> bool:
    if re.match(r"^[A-Za-z]:", text):
        return True
    return text.startswith("\\\\") or text.startswith("//") or text.startswith("/") or text.startswith("\\")


def _canonical(text: str) -> str:
    return os.path.normcase(os.path.abspath(os.path.normpath(text)))


def _resolve_dest(raw: str, base: Path) -> str | None:
    """Resolve one destination against *base*. None when there is nothing to judge."""
    text = _expand_user(raw.strip())
    if not text:
        return None
    try:
        text = _convert_git_bash(text)
        if text == ".":
            return _canonical(str(base))
        if _is_absolute_text(text):
            return _canonical(text)
        return _canonical(os.path.join(str(base), text))
    except (OSError, ValueError):
        return None


def _is_inside(dest: str, root: str) -> bool:
    if dest == root:
        return True
    prefix = root if root.endswith(os.sep) else root + os.sep
    return dest.startswith(prefix)


def _is_null_sink(raw: str) -> bool:
    """A discard or stdio device, not a file created outside the project."""
    text = raw.strip().replace("\\", "/").lower()
    if text in {"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty", "nul", "//./nul"}:
        return True
    return text.startswith("/dev/fd/")


def _project_root(cwd: object, workdir: object) -> str | None:
    """Project root is cwd, or tool_input.workdir when that is set."""
    cwd_text = cwd.strip() if isinstance(cwd, str) and cwd.strip() else ""
    if not cwd_text:
        try:
            cwd_text = str(Path.cwd())
        except OSError:
            return None
    base = _resolve_dest(cwd_text, Path(cwd_text))
    if base is None:
        return None
    if isinstance(workdir, str) and workdir.strip():
        return _resolve_dest(workdir.strip(), Path(base)) or base
    return base


def _mask_heredoc_bodies(command: str) -> str:
    """Drop heredoc bodies so a `>` inside the body is not a redirect.

    The redirect on the command line (`cat > path <<EOF`) stays visible.
    """
    lines = command.splitlines(keepends=True)
    if not lines:
        return command
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        delims = _heredoc_delimiters(line)
        out.append(line)
        i += 1
        for delim in delims:
            while i < len(lines):
                body = lines[i]
                i += 1
                if body.lstrip("\t").strip() == delim:
                    out.append(body)
                    break
                out.append("\n" if body.endswith("\n") else "")
    return "".join(out)


def _heredoc_delimiters(line: str) -> list[str]:
    delims: list[str] = []
    i = 0
    n = len(line)
    quote: str | None = None
    while i < n:
        char = line[i]
        if quote:
            if char == quote and quote != "\\":
                quote = None
            i += 1
            continue
        if char in "'\"":
            quote = char
            i += 1
            continue
        if char == "\\" and i + 1 < n:
            i += 2
            continue
        if not line.startswith("<<", i):
            i += 1
            continue
        j = i + 2
        if j < n and line[j] == "-":
            j += 1
        if j < n and line[j] == "<":
            i = j + 1
            continue
        while j < n and line[j] in " \t":
            j += 1
        if j < n and line[j] in "'\"":
            end = line.find(line[j], j + 1)
            if end == -1:
                break
            delims.append(line[j + 1:end])
            i = end + 1
            continue
        k = j
        while k < n and line[k] not in " \t\r\n|&;<>":
            k += 1
        if k > j:
            delims.append(line[j:k])
        i = max(k, i + 2)
    return delims


def _skip_hws(text: str, i: int) -> int:
    while i < len(text) and text[i] in " \t":
        i += 1
    return i


def _read_word(text: str, i: int) -> tuple[str, int]:
    """Read one shell word. Backslash keeps Windows separators; it escapes metacharacters."""
    buf: list[str] = []
    n = len(text)
    while i < n:
        char = text[i]
        if char in " \t\r\n|;<>":
            break
        if char == "&":
            break
        if char == "\\" and i + 1 < n and text[i + 1] in " \t\n|&;<>\"'$`":
            buf.append(text[i + 1])
            i += 2
            continue
        if char == "\\":
            buf.append("\\")
            i += 1
            continue
        if char == "'":
            i += 1
            while i < n and text[i] != "'":
                buf.append(text[i])
                i += 1
            if i < n:
                i += 1
            continue
        if char == '"':
            i += 1
            while i < n and text[i] != '"':
                if text[i] == "\\" and i + 1 < n and text[i + 1] in '"\\$`':
                    buf.append(text[i + 1])
                    i += 2
                    continue
                buf.append(text[i])
                i += 1
            if i < n:
                i += 1
            continue
        buf.append(char)
        i += 1
    return "".join(buf), i


def _read_redirect(text: str, i: int) -> tuple[str, str, int] | None:
    """A file redirect at *i*, or None when this is not one.

    Returns ("fd", "", end) for `2>&1` and ("redir", target, end) for a file write.
    """
    n = len(text)
    j = i
    if text[j].isdigit():
        k = j
        while k < n and text[k].isdigit():
            k += 1
        if k >= n or text[k] != ">":
            return None
        j = k
    if text.startswith("&>>", j):
        j += 3
    elif text.startswith("&>", j):
        j += 2
    elif text.startswith(">>", j):
        j += 2
        if j < n and text[j] == "|":
            j += 1
    elif j < n and text[j] == ">":
        j += 1
        if j < n and text[j] == "|":
            j += 1
    else:
        return None
    if j < n and text[j] == "&":
        k = j + 1
        if k < n and (text[k].isdigit() or text[k] == "-"):
            k += 1
            while k < n and text[k].isdigit():
                k += 1
            return ("fd", "", k)
        word, k = _read_word(text, k)
        return ("redir", word, k)
    j = _skip_hws(text, j)
    if j >= n or text[j] in "\r\n|;":
        return ("redir", "", j)
    word, k = _read_word(text, j)
    return ("redir", word, k)


def _tokenize(command: str) -> list[tuple[str, str]]:
    text = _mask_heredoc_bodies(command)
    tokens: list[tuple[str, str]] = []
    i = 0
    n = len(text)
    while i < n:
        start = i
        char = text[i]
        if char in " \t\r":
            i += 1
            continue
        if char == "\n":
            tokens.append(("op", "\n"))
            i += 1
            continue
        redir = _read_redirect(text, i)
        if redir is not None:
            kind, value, i = redir
            if kind == "redir":
                tokens.append(("redir", value))
            if i == start:
                i += 1
            continue
        if text.startswith("&&", i):
            tokens.append(("op", "&&"))
            i += 2
            continue
        if text.startswith("||", i):
            tokens.append(("op", "||"))
            i += 2
            continue
        if char == "|":
            tokens.append(("op", "|"))
            i += 1
            continue
        if char == ";":
            tokens.append(("op", ";"))
            i += 1
            continue
        if char == "&":
            tokens.append(("op", "&"))
            i += 1
            continue
        if text.startswith("<>", i):
            word, i = _read_word(text, _skip_hws(text, i + 2))
            tokens.append(("redir", word))
            continue
        if char == "<":
            i += 1
            if i < n and text[i] == "<":
                i += 1
                if i < n and text[i] == "-":
                    i += 1
                if i < n and text[i] == "<":
                    i += 1
            _, i = _read_word(text, _skip_hws(text, i))
            if i == start:
                i += 1
            continue
        word, i = _read_word(text, i)
        if word:
            tokens.append(("word", word))
        if i == start:
            i += 1
    return tokens


def _command_name(token: str) -> str:
    name = token.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if name.endswith(".exe"):
        name = name[:-4]
    return name


def _command_and_args(words: list[str]) -> tuple[str, list[str]]:
    i = 0
    while i < len(words) and _ASSIGN.match(words[i]):
        i += 1
    while i < len(words) and _command_name(words[i]) in _WRAPPERS:
        i += 1
        while i < len(words) and words[i].startswith("-"):
            flag = words[i]
            i += 1
            if flag in {"-u", "-g"} and i < len(words):
                i += 1
    if i >= len(words):
        return "", []
    return _command_name(words[i]), words[i + 1:]


def _copy_destinations(args: list[str]) -> list[str]:
    """Last operand, or the -t / --target-directory value. Sources are not writes."""
    dests: list[str] = []
    operands: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            operands.extend(args[i + 1:])
            break
        if arg.startswith("--target-directory="):
            dests.append(arg.split("=", 1)[1])
            i += 1
            continue
        if arg in {"-t", "--target-directory"} and i + 1 < len(args):
            dests.append(args[i + 1])
            i += 2
            continue
        if arg.startswith("-t") and not arg.startswith("--") and len(arg) > 2:
            dests.append(arg[2:])
            i += 1
            continue
        if arg.startswith("-") and arg != "-":
            i += 1
            continue
        operands.append(arg)
        i += 1
    if dests:
        return dests
    if len(operands) >= 2:
        return [operands[-1]]
    return []


def _tee_destinations(args: list[str]) -> list[str]:
    dests: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            dests.extend(args[i + 1:])
            break
        if arg.startswith("-") and arg != "-":
            i += 1
            continue
        dests.append(arg)
        i += 1
    return dests


def _mklink_destinations(args: list[str]) -> list[str]:
    # /D /H /J are flags. In Git-Bash /d is also the D: drive, so skip these
    # before path resolution. The link path is the first remaining operand.
    operands = [arg for arg in args if arg.upper() not in {"/D", "/H", "/J"}]
    return operands[:1]


def _ps_destinations(name: str, args: list[str]) -> list[str]:
    dest_params = _PS_DEST_PARAMS.get(name, set())
    which = "last" if name in _PS_COPY else "first"
    dests: list[str] = []
    positionals: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg.startswith("-") and arg != "-" and not re.match(r"^-\d", arg):
            pname, sep, attached = arg.partition(":")
            lname = pname[1:].lower()
            if sep:
                if lname in dest_params and attached:
                    dests.append(attached)
                i += 1
                continue
            if lname in _PS_SWITCHES:
                i += 1
                continue
            if i + 1 < len(args):
                if lname in dest_params:
                    dests.append(args[i + 1])
                i += 2
                continue
            i += 1
            continue
        positionals.append(arg)
        i += 1
    if dests:
        return dests
    if not positionals:
        return []
    return [positionals[-1] if which == "last" else positionals[0]]


def _git_mv_destinations(args: list[str], base: str) -> list[tuple[str, str]]:
    """`git mv` writes. `git -C <dir>` resolves those paths against <dir>.

    clone and fetch are not write forms here; a public HTTPS clone/fetch stays allowed.
    """
    i = 0
    git_base = base
    while i < len(args):
        arg = args[i]
        if arg == "-C" and i + 1 < len(args):
            resolved = _resolve_dest(args[i + 1], Path(base))
            if resolved:
                git_base = resolved
            i += 2
            continue
        if arg in {"-c", "--git-dir", "--work-tree", "--namespace"} and i + 1 < len(args):
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        if arg == "mv":
            return [(dest, git_base) for dest in _copy_destinations(args[i + 1:])]
        return []
    return []


def _nested_shell(name: str, args: list[str]) -> str | None:
    if name in {"powershell", "pwsh"}:
        flags = {"-command", "-c"}
    elif name == "cmd":
        flags = {"/c", "/k", "-c"}
    else:
        return None
    for i, arg in enumerate(args):
        low = arg.lower()
        if low in flags and i + 1 < len(args):
            return " ".join(args[i + 1:])
        prefix = "-command:"
        if name in {"powershell", "pwsh"} and low.startswith(prefix):
            return arg.split(":", 1)[1]
    return None


def _destinations(name: str, args: list[str], base: str) -> list[tuple[str, str]]:
    if name in _COPY_LIKE:
        return [(dest, base) for dest in _copy_destinations(args)]
    if name in _TEE:
        return [(dest, base) for dest in _tee_destinations(args)]
    if name in _MKLINK:
        return [(dest, base) for dest in _mklink_destinations(args)]
    if name in _PS_COPY or name in _PS_PATH_FIRST:
        return [(dest, base) for dest in _ps_destinations(name, args)]
    if name == "git":
        return _git_mv_destinations(args, base)
    return []


def _cd_base(segment: list[tuple[str, str]], base: str) -> str | None:
    """A bare `cd`/`pushd` in this segment, if it changes the base for later commands."""
    if any(kind == "op" and value == "|" for kind, value in segment):
        return None
    words = [value for kind, value in segment if kind == "word"]
    while words and words[0] in {"(", "{"}:
        words = words[1:]
    if not words:
        return None
    name = _command_name(words[0])
    if name not in {"cd", "pushd"}:
        return None
    args = words[1:]
    i = 0
    while i < len(args) and args[i] in {"-L", "-P", "-e", "-@"}:
        i += 1
    if i < len(args) and args[i] == "--":
        i += 1
    if i >= len(args):
        if name == "cd":
            try:
                return _canonical(_home_dir())
            except (OSError, ValueError):
                return None
        return None
    if args[i] == "-":
        return None
    return _resolve_dest(args[i], Path(base))


def _stage_outside(stage: list[tuple[str, str]], base: str, root: str, depth: int) -> str:
    for kind, value in stage:
        if kind != "redir" or not value or _is_null_sink(value):
            continue
        dest = _resolve_dest(value, Path(base))
        if dest and not _is_inside(dest, root):
            return dest
    words = [value for kind, value in stage if kind == "word"]
    name, args = _command_and_args(words)
    if not name:
        return ""
    inner = _nested_shell(name, args)
    if inner is not None:
        return _outside_destination(inner, root, depth + 1, base)
    for raw, dest_base in _destinations(name, args, base):
        if _is_null_sink(raw):
            continue
        dest = _resolve_dest(raw, Path(dest_base))
        if dest and not _is_inside(dest, root):
            return dest
    return ""


def _outside_destination(command: str, root: str, depth: int = 0, base: str | None = None) -> str:
    if depth > 3 or not command.strip() or not root:
        return ""
    tokens = _tokenize(command)
    cursor = base or root
    segment: list[tuple[str, str]] = []
    segments: list[list[tuple[str, str]]] = []
    for token in tokens:
        if token[0] == "op" and token[1] in _SEQ_OPS:
            segments.append(segment)
            segment = []
        else:
            segment.append(token)
    segments.append(segment)
    for seg in segments:
        stage: list[tuple[str, str]] = []
        stages: list[list[tuple[str, str]]] = []
        for token in seg:
            if token[0] == "op" and token[1] == "|":
                stages.append(stage)
                stage = []
            else:
                stage.append(token)
        stages.append(stage)
        for one in stages:
            hit = _stage_outside(one, cursor, root, depth)
            if hit:
                return hit
        new_base = _cd_base(seg, cursor)
        if new_base:
            cursor = new_base
    return ""


def _outside_write(command: str, root: str) -> str:
    try:
        return _outside_destination(command, root)
    except Exception:
        # A scanner bug must not crash the hook into a fail-closed block of every command.
        return ""


def _outside_message(dest: str) -> str:
    return (
        "Blocked: this terminal command writes outside the project root "
        f"({dest}). Creates, overwrites, copies, moves, and links must stay "
        "inside the project (cwd, or workdir when that is set). This hook is "
        "not an OS boundary: it stops the direct case (a redirect, tee, cp, mv, "
        "install, ln, mklink, Copy-Item, Move-Item, New-Item, Set-Content, "
        "Out-File, or Add-Content), not a path built from pieces or a program "
        "this check does not treat as a write."
    )


def main() -> None:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        # Unparseable payload: don't break unrelated tools on a parse error.
        allow()

    if not isinstance(payload, dict):
        allow()

    tool_name = payload.get("tool_name") or ""
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        allow()

    subject = subject_for(tool_name, tool_input)
    if subject:
        token = protected_hit(subject, tool_name)
        if token:
            block(
                f"Blocked: this {tool_name} call references a protected identity path "
                f"('{token}'). Writes/reads to ~/.gitconfig, ~/.gitconfig.d, ~/.ssh and "
                f"~/.githooks are gated, and so is substituting a stored token or an "
                f"HTTPS URL for the SSH key passphrase. The user must type that "
                f"passphrase themselves. This hook is not an OS boundary: revoke the "
                f"other credential or a process that evades this match can still use it."
            )

    if tool_name in TERMINAL_TOOLS:
        command = tool_input.get("command")
        if isinstance(command, str) and command.strip():
            root = _project_root(payload.get("cwd"), tool_input.get("workdir"))
            if root:
                dest = _outside_write(command, root)
                if dest:
                    block(_outside_message(dest))
    allow()


if __name__ == "__main__":
    main()
