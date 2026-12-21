import asyncio
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SCRIPT = Path(__file__).resolve().parents[1] / "bin/wiki_mcp.py"


class WikiMCPTests(unittest.TestCase):
    def test_requires_explicit_directory(self):
        result = subprocess.run(
            [sys.executable, SCRIPT],
            env={**os.environ, "WORK_WIKI_DIR": ""},
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("WORK_WIKI_DIR", result.stderr)

    def test_stdio(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            page = root / "guide.md"
            page.write_text("# Setup\nBuild cache\n# Finish\nDone", encoding="utf-8")
            asyncio.run(self.check_tools(root, page))
            self.assertEqual(list(root.iterdir()), [page])

    async def check_tools(self, root, page):
        params = StdioServerParameters(
            command=sys.executable, args=[str(SCRIPT), "--wiki", str(root)]
        )
        async with stdio_client(params) as streams, ClientSession(*streams) as client:
            await client.initialize()
            tools = await client.list_tools()
            self.assertEqual(
                {t.name for t in tools.tools}, {"wiki_search", "wiki_section"}
            )
            for mode in ({}, {"candidates": False}, {"detailed": True}):
                hits = await client.call_tool(
                    "wiki_search", {"query": "build cache", **mode}
                )
                self.assertIn("guide.md:2:", hits.content[0].text)
            section = await client.call_tool(
                "wiki_section", {"path": "guide.md", "line": 2}
            )
            self.assertEqual(section.content[0].text, "# Setup\nBuild cache")
            bad = await client.call_tool(
                "wiki_section", {"path": "../guide.md", "line": 2}
            )
            self.assertTrue(bad.is_error)
            page.write_text("Updated", encoding="utf-8")
            missing = await client.call_tool("wiki_search", {"query": "cache"})
            self.assertEqual(missing.content[0].text, "No matches.")
