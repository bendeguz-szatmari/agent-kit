"""`agentkit-infra-check`: lint, syntax and policy checks for deployment code. Never touches real hosts
or real secrets: syntax checks use a dummy vault generated from secrets.schema.yml."""

from __future__ import annotations

import argparse
import re
import secrets as pysecrets
import shutil
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

from agentkit import EXIT_CONFIG, EXIT_FAILURE, EXIT_OK
from agentkit.procs import Runner, SubprocessRunner

DUMMY_MARKER = "# agentkit: dummy-test-playbook"
NON_PLAYBOOK_FILES = {"requirements.yml", "secrets.schema.yml", ".ansible-lint", "galaxy.yml"}
VAULT_VAR_RE = re.compile(r"\bvault_[A-Za-z0-9_]+\b")
PIPE_SHELL_RE = re.compile(r"\b(curl|wget)\b[^|;&]*\|\s*(sudo\s+(-\S+\s+)*)?(ba|z|da|k)?sh\b")
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
SHELL_MODULES = {
    "shell",
    "command",
    "raw",
    "ansible.builtin.shell",
    "ansible.builtin.command",
    "ansible.builtin.raw",
}
URL_MODULES = {"get_url", "uri", "ansible.builtin.get_url", "ansible.builtin.uri"}
# `uri` against the target's own loopback (health checks) reaches nothing outside the host.
LOOPBACK_URI_MODULES = {"uri", "ansible.builtin.uri"}
LINT_LOCATION_RE = re.compile(r"^(?P<file>[^\s:]+\.ya?ml):(?P<line>\d+)(?::\d+)?$")
LINT_RULE_RE = re.compile(r"^(?P<rule>[a-z][a-z0-9-]*(?:\[[a-z0-9-]+\])?): (?P<message>.+)$")
PLAINTEXT_SECRET_RES = (
    re.compile(
        r"(?i)^\s*[A-Za-z0-9_]*(password|passwd|secret|token|api_key)[A-Za-z0-9_]*\s*:\s*['\"]?(?!\{\{)(?!CHANGEME)[^\s'\"{][^\s'\"]{5,}"
    ),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bglpat-[0-9A-Za-z_-]{20,}\b"),
)
TIMEOUT_LINT = 900


@dataclass(frozen=True)
class Finding:
    rule: str
    file: str
    line: int
    message: str

    def render(self) -> str:
        return f"FAIL [{self.rule}] {self.file}:{self.line}: {self.message}"


# --- YAML with line numbers ---------------------------------------------------------------------------


class LineDict(dict[str, Any]):
    line: int = 0


class LineLoader(yaml.SafeLoader):
    pass


def _construct_mapping(loader: LineLoader, node: yaml.MappingNode) -> LineDict:
    mapping = LineDict({str(k): v for k, v in loader.construct_mapping(node, deep=True).items()})
    mapping.line = node.start_mark.line + 1
    return mapping


LineLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)
LineLoader.add_constructor("!vault", lambda loader, node: "<vault>")


def load_yaml(path: Path) -> Any:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=LineLoader)  # noqa: S506 - SafeLoader subclass


def walk(node: Any) -> Iterator[LineDict]:
    if isinstance(node, LineDict):
        yield node
        for value in node.values():
            yield from walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from walk(item)


def _line(node: Any) -> int:
    return node.line if isinstance(node, LineDict) else 0


def _text(value: Any) -> str:
    if isinstance(value, dict):
        return " ".join(_text(v) for v in value.values())
    if isinstance(value, list):
        return " ".join(_text(v) for v in value)
    return str(value)


# --- policy rules (one function per rule) -------------------------------------------------------------


def rule_check_mode(rel: str, node: LineDict) -> list[Finding]:
    if node.get("check_mode") is False:
        return [Finding("check-mode-false", rel, _line(node), "check_mode: false would run during --check")]
    return []


def rule_local_execution(rel: str, node: LineDict) -> list[Finding]:
    findings = []
    if str(node.get("delegate_to", "")).strip() in LOCAL_HOSTS:
        findings.append(
            Finding("local-execution", rel, _line(node), "delegate_to: localhost runs on the agent server")
        )
    if "local_action" in node or "ansible.builtin.local_action" in node:
        findings.append(Finding("local-execution", rel, _line(node), "local_action runs on the agent server"))
    if str(node.get("connection", "")).strip() == "local":
        findings.append(Finding("local-execution", rel, _line(node), "connection: local runs on the agent server"))
    hosts = node.get("hosts")
    if isinstance(hosts, str) and any(h.strip() in LOCAL_HOSTS for h in re.split(r"[,:]", hosts)):
        findings.append(Finding("local-execution", rel, _line(node), "hosts: localhost runs on the agent server"))
    return findings


