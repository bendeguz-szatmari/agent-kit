"""`agentkit-guard`: Claude Code PreToolUse hook enforcing per-role tool, path and command policy.

The orchestrator sets AGENTKIT_ROLE / AGENTKIT_PROJECT for every agent run. Without a role (a human's
interactive session) the hook allows everything and only the settings.json rules apply.
Exit 0 = allow, exit 2 = block (stderr is shown to the agent). Fails closed for agent runs.
"""

from __future__ import annotations

import json
import os
import pwd
import re
import shlex
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from agentkit.syslayout import load_layout

ALLOW, BLOCK = 0, 2
WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
READ_TOOLS = {"Read"}
DESIGN_DIR = "design"  # agentkit.backlog.DESIGN_DIR; kept literal so the hook imports little
# QA's output files in the worktree root. The runner keeps them out of git and removes them before each run.
QA_LOGS = frozenset({"qa-run.log", "dev-server.log"})
DEPLOY_SUBCOMMANDS = {"check", "run", "smoke", "rollback"}
SEGMENT_SPLIT = re.compile(r"\|\||&&|;|\||&|\n")
UNPARSEABLE = "__unparseable__"
FIND_EXEC_OPTIONS = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
GIT_SUBCOMMAND_RE = re.compile(r"^[a-z][a-z-]*$")
SAFE_TOKEN = re.compile(r"^[A-Za-z0-9._@:/=+-]+$")
BASIC_COMMANDS = frozenset(
    [
        "ls",
        "cat",
        "head",
        "tail",
        "wc",
        "grep",
        "rg",
        "find",
        "sort",
        "uniq",
        "diff",
        "cut",
        "tr",
        "echo",
        "printf",
        "pwd",
        "which",
        "file",
        "stat",
        "mkdir",
        "touch",
        "cp",
        "mv",
        "sed",
        "awk",
        "jq",
        "true",
        "false",
        "test",
        "cd",
        "basename",
        "dirname",
        "realpath",
        "date",
        "tree",
        "sleep",
        "read",
        "[",
        "[[",
        ":",
        "break",
        "continue",
    ]
)
# Shell keywords with a command right behind them, and the ones that end a block.
COMMAND_KEYWORDS = frozenset({"if", "then", "elif", "else", "while", "until", "do", "!"})
BLOCK_ENDS = frozenset({"fi", "done"})
VARIABLE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
TIMEOUT_FLAGS = frozenset({"--foreground", "--preserve-status", "--verbose", "-v"})
DURATION_RE = re.compile(r"^\d+(?:\.\d+)?[smhd]?$")
RM_FLAGS = frozenset({"-f", "-v", "-i", "-I", "--force", "--verbose"})
SHELL_SPECIAL_RE = re.compile(r"[$`*?\[\]{}()<>~!\\\n]")
HEREDOC_START_RE = re.compile(r"<<-?[ \t]*['\"\\]?[A-Za-z_]")
# `<<'EOF'` and the rest of its line, which must be plain: no quotes, substitutions or second heredoc.
LITERAL_HEREDOC_RE = re.compile(r"<<(-?)[ \t]*(['\"])([A-Za-z_]\w*)\2(?=[ \t\n;|&>])([^'\"\\`$#<()\r\n]*)\n")
HEREDOC_HINT = (
    "the only heredoc agents may use is `cat > file <<'EOF'` with a quoted marker; or use the Write tool"
)
INTERPRETER_HINT = "use jq for JSON and the Read, Grep, Edit and Write tools for files"
NOT_ALLOWED_HINTS = {
    **dict.fromkeys(("python", "python3", "node", "perl", "ruby"), INTERPRETER_HINT),
    **dict.fromkeys(("sh", "bash"), "run the commands directly instead of through a script"),
}
FORBIDDEN_EXECUTABLES = frozenset(
    [
        "sqlite3",
        "glab",
        "gh",
        "agentctl",
        "ansible",
        "ansible-playbook",
        "ansible-vault",
        "ansible-galaxy",
        "ansible-inventory",
        "env",
        "printenv",
        "set",
        "export",
        "su",
        "doas",
        "ssh",
        "scp",
        "rsync",
        "nc",
        "curl",
        "wget",
        "xargs",
        "eval",
        "exec",
        "source",
        ".",
        "crontab",
        "systemctl",
        "chmod",
        "chown",
    ]
)
TEST_DIR_NAMES = frozenset({"test", "tests", "e2e", "__tests__", "spec", "integration", "playwright", "cypress"})
TEST_FILE_RE = re.compile(r"(\.|_|-)(test|spec|e2e)\.[^/]+$|^test_[^/]+$")
REDIRECT_RE = re.compile(r"^(?:\d+|&)?(>>|>\||>)(.*)$")
FD_DUP_RE = re.compile(r"\d*>&(?:\d+|-)(?=[\s;|&)]|$)")
HARMLESS_WRITE_TARGETS = frozenset({"/dev/null", "/dev/stdout", "/dev/stderr"})
GIT_ALLOWED_GLOBAL_OPTIONS = frozenset({"--no-pager"})
SECRET_FILE_RE = re.compile(r"(^|/)(\.env[^/]*|vault\.yml|id_[a-z0-9]+|[^/]*\.(pem|key|p12|pfx))$")


