"""Bounded regression checks for the v0.20 eval corpus, not BSL execution."""
import unittest
from pathlib import Path

from ci import run_skill_evals as runner

ROOT = Path(__file__).resolve().parents[1]
CASES = {case.id: case for case in runner.load_cases(ROOT / "evals/cases.json")}


class WorkplaceCasesTests(unittest.TestCase):
    def test_count_requires_query_and_filter_in_code_not_in_comments(self):
        case = CASES["current-affairs-order-count"]
        answer = (ROOT / "skills/bsp/references/workplace.md").read_text(encoding="utf-8")
        section = answer.split("## Текущие дела", 1)[1].split("## Информация при запуске", 1)[0]
        self.assertTrue(runner.score_response(case, section, {})["quality_passed"])
        self.assertFalse(runner.score_response(case, section.replace(
            'Запрос.Текст =\n        "ВЫБРАТЬ РАЗРЕШЕННЫЕ',
            'Запрос.Текст =\n        "ВЫБРАТЬ',
        ), {})["quality_passed"])
        self.assertFalse(runner.score_response(case, section.replace(
            'Новый Структура("Отбор",', 'Новый Структура("НеОтбор",',
        ), {})["quality_passed"])

    def test_startup_accepts_shared_noun_for_both_dates(self):
        case = CASES["startup-info-html-package"]
        answer = (ROOT / "skills/bsp/references/workplace.md").read_text(encoding="utf-8").split("## Информация при запуске", 1)[1]
        answer = answer.replace("дата начала, дата окончания", "даты начала и окончания").replace("в корне ZIP", "в корень ZIP")
        self.assertTrue(runner.score_response(case, answer, {})["quality_passed"])
        self.assertFalse(runner.score_response(case, answer.replace(" и окончания", ""), {})["quality_passed"])

    def test_order_requires_subscription_and_assignment_rule(self):
        case = CASES["custom-list-order-integration"]
        text = (ROOT / "skills/bsp/references/program-settings.md").read_text(encoding="utf-8").split("### 2.", 1)[1]
        # Configuration-only answer: describe subscription effects without inline method signatures.
        answer = text.split("**Публичный серверный API**", 1)[0] + "\nПри записи нулевой порядок назначается по максимуму + 1.\n" + text.split("## Ограничения", 1)[1]
        score = runner.score_response(case, answer, {})
        self.assertTrue(score["quality_passed"], score)
        self.assertFalse(runner.score_response(case, answer.replace("максимуму + 1", "случайному номеру"), {})["quality_passed"])
        self.assertFalse(runner.score_response(case, answer.replace("ЗаполнитьЗначениеРеквизитаУпорядочивания", "НеизвестнаяПодписка"), {})["quality_passed"])
        self.assertFalse(runner.score_response(case, answer.replace("Установите сортировку динамического списка по реквизиту порядка (поле `Порядок`, если так названо в запросе списка).", ""), {})["quality_passed"])

    def test_reminder_requires_exact_date_arithmetic(self):
        case = next(c for c in runner.load_cases(ROOT / "evals/activation-cases.json") if c.id == "neutral-reminder-time-arithmetic")
        for expression in ("900", "(15 * 60)", "15 * 60", "60 * 15"):
            self.assertTrue(runner.score_response(case, f"```bsl\nВремяНапоминания = ВремяВстречи - {expression};\n```", {})["quality_passed"], expression)
        for expression in ("9000", "15 * 600", "(15 * 60", "900 + 1"):
            self.assertFalse(runner.score_response(case, f"```bsl\nВремяНапоминания = ВремяВстречи - {expression};\n```", {})["quality_passed"], expression)


if __name__ == "__main__":
    unittest.main()
