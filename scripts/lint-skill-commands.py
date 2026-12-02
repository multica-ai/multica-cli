#!/usr/bin/env python3
"""Check the documented `multica` commands against the installed CLI.

This skill is only useful while it matches the CLI it describes. Two checks run:

  validity  every command path and flag written in the docs must exist in
            `multica <path> --help`. Catches renamed or removed surface.
  coverage  every top-level namespace and every `multica issue` subcommand must
            be mentioned somewhere in SKILL.md. Catches surface that shipped
            after the docs were last touched — the failure mode that actually
            happened, where the skill silently lost half the issue namespace.

Deliberate omissions go in UNDOCUMENTED_OK below, with a reason.

Usage:
  scripts/lint-skill-commands.py [--verbose]

Requires the `multica` CLI on PATH. Only `--help` is invoked, so no login,
network, or workspace is needed.
"""

from __future__ import annotations

import argparse
import re
import shlex
import shutil
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# The oldest CLI every documented command works on. Raising this is a real
# compatibility decision — the docs tell users to upgrade to it, so CI lints
# against this version as well as the newest one. `--no-start` is what pins it
# to 0.4.26; it does not exist in 0.4.25.
MIN_CLI_VERSION = "0.4.26"

# Files that must state the minimum, so a reader learns it wherever they land.
# Every file here is something a user can install *on its own* — the Cursor rule
# is copied standalone into other projects, so it needs the boundary as much as
# SKILL.md does.
VERSION_DECLARED_IN = [
    "skills/multica-cli/SKILL.md",
    "README.md",
    "README.zh.md",
    "CURSOR.md",
    ".cursor/rules/multica-cli.mdc",
]

# Files scanned for command examples. SKILL.md is the contract; the others are
# docs that get copy-pasted just as often, so they rot the same way.
DOC_FILES = [
    "skills/multica-cli/SKILL.md",
    "EXAMPLES.md",
    "README.md",
    "README.zh.md",
    "CURSOR.md",
    ".cursor/rules/multica-cli.mdc",
]

# The file that must actually teach the surface. Coverage is measured here only.
COVERAGE_FILE = "skills/multica-cli/SKILL.md"

# Surface intentionally left out of SKILL.md, with the reason it is not a gap.
UNDOCUMENTED_OK = {
    "daemon": "runtime host concern, not an agent operation",
    "update": "CLI self-update, belongs in install docs",
    "issue reorder": "board cosmetics; no agent workflow needs it",
}

# Placeholder / shell noise that is never a real token.
PLACEHOLDER = re.compile(r"^<.*>$|^\.{3}$|^N$")
BARE_WORD = re.compile(r"^[a-z][a-z0-9-]*$")
# A flag as *declared* by cobra: line starts with optional short form, then long,
# then an optional value type, then the description.
HELP_FLAG_LINE = re.compile(r"^\s+(?:(-[A-Za-z]),\s+)?(--[a-z0-9-]+)(.*)$")
# Subcommand as declared in a cobra COMMANDS block: "  name:  description".
HELP_SUBCOMMAND = re.compile(r"^\s{2,}([a-z][a-z0-9-]*):\s")

FENCED = re.compile(r"^```(bash-latest|\w*)\s*$")
INLINE_CODE = re.compile(r"`([^`\n]+)`")


class CliMissing(Exception):
    pass


def usage_path(help_text: str) -> str | None:
    """The command path cobra reports in its USAGE line, e.g. `issue get`."""
    lines = help_text.splitlines()
    for i, line in enumerate(lines):
        if line.strip() == "USAGE":
            for candidate in lines[i + 1 :]:
                tokens = candidate.split()
                if tokens and tokens[0] == "multica":
                    words = []
                    for tok in tokens[1:]:
                        if BARE_WORD.match(tok):
                            words.append(tok)
                        else:
                            break
                    return " ".join(words)
            break
    return None