@dataclass(frozen=True)
class Context:
    role: str
    worktree: Path
    project: Path
    playbook_dir: str = "deploy/ansible"  # "" when deploy is off
    deploy_os_user: str = "deploy"
    vault_password_file: str = ""
    command_heads: frozenset[str] = field(default_factory=frozenset)
    # Admin repo mode: agent-kit's files (specs, design, backlog, profile) are under this folder of the clone,
    # a snapshot that is never committed; only its specs/ may be written. "" in-repo.
    admin_prefix: str = ""
    project_name: str = ""  # as agentkit-deploy knows it; the clone's directory has another name
    # Directories the shell may be in when a command runs; () = unknown, None = the worktree.
    cwds: tuple[Path, ...] | None = None

    def kit(self, rel: str) -> str:
        """An agent-kit path (specs, design, ...) relative to the clone."""
        return f"{self.admin_prefix}/{rel}" if self.admin_prefix else rel


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    reason: str = ""


OK = Verdict(True)


def deny(reason: str) -> Verdict:
    return Verdict(False, reason)


# --- paths -------------------------------------------------------------------------------------------


def _resolve(ctx: Context, raw: str) -> Path:
    path = Path(raw)
    return (path if path.is_absolute() else ctx.worktree / path).resolve()


def _rel(base: Path, path: Path) -> PurePosixPath | None:
    try:
        return PurePosixPath(path.relative_to(base.resolve()).as_posix())
    except ValueError:
        return None


def _under(rel: PurePosixPath | None, prefix: str) -> bool:
    if rel is None:
        return False
    parts = PurePosixPath(prefix.strip("/")).parts
    return rel.parts[: len(parts)] == parts


def deploy_homes(user: str) -> tuple[Path, ...]:
    """The deploy user's home from the passwd entry (any home base), plus the conventional /home/<user>."""
    conventional = Path("/home") / user
    try:
        home = Path(pwd.getpwnam(user).pw_dir)
    except KeyError:
        return (conventional,)
    return (home, conventional) if home != conventional else (home,)


def protected_path_reason(ctx: Context, path: Path) -> str:
    """Reason why no agent may read or write this path, or '' if it is not protected."""
    project_rel = _rel(ctx.project, path)
    for internal in (".agents/state", ".agents/artifacts", ".agents/deploy-results"):
        if _under(project_rel, internal):
            return f"{internal}/ is orchestrator-only"
    if ctx.vault_password_file and path == Path(ctx.vault_password_file).resolve():
        return "the vault password file is off limits"
    if ".git" in path.parts:
        return "git internals (.git) are off limits; use git commands"
    if _under(_rel(Path("/proc"), path), "."):
        return "/proc is off limits"
    if any(_under(_rel(home, path), ".") for home in deploy_homes(ctx.deploy_os_user)):
        return "the deploy user's home directory is off limits"
    if SECRET_FILE_RE.search(path.as_posix()):
        return "secret/key/vault files are off limits"
    return ""


def check_write(ctx: Context, raw: str) -> Verdict:
    return _check_write_path(ctx, _resolve(ctx, raw))


