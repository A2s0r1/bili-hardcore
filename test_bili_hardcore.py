from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bili_hardcore as bh


class SigningTests(unittest.TestCase):
    def test_app_sign_is_sorted_and_stable(self):
        first = bh.app_sign([("b", "2"), ("a", "1")], ts=1700000000)
        second = bh.app_sign([("a", "1"), ("b", "2")], ts=1700000000)
        self.assertEqual(first, second)
        keys = [k for k, _ in first]
        self.assertEqual(keys[:-1], sorted(keys[:-1]))
        self.assertEqual(keys[-1], "sign")
        unsigned = bh.encode_pairs(first[:-1])
        import hashlib

        self.assertEqual(
            first[-1][1],
            hashlib.md5((unsigned + bh.APPSEC).encode()).hexdigest(),
        )

    def test_ticket_params_signature(self):
        params = bh.ticket_params(1700000000)
        values = dict(params)
        self.assertEqual(values["key_id"], "ec02")
        self.assertEqual(values["context[ts]"], "1700000000")
        self.assertEqual(len(values["hexsign"]), 64)


class LoginPollingTests(unittest.TestCase):
    def test_86039_is_treated_as_pending(self):
        self.assertIn(86039, bh.LOGIN_PENDING_CODES)
        self.assertIn(86090, bh.LOGIN_PENDING_CODES)
        self.assertIn(86101, bh.LOGIN_PENDING_CODES)
        self.assertNotIn(86038, bh.LOGIN_PENDING_CODES)

    def test_qr_login_keeps_polling_after_86039(self):
        class FakeQRClient(bh.BiliClient):
            def __init__(self):
                super().__init__(auth=None)
                self.polls = 0

            def fetch_ticket(self):
                return "ticket"

            def signed_post(self, url, params, auth=None):
                if url.endswith("/qrcode/auth_code"):
                    return {
                        "code": 0,
                        "data": {
                            "auth_code": "auth-code",
                            "url": "https://example.com/qr",
                        },
                    }
                if url.endswith("/qrcode/poll"):
                    self.polls += 1
                    if self.polls == 1:
                        return {"code": 86039, "message": "二维码尚未确认"}
                    return {
                        "code": 0,
                        "data": {
                            "access_token": "token-123",
                            "mid": 42,
                            "cookie_info": {
                                "cookies": [{"name": "bili_jct", "value": "csrf-1"}]
                            },
                        },
                    }
                raise AssertionError(url)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            client = FakeQRClient()
            out = io.StringIO()
            with (
                mock.patch.object(bh, "CONFIG_DIR", tmp_path),
                mock.patch.object(bh, "AUTH_PATH", tmp_path / "auth.json"),
                mock.patch.object(bh, "LOGIN_QR_PATH", tmp_path / "qr.png"),
                mock.patch.object(bh.time, "sleep"),
                contextlib.redirect_stdout(out),
            ):
                auth = client.qr_login(open_qr=False)
                saved = bh.load_auth()
            self.assertEqual(auth["access_token"], "token-123")
            self.assertEqual(saved["csrf"], "csrf-1")
            self.assertEqual(client.polls, 2)
            self.assertIn("二维码尚未确认", out.getvalue())


