import io
import json
import unittest
from unittest.mock import patch

from suggest_budget_category import agent_category


class AgentHelpTests(unittest.TestCase):
    def suggest(self, sources, category="Medical"):
        decision = {"agent-category": category, "explanation": "Nature Made sells vitamins.",
                    "source_url": "https://www.naturemade.com/", "suggested_rule": {"description": "^SP NATURE MADE$"}}
        output = [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(decision)}]}]
        if sources:
            output.append({"type": "web_search_call", "status": "completed",
                           "action": {"sources": [{"url": url} for url in sources]}})
        result = json.dumps({"status": "completed", "output": output})
        with patch("suggest_budget_category.urlopen", return_value=io.StringIO(result)):
            return agent_category(("Discover", "2026-12-01", "", "SP NATURE MADE", "Merchandise"),
                                  ["Medical", "Uncategorized"], "model", "key", "prompt")

    def test_search_source(self):
        url = "https://www.naturemade.com/"
        self.assertIn(url, self.suggest([url])[1])

    def test_unverified_source(self):
        explanation = self.suggest(["https://example.org"])[1]
        self.assertNotIn("naturemade.com", explanation)
        self.assertIn("no verifiable", explanation)

    def test_missing_search_and_uncertain_rule(self):
        _, explanation, rule = self.suggest([], "Uncategorized")
        self.assertIn("No web search", explanation)
        self.assertIsNone(rule)
