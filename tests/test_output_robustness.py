"""claude 의 출력이 꼴은 맞아 보여도 다루지 못하는 것 — 쓸 수 없는 글 · 보이지 않는 글 · 깊은 겹 · 직렬화의 실패.

- UTF-8 로 쓸 수 없는 글(짝 없는 서로게이트): 분석은 502 `invalid_answer` · 채팅은 502 `bad_output` · 장부는 `failed`.
  호출한 쪽은 언제나 응답을 받는다. 짝이 맞는 서로게이트(이모지)는 그대로 통과한다.
- 응답의 직렬화가 실패해도 연결을 끊지 않는다(마지막 방어선): 500 `internal` + 로그 한 줄
  `<요청ID 또는 ->:claude-runner:internal_error path=<경로> type=<예외 종류>` (내용 없음).
  시험하는 이음매: 라우트가 돌려주는 문서에 직렬화할 수 없는 값을 넣는다 — `UsageLedger.usage_view` 와
  `runner.server.run_claude` 를 바꿔치기한다.
- 분석의 글 칸은 보이는 글자가 하나라도 있어야 한다: 유니코드 범주 Z*(공백) · Cc(제어) · Cf(서식)만이면 거절.
  섞여 있으면 그대로 넘긴다. claude 에 주는 스키마는 그대로다(실행 자리의 검증이 더 엄격할 뿐).
- 실행 로그 줄: 실패면 `result=<결과> error=<코드>` — `error=` 는 `result=` 바로 뒤, `duration_ms=` 앞. 성공에는 없다.
- 아주 깊게 겹친 출력(봉투를 읽지 못함 — 봉투의 다른 칸이든 structured_output 안이든)은 502 `bad_output` · `failed`
  — 500 이 아니다. 읽을 수는 있는 깊이(2,000겹)의 structured_output 과 `result` 글 안의 깊은 것은 답의 꼴이라 `invalid_answer`.
"""
import json
import re
import subprocess
from unittest import mock

from tests.runner_test_case import FAKE_USAGE, RunnerTestCase
from tests.test_analysis_purpose import VALID_ANSWER, AnalysisTestCase, answer_with

LONE_SURROGATE = "\ud800"
EMOJI = "\U0001F600"
INVISIBLE_CHARACTERS = ("​", "﻿", "⁠", " ", "　", "\x00", "\t", "\n", " ", " ", "\r")


def ascii_envelope(**fields):
    """봉투를 ASCII 로(짝 없는 서로게이트도 \\ud800 꼴로 적힌다) — 가짜가 바이트로 낼 수 있게."""
    document = {"type": "result", "subtype": "success", "is_error": False, "result": "",
                "session_id": "fake-session", "usage": FAKE_USAGE}
    document.update(fields)
    return json.dumps(document, ensure_ascii=True)


def run_lines(output, request_id):
    return [line for line in output.splitlines() if line.startswith(f"{request_id}:claude-runner:run ")]


class AnalysisUnwritableTextTest(AnalysisTestCase):
    def assert_rejected_and_counted(self, request_id):
        result = self.analyze(request_id=request_id)
        self.assert_invalid_answer(result)
        rows = {row["request_id"]: row["result"] for row in self.usage()["recent"]}
        self.assertEqual(rows.get(request_id), "failed", f"쓸 수 없는 글의 답이 failed 로 남지 않았다: {rows}")

    def test_lone_surrogate_in_structured_output_is_invalid_answer(self):
        for index, answer in enumerate((answer_with(cause="원인" + LONE_SURROGATE),
                                        answer_with(remedy=LONE_SURROGATE + "대처"),
                                        answer_with(evidence=["근거", "a" + LONE_SURROGATE + "b"]))):
            with self.subTest(case=index):
                self.set_raw_output(ascii_envelope(structured_output=answer))
                self.assert_rejected_and_counted(f"surrogate-structured-{index}")

    def test_lone_surrogate_in_result_text_is_invalid_answer(self):
        cases = {
            "escaped inside the answer json": json.dumps(answer_with(cause="x" + LONE_SURROGATE), ensure_ascii=True),
            "raw in the result text": json.dumps(VALID_ANSWER, ensure_ascii=False).replace("CAUSE-MARKER", "CAUSE" + LONE_SURROGATE),
        }
        for index, (name, text) in enumerate(cases.items()):
            with self.subTest(case=name):
                self.set_raw_output(ascii_envelope(result=text))
                self.assert_rejected_and_counted(f"surrogate-result-{index}")

    def test_paired_surrogates_pass_unchanged(self):
        answer = answer_with(cause="원인 " + EMOJI, evidence=[EMOJI + " 근거"], remedy="대처 " + EMOJI)
        self.set_raw_output(ascii_envelope(structured_output=answer))
        status, payload = self.analyze()
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["answer"], answer)

    def test_runner_answers_normally_after_an_unwritable_answer(self):
        self.set_raw_output(ascii_envelope(structured_output=answer_with(cause=LONE_SURROGATE + "x")))
        self.assert_invalid_answer(self.analyze())
        self.answer_through_structured_output(VALID_ANSWER)
        self.assertEqual(self.analyze()[0], 200)