@lru_cache(maxsize=None)
def cli_help(path: str) -> str | None:
    """Return `multica <path> --help` output, or None if the path is unknown.

    Exit status is not enough: given an unknown subcommand plus `--help`, cobra
    prints the *parent's* help and exits 0, so `issue frobnicate` looks valid.
    Confirm the help we got back actually describes the path we asked for.
    """
    argv = ["multica", *shlex.split(path), "--help"] if path else ["multica", "--help"]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    except FileNotFoundError as exc:  # pragma: no cover - guarded by main()
        raise CliMissing from exc
    out = proc.stdout + proc.stderr
    if proc.returncode != 0 or "unknown command" in out:
        return None
    if usage_path(out) != path:
        return None
    return out


def declared_flags(help_text: str) -> set[str]:
    """Flags cobra declares in this command's help, ignoring prose mentions."""
    return set(declared_flag_specs(help_text))


def declared_flag_specs(help_text: str) -> dict[str, bool]:
    """Map each declared flag to whether it consumes a following value.

    Cobra prints the value type between the flag and the description, separated
    from the description by a run of spaces:

        --debug                 Print full error details      -> boolean
        --profile string        Configuration profile name    -> takes a value

    Boolean flags matter for parsing: `--debug frobnicate` does not make
    `frobnicate` a flag value, it makes it a command that has to exist.
    """
    specs: dict[str, bool] = {}
    for line in help_text.splitlines():
        m = HELP_FLAG_LINE.match(line)
        if not m:
            continue
        short, long_flag, rest = m.groups()
        # A single space then a type, then the gap before the description.
        takes_value = bool(re.match(r"^ (\S.*?)\s{2,}", rest))
        specs[long_flag] = takes_value
        if short:
            specs[short] = takes_value
    return specs


def declared_subcommands(help_text: str) -> set[str]:
    in_commands = False
    found: set[str] = set()
    for line in help_text.splitlines():
        stripped = line.strip()
        if stripped.endswith("COMMANDS") and stripped.isupper():
            in_commands = True
            continue
        if in_commands:
            if stripped and stripped.isupper() and stripped.endswith(("FLAGS", "EXAMPLES", "VARIABLES", "MORE")):
                in_commands = False
                continue
            m = HELP_SUBCOMMAND.match(line)
            if m:
                found.add(m.group(1))
    return found


def extract_command_lines(text: str, *, include_latest: bool = True) -> list[tuple[int, str]]:
    """Pull `multica ...` invocations out of fenced shell blocks and inline code."""
    lines = text.splitlines()
    out: list[tuple[int, str]] = []
    fence_lang: str | None = None

    for idx, raw in enumerate(lines, start=1):
        fence = FENCED.match(raw)
        if fence:
            fence_lang = None if fence_lang is not None else (fence.group(1) or "")
            continue

        if fence_lang is not None:
            if fence_lang in ("bash", "sh", "shell", "") or (include_latest and fence_lang == "bash-latest"):
                candidate = raw.strip()
                if candidate.startswith("multica "):
                    out.append((idx, candidate))
            continue

        for span in INLINE_CODE.findall(raw):
            span = span.strip()
            if span.startswith("multica "):
                out.append((idx, span))

    return out


def normalize(line: str) -> list[str]:
    """Tokenize a documented invocation, dropping doc-syntax noise."""
    line = line.split(" #", 1)[0].strip()
    # `[--flag <v>]` optional markers and `a | b` alternation are doc syntax.
    line = line.replace("[", " ").replace("]", " ").replace("|", " ")
    try:
        return shlex.split(line)
    except ValueError:
        return line.split()


def flag_name(token: str) -> str:
    """`--profile=dev` and `--profile dev` name the same flag."""
    return token.split("=", 1)[0]