def _check_write_path(ctx: Context, path: Path) -> Verdict:
    reason = protected_path_reason(ctx, path)
    if reason:
        return deny(reason)
    if ctx.role == "deployer":
        reports = ctx.kit(".agents/reports")
        return OK if _under(_rel(ctx.project, path), reports) else deny(f"deployer writes only {reports}/")
    rel = _rel(ctx.worktree, path)
    if rel is None:
        return deny("writes must stay inside the task worktree (not /tmp; use its build folder)")
    specs = ctx.kit("specs")
    in_specs = _under(rel, specs)
    if ctx.admin_prefix and _under(rel, ctx.admin_prefix) and not in_specs:
        return deny(f"{ctx.admin_prefix}/ is a read-only snapshot of the admin repo; write only {specs}/")
    if _under(rel, ctx.kit("releases/approvals")):
        return deny("releases/approvals/ is written only by the human")
    if _under(rel, ctx.kit(DESIGN_DIR)):
        return deny(f"{DESIGN_DIR}/ is design material written only by the human; read it, don't change it")
    in_playbooks = bool(ctx.playbook_dir) and _under(rel, ctx.playbook_dir)
    if ctx.role == "infra":
        return OK if in_playbooks or in_specs else deny(f"infra writes only {ctx.playbook_dir}/ and {specs}/")
    if in_playbooks:
        return deny(f"only the infra agent may change {ctx.playbook_dir}/")
    if ctx.role in ("po", "architect"):
        return OK if in_specs else deny(f"{ctx.role} writes only under {specs}/")
    if ctx.role == "qa":
        if in_specs or is_test_path(rel) or rel.as_posix() in QA_LOGS:
            return OK
        return deny(f"qa writes only tests and {specs}/; save command output to {ctx.worktree}/qa-run.log")
    return OK  # developer, release_manager: anywhere else in the worktree


def is_test_path(rel: PurePosixPath) -> bool:
    return any(part in TEST_DIR_NAMES for part in rel.parts[:-1]) or bool(TEST_FILE_RE.search(rel.name))


def check_read(ctx: Context, raw: str) -> Verdict:
    reason = protected_path_reason(ctx, _resolve(ctx, raw))
    return deny(reason) if reason else OK


# --- bash ------------------------------------------------------------------------------------------


def strip_literal_heredocs(command: str) -> str:
    """The command without the text of heredocs that are plain data: `cat <<'EOF'` with a quoted marker. Every
    other heredoc stays, and its lines are then checked as commands."""
    while True:
        shorter = _strip_first_heredoc(command)
        if shorter == command:
            return command
        command = shorter


def _strip_first_heredoc(command: str) -> str:
    """Reads quotes like `_split_unquoted` and gives up at the same constructs."""
    start = index = 0
    quote = ""
    while index < len(command):
        char, pair = command[index], command[index : index + 2]
        if quote == "'":
            quote = "" if char == "'" else quote
        elif pair == "\\\n" or char == "`" or pair in ("$(", "${"):
            return command
        elif char == "\\":
            index += 1
        elif quote:
            quote = "" if char == '"' else quote
        elif pair == "<<":
            match = LITERAL_HEREDOC_RE.match(command, index)
            if match is None or command[start:index].split()[:1] != ["cat"]:
                return command
            return _without_heredoc(command, match)
        elif char == "#" or pair in ("<(", ">(", "$'", '$"'):
            return command
        elif char in "'\"":
            quote = char
        elif char in ";|&\n":
            start = index + 1
        index += 1
    return command


def _without_heredoc(command: str, match: re.Match[str]) -> str:
    tabs, _, marker, rest = match.groups()
    position = match.end()
    while position < len(command):
        newline = command.find("\n", position)
        end = len(command) if newline < 0 else newline
        line = command[position:end]
        position = end + 1
        if (line.lstrip("\t") if tabs else line) == marker:
            return f"{command[: match.start()]} {rest}\n{command[position:]}"
    return command  # no end marker


def _split_unquoted(command: str) -> list[str] | None:
    """The command split at `;`, `|`, `&` and newlines outside quotes. None when the text has a construct that
    can hide where a quote ends or a command starts (substitution, heredoc, comment, `$'..'`, line
    continuation, open quote): the caller then splits everywhere, which only ever blocks more."""
    chunks: list[str] = []
    start = index = 0
    quote = ""
    while index < len(command):
        char, pair = command[index], command[index : index + 2]
        if quote == "'":
            quote = "" if char == "'" else quote
        elif pair == "\\\n" or char == "`" or pair in ("$(", "${"):
            return None
        elif char == "\\":
            index += 1  # the next character is literal
        elif quote:
            quote = "" if char == '"' else quote
        elif char == "#" or pair in ("<<", "<(", ">(", "$'", '$"'):
            return None
        elif char in "'\"":
            quote = char
        elif char in ";|&\n":
            chunks.append(command[start:index])
            start = index + 1
        index += 1
    return None if quote else [*chunks, command[start:]]