class ChatUnwritableTextTest(RunnerTestCase):
    def test_lone_surrogate_in_chat_result_is_bad_output(self):
        self.set_raw_output(ascii_envelope(result="x" + LONE_SURROGATE + "y"))
        result = self.run_claude(request_id="chat-surrogate-1")
        self.assert_error(result, 502, "bad_output")
        rows = {row["request_id"]: row["result"] for row in self.usage()["recent"]}
        self.assertEqual(rows, {"chat-surrogate-1": "failed"})
        self.assertEqual(self.usage()["total"]["today"], 1)

    def test_paired_surrogates_in_chat_pass(self):
        self.set_raw_output(ascii_envelope(result="답 " + EMOJI))
        status, payload = self.run_claude()
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["text"], "답 " + EMOJI)


class UnserializableResponseTest(RunnerTestCase):
    """마지막 방어선 — 라우트가 만든 문서를 직렬화하지 못해도 500 internal 로 답하고 연결을 끊지 않는다."""

    def assert_internal_with_one_line(self, request, prefix, path):
        with self.captured_output() as (standard_output, standard_error):
            status, payload = request()
        self.assert_error((status, payload), 500, "internal")
        lines = [line for line in standard_output.getvalue().splitlines() if ":internal_error" in line]
        self.assertEqual(len(lines), 1, f"직렬화 실패의 로그 줄이 하나가 아니다: {standard_output.getvalue().splitlines()}")
        self.assertRegex(lines[0], rf"^{re.escape(prefix)}:claude-runner:internal_error path={re.escape(path)} type=[A-Za-z_]\w*$")
        for leaked in ("UNSERIALIZABLE-MARKER", "Traceback", "surrogates not allowed"):
            self.assertNotIn(leaked, standard_output.getvalue() + standard_error.getvalue())
        self.assertEqual(self.health()[0], 200, "직렬화 실패 뒤 서버가 답하지 않는다")

    def test_unserializable_settings_document_is_500_not_a_dropped_connection(self):
        from runner.usage_ledger import UsageLedger
        for name, value in (("lone surrogate", "UNSERIALIZABLE-MARKER" + LONE_SURROGATE), ("object", object())):
            with self.subTest(case=name):
                with mock.patch.object(UsageLedger, "usage_view", lambda ledger, moment: {"bad": value}):
                    self.assert_internal_with_one_line(lambda: self.settings_request("GET", "/usage"), "-", "/usage")

    def test_unserializable_run_answer_is_500_with_the_request_id(self):
        from runner.claude_process import ClaudeResult
        unserializable = ClaudeResult(result="succeeded", text="UNSERIALIZABLE-MARKER" + LONE_SURROGATE, usage=None)
        with mock.patch("runner.server.run_claude", lambda *arguments, **keywords: unserializable):
            self.assert_internal_with_one_line(lambda: self.run_claude(request_id="unserializable-1"),
                                               "unserializable-1", "/runs")


class AnalysisInvisibleTextTest(AnalysisTestCase):
    def test_fields_of_only_invisible_characters_are_rejected(self):
        everything = "".join(INVISIBLE_CHARACTERS)
        cases = {f"cause {ord(character):04x}": answer_with(cause=character * 3) for character in INVISIBLE_CHARACTERS}
        cases.update({
            "cause of all of them": answer_with(cause=everything),
            "remedy of all of them": answer_with(remedy=everything),
            "evidence item of all of them": answer_with(evidence=["보이는 근거", everything]),
            "zero width space only remedy": answer_with(remedy="​"),
        })
        for name, answer in cases.items():
            with self.subTest(case=name):
                self.set_raw_output(ascii_envelope(structured_output=answer))
                self.assert_invalid_answer(self.analyze(), name)

    def test_one_visible_character_among_invisible_ones_passes_unchanged(self):
        mixed = "​﻿ 　\t원⁠\n"
        answer = answer_with(cause=mixed, remedy="​" + "x", evidence=["　a　"])
        self.set_raw_output(ascii_envelope(structured_output=answer))
        status, payload = self.analyze()
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["answer"], answer, "보이지 않는 글자를 다듬었다(그대로 넘겨야 한다)")

    def test_schema_given_to_claude_is_unchanged(self):
        from tests.test_analysis_purpose import ANALYSIS_ANSWER_SCHEMA
        self.answer_through_structured_output(VALID_ANSWER)
        self.assertEqual(self.analyze()[0], 200)
        arguments = self.records()[0]["argv"]
        self.assertEqual(json.loads(arguments[arguments.index("--json-schema") + 1]), ANALYSIS_ANSWER_SCHEMA)


