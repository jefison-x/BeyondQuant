import unittest

from packages.contracts.public_projection import project_public_answer_text


class PublicAnswerTests(unittest.TestCase):
    def test_ingress_failure_does_not_change_verified_prices_or_claim_permission_denial(self):
        answer = "600036.SH 收盘 10.00 元。补充查询：ACP_INGRESS_OBSERVATION_UNAVAILABLE。"
        public = project_public_answer_text(answer)
        self.assertEqual(public, "600036.SH 收盘 10.00 元。补充查询：本次读取状态无法确认。")
        self.assertEqual(project_public_answer_text(public), public)
