"""Backward-compatibility check of a SQLite pack against shipped app versions.

Apps keep running for months after a converter change, so every new pack must
still work for the client versions in the stores. This script answers that
question mechanically instead of by reading old app code each time.

Two subcommands:

  extract   Reads the SQL a client version runs from its git tag (Swift,
            Objective-C, Java, Kotlin, Go string literals) and writes a
            contract file <client>.json into the contracts directory. Run it
            whenever an app version ships (see the gtfs-sqlite-runtime skill,
            references/client-compat.md).

  check     Compares a candidate pack with the current production pack
            (baseline) for every contract:
              * schema_version accepted by the client's version check
              * every baseline table and column still exists, with its type
              * every contract statement that compiles against the baseline
                still compiles against the candidate (EXPLAIN, nothing runs),
                and SELECTs still return the same column names (new ones may
                be added)
              * value formats of text columns (e.g. "5:30:00" vs "05:30:00")
                did not drift; old clients compare times and dates as text
            Errors exit 1; format drift is a warning unless --strict.

Contracts contain SQL from private app repositories, and this repository is
public, so they live in the private gorkemg/bustrack-ops repository
(compat/gtfs-client-contracts/). The script looks for them in
$BUSTRACK_CLIENT_CONTRACTS, else in ../bustrack-ops/compat/gtfs-client-contracts
next to this checkout. Never commit contract files here.

Statements that do not compile against the baseline either are dynamic SQL the
extractor cannot resolve; they are reported as unresolved, not as failures.
"""

from __future__ import annotations

import argparse
import os
import json
import re
import sqlite3
import subprocess
import sys
import tempfile
import zipfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CONTRACTS_DIR = Path(os.environ.get("BUSTRACK_CLIENT_CONTRACTS")
                     or REPO_ROOT.parent / "bustrack-ops" / "compat" / "gtfs-client-contracts")
SOURCE_SUFFIXES = (".swift", ".m", ".java", ".kt", ".go")
SKIP_PATH = re.compile(r"(^|/)(tests?|androidTest|testdata|.*Tests?|.*UITests)(/|$)|_test\.go$", re.IGNORECASE)
SQL_START = re.compile(r"^\s*\(?\s*(SELECT|WITH|PRAGMA|CREATE|INSERT|UPDATE|DELETE|REPLACE)\b")  # clients write SQL keywords upper case
SQL_HINT = re.compile(r"\b(FROM|INTO|TABLE|INDEX|SET|table_info|index_list)\b", re.IGNORECASE)
FORMAT_SPEC = re.compile(r"%(?:\d+\$)?[-+ #0]*\d*(?:\.\d+)?(?:hh|h|ll|l|q|z|t|j)?[@dDiuUxXoOfFeEgGcCsSpaA]")
FORMAT_SAMPLE_ROWS = 20000
FORMAT_DRIFT_SHARE = 0.01

# --- extraction -----------------------------------------------------------------

_LITERAL = re.compile(
    r'"""(?P<triple>.*?)"""'                  # Swift / Kotlin multi-line
    r'|`(?P<raw>[^`]*)`'                      # Go raw string
    r'|@?"(?P<plain>(?:[^"\\\n]|\\.)*)"',     # C, ObjC, Java, Kotlin, Swift, Go
    re.DOTALL,
)
_CONCAT_GAP = re.compile(r"^\s*\+\s*(?:(?P<expr>[^;{}\n\"]{1,120}?)\s*\+\s*)?$")


_VALUE_CONTEXT = re.compile(r"(?:[(=,<>'+*/-]|\b(?:IN|LIKE|IS|BY|LIMIT|OFFSET|FROM|JOIN|SELECT|WHERE|AND|OR|NOT|THEN|ELSE|WHEN))\s*$",
                            re.IGNORECASE)


def placeholder(before: str) -> str:
    """Stand-in for an interpolated expression: a value where SQL expects one,
    nothing where code splices in a whole clause (e.g. an optional predicate)."""
    return "1" if _VALUE_CONTEXT.search(before) else ""


