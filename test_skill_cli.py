from __future__ import annotations

import argparse
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
SKILL_CLI = ROOT / ".agents" / "skills" / "bili-hardcore" / "scripts" / "bili_cli.py"
spec = importlib.util.spec_from_file_location("bili_skill_cli", SKILL_CLI)
assert spec is not None and spec.loader is not None
skill = importlib.util.module_from_spec(spec)
spec.loader.exec_module(skill)


class SkillTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.base = base
        patches = [
            mock.patch.object(skill, "CONFIG_DIR", base),
            mock.patch.object(skill, "AUTH_PATH", base / "auth.json"),
            mock.patch.object(skill, "CONFIG_PATH", base / "config.json"),
            mock.patch.object(skill, "TICKET_PATH", base / "ticket.json"),
            mock.patch.object(skill, "LOGIN_STATE_PATH", base / "login_state.json"),
            mock.patch.object(skill, "CHALLENGE_PATH", base / "challenge.json"),
            mock.patch.object(skill, "PENDING_PATH", base / "pending_question.json"),
            mock.patch.object(skill, "QUIZ_STATE_PATH", base / "quiz_state.json"),
            mock.patch.object(skill, "CACHE_PATH", base / "cache.json"),
            mock.patch.object(skill, "LOGIN_QR_PATH", base / "login_qr.png"),
            mock.patch.object(skill, "CAPTCHA_PATH", base / "captcha.jpg"),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        skill.write_private_json(
            skill.CONFIG_PATH,
            {"quiz": {"categories": "知识,文史", "min_delay": 0}},
        )

    def write_auth(self):
        skill.write_private_json(
            skill.AUTH_PATH,
            {"access_token": "token", "csrf": "csrf", "mid": "42", "cookie": "x=y"},
        )


class QrTests(SkillTestBase):
    @unittest.skipUnless(skill.qrcode is not None, "qrcode not installed")
    def test_qr_assets(self):
        assets = skill.build_qr_assets("https://example.com/qr")
        png = Path(assets["qr_png"])
        self.assertTrue(png.exists())
        self.assertTrue(png.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertGreater(len(png.read_bytes()), 100)
        self.assertIn("▀", assets["qr_ascii_dark_bg"])
        self.assertNotEqual(
            assets["qr_ascii_dark_bg"], assets["qr_ascii_light_bg"]
        )

    def test_parse_choice(self):
        self.assertEqual(skill.parse_choice("c"), "C")
        self.assertEqual(skill.parse_choice("B."), "B")
        self.assertIsNone(skill.parse_choice("AB"))
        self.assertIsNone(skill.parse_choice("H"))


class LoginTests(SkillTestBase):
    def test_login_start_and_poll(self):
        class FakeClient:
            def __init__(self):
                self.polls = 0

            def qr_auth_code(self):
                return {
                    "code": 0,
                    "data": {
                        "auth_code": "auth-code",
                        "url": "https://example.com/qr",
                    },
                }

            def qr_poll(self, auth_code):
                self.polls += 1
                if self.polls == 1:
                    return {"code": 86039, "message": "二维码尚未确认"}
                return {
                    "code": 0,
                    "data": {
                        "access_token": "access-123",
                        "refresh_token": "refresh-123",
                        "mid": 42,
                        "cookie_info": {
                            "cookies": [
                                {"name": "SESSDATA", "value": "sess"},
                                {"name": "bili_jct", "value": "csrf"},
                            ]
                        },
                    },
                }

        fake = FakeClient()
        qr_assets = {
            "qr_png": str(self.base / "qr.png"),
            "qr_ascii_dark_bg": "qr-dark",
            "qr_ascii_light_bg": "qr-light",
        }
        with (
            mock.patch.object(skill, "BiliClient", return_value=fake),
            mock.patch.object(skill, "build_qr_assets", return_value=qr_assets),
        ):
            start = skill.cmd_login_start(argparse.Namespace())
            self.assertTrue(start["ok"])
            self.assertIn("qr_png", start)
            self.assertTrue(skill.LOGIN_STATE_PATH.exists())
            self.assertEqual(skill.load_json(skill.LOGIN_STATE_PATH)["auth_code"], "auth-code")
            with mock.patch.object(skill.time, "sleep"):
                pending = skill.cmd_login_poll(argparse.Namespace(wait=0))
                self.assertEqual(pending["status"], "pending")
                done = skill.cmd_login_poll(argparse.Namespace(wait=0))
            self.assertEqual(done["status"], "logged_in")
            self.assertFalse(skill.LOGIN_STATE_PATH.exists())
            auth = skill.load_auth()
            self.assertEqual(auth["access_token"], "access-123")
            self.assertEqual(auth["csrf"], "csrf")

    def test_login_poll_without_session(self):
        out = skill.cmd_login_poll(argparse.Namespace(wait=0))
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], "no_login_session")


