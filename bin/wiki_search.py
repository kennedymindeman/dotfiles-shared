#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Search an explicitly selected local Markdown wiki."""

import argparse
import os
import re
import sqlite3
import stat
import subprocess
import sys
import unicodedata
from collections import Counter
from contextlib import closing
from pathlib import Path


def git_marker(directory):
    try:
        (directory / ".git").lstat()
    except FileNotFoundError:
        return False
    return True


def tracked_pages(root):
    # A failed Git lookup must never expose untracked notes.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1")
    records = subprocess.check_output(
        ["git", "-c", "core.fsmonitor=false", "ls-files", "--stage", "-z"],
        cwd=root,
        env=env,
    )
    tracked = set()
    for record in records.split(b"\0"):
        if record:
            metadata, name = record.split(b"\t", 1)
            mode, _, stage = metadata.split()
            if mode in (b"100644", b"100755") and stage == b"0":
                tracked.add(root / name.decode("utf-8"))
    return tracked


def linked(info):
    return stat.S_ISLNK(info.st_mode) or (
        os.name == "nt" and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def pages(directory, tracked):
    for path in directory.iterdir():
        if path.name.startswith(".") or re.search(
            r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]", path.name
        ):
            continue
        info = path.lstat()
        if linked(info) or (
            os.name == "nt" and info.st_file_attributes & stat.FILE_ATTRIBUTE_HIDDEN
        ):
            continue
        if stat.S_ISDIR(info.st_mode):
            if not git_marker(path):
                yield from pages(path, tracked)
        elif (
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and path.suffix.lower() == ".md"
            and (tracked is None or path in tracked)
        ):
            yield path