def stray_words(tokens: list[str], flag_specs: dict[str, bool]) -> list[str]:
    """Bare words in an invocation that named no command — i.e. a typo'd command.

    Flag *values* are not stray: in `multica --profile dev`, `dev` belongs to
    `--profile`. But only flags that actually take a value swallow the next
    token — assuming they all do lets `multica --debug frobnicate` hide a bad
    command behind a boolean flag.
    """
    stray: list[str] = []
    skip_value = False
    for tok in tokens[1:]:
        if skip_value and not tok.startswith("-"):
            skip_value = False
            continue
        skip_value = False
        if tok.startswith("-"):
            # Long flags may carry their value inline (`--profile=dev`), and
            # boolean flags never consume the following token at all. An
            # unrecognised flag is reported separately; treat it as boolean so
            # a following bad command is still surfaced.
            if "=" not in tok:
                skip_value = flag_specs.get(flag_name(tok), False)
            continue
        if BARE_WORD.match(tok) and not PLACEHOLDER.match(tok):
            stray.append(tok)
    return stray


def resolve_path(tokens: list[str], top_level: set[str]) -> tuple[str, list[str], str | None] | None:
    """Split tokens into a valid command path, its flags, and a bad subcommand.

    Global flags may precede the command, so scan for the first token that names
    a top-level command. Then take the longest run of bare words that `--help`
    still accepts, so a positional value that happens to look like a word (e.g.
    `config set key`) is not mistaken for a subcommand.

    Walking back that way would also swallow a typo — `issue frobnicate` would
    quietly resolve to `issue`. So when the resolved path is a command *group*,
    the word that follows it had to be one of its subcommands; report it if not.
    """
    start = next((i for i, t in enumerate(tokens) if t in top_level), None)
    if start is None:
        return None

    words: list[str] = []
    for tok in tokens[start:]:
        if BARE_WORD.match(tok) and not PLACEHOLDER.match(tok):
            words.append(tok)
        else:
            break

    while words:
        path = " ".join(words)
        help_text = cli_help(path)
        if help_text is not None:
            flags = [t for t in tokens if t.startswith("-")]
            subs = declared_subcommands(help_text)
            leftover = tokens[start + len(words) :]
            bad_sub = None
            if subs and leftover and BARE_WORD.match(leftover[0]) and leftover[0] not in subs:
                bad_sub = leftover[0]
            return path, flags, bad_sub
        words.pop()
    return None


def check_validity(verbose: bool, *, include_latest: bool = True) -> list[str]:
    root_help = cli_help("")
    assert root_help is not None
    top_level = declared_subcommands(root_help)
    global_flag_specs = declared_flag_specs(root_help)
    global_flags = set(global_flag_specs)

    errors: list[str] = []
    checked = 0

    for rel in DOC_FILES:
        path = REPO_ROOT / rel
        if not path.exists():
            errors.append(f"{rel}: listed in DOC_FILES but missing from the repo")
            continue

        commands = extract_command_lines(path.read_text(encoding="utf-8"), include_latest=include_latest)
        for lineno, line in commands:
            tokens = normalize(line)
            if not tokens or tokens[0] != "multica":
                continue

            resolved = resolve_path(tokens, top_level)
            if resolved is None:
                # Either a root-level invocation such as `multica --version`, or a
                # top-level command that does not exist. Those must not be conflated:
                # treating everything unresolved as root-level silently accepts
                # `multica frobnicate`, which is the whole point of this check.
                stray = stray_words(tokens, global_flag_specs)
                if stray:
                    errors.append(
                        f"{rel}:{lineno}: `multica` has no command `{stray[0]}`\n"
                        f"    in: {line}"
                    )
                bad = [f for f in tokens if f.startswith("-") and flag_name(f) not in global_flags]
                if bad:
                    errors.append(f"{rel}:{lineno}: unknown global flag(s) {bad} in: {line}")
                checked += 1
                continue

            cmd_path, flags, bad_sub = resolved
            help_text = cli_help(cmd_path)
            assert help_text is not None
            allowed = declared_flags(help_text) | global_flags
            checked += 1

            if bad_sub is not None:
                errors.append(
                    f"{rel}:{lineno}: `multica {cmd_path}` has no subcommand `{bad_sub}`\n"
                    f"    in: {line}"
                )

            unknown = [f for f in flags if flag_name(f) not in allowed]
            if unknown:
                errors.append(
                    f"{rel}:{lineno}: `multica {cmd_path}` does not accept {', '.join(unknown)}\n"
                    f"    in: {line}"
                )
            elif verbose:
                print(f"  ok  {rel}:{lineno}  multica {cmd_path}")

    if verbose:
        print(f"\nvalidity: {checked} documented invocations resolved")
    return errors