class ConfigTests(unittest.TestCase):
    def test_config_round_trip_and_category_normalization(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            with mock.patch.object(bh, "CONFIG_PATH", path):
                cfg = bh.load_config()
                cfg["llm"]["model"] = "my-model"
                cfg["llm"]["api_key"] = "key-123"
                cfg["quiz"]["categories"] = "文史,知识"
                bh.save_config(cfg)
                loaded = bh.load_config()
            self.assertEqual(loaded["llm"]["model"], "my-model")
            self.assertEqual(bh.configured_categories(loaded), ["文史", "知识"])
            self.assertTrue(bh.llm_is_configured(loaded))

    def test_setup_wizard_saves_answers(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            inputs = ["", "test-model", "", "", "文史,知识"]
            out = io.StringIO()
            with (
                mock.patch.object(bh, "CONFIG_PATH", path),
                mock.patch("builtins.input", side_effect=inputs),
                mock.patch.object(bh.getpass, "getpass", return_value="sk-test"),
                contextlib.redirect_stdout(out),
            ):
                cfg = bh.run_setup_wizard(test_connection=False)
                saved = bh.load_config()
            self.assertEqual(cfg["llm"]["model"], "test-model")
            self.assertEqual(saved["llm"]["api_key"], "sk-test")
            self.assertEqual(saved["llm"]["base_url"], bh.DEFAULT_LLM_BASE_URL)
            self.assertEqual(bh.configured_categories(saved), ["文史", "知识"])

    def test_placeholder_env_does_not_override_saved_key(self):
        cfg = bh.default_config()
        cfg["llm"].update(
            {"base_url": "https://saved.example/v1", "api_key": "sk-real", "model": "m"}
        )
        with mock.patch.dict(os.environ, {"LLM_API_KEY": "sk-..."}, clear=False):
            settings = bh.effective_llm_settings(cfg)["primary"]
        self.assertEqual(settings["api_key"], "sk-real")
        self.assertTrue(bh.llm_is_configured(cfg))

    def test_environment_overrides_saved_config(self):
        cfg = bh.default_config()
        cfg["llm"].update(
            {"base_url": "https://saved.example/v1", "api_key": "saved", "model": "saved"}
        )
        env = {
            "LLM_BASE_URL": "https://env.example/v1",
            "LLM_API_KEY": "env-key",
            "LLM_MODEL": "env-model",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            settings = bh.effective_llm_settings(cfg)["primary"]
        self.assertEqual(settings["base_url"], "https://env.example/v1")
        self.assertEqual(settings["api_key"], "env-key")
        self.assertEqual(settings["model"], "env-model")


class AnswerParsingTests(unittest.TestCase):
    def setUp(self):
        self.options = ["王勃", "杨炯", "卢照邻", "骆宾王"]

    def test_plain_json(self):
        idx, conf, reason = bh.parse_model_answer(
            '{"answer":"C","confidence":0.91,"reason":"测试"}', self.options
        )
        self.assertEqual(idx, 2)
        self.assertAlmostEqual(conf, 0.91)
        self.assertEqual(reason, "测试")

    def test_fenced_json(self):
        text = '```json\n{"answer": "B", "confidence": "0.6", "reason": "ok"}\n```'
        idx, conf, _ = bh.parse_model_answer(text, self.options)
        self.assertEqual(idx, 1)
        self.assertAlmostEqual(conf, 0.6)

    def test_option_text_instead_of_letter(self):
        idx, _, _ = bh.parse_model_answer(
            '{"answer":"骆宾王","confidence":0.7}', self.options
        )
        self.assertEqual(idx, 3)

    def test_letter_with_prefix(self):
        idx, _, _ = bh.parse_model_answer(
            '{"answer":"D. 骆宾王","confidence":0.7}', self.options
        )
        self.assertEqual(idx, 3)

    def test_non_json_fallback(self):
        idx, _, _ = bh.parse_model_answer("答案：B", self.options)
        self.assertEqual(idx, 1)

    def test_invalid_answer_raises(self):
        with self.assertRaises(ValueError):
            bh.parse_model_answer('{"answer":"Z"}', self.options)

    def test_messages_include_forbidden(self):
        messages = bh.build_messages("题干", self.options, forbidden_indices=[0, 2])
        user = messages[-1]["content"]
        self.assertIn("B. 杨炯", user)
        self.assertIn("A、C 已被确认是错误选项", user)


class CacheTests(unittest.TestCase):
    def test_key_is_option_order_independent(self):
        k1 = bh.cache_key("问题", ["甲", "乙"])
        k2 = bh.cache_key(" 问题 ", ["乙", "甲"])
        self.assertEqual(k1, k2)

    def test_record_and_lookup(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = bh.AnswerCache(Path(tmp) / "cache.json")
            q = "以下哪个是初唐四杰？"
            opts = ["甲", "乙", "丙", "丁"]
            self.assertEqual(cache.lookup(q, opts), (None, []))
            cache.record(q, opts, 1, correct=False)
            cache.record(q, opts, 3, correct=True)
            idx, wrong = cache.lookup(q, list(reversed(opts)))
            # 反转后“丁”的下标是 0。
            self.assertEqual(idx, 0)
            # 原选项“乙”反转后的下标是 2。
            self.assertIn(2, wrong)

    def test_cache_persists(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cache.json"
            first = bh.AnswerCache(path)
            first.record("q", ["a", "b"], 0, correct=True)
            second = bh.AnswerCache(path)
            self.assertEqual(second.lookup("q", ["a", "b"])[0], 0)


class CategoryTests(unittest.TestCase):
    def test_select_by_name_and_substring(self):
        cats = [
            {"id": 1, "name": "动画/漫画"},
            {"id": 2, "name": "知识"},
            {"id": 6, "name": "文史"},
            {"id": 7, "name": "游戏"},
        ]
        selected = bh.select_categories(cats, ["知识", "文史"])
        self.assertEqual([c["id"] for c in selected], [2, 6])

    def test_unknown_category_raises(self):
        cats = [{"id": 2, "name": "知识"}]
        with self.assertRaises(bh.BiliError):
            bh.select_categories(cats, ["不存在"])

    def test_more_than_three_raises(self):
        cats = [{"id": i, "name": str(i)} for i in range(4)]
        with self.assertRaises(bh.BiliError):
            bh.select_categories(cats, ["0", "1", "2", "3"])


class FakeLLM:
    def __init__(self, answers):
        self.answers = answers
        self.config = bh.LLMConfig("http://example.invalid", "key", "fake-model")

    def chat(self, messages, **kwargs):
        # 题目编号由测试数据里的题干包含，例如 “Q1”。
        user = messages[-1]["content"]
        for key, answer in self.answers.items():
            if key in user:
                return json.dumps({"answer": answer, "confidence": 0.99})
        return json.dumps({"answer": "A", "confidence": 0.5})


class FakeClient:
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
                "question_num": 2,
                "question": "Q2 史记的作者是谁？",
                "answers": [
                    {"ans_text": "司马迁", "ans_hash": "h2a"},
                    {"ans_text": "班固", "ans_hash": "h2b"},
                ],
            },
            {
                "id": 13,
                "question_num": 100,
                "question": "Q3 红楼梦的作者是谁？",
                "answers": [
                    {"ans_text": "曹雪芹", "ans_hash": "h3a"},
                    {"ans_text": "吴承恩", "ans_hash": "h3b"},
                ],
            },
        ]
        # Q1 的正确选项是 B，Q2 是 A，Q3 故意让模型答错（选 B）。
        self.correct = {11: 1, 12: 0, 13: 0}
        self.index = 0
        self.score = 0
        self.submitted = []

    def question(self):
        if self.index >= len(self.questions):
            return {"code": bh.CODE_FINISHED, "message": "done"}
        q = self.questions[self.index]
        return {"code": 0, "data": {**q, "stage": 2}}

    def submit_answer(self, qid, ans_hash, ans_text):
        q = self.questions[self.index]
        self.submitted.append((qid, ans_hash, ans_text))
        # 判断提交的是正确选项：按哈希反查下标。
        idx = next(
            i for i, a in enumerate(q["answers"]) if a["ans_hash"] == ans_hash
        )
        if idx == self.correct[qid]:
            self.score += 1
        self.index += 1
        return {"code": 0, "message": "OK"}

    def result(self):
        return {"code": 0, "data": {"score": self.score, "pass": self.score >= 2}}

    def member_info(self):
        return {"code": 0, "data": {"senior_member": int(self.score >= 2)}}


class CheckCommandTests(unittest.TestCase):
    def test_check_does_not_start_or_submit(self):
        class ReadOnlyFakeClient:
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

            def submit_captcha(self, *args, **kwargs):
                raise AssertionError("check 不应提交验证码")

            def submit_answer(self, *args, **kwargs):
                raise AssertionError("check 不应提交答案")

            def question(self):
                raise AssertionError("check 不应取题")

            def qr_login(self, *args, **kwargs):
                raise AssertionError("已有登录态时不应重新扫码")

        args = bh.default_run_args()
        args.no_open = True
        args.test_llm = False
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(bh, "CONFIG_PATH", Path(tmp) / "config.json"),
                mock.patch.object(bh, "make_client", return_value=ReadOnlyFakeClient()),
                mock.patch.object(bh, "load_auth", return_value={"access_token": "x"}),
                contextlib.redirect_stdout(out),
            ):
                rc = bh.cmd_check(args)
        self.assertEqual(rc, 0)
        self.assertIn("未开始新的答题", out.getvalue())
        self.assertIn("知识", out.getvalue())
        self.assertIn("文史", out.getvalue())


class AnswerLoopTests(unittest.TestCase):
    def test_loop_scores_and_caches(self):
        client = FakeClient()
        llm = FakeLLM({"Q1": "B", "Q2": "A", "Q3": "B"})
        with tempfile.TemporaryDirectory() as tmp:
            cache = bh.AnswerCache(Path(tmp) / "cache.json")
            with mock.patch.object(bh, "RESULT_PATH", Path(tmp) / "result.json"):
                final = bh.answer_loop(
                    client, cache, llm, None, min_delay=0, initial_score=0
                )
            self.assertIsNotNone(final)
            self.assertEqual(final["score"], 2)
            # 前两题正确，第三题错误；选择结果写入缓存。
            self.assertEqual(cache.lookup("Q1 初唐四杰不包括谁？", ["王勃", "李白"])[0], 1)
            self.assertEqual(cache.lookup("Q2 史记的作者是谁？", ["司马迁", "班固"])[0], 0)
            idx, wrong = cache.lookup("Q3 红楼梦的作者是谁？", ["曹雪芹", "吴承恩"])
            self.assertIsNone(idx)
            self.assertEqual(wrong, [1])
            self.assertTrue(Path(tmp, "result.json").exists())

    def test_cache_avoids_llm_call(self):
        client = FakeClient()
        client.correct = {11: 1, 12: 0, 13: 0}
        with tempfile.TemporaryDirectory() as tmp:
            cache = bh.AnswerCache(Path(tmp) / "cache.json")
            cache.record("Q1 初唐四杰不包括谁？", ["王勃", "李白"], 1, correct=True)
            cache.record("Q2 史记的作者是谁？", ["司马迁", "班固"], 0, correct=True)
            cache.record("Q3 红楼梦的作者是谁？", ["曹雪芹", "吴承恩"], 0, correct=True)
            called = {"n": 0}

            class FailingLLM(FakeLLM):
                def chat(self, messages, **kwargs):
                    called["n"] += 1
                    return super().chat(messages, **kwargs)

            with mock.patch.object(bh, "RESULT_PATH", Path(tmp) / "result.json"):
                final = bh.answer_loop(
                    client,
                    cache,
                    FailingLLM({}),
                    None,
                    min_delay=0,
                    initial_score=0,
                )
            self.assertEqual(final["score"], 3)
            self.assertEqual(called["n"], 0)


if __name__ == "__main__":
    unittest.main()
