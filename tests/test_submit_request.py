"""The Plan and Apply job requests, through the real OCI SDK down to the HTTP layer.

The earlier tests replaced the SDK's `call_api`, so the request body was never serialized and a
response model used as a request model went unnoticed: on the Micro every submission failed
inside the SDK before anything was sent. Here only the HTTP session is replaced. No request
leaves this process.
"""

import contextlib
import io
import json
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from oci._vendor import requests  # the copy the SDK itself uses and catches errors from

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
import micro_retry as micro  # noqa: E402
import oci_retry as retry  # noqa: E402
import test_oci_retry as base  # noqa: E402
from test_micro_retry import NOW as RUN_NOW, MicroCase  # noqa: E402

import oci  # noqa: E402

# Other suites leave a read-only guard on the SDK's BaseClient.call_api. These tests need the
# SDK's own function: taken here at import time, before any test has run, and checked.
SDK_CALL_API = oci.base_client.BaseClient.call_api
assert not hasattr(SDK_CALL_API, "read_only_guard"), "the SDK was already patched at import"


class RealSdkCase(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(oci.base_client.BaseClient, "call_api", SDK_CALL_API)
        patcher.start()
        self.addCleanup(patcher.stop)


STACK = "ocid1.ormstack.oc1.ap-osaka-1.aaaaaaaafixturestackid"
PLAN_ID = "ocid1.ormjob.oc1.ap-osaka-1.aaaaaaaafixtureplanid"
JOBS_URL = f"https://resourcemanager.{retry.REGION}.oraclecloud.com/20180917/jobs"


def response(status, body):
    answer = requests.Response()
    answer.status_code = status
    answer._content = json.dumps(body).encode()
    answer.headers["content-type"] = "application/json"
    answer.headers["opc-request-id"] = "fixture-request"
    answer.url = JOBS_URL
    return answer


class Wire:
    """Stands in for the HTTP session of a real ResourceManagerClient."""

    def __init__(self, fail=None):
        self.sent, self.fail = [], fail

    def __call__(self, method, url, **kwargs):
        headers = dict(kwargs.get("headers") or {})
        body = json.loads(kwargs.get("data") or "null")
        self.sent.append(NS(method=method, url=url, body=body, headers=headers))
        if isinstance(self.fail, BaseException):
            raise self.fail
        if self.fail:
            return response(self.fail, {"code": "FixtureError", "message": f"secret {STACK}"})
        details = body["jobOperationDetails"]
        return response(200, {"id": "ocid1.ormjob.oc1.ap-osaka-1.aaaaaaaafixturenewjob",
                              "stackId": body["stackId"], "displayName": body["displayName"],
                              "operation": details["operation"], "lifecycleState": "ACCEPTED"})


def adapter(fail=None, read_only=False, breaker=False):
    """retry.OCI with a real SDK client; only the session's request function is replaced.

    The SDK's circuit breaker is shared by every client of one service in a process and opens
    after repeated failures, so it is switched off here unless a test asks for it."""
    import oci

    api = object.__new__(retry.OCI)
    api.oci, api.stack_id, api.read_only = oci, STACK, read_only
    signer = Mock(spec=oci.auth.signers.SecurityTokenSigner)
    options = {} if breaker else {
        "circuit_breaker_strategy": oci.circuit_breaker.NoCircuitBreakerStrategy()}
    api.rm = oci.resource_manager.ResourceManagerClient(
        {"region": retry.REGION}, signer=signer, timeout=(3, 8),
        retry_strategy=oci.retry.NoneRetryStrategy(), **options)
    wire = Wire(fail)
    api.rm.base_client.session.request = wire
    return api, wire


class SdkSerializationTests(RealSdkCase):
    def test_sdk_is_the_pinned_version(self):
        import oci

        pinned = re.search(r"^oci==(\S+)$", (ROOT / "requirements.txt").read_text(), re.M).group(1)
        self.assertEqual((oci.__version__, pinned), ("2.192.0", "2.192.0"))

    def test_plan_request_body_and_retry_token(self):
        api, wire = adapter()
        job = api.submit("PLAN", "oci-micro-fixture-name")
        self.assertEqual(len(wire.sent), 1)
        sent = wire.sent[0]
        self.assertEqual((sent.method, sent.url), ("POST", JOBS_URL))
        self.assertEqual(sent.body, {"stackId": STACK, "displayName": "oci-micro-fixture-name",
                                     "jobOperationDetails": {"operation": "PLAN"}})
        self.assertEqual(sent.headers["opc-retry-token"], "oci-micro-fixture-name")
        self.assertEqual((job.operation, job.display_name, job.stack_id),
                         ("PLAN", "oci-micro-fixture-name", STACK))

    def test_apply_request_references_exactly_the_validated_plan(self):
        api, wire = adapter()
        job = api.submit("APPLY", "oci-micro-fixture-apply", PLAN_ID)
        self.assertEqual(len(wire.sent), 1)
        sent = wire.sent[0]
        self.assertEqual(sent.body, {
            "stackId": STACK, "displayName": "oci-micro-fixture-apply",
            "jobOperationDetails": {"operation": "APPLY",
                                    "executionPlanStrategy": "FROM_PLAN_JOB_ID",
                                    "executionPlanJobId": PLAN_ID}})
        self.assertEqual(sent.headers["opc-retry-token"], "oci-micro-fixture-apply")
        self.assertEqual(job.operation, "APPLY")
        # never an Apply that plans by itself or picks "the latest" plan
        self.assertNotIn("AUTO_APPROVED", json.dumps(sent.body))
        self.assertNotIn("LATEST", json.dumps(sent.body))

    def test_read_only_adapter_never_reaches_the_wire(self):
        api, wire = adapter(read_only=True)
        for operation, plan in (("PLAN", None), ("APPLY", PLAN_ID)):
            with self.assertRaises(retry.Halt):
                api.submit(operation, "oci-micro-x", plan)
        self.assertEqual(wire.sent, [])


class PrepareTests(RealSdkCase):
    """prepare() proves the request can be formed. It sends nothing."""

    def test_prepare_sends_nothing_for_plan_and_apply(self):
        api, wire = adapter()
        api.prepare("PLAN", "oci-micro-a")
        api.prepare("APPLY", "oci-micro-b", PLAN_ID)
        self.assertEqual(wire.sent, [])

    def test_response_model_in_a_request_is_caught_before_anything_is_sent(self):
        """The defect found on the Micro, reproduced: PlanJobOperationDetails is what OCI
        returns; a request needs CreatePlanJobOperationDetails."""
        import oci

        models = oci.resource_manager.models
        for wrong, operation, plan in ((models.PlanJobOperationDetails, "PLAN", None),
                                       (models.ApplyJobOperationDetails, "APPLY", PLAN_ID)):
            api, wire = adapter()
            good = api.job_request

            def broken(op, name, plan_id=None, wrong=wrong, good=good):
                request = good(op, name, plan_id)
                request.job_operation_details = wrong()
                return request
            api.job_request = broken
            with self.assertRaises(TypeError):
                api.prepare(operation, "oci-micro-x", plan)
            self.assertEqual(wire.sent, [])

    def test_prepare_refuses_a_body_other_than_the_expected_one(self):
        api, wire = adapter()
        good = api.job_request

        def other_plan(operation, name, plan_id=None):
            return good(operation, name, "ocid1.ormjob.oc1..another")
        api.job_request = other_plan
        with self.assertRaises(ValueError):
            api.prepare("APPLY", "oci-micro-x", PLAN_ID)
        self.assertEqual(wire.sent, [])

    def test_read_only_adapter_cannot_prepare(self):
        api, wire = adapter(read_only=True)
        with self.assertRaises(retry.Halt):
            api.prepare("PLAN", "oci-micro-x")


def runner(kind, api, state=None):
    store = Mock(data=state if state is not None else {})
    now = time.monotonic()
    return kind(store, api, base.TARGET, {}, now + 600, now + 700), store


def submit(run, operation, plan_id=None):
    """(error or None, what the run printed)."""
    out, error = io.StringIO(), None
    with contextlib.redirect_stdout(out):
        try:
            run.submit(operation, plan_id)
        except (retry.Halt, retry.Ambiguous) as caught:
            error = caught
    return error, out.getvalue()


class SubmitFlowTests(RealSdkCase):
    """Retry.submit in both operating modes, on the real SDK path."""

    MODES = ((retry.Retry, "oci-retry-"), (micro.BoundedRetry, "oci-micro-"))

    def test_plan_and_apply_are_sent_once_under_the_recorded_name(self):
        for kind, prefix in self.MODES:
            api, wire = adapter()
            run, store = runner(kind, api)
            error, printed = submit(run, "PLAN")
            self.assertIsNone(error, printed)
            pending = store.data["pending"]
            self.assertTrue(pending["name"].startswith(prefix))
            self.assertEqual(len(wire.sent), 1)
            self.assertEqual(wire.sent[0].body["displayName"], pending["name"])
            self.assertEqual(wire.sent[0].headers["opc-retry-token"], pending["name"])
            self.assertTrue(pending["id"].startswith("ocid1.ormjob."))
            self.assertNotIn("attempts", store.data)           # a Plan is not an Apply attempt
            api2, wire2 = adapter()
            run2, store2 = runner(kind, api2)
            error, printed = submit(run2, "APPLY", PLAN_ID)
            self.assertIsNone(error, printed)
            self.assertEqual(wire2.sent[0].body["jobOperationDetails"]["executionPlanJobId"], PLAN_ID)
            self.assertEqual((store2.data["attempts"], store2.data["pending"]["plan_id"]),
                             (1, PLAN_ID))
            self.assertEqual(printed, "")

    def test_write_ahead_record_exists_before_the_request_leaves(self):
        api, wire = adapter()
        run, store = runner(micro.BoundedRetry, api)
        seen = []
        original = api.rm.base_client.session.request

        def watching(method, url, **kwargs):
            seen.append((dict(store.data.get("pending") or {}), store.save.call_count))
            return original(method, url, **kwargs)
        api.rm.base_client.session.request = watching
        submit(run, "APPLY", PLAN_ID)
        pending, saves = seen[0]
        self.assertEqual((pending["operation"], pending["plan_id"]), ("APPLY", PLAN_ID))
        self.assertNotIn("id", pending)
        self.assertGreaterEqual(saves, 1)

    def test_micro_run_never_sends_the_same_operation_twice(self):
        api, wire = adapter()
        run, store = runner(micro.BoundedRetry, api)
        self.assertIsNone(submit(run, "PLAN")[0])
        with self.assertRaises(micro.RunLimit):
            run.submit("PLAN")
        self.assertEqual(len(wire.sent), 1)

    def test_local_request_error_halts_with_no_pending_record_and_nothing_sent(self):
        import oci

        for kind, prefix in self.MODES:
            for operation, plan in (("PLAN", None), ("APPLY", PLAN_ID)):
                api, wire = adapter()
                good = api.job_request

                def broken(op, name, plan_id=None, good=good):
                    request = good(op, name, plan_id)
                    request.job_operation_details = oci.resource_manager.models.PlanJobOperationDetails()
                    return request
                api.job_request = broken
                run, store = runner(kind, api)
                error, printed = submit(run, operation, plan)
                self.assertIsInstance(error, retry.Halt)
                self.assertEqual(error.args[0], "SUBMIT_INVALID")
                self.assertEqual(wire.sent, [])
                self.assertNotIn("pending", store.data)        # nothing was sent, nothing to wait for
                self.assertNotIn("attempts", store.data)
                store.save.assert_not_called()
                self.assertRegex(printed, rf"^submit_error stage=prepare operation={operation} "
                                          r"type=TypeError status=- code=- at=base_client\.py:\d+\n$")

    def test_existing_pending_record_is_not_touched_by_a_local_error(self):
        api, wire = adapter()
        api.job_request = Mock(side_effect=AttributeError("models"))
        earlier = {"name": "oci-micro-earlier", "operation": "PLAN", "time": retry.timestamp()}
        run, store = runner(micro.BoundedRetry, api, {"pending": dict(earlier)})
        error, printed = submit(run, "PLAN")
        self.assertEqual(error.args[0], "SUBMIT_INVALID")
        self.assertEqual(store.data["pending"], earlier)
        self.assertIn("type=AttributeError", printed)

    def test_unclear_outcomes_keep_the_pending_record(self):
        """Timeouts, lost answers, 409 and 5xx: the request may have been accepted."""
        unclear = (requests.exceptions.ReadTimeout("read"), requests.exceptions.ConnectionError("reset"),
                   409, 429, 500, 502, 503, 504)
        for kind, prefix in self.MODES:
            for failure in unclear:
                for operation, plan in (("PLAN", None), ("APPLY", PLAN_ID)):
                    api, wire = adapter(failure)
                    run, store = runner(kind, api)
                    error, printed = submit(run, operation, plan)
                    self.assertIsInstance(error, retry.Ambiguous, f"{failure} {printed}")
                    self.assertEqual(len(wire.sent), 1)
                    pending = store.data["pending"]
                    self.assertEqual(pending["operation"], operation)
                    self.assertNotIn("id", pending)
                    self.assertIn(f"submit_error stage=send operation={operation} ", printed)

    def test_type_error_after_the_request_left_is_not_treated_as_unsent(self):
        """The same exception type as the local defect, but raised once the request is out:
        the job may exist, so the record stays and nothing is released for a new attempt."""
        for error_type in (TypeError, ValueError, KeyError):
            api, wire = adapter(error_type("after send"))
            run, store = runner(micro.BoundedRetry, api)
            error, printed = submit(run, "APPLY", PLAN_ID)
            self.assertIsInstance(error, retry.Ambiguous)
            self.assertEqual(len(wire.sent), 1)
            self.assertEqual(store.data["pending"]["operation"], "APPLY")
            self.assertEqual(store.data["attempts"], 1)
            self.assertIn(f"stage=send operation=APPLY type={error_type.__name__}", printed)

    def test_refusals_by_oci_still_halt_as_before(self):
        for status, result in ((401, "AUTH_ERROR"), (403, "PERMISSION_ERROR"), (404, "PERMISSION_ERROR")):
            api, wire = adapter(status)
            run, store = runner(micro.BoundedRetry, api)
            error, printed = submit(run, "PLAN")
            self.assertIsInstance(error, retry.Halt)
            self.assertEqual(error.args[0], result)
            self.assertIn(f"stage=send operation=PLAN type=ServiceError status={status} "
                          "code=FixtureError", printed)

    def test_log_line_carries_no_identifier_message_or_secret(self):
        for failure in (500, 404, requests.exceptions.ReadTimeout(f"secret {STACK}")):
            api, wire = adapter(failure)
            run, store = runner(micro.BoundedRetry, api)
            error, printed = submit(run, "APPLY", PLAN_ID)
            for secret in (STACK, PLAN_ID, "secret", "ocid1"):
                self.assertNotIn(secret, printed)
            # The request number OCI gave its answer is the one value of the response that is
            # logged (approved 2026-11-27): it identifies the call, not a resource.
            self.assertRegex(printed, r"^submit_error stage=send operation=APPLY type=\w+ "
                                      r"status=(\d{3}|-) code=[\w.-]+ at=[\w.]+:\d+ "
                                      r"request_id=(fixture-request|-) "
                                      r"(wait_headers=none|[a-z-]+=[\w./:,-]+)\n$")

    def test_new_result_is_terminal_and_explained_in_both_modes(self):
        self.assertIn("SUBMIT_INVALID", retry.TERMINAL)
        for reasons in (retry.REASONS, micro.REASONS):
            self.assertIn("보낸 요청은 없습니다", reasons["SUBMIT_INVALID"])
        with tempfile.NamedTemporaryFile("r", suffix=".md") as out:   # the GitHub Actions report
            retry.summary({"GITHUB_STEP_SUMMARY": out.name}, {"halt": "SUBMIT_INVALID"},
                          "SUBMIT_INVALID", None, retry.utcnow())
            text = out.read()
        self.assertIn("결과 · SUBMIT_INVALID · Job 요청을 만들지 못했습니다", text)
        self.assertIn("중단 · SUBMIT_INVALID", text)


class OnlyPlanAndApplyOnTheConfiguredStackTests(RealSdkCase):
    """With the stack condition gone from the IAM policy, this is what binds the job requests:
    the program can form only a PLAN or an APPLY, and only for the stack it was configured
    with. Anything else stops before a request exists."""

    OTHER = "ocid1.ormstack.oc1.ap-osaka-1.aaaaaaaaanotherstack"

    def test_no_other_operation_can_be_prepared_or_sent(self):
        for operation in ("DESTROY", "IMPORT_TF_STATE", "PLAN_ROLLBACK", "APPLY_ROLLBACK",
                          "destroy", "plan", "", None):
            api, wire = adapter()
            with self.assertRaises(ValueError):
                api.prepare(operation, "oci-micro-x", PLAN_ID)
            for kind, prefix in SubmitFlowTests.MODES:
                api, wire = adapter()
                run, store = runner(kind, api)
                error, printed = submit(run, operation, PLAN_ID)
                self.assertIsInstance(error, retry.Halt, operation)
                self.assertEqual(error.args[0], "SUBMIT_INVALID")
                self.assertEqual(wire.sent, [])
                self.assertNotIn("pending", store.data)

    def test_apply_needs_the_validated_plan_id(self):
        api, wire = adapter()
        for plan in (None, ""):
            with self.assertRaises(ValueError):
                api.prepare("APPLY", "oci-micro-x", plan)
        self.assertEqual(wire.sent, [])

    def test_request_for_another_stack_is_refused_before_it_is_sent(self):
        for operation, plan in (("PLAN", None), ("APPLY", PLAN_ID)):
            api, wire = adapter()
            good = api.job_request

            def elsewhere(op, name, plan_id=None, good=good):
                request = good(op, name, plan_id)
                request.stack_id = self.OTHER
                return request
            api.job_request = elsewhere
            with self.assertRaises(ValueError):
                api.prepare(operation, "oci-micro-x", plan)
            run, store = runner(micro.BoundedRetry, api)
            error, printed = submit(run, operation, plan)
            self.assertEqual(error.args[0], "SUBMIT_INVALID")
            self.assertEqual(wire.sent, [])

    def test_every_sent_request_names_the_configured_stack(self):
        for operation, plan in (("PLAN", None), ("APPLY", PLAN_ID)):
            api, wire = adapter()
            run, store = runner(micro.BoundedRetry, api)
            self.assertIsNone(submit(run, operation, plan)[0])
            self.assertEqual([sent.body["stackId"] for sent in wire.sent], [STACK])
            self.assertEqual(wire.sent[0].body["jobOperationDetails"]["operation"], operation)

    def test_answer_for_another_stack_or_operation_halts(self):
        """OCI answering with a different stack or operation is never accepted as ours."""
        api, wire = adapter()
        original = api.rm.base_client.session.request

        def other_stack(method, url, **kwargs):
            answer = original(method, url, **kwargs)
            body = json.loads(answer._content)
            body["stackId"] = self.OTHER
            answer._content = json.dumps(body).encode()
            return answer
        api.rm.base_client.session.request = other_stack
        run, store = runner(micro.BoundedRetry, api)
        error, printed = submit(run, "PLAN")
        self.assertIsInstance(error, retry.Halt)
        self.assertEqual(error.args[0], "UNKNOWN_ERROR")

    def test_program_source_has_no_other_job_kind(self):
        """Only two operation names reach submit(), and no destroy or import model is used."""
        for name in ("oci_retry.py", "micro_retry.py"):
            source = (ROOT / "scripts" / name).read_text()
            self.assertEqual(set(re.findall(r"""\.submit\(\s*["'](\w+)["']""", source)) - {"PLAN", "APPLY"},
                             set(), name)
            for word in ("Destroy", "DESTROY", "ImportTfState", "Rollback", "delete_stack",
                         "update_stack", "create_stack", "cancel_job"):
                self.assertNotIn(word, source, name)

    def test_changed_stack_or_target_halts_before_any_request(self):
        """The state file is bound to the stack and target it was first used with."""
        api, wire = adapter()
        api.inspect = Mock(return_value=([], False, [], []))
        api.jobs = Mock(return_value=[])
        run, store = runner(micro.BoundedRetry, api, {"binding": "0" * 64})
        with self.assertRaises(retry.Halt):
            run.run()
        self.assertEqual(wire.sent, [])
        api.inspect.assert_not_called()


class MicroRunTests(MicroCase):
    """Whole timer ticks of the shipped Micro runner (fake OCI, real state files)."""

    def test_local_request_error_halts_alerts_once_and_never_retries(self):
        self.api.errors["prepare"] = TypeError(f"Field job_operation_details {STACK}")
        self.assertEqual(self.go(), 1)
        state = self.state()
        self.assertEqual(state["halt"], "SUBMIT_INVALID")
        self.assertNotIn("pending", state)
        self.assertNotIn("attempts", state)
        self.assertEqual(self.api.submitted, [])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("SUBMIT_INVALID", self.sent[0])
        self.assertIn("자동 재시도 HALT", self.sent[0])
        printed = self.output.getvalue()
        self.assertRegex(printed, r"submit_error stage=prepare operation=PLAN type=TypeError "
                                  r"status=- code=- at=test_micro_retry\.py:\d+")
        self.assertIn("result=SUBMIT_INVALID", printed)
        self.assertNotIn(STACK, printed + "\n".join(self.sent))
        for after in (20, 20, 20):                             # later ticks: stopped, silent
            self.assertEqual(self.go(after=after), 0)
        self.assertEqual(self.api.submitted, [])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.state()["halt"], "SUBMIT_INVALID")
        self.assertEqual(self.made, 0)                         # no OCI client is even created

    def test_halt_stands_when_telegram_cannot_be_reached(self):
        self.api.errors["prepare"] = TypeError("local")
        with patch.object(retry, "utcnow", return_value=RUN_NOW), \
                patch.object(retry, "open_request", side_effect=OSError("telegram down")), \
                patch.object(micro, "make_api", return_value=self.api), \
                contextlib.redirect_stdout(self.output):
            self.assertEqual(micro.main(["run"], self.env), 1)
        state = self.state()
        self.assertEqual((state["halt"], state["notify_failures"]), ("SUBMIT_INVALID", 1))
        self.assertNotIn("pending", state)
        self.assertEqual(self.go(after=20), 0)                 # still halted on the next tick
        self.assertEqual((self.api.submitted, self.made), ([], 0))

    def test_unclear_plan_submission_is_protected_then_released_once(self):
        """The 20 minute tick after an unanswered Plan request must not send another one.
        After 30 minutes the unseen Plan (which creates nothing) is released, and the tick
        after that sends exactly one new Plan."""
        self.api.errors["submit"] = TimeoutError(f"no answer {STACK}")
        self.assertEqual(self.go(), 0)
        first = self.state()["pending"]
        self.assertEqual((first["operation"], self.state()["last"]), ("PLAN", "JOB_IN_PROGRESS"))
        self.assertNotIn("halt", self.state())
        self.assertRegex(self.output.getvalue(), r"submit_error stage=send operation=PLAN "
                                                 r"type=TimeoutError status=- code=- at=")
        self.assertNotIn(STACK, self.output.getvalue())
        self.api.errors.pop("submit")
        self.assertEqual(self.go(after=20), 0)
        self.assertEqual(self.state()["pending"], first)       # same record, nothing new sent
        self.assertEqual(self.api.submitted, [])
        self.assertEqual(self.go(after=20), 0)                 # 40 minutes: released
        self.assertNotIn("pending", self.state())
        self.assertEqual(self.api.submitted, [])
        self.assertEqual(self.go(after=20), 0)
        self.assertEqual(self.api.submitted.count("PLAN"), 1)
        self.assertEqual(self.sent, [])                        # none of this is an alert

    def test_unclear_apply_submission_is_never_sent_again(self):
        self.api.errors["submit"] = None
        calls = []
        original = self.api.submit

        def submit(operation, name, plan_id=None):
            calls.append(operation)
            if operation == "APPLY":
                raise TypeError("raised after the request left")
            return original(operation, name, plan_id)
        self.api.submit = submit
        self.assertEqual(self.go(), 0)
        state = self.state()
        self.assertEqual((state["pending"]["operation"], state["attempts"]), ("APPLY", 1))
        self.assertNotIn("halt", state)
        self.assertIn("submit_error stage=send operation=APPLY type=TypeError",
                      self.output.getvalue())
        for after in (20, 20, 20, 60):
            self.go(after=after)
        self.assertEqual(calls.count("APPLY"), 1)
        self.assertEqual(self.state()["pending"]["operation"], "APPLY")

    def test_other_run_errors_are_named_in_the_journal(self):
        self.api.errors["inspect"] = base.FakeServiceError(500, "InternalError")
        self.go()
        self.assertRegex(self.output.getvalue(), r"run_error type=FakeServiceError status=500 "
                                                 r"code=InternalError at=test_micro_retry\.py:\d+")


class GitHubModeTests(unittest.TestCase):
    """The GitHub Actions entry point shares the submit code: same halt, saved the same way."""

    setUp = base.EntryPointTests.setUp
    run_main = base.EntryPointTests.run_main

    def test_local_request_error_is_a_saved_halt(self):
        self.assertEqual(self.run_main(retry.Halt("SUBMIT_INVALID")), (1, 1))
        self.assertEqual(self.store.data["halt"], "SUBMIT_INVALID")
        self.assertIn("stop_requested", self.store.data)
        self.assertEqual(self.run_main("SUCCESS"), (0, 0))     # later runs never reach OCI

    def test_unclear_submission_is_not_a_halt(self):
        self.store.data["pending"] = {"name": "oci-retry-x", "operation": "APPLY"}
        self.assertEqual(self.run_main(retry.Ambiguous()), (0, 1))
        self.assertNotIn("halt", self.store.data)
        self.assertEqual(self.store.data["pending"], {"name": "oci-retry-x", "operation": "APPLY"})


if __name__ == "__main__":
    unittest.main()