def rule_pipe_to_shell(rel: str, node: LineDict) -> list[Finding]:
    return [
        Finding("pipe-to-shell", rel, _line(node), f"{module} pipes a download into a shell")
        for module in SHELL_MODULES & node.keys()
        if PIPE_SHELL_RE.search(_text(node[module]))
    ]


def rule_url_allowlist(rel: str, node: LineDict, allowlist: frozenset[str]) -> list[Finding]:
    findings = []
    for module in URL_MODULES & node.keys():
        args = node[module]
        url = str(args.get("url", "")) if isinstance(args, dict) else ""
        host = urlparse(url).hostname or ""
        if not url or "{{" in host:
            findings.append(
                Finding("url-allowlist", rel, _line(node), f"{module} url host must be a literal allowlisted host")
            )
        elif module in LOOPBACK_URI_MODULES and host in LOCAL_HOSTS:
            continue
        elif not any(host == allowed or host.endswith("." + allowed) for allowed in allowlist):
            findings.append(
                Finding(
                    "url-allowlist",
                    rel,
                    _line(node),
                    f"{module} host {host} is not in deploy.download_allowlist",
                )
            )
    return findings


def _is_task(node: LineDict) -> bool:
    return "name" in node or (
        any(k for k in node if "." in k or k in SHELL_MODULES | URL_MODULES) and "hosts" not in node
    )


def rule_vault_no_log(rel: str, node: LineDict, secret_names: frozenset[str]) -> list[Finding]:
    if not _is_task(node) or "hosts" in node or any(k in node for k in ("block", "tasks", "roles")):
        return []
    used = set(VAULT_VAR_RE.findall(_text({k: v for k, v in node.items() if k not in ("name", "when")})))
    used |= {name for name in secret_names if name in _text(node)}
    if used and node.get("no_log") is not True:
        return [Finding("vault-no-log", rel, _line(node), f"uses {sorted(used)[0]} without no_log: true")]
    return []


def rule_ignore_errors(rel: str, node: LineDict) -> list[Finding]:
    if node.get("ignore_errors") in (True, "true", "yes"):
        return [Finding("ignore-errors", rel, _line(node), "ignore_errors: true hides deploy failures")]
    return []


def rule_latest(rel: str, node: LineDict) -> list[Finding]:
    for value in node.values():
        if isinstance(value, dict) and str(value.get("state", "")) == "latest":
            return [Finding("package-latest", rel, _line(node), "state: latest makes deploys unpinned")]
    return []


def scan_plaintext_secrets(rel: str, text: str) -> list[Finding]:
    findings = []
    for number, line in enumerate(text.splitlines(), start=1):
        if line.lstrip().startswith("#"):
            continue
        for pattern in PLAINTEXT_SECRET_RES:
            if pattern.search(line):
                findings.append(
                    Finding("plaintext-secret", rel, number, "looks like a credential outside the vault")
                )
                break
    return findings


# --- driver -------------------------------------------------------------------------------------------


def is_vault_file(path: Path) -> bool:
    return path.name.startswith("vault.yml")


def is_dummy(text: str) -> bool:
    return text.lstrip().startswith(DUMMY_MARKER)


def yaml_files(root: Path) -> list[Path]:
    return sorted(
        p for p in root.rglob("*") if p.suffix in (".yml", ".yaml") and p.is_file() and ".git" not in p.parts
    )


def load_schema(root: Path) -> tuple[list[dict[str, Any]], list[Finding]]:
    path = root / "secrets.schema.yml"
    if not path.is_file():
        return [], [Finding("secrets-schema", "secrets.schema.yml", 0, "missing secrets.schema.yml")]
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    entries = data.get("secrets") or []
    bad = [e for e in entries if not isinstance(e, dict) or not str(e.get("name", "")).strip()]
    findings = [Finding("secrets-schema", "secrets.schema.yml", 0, "every entry needs a name") for _ in bad]
    if any("value" in e for e in entries if isinstance(e, dict)):
        findings.append(Finding("secrets-schema", "secrets.schema.yml", 0, "schema must not contain values"))
    return [e for e in entries if e not in bad], findings