def split_segments(command: str, strict: bool = False) -> list[list[str]]:
    """The commands of a command line as argument lists. `strict` splits at operators inside quotes too."""
    text = FD_DUP_RE.sub(" ", command)
    chunks = None if strict else _split_unquoted(text)
    segments: list[list[str]] = []
    for chunk in SEGMENT_SPLIT.split(text) if chunks is None else chunks:
        if not chunk.strip():
            continue
        try:
            tokens = shlex.split(chunk, posix=True)
        except ValueError:
            return [[UNPARSEABLE]]
        segments.append(_strip_env_assignments(tokens))
    return segments


def _strip_env_assignments(tokens: list[str]) -> list[str]:
    index = 0
    while index < len(tokens) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[index]):
        index += 1
    return tokens[index:]


def split_redirections(tokens: list[str]) -> tuple[list[str], list[str]]:
    """Separate output redirections (`>f`, `> f`, `2>>f`, `&>f`) from the command's own arguments."""
    args: list[str] = []
    targets: list[str] = []
    pending = False
    for token in tokens:
        if pending:
            targets.append(token)
            pending = False
            continue
        match = REDIRECT_RE.match(token)
        if match is None:
            args.append(token)
        elif match.group(2):
            targets.append(match.group(2))
        else:
            pending = True
    if pending:
        targets.append("")
    return args, targets


def check_redirect(ctx: Context, target: str, loops: dict[str, list[str]]) -> Verdict:
    if not target:
        return deny("redirection without a target")
    if target in HARMLESS_WRITE_TARGETS:
        return OK
    for name, words in loops.items():
        variable = re.compile(rf"\$(?:{name}\b|\{{{name}\}})")
        if variable.search(target):
            for word in words:
                verdict = check_write(ctx, variable.sub(lambda _, word=word: word, target))  # type: ignore[misc]
                if not verdict.allowed:
                    return verdict
    return check_write(ctx, target)


def check_bash(ctx: Context, command: str) -> Verdict:
    if ctx.role in ("po", "architect"):
        return deny(f"{ctx.role} has no shell access")
    if ctx.role != "deployer":
        command = strip_literal_heredocs(command)
    verdict = _check_command(ctx, command)
    if not verdict.allowed and HEREDOC_START_RE.search(command):
        return deny(f"{verdict.reason}. Heredocs: {HEREDOC_HINT}")
    return verdict


def _check_command(ctx: Context, command: str) -> Verdict:
    has_substitution = "`" in command or "$(" in command or "<(" in command
    if has_substitution and ctx.role in ("deployer", "infra", "release_manager"):
        return deny("command substitution is not allowed for this role")
    if re.search(r"\b(curl|wget)\b[^|]*\|\s*(ba|z|da)?sh\b", command):
        return deny("piping downloads into a shell is forbidden")
    segments = split_segments(command, strict=ctx.role == "deployer")
    if not segments:
        return deny("empty command")
    ctx = replace(ctx, cwds=_possible_cwds(ctx, segments))
    loops = _loop_words(segments)
    for tokens in segments:
        args, targets = split_redirections(tokens)
        for verdict in (*(check_redirect(ctx, t, loops) for t in targets), _check_segment(ctx, args)):
            if not verdict.allowed:
                return verdict
    return OK


def _possible_cwds(ctx: Context, segments: list[list[str]]) -> tuple[Path, ...]:
    """Every directory a command of this line may run in, or () when a `cd` can't be followed."""
    cwds = list(ctx.cwds if ctx.cwds is not None else (ctx.worktree,))
    for tokens in segments:
        args, _ = split_redirections(tokens)
        for index, token in enumerate(args):
            if not re.search(r"(?:^|\W)cd$", token):
                continue
            target = args[index + 1 :]
            if len(target) != 1 or not target[0].startswith("/") or SHELL_SPECIAL_RE.search(target[0]):
                return ()
            cwds.append(Path(target[0]))
    return tuple(cwds)


