import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from nyx_cc import claude_models


class ModelPicker(unittest.TestCase):
    def test_claude_code_marks_older_models_explicitly(self):
        entries = claude_models([
            {"value": "opus", "resolvedModel": "claude-opus-5-5"},
            {"value": "claude-fable-5-2", "displayName": "Fable 5.2"},
            {"value": "claude-fable-5-1", "overflow": True},
        ])
        self.assertEqual([m["id"] for m in entries if not m["more"]], ["opus", "claude-fable-5-2"])
        self.assertEqual([m["id"] for m in entries if m["more"]], ["claude-fable-5-1"])