class FailureCodeInLogLineTest(AnalysisTestCase):
    def capture(self, request, request_id):
        with self.captured_output() as (standard_output, _):
            request()
        lines = run_lines(standard_output.getvalue(), request_id)
        self.assertEqual(len(lines), 1, f"요청 한 건의 로그 줄이 하나가 아니다: {standard_output.getvalue().splitlines()}")
        return lines[0]

    def assert_failure_line(self, line, request_id, purpose, result, code):
        self.assertRegex(line, rf"^{re.escape(request_id)}:claude-runner:run purpose={purpose} result={result} "
                               rf"error={code} duration_ms=\d+")
        self.assertEqual(line.count("error="), 1)

    def test_analysis_invalid_answer_line_has_the_code(self):
        self.answer_through_structured_output(answer_with(recommended_action="run_shell"))
        line = self.capture(lambda: self.analyze(request_id="log-code-1"), "log-code-1")
        self.assert_failure_line(line, "log-code-1", "analysis", "failed", "invalid_answer")
        self.assertNotIn("run_shell", line)

    def test_chat_failures_have_their_codes(self):
        for mode, result, code in (("broken_json", "failed", "bad_output"), ("fail", "failed", "claude_failed"),
                                   ("sleep", "timed_out", "timeout")):
            with self.subTest(mode=mode):
                self.set_mode(mode)
                request_id = f"log-code-{mode.replace('_', '-')}"
                line = self.capture(lambda: self.run_claude(request_id=request_id), request_id)
                self.assert_failure_line(line, request_id, "chat", result, code)

    def test_internal_failure_has_the_internal_code(self):
        with mock.patch.object(subprocess, "Popen", side_effect=OSError("spawn failed")):
            line = self.capture(lambda: self.run_claude(request_id="log-code-internal"), "log-code-internal")
        self.assert_failure_line(line, "log-code-internal", "chat", "failed", "internal")

    def test_success_lines_have_no_code(self):
        self.answer_through_structured_output(VALID_ANSWER)
        analysis_line = self.capture(lambda: self.analyze(request_id="log-ok-analysis"), "log-ok-analysis")
        self.set_mode("json")
        chat_line = self.capture(lambda: self.run_claude(request_id="log-ok-chat"), "log-ok-chat")
        for line in (analysis_line, chat_line):
            self.assertIn("result=succeeded", line)
            self.assertNotIn("error=", line, f"성공의 줄에 error= 가 있다: {line}")


class DeepOutputTest(AnalysisTestCase):
    def deep_envelope(self, depth, where):
        opening, closing = "[" * depth, "]" * depth
        if where == "envelope":
            return ('{"type": "result", "is_error": false, "result": "", "usage": {}, "deep": '
                    + opening + closing + "}")
        return '{"type": "result", "is_error": false, "result": "", "usage": {}, "structured_output": ' + opening + closing + "}"

    def assert_bad_output_counted(self, request, request_id):
        result = request()
        self.assert_error(result, 502, "bad_output")
        rows = {row["request_id"]: row["result"] for row in self.usage()["recent"]}
        self.assertEqual(rows.get(request_id), "failed", f"깊은 출력이 failed 로 남지 않았다: {rows}")

    def test_deep_envelope_is_bad_output_for_analysis_and_chat(self):
        self.set_raw_output(self.deep_envelope(200_000, "envelope"))
        self.assert_bad_output_counted(lambda: self.analyze(request_id="deep-analysis-1"), "deep-analysis-1")
        self.assert_bad_output_counted(lambda: self.run_claude(request_id="deep-chat-1"), "deep-chat-1")

    def test_structured_output_too_deep_to_read_is_bad_output(self):
        # 봉투를 읽다 난 것 — 어느 칸이 깊은지 가르지 않는다
        self.set_raw_output(self.deep_envelope(200_000, "structured_output"))
        self.assert_bad_output_counted(lambda: self.analyze(request_id="deep-structured-1"), "deep-structured-1")

    def test_readable_but_deep_structured_output_is_invalid_answer(self):
        # 2,000겹은 파이썬 3.12 의 JSON 이 읽는다 — 읽은 뒤 꼴이 틀린 답이다(500 이 아니다)
        self.set_raw_output(self.deep_envelope(2_000, "structured_output"))
        self.assert_invalid_answer(self.analyze(request_id="deep-structured-2"))
        rows = {row["request_id"]: row["result"] for row in self.usage()["recent"]}
        self.assertEqual(rows.get("deep-structured-2"), "failed")

    def test_deep_json_inside_the_result_text_is_invalid_answer(self):
        self.set_raw_output(ascii_envelope(result="[" * 200_000 + "]" * 200_000))
        self.assert_invalid_answer(self.analyze())