def _loop_words(segments: list[list[str]]) -> dict[str, list[str]]:
    """The words each `for` variable of the command line takes."""
    loops: dict[str, list[str]] = {}
    for tokens in segments:
        rest = _strip_keywords(tokens)
        if rest[:1] == ["for"] and rest[2:3] == ["in"] and VARIABLE_RE.match(rest[1]):
            loops.setdefault(rest[1], []).extend(rest[3:])
    return loops


def _strip_keywords(tokens: list[str]) -> list[str]:
    while tokens and tokens[0] in COMMAND_KEYWORDS:
        tokens = _strip_env_assignments(tokens[1:])
    return tokens


def is_recursive_force(args: list[str]) -> bool:
    flags = [a for a in args if a.startswith("-")]
    short = "".join(a[1:] for a in flags if not a.startswith("--"))
    recursive = "r" in short or "R" in short or "--recursive" in flags
    force = "f" in short or "--force" in flags
    return recursive and force


def _check_for(ctx: Context, tokens: list[str]) -> Verdict:
    """`for NAME in WORD...`; the loop's commands are segments of their own."""
    if tokens[2:3] != ["in"] or not VARIABLE_RE.match(tokens[1]):
        return deny("write loops as `for name in word ...; do ...; done`")
    for word in tokens[3:]:
        if "`" in word or "$(" in word:
            return deny("no command substitution in a for list; use file patterns or {1..5}")
        reason = protected_path_reason(ctx, _resolve(ctx, word))
        if reason:
            return deny(reason)
        if ctx.role != "infra" and ctx.playbook_dir and ctx.playbook_dir in word:
            return deny(f"no loops over {ctx.playbook_dir}/; only the infra agent may modify it")
    return OK


def _check_block_end(ctx: Context, tokens: list[str]) -> Verdict:
    """`done` and `fi` take no arguments, only an input file (`done < list.txt`)."""
    rest = tokens[1:]
    if rest and rest[0].startswith("<"):
        source = [rest[0][1:], *rest[1:]] if len(rest[0]) > 1 else rest[1:]
        return check_read(ctx, source[0]) if len(source) == 1 else deny("only one input file after `done`")
    return deny(f"unexpected words after `{tokens[0]}`") if rest else OK


def _check_prefix(ctx: Context, tokens: list[str]) -> Verdict:
    """`time` and `timeout`: the command behind them follows the same rules."""
    rest = tokens[1:]
    if tokens[0] == "time":
        rest = _strip_env_assignments(rest[1:] if rest[:1] == ["-p"] else rest)
    else:
        while rest and rest[0].startswith("-"):
            if rest[0] in ("-k", "-s"):
                rest = rest[2:]
            elif rest[0] in TIMEOUT_FLAGS or rest[0].startswith(("--signal=", "--kill-after=")):
                rest = rest[1:]
            else:
                return deny(f"timeout option {rest[0]} is not allowed")
        if not rest or not DURATION_RE.match(rest[0]):
            return deny("write `timeout <seconds> <command>`")
        rest = rest[1:]
    return _check_segment(ctx, rest) if rest else deny(f"{tokens[0]} without a command")


def _check_rm(ctx: Context, tokens: list[str]) -> Verdict:
    """Single files the role may write, by plain name: the guard must know what is removed."""
    args = tokens[1:]
    split = args.index("--") if "--" in args else len(args)
    flags = [a for a in args[:split] if a.startswith("-")]
    files = [a for a in args[:split] if not a.startswith("-")] + args[split + 1 :]
    if not RM_FLAGS.issuperset(flags):
        return deny("rm removes single files only (-f, -v and -i are allowed)")
    for raw in files:
        if SHELL_SPECIAL_RE.search(raw):
            return deny("name every file for rm in full, without variables or patterns")
        cwds = ctx.cwds if ctx.cwds is not None else (ctx.worktree,)
        if not raw.startswith("/") and not cwds:
            return deny("after this `cd`, give rm absolute paths")
        for cwd in cwds or (ctx.worktree,):
            path = cwd / raw
            # The link itself is removed, not its target: resolve only the directory.
            verdict = _check_write_path(ctx, path.parent.resolve() / path.name)
            if not verdict.allowed:
                return verdict
    return OK


