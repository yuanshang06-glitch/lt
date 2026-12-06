import unittest

from test_tasks import TaskRunnerFixture
import lt_task_runner as runner


class OwnerDecisionReplyTest(unittest.TestCase):
    def test_explicit_negative_replies_do_not_require_a_decision(self):
        for answer in ("无", "否", "不需要", "无需", "不用", "没有"):
            for suffix in ("", "。", ", 本轮已处理", "；继续下一步", "!"):
                with self.subTest(answer=answer, suffix=suffix):
                    self.assertIsNone(runner._decision_line(f"需要主人决定：{answer}{suffix}"))

    def test_negative_character_prefixes_leave_real_questions_intact(self):
        for question in ("无论选哪个都行吗？", "否决哪个方案？", "不需要等结果就可以发布吗？",
                         "无需审批的范围是哪一部分？", "不用旧版的话选哪个？", "没有备份时怎么处理？"):
            with self.subTest(question=question):
                line = f"需要主人决定：{question}"
                self.assertEqual(runner._decision_line(line), line)

    def test_markdown_and_later_decision(self):
        negative = "> - **需要主人决定：** **没有**。"
        positive = "> - **需要主人决定：** 请选择格式。"
        self.assertIsNone(runner._decision_line(negative))
        self.assertEqual(runner._decision_line(f"{negative}\n{positive}"), positive)

    def test_owner_help_lines_retain_their_existing_reply_rules(self):
        self.assertIsNone(runner._owner_help_line("需要主人出面：不需要出面。"))
        self.assertIsNone(runner._owner_help_line("需要主人出面：否。"))
        line = "需要主人出面：无。"
        self.assertEqual(runner._owner_help_line(line), line)


class TaskLT15Test(TaskRunnerFixture, unittest.TestCase):
    def test_explicit_negative_decision_permits_automatic_nudge(self):
        self.start(text="第一步已记录。\n需要主人决定：无。")
        self.tick(610)
        self.assertEqual(self.messages, [(self.worker, self.fixed)])
        self.assertEqual(self.incidents("主人决定"), [])
