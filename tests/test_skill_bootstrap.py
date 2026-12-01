"""Validate skill bootstrap metadata and reference routing."""
import re
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / "skills" / "bsp"


class SkillBootstrapTests(unittest.TestCase):
    def test_description_is_utf8_and_human_readable(self):
        router = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        description = router.split("description: ", 1)[1].splitlines()[0].strip().strip("'\"")
        self.assertIn("БСП 3.1.11", description)
        self.assertIn("проверка методов и сигнатур", description)
        self.assertIn("задач только на платформе", description)

    def test_router_chooses_the_smallest_complete_integration(self):
        router = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        for cue in ("existing integration", "BSP behavior", "platform-only task",
                    "custom code only", "access checks", "data integrity"):
            with self.subTest(cue=cue):
                self.assertIn(cue, router)

    def test_router_routes_to_every_shipped_reference(self):
        router = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        routed = set(re.findall(r"`references/([a-z][a-z-]+\.md)`", router))
        shipped = {path.name for path in (SKILL / "references").glob("*.md")}
        self.assertEqual(routed, shipped)


if __name__ == "__main__":
    unittest.main()