def _substitute(pattern: re.Pattern[str], text: str) -> str:
    out, last = [], 0
    for match in pattern.finditer(text):
        out.append(text[last:match.start()])
        out.append(placeholder("".join(out)))
        last = match.end()
    out.append(text[last:])
    return "".join(out)


_SWIFT_INTERPOLATION = re.compile(r"\\\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)")
_KOTLIN_TEMPLATE = re.compile(r"\$\{[^}]*\}|\$[A-Za-z_][A-Za-z0-9_]*")


def _unescape(text: str) -> str:
    text = _substitute(_SWIFT_INTERPOLATION, text)
    text = _substitute(_KOTLIN_TEMPLATE, text)
    text = text.replace('\\"', '"').replace("\\n", " ").replace("\\t", " ")
    return _substitute(FORMAT_SPEC, text)


def extract_sql(source: str) -> list[tuple[int, str]]:
    """SQL statements in one source file as (line, sql).

    Adjacent literals and Java/Kotlin `"a" + expr + "b"` chains are joined,
    with a placeholder for the expression, so most dynamic SQL compiles.
    """
    literals = [(m.start(), m.end(), _unescape(m.group("triple") or m.group("raw") or m.group("plain") or ""))
                for m in _LITERAL.finditer(source)]
    statements: list[tuple[int, str]] = []
    index = 0
    while index < len(literals):
        start, end, text = literals[index]
        parts = [text]
        while index + 1 < len(literals):
            gap = source[end:literals[index + 1][0]]
            if gap.strip() == "" and source[literals[index + 1][0]] in "@\"":  # ObjC/C adjacent literals
                parts.append(literals[index + 1][2])
            else:
                match = _CONCAT_GAP.match(gap)
                if not match:
                    break
                gap_value = f" {placeholder(''.join(parts))} " if match.group("expr") else ""
                parts.append(gap_value + literals[index + 1][2])
            index += 1
            end = literals[index][1]
        sql = " ".join("".join(parts).split())
        sql = re.sub(r"\bIN\s+\?", "IN (?)", sql, flags=re.IGNORECASE)  # gorm expands slices
        line_start = source.rfind("\n", 0, start) + 1
        if "//" in source[line_start:start] or source[line_start:start].lstrip().startswith("*"):
            index += 1
            continue  # commented-out code
        if SQL_START.match(sql) and (SQL_HINT.search(sql) or sql.upper().startswith("PRAGMA")):
            statements.append((source.count("\n", 0, start) + 1, sql))
        index += 1
    return statements


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


def extract_contract(repo: Path, ref: str, client: str, accepted_majors: list[str], note: str = "",
                     include: str = "") -> dict:
    commit = git(repo, "rev-parse", f"{ref}^{{commit}}").strip()
    statements, seen = [], set()
    for path in git(repo, "ls-tree", "-r", "--name-only", commit).splitlines():
        if not path.endswith(SOURCE_SUFFIXES) or SKIP_PATH.search(path):
            continue
        if include and not re.search(include, path):
            continue
        source = git(repo, "show", f"{commit}:{path}")
        for line, sql in extract_sql(source):
            if sql not in seen:
                seen.add(sql)
                statements.append({"source": f"{path}:{line}", "sql": sql})
    return {
        "client": client,
        "ref": ref,
        "commit": commit,
        "extracted_at": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "note": note,
        "include": include,
        "schema_check": {"accepted_majors": accepted_majors},
        "statements": statements,
    }


# --- checks -----------------------------------------------------------------------

def schema_version(connection: sqlite3.Connection) -> str:
    row = connection.execute("SELECT value FROM app_metadata WHERE key = 'schema_version'").fetchone()
    return str(row[0]) if row else ""


def accepts(contract: dict, version: str) -> bool:
    check = contract.get("schema_check", {})
    if "accepted_versions" in check:
        return version in check["accepted_versions"]
    return version.split(".")[0] in check.get("accepted_majors", ["1"])


