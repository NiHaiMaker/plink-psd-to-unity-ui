#!/usr/bin/env python3
"""Page through the local SKILL.md and check page coverage before skill commands."""

import argparse
from contextlib import closing
import hashlib
import os
from pathlib import Path
import secrets
import sqlite3
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
END = "<!-- END plink-psd-to-unity-ui -->"
PAGE_BYTES = 14000


def pages(root):
    text = (root / "SKILL.md").read_text(encoding="utf-8-sig")
    header, separator, body = text.partition("\n---\n")
    if (not header.startswith("---\n") or not separator or
            "name: plink-psd-to-unity-ui" not in header.splitlines() or
            not body.rstrip().endswith("\n" + END)):
        raise ValueError("SKILL.md header or end marker missing")
    lines = text.splitlines(keepends=True)
    parts = []
    start, size = 0, 0
    for index, line in enumerate(lines):
        length = len(line.encode("utf-8"))
        if length > PAGE_BYTES:
            raise ValueError(f"SKILL.md line {index + 1} exceeds the page limit")
        if size + length > PAGE_BYTES:
            parts.append((start + 1, index, "".join(lines[start:index])))
            start, size = index, 0
        size += length
    parts.append((start + 1, len(lines), "".join(lines[start:])))
    return parts


def task_key(root, task):
    thread = os.getenv("CODEX_THREAD_ID") or os.getenv("CODEX_SESSION_ID")
    if not thread and not task:
        raise ValueError("no session ID; supply the same --task ID to all skill commands")
    scope = (os.path.normcase(str(root.resolve())), thread or "", task or "")
    return hashlib.sha256("\0".join(scope).encode()).hexdigest()


def reading(root, task, action, code=None, number=None):
    parts = pages(root)
    key = task_key(root, task)
    digest = hashlib.sha256("".join(p[2] for p in parts).encode()).hexdigest()
    # Keep state outside the installation. Concurrent calls must check and advance
    # the same record atomically. Never store the document or raw session ID.
    db = Path(tempfile.gettempdir()) / "plink-psd-to-unity-ui-reading.sqlite3"
    try:
        with closing(sqlite3.connect(str(db))) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("CREATE TABLE IF NOT EXISTS reading (scope TEXT PRIMARY KEY, "
                         "digest TEXT, page INTEGER, previous TEXT, token TEXT, proof TEXT)")
            if action == "page" and number == 1:
                if code is not None:
                    raise ValueError("page 1 starts a new reading; omit --previous")
                token = secrets.token_hex(12)
                conn.execute("INSERT OR REPLACE INTO reading VALUES (?,?,1,NULL,?,NULL)",
                             (key, digest, token))
                return parts, token

            row = conn.execute("SELECT digest,page,previous,token,proof FROM reading "
                               "WHERE scope=?", (key,)).fetchone()
            if not row or row[0] != digest:
                raise ValueError("reading missing or SKILL.md changed; restart read_skill.py --page 1")
            _, page, previous, token, proof = row
            if action == "page":
                if number == page and code == previous:
                    return parts, token  # Recover a truncated response without advancing.
                if number != page + 1 or number > len(parts) or code != token:
                    raise ValueError(f"expected page {page + 1} with --previous from page {page}")
                token = secrets.token_hex(12)
                conn.execute("UPDATE reading SET page=?,previous=?,token=? WHERE scope=?",
                             (number, code, token, key))
                return parts, token
            if action == "verify":
                if page != len(parts) or code != token:
                    raise ValueError("read through the last page and pass its PAGE_CODE to --verify")
                if not proof:
                    proof = secrets.token_hex(16)
                    conn.execute("UPDATE reading SET proof=? WHERE scope=?", (proof, key))
                return proof
            if not proof or code != proof:
                raise ValueError("current --read-proof required; run read_skill.py --page 1 through --verify")
            if action == "finish":
                conn.execute("DELETE FROM reading WHERE scope=?", (key,))
    except sqlite3.Error as error:
        raise ValueError(f"read_skill.py cannot access reading state: {error}") from error


def require_read(proof, root=ROOT, task=None):
    reading(root, task, "check", proof)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--page", type=int)
    action.add_argument("--verify", metavar="LAST_PAGE_CODE")
    action.add_argument("--finish", metavar="READ_PROOF")
    parser.add_argument("--previous", help="PAGE_CODE from the preceding page")
    parser.add_argument("--task", help="task ID for parallel tasks or clients without a session ID")
    args = parser.parse_args()
    try:
        if args.page is None and args.previous is not None:
            parser.error("--previous requires --page")
        if args.finish is not None:
            reading(ROOT, args.task, "finish", args.finish)
            print("Reading closed")
            return
        if args.verify is not None:
            print("READ_PROOF =", reading(ROOT, args.task, "verify", args.verify))
            return
        if args.page < 1:
            parser.error("page must be positive")
        parts, token = reading(ROOT, args.task, "page", args.previous, args.page)
        start, end, text = parts[args.page - 1]
        header = f"SKILL.md page {args.page}/{len(parts)} | lines {start}-{end}/{parts[-1][1]}\n"
        footer = f"\nPAGE_CODE {args.page} = {token}\n"
        if args.page < len(parts):
            footer += f"Next: --page {args.page + 1} --previous {token}\n"
        else:
            footer += f"Next: --verify {token}\n"
        sys.stdout.buffer.write((header + text + footer).encode("utf-8"))
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