def _not_allowed(ctx: Context, name: str) -> Verdict:
    hint = NOT_ALLOWED_HINTS.get(name, "")
    if name.startswith("$"):
        hint = "write the program's path in full, not as a variable"
    reason = f"`{name}` is not on the {ctx.role} command allowlist (profile commands, git, basic tools)"
    return deny(f"{reason}; {hint}" if hint else reason)


def _check_segment(ctx: Context, tokens: list[str]) -> Verdict:  # noqa: PLR0912 - flat rule list
    if ctx.role != "deployer":
        tokens = _strip_keywords(tokens)
    if not tokens:
        return OK
    head = tokens[0]
    if head == UNPARSEABLE:
        return deny(
            "the quoting could not be read. Use plain quotes without substitution, heredocs or comments, or the "
            "file tools (Read, Grep, Write) instead"
        )
    name = PurePosixPath(head).name
    for token in tokens:
        if token.startswith("-") or not ("/" in token or "." in token):
            continue
        reason = protected_path_reason(ctx, _resolve(ctx, token))
        if reason:
            return deny(reason)
    if ctx.role == "deployer":
        return _check_deployer(ctx, tokens)
    if head == "for":
        return _check_for(ctx, tokens)
    if head in BLOCK_ENDS:
        return _check_block_end(ctx, tokens)
    if head in ("time", "timeout"):
        return _check_prefix(ctx, tokens)
    if name == "sudo":
        return deny("sudo is not allowed for this role")
    if name == "rm" and is_recursive_force(tokens[1:]):
        return deny("rm -rf is forbidden")
    if head == "rm":
        return _check_rm(ctx, tokens)
    if name == "find":
        verdict = _check_find_exec(ctx, tokens)
        if not verdict.allowed:
            return verdict
    if name in FORBIDDEN_EXECUTABLES:
        return deny(f"{name} is not allowed for agents")
    if name.startswith("agentkit-"):
        if ctx.role == "infra" and name == "agentkit-infra-check":
            return OK
        return deny(f"{name} is orchestrator/human-only")
    if name == "git":
        return _check_git(tokens)
    if (
        ctx.role != "infra"
        and ctx.playbook_dir
        and any(ctx.playbook_dir in t for t in tokens[1:])
        and name not in ("cat", "ls", "grep", "rg", "head", "tail", "find", "diff", "wc")
    ):
        return deny(f"only the infra agent may modify {ctx.playbook_dir}/")
    if name in BASIC_COMMANDS:
        return OK
    if ctx.role in ("developer", "qa") and (head in ctx.command_heads or name in ctx.command_heads):
        return OK
    return _not_allowed(ctx, name)


GIT_FORBIDDEN = frozenset(
    {"push", "tag", "remote", "config", "filter-branch", "update-ref", "gc", "worktree", "credential"}
)


def _check_find_exec(ctx: Context, tokens: list[str]) -> Verdict:
    """Commands started by find's -exec and similar options follow the same rules as any other command."""
    for index, token in enumerate(tokens):
        if token in FIND_EXEC_OPTIONS:
            verdict = _check_segment(ctx, tokens[index + 1 :])
            if not verdict.allowed:
                return verdict
    return OK


def git_subcommand(tokens: list[str]) -> tuple[str, str]:
    """(subcommand, first disallowed global option or '')."""
    for token in tokens[1:]:
        if not token.startswith("-"):
            return token, ""
        if token not in GIT_ALLOWED_GLOBAL_OPTIONS:
            return "", token
    return "", ""


def _check_git(tokens: list[str]) -> Verdict:
    sub, bad_option = git_subcommand(tokens)
    if bad_option:
        return deny(f"git global option {bad_option} is not allowed (only --no-pager)")
    if sub and not GIT_SUBCOMMAND_RE.match(sub):  # e.g. `push$x`, `pus?` or `push)`: the shell runs `push`
        return deny(f"`git {sub}`: write the git subcommand as a plain word")
    if sub in GIT_FORBIDDEN:
        return deny(f"git {sub} is reserved for the orchestrator or the human")
    if sub == "branch" and any(t in ("-D", "-d", "-m", "-M", "--delete", "--move") for t in tokens):
        return deny("branch deletion/renaming is reserved for the orchestrator")
    return OK