def sections(lines):
    """Yield start line, heading and Markdown including the heading."""
    start, heading, fence = 0, "", ""
    for i, line in enumerate(lines):
        marker = re.match(r" {0,3}(`{3,}|~{3,})(.*)", line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip(" \t"):
                fence = ""
        elif marker:
            fence = marker[1]
        elif re.match(r" {0,3}#{1,6}(?:\s|$)", line):
            if i > start:
                yield start + 1, heading, "\n".join(lines[start:i])
            start, heading = i, line
    if lines:
        yield start + 1, heading, "\n".join(lines[start:])


def index(db, root):
    db.execute("PRAGMA temp_store = MEMORY")
    for table, columns in (
        ("pages", "path UNINDEXED, headings, body"),
        ("sections", "path UNINDEXED, start UNINDEXED, heading, body"),
        ("lines", "path UNINDEXED, lineno UNINDEXED, text"),
    ):
        db.execute(
            f"CREATE VIRTUAL TABLE {table} USING fts5({columns}, tokenize='porter unicode61')"
        )
    tracked = None
    if any(git_marker(p) for p in (root, *root.parents)):
        tracked = tracked_pages(root)
    for path in pages(root, tracked):
        name = path.relative_to(root).as_posix()
        with path.open(encoding="utf-8-sig") as source:
            lines = [line.rstrip("\n") for line in source]
        lines = [re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", line) for line in lines]
        headings = []
        for start, heading, body in sections(lines):
            headings.append(heading)
            db.execute(
                "INSERT INTO sections VALUES (?,?,?,?)", (name, start, heading, body)
            )
        db.execute(
            "INSERT INTO pages VALUES (?,?,?)",
            (name, "\n".join(headings), "\n".join(lines)),
        )
        db.executemany(
            "INSERT INTO lines VALUES (?,?,?)",
            ((name, i, line) for i, line in enumerate(lines, 1)),
        )


def excerpt(db, path, start, heading, body, words):
    marker = "\x01"
    while marker in body:
        marker += "\x02"
    sql = """
        SELECT lineno, snippet(lines, 2, ?, '', '...', 25)
        FROM lines WHERE lines MATCH ? AND path = ? AND lineno BETWEEN ? AND ?
        ORDER BY bm25(lines), lineno LIMIT 1
    """
    bounds = (path, start, start + body.count("\n"))
    hit = db.execute(sql, (marker, " OR ".join(words), *bounds)).fetchone()
    if not hit:
        # FTS5 treats underscores as separators. A phrase can span two lines.
        parts = re.findall(r"[^\W_]+", " ".join(words))
        query = " OR ".join(f'"{part}"' for part in parts)
        hit = db.execute(sql, (marker, query, *bounds)).fetchone()
    if not hit:
        raise ValueError(f"No matching line at {path}:{start}")
    lineno, text = hit
    offset = max(0, text.find(marker) - 50)
    text = text[offset:].replace(marker, "")
    text = re.sub(r"https?://[^\s)]+", "[link]", text)
    text = re.sub(r"[a-zA-Z0-9_/-]{30,}", "[id]", text)
    suffix = f" [{heading[:55]}]" if heading and lineno != start else ""
    result = "".join(c if c.isprintable() else " " for c in text[:145] + suffix)
    return f"{path}:{lineno}:{result}"


def candidates(db, words, *, full_page_order_only=False):
    distinct = {}
    for word in words:
        distinct.setdefault(word.lower(), word)
    words = list(distinct.values())
    if not words:
        return [], 0
    page_hits = db.execute(
        "SELECT path FROM pages WHERE pages MATCH ? ORDER BY bm25(pages,0,5,1), path",
        (" ".join(words),),
    )
    ranks = {path: i for i, (path,) in enumerate(page_hits)}
    if not ranks:
        return [], 0
    query = " OR ".join(words)
    # Callers with an established full-page order can retain it and let
    # section scores decide between partial pages.
    scores = {}
    if not full_page_order_only:
        scores = dict(
            db.execute(
                "SELECT path, bm25(pages,0,5,1) FROM pages WHERE pages MATCH ?",
                (query,),
            )
        )
    matches = Counter(
        rowid
        for word in words
        for (rowid,) in db.execute(
            "SELECT rowid FROM sections WHERE sections MATCH ?", (word,)
        )
    )
    hits = db.execute(
        "SELECT rowid, path, start, bm25(sections,0,0,4,1) FROM sections WHERE sections MATCH ?",
        (query,),
    )
    ranked = sorted(
        (
            -matches[rowid],
            path == "log.md" or (not full_page_order_only and path.endswith("/log.md")),
            path not in ranks,
            ranks.get(path, len(ranks)) if full_page_order_only else scores[path],
            score,
            path,
            start,
            rowid,
        )
        for rowid, path, start, score in hits
    )
    results = []
    for *_, rowid in ranked[:20]:
        row = db.execute("SELECT * FROM sections WHERE rowid = ?", (rowid,)).fetchone()
        results.append(excerpt(db, *row, words))
    return results, len(results)


def section(db, path, line):
    if not 1 <= line <= sys.maxsize:
        raise ValueError("Expected a positive line number within the page")
    row = db.execute(
        "SELECT start, body FROM sections WHERE path = ? AND start <= ? ORDER BY start DESC LIMIT 1",
        (path, line),
    ).fetchone()
    if not row or line > row[0] + row[1].count("\n"):
        raise ValueError("No indexed section at this path and line")
    return row[1]


def wiki_root(directory):
    root = Path(directory)
    if not root.is_absolute() or root.drive.startswith("\\\\"):
        raise ValueError("Expected an absolute local directory")
    if any(linked(p.lstat()) for p in (*reversed(root.parents), root)):
        raise ValueError("Choose a directory directly instead of a link")
    root = root.resolve(strict=True)
    return root


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--wiki",
        default=os.getenv("WORK_WIKI_DIR"),
        help="local directory (default WORK_WIKI_DIR)",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--query", help="keywords for up to 20 ranked excerpts")
    mode.add_argument(
        "--section",
        nargs=2,
        metavar=("PATH", "LINE"),
        help="open a result at its 1-based line",
    )
    args = parser.parse_args()
    if not args.wiki or not args.wiki.strip():
        parser.error("Set WORK_WIKI_DIR or pass --wiki")
    try:
        root = wiki_root(args.wiki)
        with closing(sqlite3.connect(":memory:")) as db:
            index(db, root)
            if args.section:
                print(section(db, args.section[0], int(args.section[1])))
            else:
                words = [
                    f'"{w}"'
                    for w in re.findall(
                        r"\w+", unicodedata.normalize("NFC", args.query)
                    )
                    if w.strip("_")
                ]
                if not words:
                    parser.error("Enter one or more keywords")
                for hit in candidates(db, words)[0]:
                    print(hit)
    except (OSError, ValueError, sqlite3.Error, subprocess.CalledProcessError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