def table_columns(connection: sqlite3.Connection) -> dict[str, dict[str, str]]:
    tables = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    return {table: {row[1]: (row[2] or "").upper() for row in connection.execute(f'PRAGMA table_info("{table}")')}
            for table in tables}


def compiles(connection: sqlite3.Connection, sql: str) -> str | None:
    """None if the statement compiles, else the error. Nothing is executed."""
    try:
        connection.execute("EXPLAIN " + sql, _dummy_parameters(sql)).fetchone()
        return None
    except (sqlite3.Error, ValueError) as error:
        return str(error)


def _dummy_parameters(sql: str):
    named = re.findall(r"[:@$]([A-Za-z_][A-Za-z0-9_]*)", re.sub(r"'[^']*'", "", sql))
    if named:
        return {name: None for name in named}
    return [None] * len(re.findall(r"\?\d*", re.sub(r"'[^']*'", "", sql)))


def result_columns(connection: sqlite3.Connection, sql: str) -> list[str] | None:
    if not re.match(r"^\s*(SELECT|WITH)\b", sql, re.IGNORECASE):
        return None
    try:
        cursor = connection.execute(f"SELECT * FROM ({sql.rstrip().rstrip(';')}) LIMIT 0", _dummy_parameters(sql))
        return [item[0] for item in cursor.description or []]
    except (sqlite3.Error, ValueError):
        return None


def value_shape(value) -> str:
    """Digits become 9 and letters A, so "5:30:00" and "05:30:00" differ."""
    return re.sub(r"[A-Za-z]", "A", re.sub(r"\d", "9", str(value)))[:24]


def format_profile(connection: sqlite3.Connection, table: str, column: str) -> Counter:
    shapes = Counter()
    for (value,) in connection.execute(
        f'SELECT "{column}" FROM "{table}" WHERE typeof("{column}") = \'text\' LIMIT {FORMAT_SAMPLE_ROWS}'
    ):
        shapes[value_shape(value)] += 1
    return shapes


FORMAT_COLUMNS = re.compile(r"(_time|_date|^date|_secs|_type|_id)$")


def check(baseline_path: Path, candidate_path: Path, contracts: list[dict], verbose: bool = False) -> dict:
    baseline = sqlite3.connect(f"{baseline_path.resolve().as_uri()}?mode=ro", uri=True)
    candidate = sqlite3.connect(f"{candidate_path.resolve().as_uri()}?mode=ro", uri=True)
    errors, warnings, info = [], [], []

    version = schema_version(candidate)
    for contract in contracts:
        if not accepts(contract, version):
            errors.append(f"{contract['client']}: rejects schema_version {version!r}")

    old_tables, new_tables = table_columns(baseline), table_columns(candidate)
    for table, columns in old_tables.items():
        if table not in new_tables:
            errors.append(f"table {table} removed")
            continue
        for column, kind in columns.items():
            if column not in new_tables[table]:
                errors.append(f"column {table}.{column} removed")
            elif new_tables[table][column] != kind:
                errors.append(f"column {table}.{column} type {kind or 'none'} -> {new_tables[table][column] or 'none'}")
        for column in columns:
            if column in new_tables[table] and FORMAT_COLUMNS.search(column):
                old, new = format_profile(baseline, table, column), format_profile(candidate, table, column)
                total = sum(new.values())
                drift = {shape: count for shape, count in new.items() if shape not in old and total and count / total >= FORMAT_DRIFT_SHARE}
                if drift:
                    top = ", ".join(f"{shape!r} {count / total:.0%}" for shape, count in sorted(drift.items(), key=lambda item: -item[1])[:3])
                    was = ", ".join(repr(shape) for shape, _ in old.most_common(3))
                    warnings.append(f"format drift {table}.{column}: new {top}; baseline {was}")
    added = sorted(set(new_tables) - set(old_tables))
    if added:
        info.append(f"tables added: {', '.join(added)}")

    for contract in contracts:
        unresolved = compiled = 0
        for statement in contract["statements"]:
            sql = statement["sql"]
            problem = compiles(baseline, sql)
            if problem is not None:
                unresolved += 1
                if verbose:
                    info.append(f"  unresolved {contract['client']} {statement['source']}: {problem} :: {sql[:120]}")
                continue
            compiled += 1
            failure = compiles(candidate, sql)
            if failure is not None:
                errors.append(f"{contract['client']} {statement['source']}: {failure} :: {sql[:160]}")
                continue
            old_columns, new_columns = result_columns(baseline, sql), result_columns(candidate, sql)
            if old_columns is not None and new_columns is not None and not set(old_columns) <= set(new_columns):
                missing = sorted(set(old_columns) - set(new_columns))
                errors.append(f"{contract['client']} {statement['source']}: result columns lost {missing}")
        info.append(f"{contract['client']} ({contract['ref']}): {compiled} statements replayed, {unresolved} unresolved")

    return {"schema_version": version, "errors": errors, "warnings": warnings, "info": info}