def policy_findings(root: Path, allowlist: frozenset[str]) -> list[Finding]:
    schema, findings = load_schema(root)
    names = frozenset(str(e["name"]) for e in schema)
    used: set[str] = set()
    for path in sorted(p for p in root.rglob("*") if p.is_file() and ".git" not in p.parts):
        rel = path.relative_to(root).as_posix()
        if path.suffix not in (".yml", ".yaml", ".j2", ".cfg", ".ini", ".env", ".conf") or is_vault_file(path):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if rel == "secrets.schema.yml":
            continue
        used |= set(VAULT_VAR_RE.findall(text)) | {n for n in names if re.search(rf"\b{re.escape(n)}\b", text)}
        findings += scan_plaintext_secrets(rel, text)
        if path.suffix not in (".yml", ".yaml") or is_dummy(text):
            continue
        try:
            document = load_yaml(path)
        except yaml.YAMLError as exc:
            findings.append(Finding("yaml", rel, 0, f"invalid YAML: {exc}"))
            continue
        for node in walk(document):
            findings += (
                rule_check_mode(rel, node) + rule_local_execution(rel, node) + rule_pipe_to_shell(rel, node)
            )
            findings += rule_url_allowlist(rel, node, allowlist) + rule_vault_no_log(rel, node, names)
            findings += rule_ignore_errors(rel, node) + rule_latest(rel, node)
    findings += [
        Finding("secret-undeclared", "secrets.schema.yml", 0, f"{n} is used but not declared")
        for n in sorted(used - names)
    ]
    findings += [
        Finding("secret-unused", "secrets.schema.yml", 0, f"{n} is declared but never used")
        for n in sorted(names - used)
    ]
    return findings


def playbooks(root: Path) -> list[Path]:
    found = []
    for path in sorted(root.glob("*.yml")):
        if path.name in NON_PLAYBOOK_FILES:
            continue
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError:
            continue
        if (
            isinstance(data, list)
            and data
            and all(
                isinstance(p, dict)
                and ("hosts" in p or "import_playbook" in p or "ansible.builtin.import_playbook" in p)
                for p in data
            )
        ):
            found.append(path)
    return found


def make_dummy_vaults(runner: Runner, copy: Path, schema: list[dict[str, Any]], password_file: Path) -> list[str]:
    """Replace every vault file in the temp copy with an encrypted dummy built from the schema."""
    problems = []
    environments = sorted({env for e in schema for env in (e.get("environments") or [])}) or ["all"]
    for env in environments:
        target = copy / "group_vars" / env / "vault.yml"
        target.parent.mkdir(parents=True, exist_ok=True)
        values = {
            str(e["name"]): f"dummy-{pysecrets.token_hex(4)}"
            for e in schema
            if env in (e.get("environments") or [env])
        }
        target.write_text(yaml.safe_dump(values or {"vault_placeholder": "dummy"}), encoding="utf-8")
        result = runner.run(
            ["ansible-vault", "encrypt", "--vault-password-file", str(password_file), str(target)],
            timeout=120,
        )
        if not result.ok:
            problems.append(f"dummy vault for {env}: {result.output[-300:]}")
    return problems


def syntax_findings(
    runner: Runner, root: Path, schema: list[dict[str, Any]], collections: Path | None = None
) -> list[Finding]:
    findings: list[Finding] = []
    with tempfile.TemporaryDirectory(prefix="agentkit-infracheck-") as tmp:
        copy = Path(tmp) / "tree"
        shutil.copytree(root, copy, ignore=shutil.ignore_patterns(".git", "vault.yml"))
        password_file = Path(tmp) / "dummy-vault-pass"
        password_file.write_text(pysecrets.token_hex(16), encoding="utf-8")
        password_file.chmod(0o600)
        for problem in make_dummy_vaults(runner, copy, schema, password_file):
            findings.append(Finding("dummy-vault", "group_vars", 0, problem))
        inventories = sorted((copy / "inventories").glob("*.yml")) if (copy / "inventories").is_dir() else []
        if not inventories:
            findings.append(Finding("syntax", "inventories", 0, "no inventories/*.yml found"))
        env = {
            "ANSIBLE_VAULT_PASSWORD_FILE": str(password_file),
            "ANSIBLE_CONFIG": str(copy / "ansible.cfg"),
            "ANSIBLE_NOCOLOR": "1",
            **_collections_env(collections),
        }
        for playbook in playbooks(copy):
            if is_dummy(playbook.read_text(encoding="utf-8")):
                continue
            for inventory in inventories:
                result = runner.run(
                    ["ansible-playbook", "-i", str(inventory), "--syntax-check", str(playbook)],
                    cwd=copy,
                    env=env,
                    timeout=300,
                )
                if not result.ok:
                    detail = result.output.replace(str(copy) + "/", "")[-600:]
                    findings.append(Finding("syntax", playbook.name, 0, f"with {inventory.name}: {detail}"))
    return findings


def _collections_env(collections: Path | None) -> dict[str, str]:
    return {"ANSIBLE_COLLECTIONS_PATH": str(collections)} if collections is not None else {}


def parse_lint_output(output: str) -> list[Finding]:
    """ansible-lint prints `rule: message` followed by `file:line[:col]`; pair them up."""
    findings = []
    pending = ""
    for raw in output.splitlines():
        line = raw.strip()
        if rule := LINT_RULE_RE.match(line):
            pending = f"{rule['rule']}: {rule['message']}"
        elif (location := LINT_LOCATION_RE.match(line)) and pending:
            findings.append(Finding("ansible-lint", location["file"], int(location["line"]), pending))
            pending = ""
    return findings


