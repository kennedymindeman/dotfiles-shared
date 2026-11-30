import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), ROOT / "herdr" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


next_waiting = load("next-waiting")
find_session = load("find-session")


def agent(pane, status, seq=None, focused=False):
    entry = {"pane_id": pane, "agent_status": status, "focused": focused}
    if seq is not None:
        entry["completion_seq"] = seq
    return entry


class NextWaitingTests(unittest.TestCase):
    def test_blocked_first_then_finished_newest_first(self):
        agents = [
            agent("old", "idle", 1),
            agent("busy", "working"),
            agent("new", "done", 9),
            agent("stuck", "blocked"),
            agent("mid", "idle", 5),
        ]
        order = [a["pane_id"] for a in next_waiting.waiting(agents)]
        self.assertEqual(order, ["stuck", "new", "mid", "old"])

    def test_repeat_presses_cycle_from_the_focused_agent(self):
        agents = [agent("stuck", "blocked"), agent("new", "done", 9), agent("old", "idle", 1)]
        seen = []
        for _ in range(4):
            pane = next_waiting.next_agent(agents)["pane_id"]
            seen.append(pane)
            for a in agents:
                a["focused"] = a["pane_id"] == pane
        self.assertEqual(seen, ["stuck", "new", "old", "stuck"])

    def test_focused_working_agent_starts_at_the_front(self):
        agents = [agent("busy", "working", focused=True), agent("new", "done", 9)]
        self.assertEqual(next_waiting.next_agent(agents)["pane_id"], "new")

    def test_nothing_waiting(self):
        self.assertIsNone(next_waiting.next_agent([agent("busy", "working")]))


class FindSessionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)

    def session(self, session_id, *events):
        directory = self.state / session_id
        directory.mkdir()
        lines = [json.dumps(e) for e in events] + ['{"type": "user.mess']
        (directory / "events.jsonl").write_text("\n".join(lines), encoding="utf-8")

    def pane(self, tab, title, session_id, agent="copilot"):
        return {
            "pane_id": tab + ":p",
            "tab_id": tab,
            "terminal_title_stripped": title,
            "agent_session": {"agent": agent, "value": session_id},
        }

    def test_ranks_title_matches_first_then_hit_count(self):
        message = lambda kind, text: {"type": kind, "data": {"content": text}}
        self.session("a", message("user.message", "deploy once"))
        self.session("b", message("user.message", "Deploy it"), message("assistant.message", "deployed, DEPLOY done"))
        self.session("c", message("system.message", "deploy"), message("user.message", "unrelated"))
        self.session("d", message("user.message", "deploy"))
        panes = [
            self.pane("t1", "notes", "a"),
            self.pane("t2", "notes", "b"),
            self.pane("t3", "Deploy plan", "c"),
            self.pane("t4", "notes", "d", agent="claude"),
            {"pane_id": "t5:p", "tab_id": "t5"},
        ]
        results = find_session.search(panes, "deploy", self.state)
        self.assertEqual([(r["tab_id"], r["hits"]) for r in results], [("t3", 0), ("t2", 3), ("t1", 1)])

    def test_snippets_are_short_and_highlighted(self):
        pattern = find_session.re.compile("needle", find_session.re.IGNORECASE)
        text = "x" * 200 + "\nNeedle " + "y" * 200
        [snippet] = find_session.snippets(text, pattern)
        self.assertIn(find_session.HIGHLIGHT.format("Needle"), snippet)
        plain = find_session.re.sub(r"\033\[[0-9;]*m", "", snippet)
        self.assertEqual(len(plain), find_session.SNIPPET)

    def test_missing_session_file_is_no_match(self):
        self.assertEqual(find_session.search([self.pane("t1", "x", "gone")], "word", self.state), [])

    def test_malformed_events_are_skipped(self):
        directory = self.state / "bad"
        directory.mkdir()
        (directory / "events.jsonl").write_bytes(
            b'[1]\n"text"\n{"type": "user.message", "data": "x"}\n'
            b'{"type": "user.message", "data": {"content": "word here"}}\n'
            b'{"type": "user.message", "data": {"content": "word \xe2\x80'
        )
        [result] = find_session.search([self.pane("t1", "x", "bad")], "word", self.state)
        self.assertEqual(result["hits"], 1)

    def test_title_only_match_has_a_preview_and_one_line_title(self):
        [result] = find_session.search([self.pane("t1", "Word\nfake\tline", "none")], "word", self.state)
        self.assertEqual(result["title"], "Word fake line")
        self.assertEqual(result["snippets"], ["(matches the title only)"])

    def test_snippet_near_the_end_keeps_full_length(self):
        pattern = find_session.re.compile("end")
        [snippet] = find_session.snippets("x" * 200 + " end", pattern)
        plain = find_session.re.sub(r"\033\[[0-9;]*m", "", snippet)
        self.assertEqual(len(plain), find_session.SNIPPET)


if __name__ == "__main__":
    unittest.main()
