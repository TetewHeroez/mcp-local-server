import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import config
import server
from tools import register_tools
from tools.skills import manager as skills_manager


class DummyRegistry:
    def __init__(self) -> None:
        self.tools: dict[str, object] = {}
        self.annotations: dict[str, object] = {}

    def tool(self, description: str = "", annotations=None):
        def register(fn):
            self.tools[fn.__name__] = fn
            self.annotations[fn.__name__] = annotations
            return fn

        return register


class SkillsToolsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.agents_dir = self.temp_dir / ".agents"
        self.skills_dir = self.agents_dir / "skills"
        self.usage_dir = self.agents_dir / "usage"
        self.skills_dir.mkdir(parents=True)
        self.usage_dir.mkdir(parents=True)

        self.enterContext(patch.object(config, "LOCAL_CONFIG_FILE", self.temp_dir / "local.toml"))
        self.enterContext(patch.object(config, "ENV_FILE", self.temp_dir / ".env"))
        self.enterContext(patch.dict(os.environ))
        os.environ["SKILLS_AGENTS_DIR"] = str(self.agents_dir)
        os.environ["SKILLS_TRACK_USAGE"] = "true"
        os.environ["SKILLS_DEVICE_NAME"] = "Test-Host"
        os.environ.pop("SKILLS_MAX_CHARS", None)
        os.environ.pop("ENABLE_SKILLS_TOOLS", None)
        self.enterContext(patch.object(config, "get_read_only_dirs", return_value=[]))

        self._seed_skills()

    def _seed_skills(self) -> None:
        s1 = self.skills_dir / "proof-audit"
        (s1 / "references").mkdir(parents=True)
        (s1 / "SKILL.md").write_text(
            "---\n"
            "name: proof-audit\n"
            "description: >-\n"
            "  Audit an existing mathematical claim\n"
            "  or proof.\n"
            "---\n\n"
            "# Proof Audit\n"
            "Detailed mathematical instructions.\n",
            encoding="utf-8",
        )
        (s1 / "references" / "revision.md").write_text("# Revision Guide\n", encoding="utf-8")

        s2 = self.skills_dir / "impeccable"
        (s2 / "reference").mkdir(parents=True)
        (s2 / "SKILL.md").write_text(
            "---\n"
            "name: impeccable\n"
            'description: "Primary UI/UX design skill."\n'
            "---\n\n"
            "# Impeccable\n"
            + ("x" * 2500),
            encoding="utf-8",
        )
        (s2 / "reference" / "craft.md").write_text("# Craft Floor\n", encoding="utf-8")

        s3 = self.skills_dir / "humanizer"
        s3.mkdir(parents=True)
        (s3 / "SKILL.md").write_text(
            "---\n"
            "name: humanizer\n"
            "description: |\n"
            "  Rewrite prose naturally\n"
            "  while preserving facts.\n"
            "---\n\n"
            "# Humanizer\n",
            encoding="utf-8",
        )

    def test_list_skills_parses_frontmatter_and_filters_query(self) -> None:
        result = skills_manager.list_skills()
        self.assertEqual(result["count"], 3)
        by_name = {item["name"]: item for item in result["skills"]}
        self.assertEqual(
            by_name["proof-audit"]["description"],
            "Audit an existing mathematical claim or proof.",
        )
        self.assertTrue(by_name["proof-audit"]["has_references"])
        self.assertEqual(by_name["impeccable"]["description"], "Primary UI/UX design skill.")
        self.assertTrue(by_name["impeccable"]["has_references"])
        self.assertEqual(
            by_name["humanizer"]["description"],
            "Rewrite prose naturally while preserving facts.",
        )
        self.assertFalse(by_name["humanizer"]["has_references"])

        filtered = skills_manager.list_skills(query="mathematical")
        self.assertEqual(filtered["count"], 1)
        self.assertEqual(filtered["skills"][0]["name"], "proof-audit")

    def test_list_skills_handles_missing_directory(self) -> None:
        os.environ["SKILLS_AGENTS_DIR"] = str(self.temp_dir / "missing-agents")
        result = skills_manager.list_skills()
        self.assertEqual(result["count"], 0)
        self.assertEqual(result["skills"], [])
        self.assertIn("error", result)

    def test_get_skill_reads_main_and_reference_without_double_tracking(self) -> None:
        main_res = skills_manager.get_skill(name="proof-audit")
        self.assertEqual(main_res["name"], "proof-audit")
        self.assertEqual(main_res["file"], "SKILL.md")
        self.assertFalse(main_res["truncated"])
        self.assertIn("references/revision.md", main_res["references"])
        self.assertIn("# Proof Audit", main_res["content"])
        self.assertTrue(main_res["tracking"]["tracked"])
        self.assertEqual(main_res["tracking"]["device"], "Test-Host")

        ref_res = skills_manager.get_skill(name="proof-audit", resource_path="references/revision.md")
        self.assertEqual(ref_res["file"], "references/revision.md")
        self.assertFalse(ref_res["tracking"]["tracked"])
        self.assertEqual(ref_res["tracking"]["reason"], "skipped")
        self.assertIn("# Revision Guide", ref_res["content"])

        log_file = self.usage_dir / "Test-Host.jsonl"
        lines = log_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        entry = json.loads(lines[0])
        self.assertEqual(entry["skill"], "proof-audit")
        self.assertEqual(entry["device"], "Test-Host")
        self.assertEqual(entry["source"], "mcp")

    def test_get_skill_respects_max_chars_and_tracking_switches(self) -> None:
        truncated = skills_manager.get_skill(name="impeccable", track=False, max_chars=1200)
        self.assertTrue(truncated["truncated"])
        self.assertEqual(truncated["returned_chars"], 1200)
        self.assertGreater(truncated["total_chars"], 1200)
        self.assertFalse(truncated["tracking"]["tracked"])

        os.environ["SKILLS_TRACK_USAGE"] = "false"
        disabled = skills_manager.get_skill(name="humanizer", track=True)
        self.assertFalse(disabled["tracking"]["tracked"])
        self.assertEqual(disabled["tracking"]["reason"], "tracking_disabled")

        os.environ["SKILLS_TRACK_USAGE"] = "true"
        with patch.object(config, "get_read_only_dirs", return_value=[self.agents_dir]):
            ro_res = skills_manager.get_skill(name="humanizer", track=True)
        self.assertFalse(ro_res["tracking"]["tracked"])
        self.assertEqual(ro_res["tracking"]["reason"], "usage_dir_read_only")

    def test_get_skill_blocks_traversal_and_sensitive_files(self) -> None:
        with self.assertRaises(ValueError):
            skills_manager.get_skill(name="../skills")
        with self.assertRaises(PermissionError):
            skills_manager.get_skill(name="proof-audit", resource_path="../../usage/Test-Host.jsonl")
        with self.assertRaises(ValueError):
            skills_manager.get_skill(name="proof-audit", resource_path=str(self.agents_dir))

        secret_file = self.skills_dir / "proof-audit" / ".env"
        secret_file.write_text("SECRET=1\n", encoding="utf-8")
        with self.assertRaises(PermissionError):
            skills_manager.get_skill(name="proof-audit", resource_path=".env")

    def test_skill_usage_report_aggregates_multi_device_and_window(self) -> None:
        skills_manager.get_skill(name="proof-audit")

        now = datetime.now(timezone.utc)
        recent_ts = (now - timedelta(days=2)).isoformat(timespec="seconds").replace("+00:00", "Z")
        old_ts = (now - timedelta(days=45)).isoformat(timespec="seconds").replace("+00:00", "Z")
        other_log = self.usage_dir / "Other-PC.jsonl"
        other_log.write_text(
            json.dumps({"ts": recent_ts, "skill": "proof-audit", "device": "Other-PC", "source": "antigravity"})
            + "\n"
            + json.dumps({"ts": old_ts, "skill": "impeccable", "device": "Other-PC", "source": "mcp"})
            + "\n"
            + "not-valid-json\n",
            encoding="utf-8",
        )

        all_time = skills_manager.skill_usage_report()
        self.assertEqual(all_time["total_events"], 3)
        self.assertEqual(all_time["by_source"], {"antigravity": 1, "mcp": 2})
        self.assertEqual(all_time["skills"][0]["skill"], "proof-audit")
        self.assertEqual(all_time["skills"][0]["total"], 2)
        self.assertEqual(all_time["skills"][0]["devices"], {"Other-PC": 1, "Test-Host": 1})
        self.assertEqual(all_time["unused_installed_skills"], ["humanizer"])

        recent = skills_manager.skill_usage_report(days=7)
        self.assertEqual(recent["total_events"], 2)
        self.assertEqual(recent["unused_installed_skills"], ["humanizer", "impeccable"])

    def test_registration_and_server_instructions_follow_flag(self) -> None:
        os.environ["ENABLE_WORD_TOOLS"] = "false"
        os.environ["ENABLE_SKILLS_TOOLS"] = "false"
        reg_off = DummyRegistry()
        register_tools(reg_off)
        self.assertNotIn("list_skills", reg_off.tools)
        self.assertIsNone(server._server_instructions())

        os.environ["ENABLE_SKILLS_TOOLS"] = "true"
        reg_on = DummyRegistry()
        register_tools(reg_on)
        self.assertIn("list_skills", reg_on.tools)
        self.assertIn("get_skill", reg_on.tools)
        self.assertIn("skill_usage_report", reg_on.tools)
        self.assertIsNotNone(server._server_instructions())
        self.assertIn("list_skills()", server._server_instructions())


if __name__ == "__main__":
    unittest.main()