def lint_findings(runner: Runner, root: Path, collections: Path | None = None) -> list[Finding]:
    if shutil.which("ansible-lint") is None:
        return [Finding("ansible-lint", ".", 0, "ansible-lint is not installed")]
    result = runner.run(
        [
            "ansible-lint",
            "--profile",
            "production",
            "--enable-list",
            "no-log-password",
            "--nocolor",
            "-q",
            "--offline",
        ],
        cwd=root,
        env=_collections_env(collections),
        timeout=TIMEOUT_LINT,
    )
    if result.ok:
        return []
    return parse_lint_output(result.output)[:50] or [Finding("ansible-lint", ".", 0, result.output[-800:])]


def galaxy_findings(runner: Runner, root: Path, target: Path) -> list[Finding]:
    requirements = root / "requirements.yml"
    if not requirements.is_file():
        return []
    data = yaml.safe_load(requirements.read_text(encoding="utf-8")) or {}
    findings = [
        Finding("galaxy", "requirements.yml", 0, f"collection {c.get('name')} must pin an exact version")
        for c in data.get("collections", [])
        if not isinstance(c, dict) or not re.fullmatch(r"=?=?\d+\.\d+\.\d+", str(c.get("version", "")).strip())
    ]
    if data.get("roles"):
        findings.append(Finding("galaxy", "requirements.yml", 0, "use collections only; vendor roles into roles/"))
    if findings:
        return findings
    result = runner.run(
        ["ansible-galaxy", "collection", "install", "-r", str(requirements), "-p", str(target)], timeout=900
    )
    return [] if result.ok else [Finding("galaxy", "requirements.yml", 0, result.output[-500:])]


def run_checks(runner: Runner, root: Path, allowlist: frozenset[str], skip_lint: bool = False) -> list[Finding]:
    if not root.is_dir():
        return [Finding("layout", str(root), 0, "playbook directory not found")]
    schema, _ = load_schema(root)
    with tempfile.TemporaryDirectory(prefix="agentkit-collections-") as collections:
        installed = Path(collections)
        findings = galaxy_findings(runner, root, installed)
        findings += policy_findings(root, allowlist)
        findings += syntax_findings(runner, root, schema, installed)
        if not skip_lint:
            findings += lint_findings(runner, root, installed)
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agentkit-infra-check", description=__doc__)
    parser.add_argument("--dir", type=Path, default=None, help="playbook_dir (default: from the profile)")
    parser.add_argument("--allow-host", action="append", default=[], help="extra allowlisted download host")
    parser.add_argument("--skip-lint", action="store_true", help="skip ansible-lint (tests only)")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    root, allow = _resolve_target(args.dir)
    if root is None:
        print("agentkit-infra-check: cannot determine playbook_dir; pass --dir", file=sys.stderr)
        return EXIT_CONFIG
    if args.dry_run:
        print(f"dry-run: would check {root}")
        return EXIT_OK
    findings = run_checks(SubprocessRunner(), root, frozenset(allow) | frozenset(args.allow_host), args.skip_lint)
    if findings:
        print(f"agentkit-infra-check: {len(findings)} problem(s) in {root}")
        for finding in findings:
            print(finding.render())
        return EXIT_FAILURE
    print(f"agentkit-infra-check: OK ({root})")
    print(f"WARNING: container idempotency run skipped: {idempotency_skip_reason()}")
    return EXIT_OK


def idempotency_skip_reason() -> str:
    """Spec §7g step 6 is optional. The reference provision.yml manages systemd units, ufw and PostgreSQL,
    which a plain `docker run` container cannot host, so the run is not attempted yet."""
    if shutil.which("docker") is None:
        return "docker is not available"
    return "not implemented (needs a systemd-enabled image of deploy.targets.os)"


def _resolve_target(directory: Path | None) -> tuple[Path | None, list[str]]:
    from agentkit.paths import find_project_root

    project = find_project_root()
    allow: list[str] = []
    profile_file = project / ".agents" / "profile.yaml"
    playbook_dir = None
    if profile_file.is_file():
        raw = yaml.safe_load(profile_file.read_text(encoding="utf-8")) or {}
        deploy = raw.get("deploy") or {}
        allow = [str(h) for h in deploy.get("download_allowlist") or []]
        playbook_dir = deploy.get("playbook_dir")
    if directory is not None:
        return directory.resolve(), allow
    return ((project / str(playbook_dir)).resolve() if playbook_dir else None), allow


if __name__ == "__main__":
    sys.exit(main())
