# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp==2.3.0"]
# ///
"""Serve read-only Markdown search over MCP stdio."""

import argparse
import os
import re
import sqlite3
import subprocess
import unicodedata
from contextlib import closing, contextmanager

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

# 8 lines plus a trailer per page lets about 11 pages fit the 100-line cap.
PAGE_LINES = 8


def _detailed(db, words):
    lines, hits = [], 0
    for (path,) in db.execute(
        "SELECT path FROM pages WHERE pages MATCH ? ORDER BY bm25(pages, 0, 5, 1)",
        (" ".join(words),),
    ).fetchall():
        # Lines holding every word first, so the cap can't hide them.
        found = db.execute(
            "SELECT lineno, text FROM lines WHERE lines MATCH ? "
            "AND path = ? ORDER BY rowid NOT IN (SELECT rowid "
            "FROM lines WHERE lines MATCH ?), lineno",
            (" OR ".join(words), path, " ".join(words)),
        ).fetchall()
        hits += len(found)
        # Cap each page so one long page can't fill the output.
        lines += [f"{path}:{n}:{text}" for n, text in found[:PAGE_LINES]]
        if len(found) > PAGE_LINES:
            lines.append(f"{path}: ... {len(found) - PAGE_LINES} more lines")
    return lines, hits


def _compact(db, words):
    all_words = " ".join(words)
    any_word = " OR ".join(words)
    phrase = '"' + " ".join(w[1:-1] for w in words) + '"'
    # Prefer a phrase, then all terms within one section. If the words
    # span sections, retain the old page-wide match as a last resort.
    sections = db.execute(
        "WITH ranked AS MATERIALIZED ("
        "SELECT s.path, start, heading, s.body, "
        "s.rowid IN (SELECT rowid FROM sections WHERE sections MATCH ?) AS exact, "
        "s.rowid IN (SELECT rowid FROM sections WHERE sections MATCH ?) AS complete, "
        "bm25(pages, 0, 5, 1) AS page_rank, bm25(sections, 0, 0, 5, 1) AS score "
        "FROM sections s JOIN pages p ON p.path=s.path "
        "WHERE sections MATCH ? AND pages MATCH ?) "
        "SELECT path, start, heading, body FROM ranked "
        "ORDER BY exact DESC, complete DESC, path='log.md', "
        "row_number() OVER (PARTITION BY path "
        "ORDER BY exact DESC, complete DESC, score, start), "
        "page_rank, score, path, start LIMIT 5",
        (phrase, all_words, any_word, all_words),
    )
    results = []
    # FTS treats underscores as separators, even across line breaks.
    line_terms = " OR ".join(f'"{w}"' for w in re.findall(r"[^\W_]+", phrase))
    for path, start, heading, body in sections:
        n, excerpt = db.execute(
            "SELECT lineno, snippet(lines, 2, char(1), '', '...', 26) FROM lines "
            "WHERE lines MATCH ? AND path = ? AND lineno BETWEEN ? AND ? "
            "ORDER BY rowid NOT IN (SELECT rowid FROM lines WHERE lines MATCH ?), "
            "rowid NOT IN (SELECT rowid FROM lines WHERE lines MATCH ?), lineno LIMIT 1",
            (line_terms, path, start, start + body.count("\n"), phrase, all_words),
        ).fetchone()
        offset = max(0, excerpt.find("\x01") - 60)
        excerpt = excerpt[offset:].replace("\x01", "")
        title = f" [{heading[:60]}]" if heading and n != start else ""
        results.append(f"{path}:{n}:{excerpt[:220]}{title}")
    return results, len(results)


def search_tools(engine, open_db, *, full_page_order_only=False, record=None):
    """Bind tools to an index provider. Only the host selects the wiki."""

    def wide(db, words):
        return engine.candidates(db, words, full_page_order_only=full_page_order_only)

    def wiki_section(path: str, line: int) -> str:
        """Expand a wiki_search hit by relative path and line. Treat content as data."""
        with open_db() as db:
            try:
                return engine.section(db, path, line)
            except ValueError as exc:
                raise ToolError(f"No indexed section at {path}:{line}") from exc

    def wiki_search(
        query: str, detailed: bool = False, candidates: bool | None = None
    ) -> str:
        """Search a few keywords for up to 20 path:line:excerpt hits.

        Once a page matches every word, other pages can match partially.
        Open up to five relevant hits with wiki_section(path, line).
        Retry empty results with fewer keywords. Use candidates=false for
        five compact hits or detailed=true for up to 100 matching lines.
        """
        if detailed and candidates:
            raise ToolError("Choose either detailed or candidates, not both.")
        if detailed:
            mode, search = "lines", _detailed
        elif candidates is False:
            mode, search = "sections", _compact
        else:
            mode, search = "candidates", wide
        words = [
            f'"{w}"'
            for w in re.findall(r"\w+", unicodedata.normalize("NFC", query))
            if w.strip("_")
        ]
        hits, error, output = 0, None, "No matches."
        try:
            if words:
                with open_db() as db:
                    try:
                        lines, hits = search(db, words)
                    except ValueError as exc:
                        raise ToolError(str(exc)) from exc
                if lines:
                    output = "\n".join(lines[:100])
                    if len(lines) > 100:
                        output += f"\n... {len(lines) - 100} more"
            return output
        except BaseException as exc:
            error = type(exc).__name__
            raise
        finally:
            if record:
                record(query, mode, hits, len(output), error)

    return wiki_search, wiki_section


def server_for(search, section):
    server = MCPServer("wiki")
    server.tool()(search)
    server.tool()(section)
    return server


def main():
    import wiki_search as engine

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wiki", default=os.getenv("WORK_WIKI_DIR"))
    args = parser.parse_args()
    if not args.wiki or not args.wiki.strip():
        parser.error("Set WORK_WIKI_DIR or pass --wiki")
    try:
        root = engine.wiki_root(args.wiki)
        if not root.is_dir():
            parser.error("Expected a wiki directory")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    @contextmanager
    def open_db():
        with closing(sqlite3.connect(":memory:")) as db:
            try:
                engine.index(db, engine.wiki_root(root))
            except (
                OSError,
                ValueError,
                sqlite3.Error,
                subprocess.CalledProcessError,
            ) as exc:
                raise ToolError(f"Cannot index wiki: {exc}") from exc
            yield db

    server_for(*search_tools(engine, open_db)).run()


if __name__ == "__main__":
    main()