class FakeQuizClient:
    def __init__(self):
        self.questions = [
            {
                "id": 11,
                "question_num": 1,
                "question": "Q1 初唐四杰不包括谁？",
                "answers": [
                    {"ans_text": "王勃", "ans_hash": "h1a"},
                    {"ans_text": "李白", "ans_hash": "h1b"},
                ],
            },
            {
                "id": 12,
                "question_num": 100,
                "question": "Q2 史记的作者是谁？",
                "answers": [
                    {"ans_text": "司马迁", "ans_hash": "h2a"},
                    {"ans_text": "班固", "ans_hash": "h2b"},
                ],
            },
        ]
        self.correct = {11: 1, 12: 0}
        self.index = 0
        self.score = 0
        self.submitted: list[tuple[int, str]] = []
        self.captcha_submitted: list[tuple[str, str, str]] = []
        self.question_calls = 0

    def entry(self):
        return {
            "code": 0,
            "data": {"eligible": True, "stage": 1, "chance": 3},
        }

    def category(self):
        return {
            "code": 0,
            "data": {
                "categories": [
                    {"id": 2, "name": "知识"},
                    {"id": 6, "name": "文史"},
                ]
            },
        }

    def captcha(self):
        return {
            "code": 0,
            "data": {
                "type": "bilibili",
                "url": "https://example.com/captcha.jpg",
                "token": "cap-token",
            },
        }

    def submit_captcha(self, code, token, ids):
        self.captcha_submitted.append((code, token, ids))
        return {"code": 0, "message": "OK"}

    def question(self):
        self.question_calls += 1
        if self.index >= len(self.questions):
            return {"code": 41105, "message": "finished"}
        q = self.questions[self.index]
        return {
            "code": 0,
            "data": {
                **q,
                "start_time": 1700000000,
                "stage": 2,
            },
        }

    def submit_answer(self, qid, ans_hash, ans_text):
        q = self.questions[self.index]
        idx = next(
            i for i, answer in enumerate(q["answers"]) if answer["ans_hash"] == ans_hash
        )
        self.submitted.append((qid, ans_text))
        if idx == self.correct[qid]:
            self.score += 1
        self.index += 1
        return {"code": 0, "message": "OK"}

    def result(self):
        return {"code": 0, "data": {"score": self.score, "pass": self.score >= 2}}


class QuizFlowTests(SkillTestBase):
    def _fake_download(self, url, path, timeout=20):
        Path(path).write_bytes(b"fake-jpeg-data")

    def test_begin_captcha_answer_loop(self):
        self.write_auth()
        fake = FakeQuizClient()
        args = argparse.Namespace(categories="知识,文史", refresh=False)

        with (
            mock.patch.object(skill, "auth_client", return_value=fake),
            mock.patch.object(skill, "download_file", side_effect=self._fake_download),
        ):
            started = skill.cmd_begin(args)
            self.assertTrue(started["ok"])
            self.assertEqual(started["status"], "captcha")
            challenge = skill.load_json(skill.CHALLENGE_PATH)
            self.assertEqual(challenge["ids"], "2,6")
            self.assertEqual(challenge["categories"], ["知识", "文史"])

            q1 = skill.cmd_captcha_submit(argparse.Namespace(code="abcd"))
            self.assertTrue(q1["ok"])
            self.assertEqual(q1["status"], "question")
            self.assertEqual(q1["question_num"], 1)
            self.assertEqual(q1["options"][0]["label"], "A")
            self.assertEqual(fake.captcha_submitted, [("abcd", "cap-token", "2,6")])

            a1 = skill.cmd_answer(argparse.Namespace(choice="B"))
            # answer 成功后直接返回下一题，不再需要单独 next。
            self.assertEqual(a1["status"], "question")
            self.assertEqual(a1["question_num"], 100)
            self.assertTrue(a1["previous_answer"]["correct"])
            self.assertEqual(a1["previous_answer"]["score"], 1)
            self.assertEqual(fake.submitted[0], (11, "李白"))
            self.assertEqual(fake.question_calls, 2)

            a2 = skill.cmd_answer(argparse.Namespace(choice="A"))
            self.assertEqual(a2["status"], "finished")
            self.assertTrue(a2["correct"])
            self.assertEqual(a2["score"], 2)
            self.assertTrue(a2["passed"])
            self.assertFalse(skill.PENDING_PATH.exists())

            cache = skill.AnswerCache()
            self.assertEqual(cache.lookup("Q1 初唐四杰不包括谁？", ["王勃", "李白"])[0], 1)

    def test_wrong_captcha_refreshes_image(self):
        self.write_auth()
        fake = FakeQuizClient()

        class WrongCaptchaClient(FakeQuizClient):
            def submit_captcha(self, code, token, ids):
                return {"code": -105, "message": "验证码错误"}

        wrong = WrongCaptchaClient()
        with (
            mock.patch.object(skill, "auth_client", return_value=fake),
            mock.patch.object(skill, "download_file", side_effect=self._fake_download),
        ):
            skill.cmd_begin(argparse.Namespace(categories="知识,文史", refresh=False))
        with (
            mock.patch.object(skill, "auth_client", return_value=wrong),
            mock.patch.object(skill, "download_file", side_effect=self._fake_download),
        ):
            out = skill.cmd_captcha_submit(argparse.Namespace(code="bad"))
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], "captcha_failed")
        self.assertTrue(out["captcha_refreshed"])
        self.assertTrue(Path(out["captcha_image"]).exists())


if __name__ == "__main__":
    unittest.main()