def open_pack(path: Path, scratch: Path) -> Path:
    """Accept a .sqlite file or a release .sqlite.zip (first .sqlite member)."""
    if not zipfile.is_zipfile(path):
        return path
    with zipfile.ZipFile(path) as archive:
        member = next(name for name in archive.namelist() if name.endswith(".sqlite"))
        scratch.mkdir(parents=True, exist_ok=True)
        return Path(archive.extract(member, scratch))


def load_contracts(directory: Path) -> list[dict]:
    if not directory.is_dir() or not any(directory.glob("*.json")):
        raise SystemExit(f"no client contracts in {directory}: clone gorkemg/bustrack-ops next to this repository "
                         "or pass --contracts / set BUSTRACK_CLIENT_CONTRACTS")
    return [json.loads(path.read_text(encoding="utf-8")) for path in sorted(directory.glob("*.json"))]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    extract = sub.add_parser("extract", help="write a contract from a client's git tag")
    extract.add_argument("--repo", type=Path, required=True)
    extract.add_argument("--ref", required=True)
    extract.add_argument("--client", required=True, help="file name, e.g. ios-umass-2026.1.3")
    extract.add_argument("--accepted-majors", default="1", help="comma separated majors the client accepts")
    extract.add_argument("--note", default="")
    extract.add_argument("--include", default="", help="only source paths matching this regex")
    extract.add_argument("--out-dir", type=Path, default=CONTRACTS_DIR)
    run = sub.add_parser("check", help="compare a candidate pack with the production pack")
    run.add_argument("baseline", type=Path, help="current production .sqlite or .sqlite.zip")
    run.add_argument("candidate", type=Path, help="new .sqlite or .sqlite.zip")
    run.add_argument("--contracts", type=Path, default=CONTRACTS_DIR)
    run.add_argument("--strict", action="store_true", help="treat format drift as an error")
    run.add_argument("--verbose", action="store_true", help="list statements that do not compile on the baseline either")
    args = parser.parse_args(argv)

    if args.command == "extract":
        contract = extract_contract(args.repo, args.ref, args.client,
                                    [major.strip() for major in args.accepted_majors.split(",") if major.strip()], args.note,
                                    args.include)
        args.out_dir.mkdir(parents=True, exist_ok=True)
        path = args.out_dir / f"{args.client}.json"
        path.write_text(json.dumps(contract, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"{path}: {len(contract['statements'])} statements from {args.ref} ({contract['commit'][:8]})")
        return 0

    with tempfile.TemporaryDirectory() as scratch:
        baseline = open_pack(args.baseline, Path(scratch) / "baseline")
        candidate = open_pack(args.candidate, Path(scratch) / "candidate")
        report = check(baseline, candidate, load_contracts(args.contracts), verbose=args.verbose)
    print(f"candidate schema_version {report['schema_version']}")
    for line in report["info"]:
        print(f"  info: {line}")
    for line in report["warnings"]:
        print(f"  WARNING: {line}")
    for line in report["errors"]:
        print(f"  ERROR: {line}")
    failed = bool(report["errors"]) or (args.strict and bool(report["warnings"]))
    print("FAIL" if failed else "OK: no regression for the recorded clients")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