def _check_deployer(ctx: Context, tokens: list[str]) -> Verdict:
    name = PurePosixPath(tokens[0]).name
    if name in ("ls", "cat", "head", "tail", "grep", "date", "echo", "pwd", "wc"):
        return OK
    deploy_bin = load_layout().deploy_bin
    expected_prefix = ["sudo", "-n", "-u", ctx.deploy_os_user, deploy_bin]
    if tokens[:5] != expected_prefix:
        return deny(f"deployer may only run: sudo -n -u {ctx.deploy_os_user} {deploy_bin} <subcommand> ...")
    rest = tokens[5:]
    if not rest or rest[0] not in DEPLOY_SUBCOMMANDS:
        return deny(f"allowed subcommands: {', '.join(sorted(DEPLOY_SUBCOMMANDS))}")
    if not ctx.project_name or rest[1:2] != [ctx.project_name]:
        return deny(f"the argument after {rest[0]} must be this project's name ({ctx.project_name or 'unknown'})")
    if not all(SAFE_TOKEN.match(t) and not t.startswith("-") for t in rest[1:]):
        return deny("agentkit-deploy arguments must be plain project/environment/version tokens")
    return OK


# --- entry point ----------------------------------------------------------------------------------


def evaluate(ctx: Context, tool: str, tool_input: dict[str, Any]) -> Verdict:
    if tool == "Bash":
        return check_bash(ctx, str(tool_input.get("command", "")))
    if tool in WRITE_TOOLS:
        target = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
        return check_write(ctx, str(target)) if target else deny("missing file path")
    if tool in READ_TOOLS:
        target = tool_input.get("file_path", "")
        return check_read(ctx, str(target)) if target else OK
    if tool in ("Glob", "Grep"):
        target = tool_input.get("path", "")
        return check_read(ctx, str(target)) if target else OK
    return OK


def load_context(
    role: str, project: Path, worktree: Path, admin_prefix: str = "", project_name: str = ""
) -> Context:
    admin_prefix = admin_prefix.strip("/")
    if admin_prefix and (PurePosixPath(admin_prefix).is_absolute() or ".." in PurePosixPath(admin_prefix).parts):
        raise ValueError(f"invalid admin dir {admin_prefix!r}")
    profile = (project / admin_prefix if admin_prefix else project) / ".agents" / "profile.yaml"
    raw = yaml.safe_load(profile.read_text(encoding="utf-8")) or {}
    deploy = raw.get("deploy") or {}
    commands = ((raw.get("stack") or {}).get("commands")) or {}
    heads: set[str] = set()
    for command in commands.values():
        for tokens in split_segments(str(command)):
            if tokens:
                heads.update({tokens[0], PurePosixPath(tokens[0]).name})
    return Context(
        role=role,
        worktree=worktree.resolve(),
        project=project.resolve(),
        playbook_dir=str(deploy.get("playbook_dir", "deploy/ansible")).strip("/") if raw.get("deploy") else "",
        deploy_os_user=str(deploy.get("deploy_os_user", "deploy")),
        vault_password_file=str(deploy.get("vault_password_file", "")),
        command_heads=frozenset(h for h in heads if h and h != "TODO"),
        admin_prefix=admin_prefix,
        project_name=project_name,
    )


def main() -> int:
    role = os.environ.get("AGENTKIT_ROLE", "")
    if not role:
        return ALLOW
    try:
        event = json.load(sys.stdin)
        project = Path(os.environ["AGENTKIT_PROJECT"])
        worktree = Path(os.environ.get("AGENTKIT_WORKTREE") or event.get("cwd") or str(Path.cwd()))
        ctx = load_context(
            role.replace("-", "_"),
            project,
            worktree,
            os.environ.get("AGENTKIT_ADMIN_DIR", ""),
            os.environ.get("AGENTKIT_PROJECT_NAME", ""),
        )
        ctx = replace(ctx, cwds=(Path(event.get("cwd") or worktree),))
        verdict = evaluate(ctx, str(event.get("tool_name", "")), event.get("tool_input") or {})
    except Exception as exc:  # fail closed for agent runs
        print(f"agentkit-guard: policy error, blocking: {type(exc).__name__}: {exc}", file=sys.stderr)
        return BLOCK
    if verdict.allowed:
        return ALLOW
    print(f"agentkit-guard: blocked for role {role}: {verdict.reason}", file=sys.stderr)
    return BLOCK


if __name__ == "__main__":
    sys.exit(main())