def check_coverage(verbose: bool) -> list[str]:
    skill = (REPO_ROOT / COVERAGE_FILE).read_text(encoding="utf-8")
    root_help = cli_help("")
    assert root_help is not None

    errors: list[str] = []
    expected: list[str] = sorted(declared_subcommands(root_help))
    for sub in sorted(declared_subcommands(cli_help("issue") or "")):
        expected.append(f"issue {sub}")

    for name in expected:
        if name in UNDOCUMENTED_OK:
            continue
        # Always match on the full invocation: a bare namespace name like
        # "label" or "chat" would otherwise be satisfied by ordinary prose.
        needle = f"multica {name}"
        if needle not in skill:
            errors.append(
                f"{COVERAGE_FILE}: `multica {name}` exists in the CLI but is never mentioned.\n"
                f"    Document it, or add it to UNDOCUMENTED_OK in {Path(__file__).name} with a reason."
            )
        elif verbose:
            print(f"  ok  covered: multica {name}")

    stale = [k for k in UNDOCUMENTED_OK if k not in expected]
    for name in stale:
        errors.append(f"UNDOCUMENTED_OK lists `{name}`, which is no longer a CLI command — drop the entry.")

    if verbose:
        print(f"\ncoverage: {len(expected)} commands required, {len(UNDOCUMENTED_OK)} deliberately skipped")
    return errors


def check_declared_version(verbose: bool) -> list[str]:
    """The docs must name the minimum CLI version, and name the same one."""
    errors: list[str] = []
    for rel in VERSION_DECLARED_IN:
        path = REPO_ROOT / rel
        if not path.exists():
            errors.append(f"{rel}: listed in VERSION_DECLARED_IN but missing from the repo")
            continue
        if MIN_CLI_VERSION not in path.read_text(encoding="utf-8"):
            errors.append(
                f"{rel}: does not state the minimum CLI version ({MIN_CLI_VERSION}).\n"
                f"    Every documented command must work on that version, and the reader has to be told."
            )
        elif verbose:
            print(f"  ok  {rel} declares {MIN_CLI_VERSION}")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--verbose", action="store_true", help="print every command as it is checked")
    parser.add_argument(
        "--validity-only",
        action="store_true",
        help=(
            "skip coverage and bash-latest examples. Use when linting against the declared minimum "
            "CLI: 'is everything documented?' is a question about the newest CLI, and "
            "an exemption for a command that version predates is not a stale exemption."
        ),
    )
    args = parser.parse_args()

    if shutil.which("multica") is None:
        print(
            "error: the `multica` CLI is not on PATH.\n"
            "This lint compares the docs against the real CLI, so it needs the binary:\n"
            "  brew install multica-ai/tap/multica\n"
            "  # or: curl -fsSL https://raw.githubusercontent.com/multica-ai/multica/main/scripts/install.sh | bash",
            file=sys.stderr,
        )
        return 2

    try:
        version = subprocess.run(["multica", "version"], capture_output=True, text=True, timeout=30).stdout.strip()
        print(f"Linting docs against: {version.splitlines()[0] if version else 'multica (unknown version)'}")
        print(f"Declared minimum:     v{MIN_CLI_VERSION}\n")
        errors = check_declared_version(args.verbose) + check_validity(
            args.verbose, include_latest=not args.validity_only
        )
        if args.validity_only:
            print("\n(coverage check skipped: --validity-only)")
        else:
            errors += check_coverage(args.verbose)
    except CliMissing:
        print("error: `multica` disappeared from PATH mid-run", file=sys.stderr)
        return 2

    if errors:
        print(f"\n{len(errors)} problem(s) found:\n", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        print(
            "\nThe docs have drifted from the CLI. Update them, or record the omission "
            "in UNDOCUMENTED_OK.",
            file=sys.stderr,
        )
        return 1

    print("OK — documented commands match the installed CLI.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
