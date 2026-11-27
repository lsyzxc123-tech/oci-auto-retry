"""mode=fix-policy: one use. Replaces the two job statements of the policy oci-retry-micro.

Nothing else can be written: not another policy, not a different number of statements, not a
dynamic group, user or limit. The registered statements are put back when the replacement
cannot be confirmed.
"""

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
import oci_deploy as deploy  # noqa: E402
import oci_probe as probe  # noqa: E402
import oci_retry as retry  # noqa: E402
import test_oci_deploy as dry  # noqa: E402

from test_clear_halt import flat_form  # noqa: E402

PLANNED = deploy.policy_statements(dry.STACK)       # eleven statements
BROKEN = flat_form(dry.STACK)                       # the twelve registered before this change
POLICY_ID = "ocid1.policy.oc1..aaaaaaaafixturepolicy"


class Tenancy:
    """An IAM that stores what update_policy sends, like the real one."""

    def __init__(self, statements=BROKEN, state="ACTIVE", others=()):
        self.statements, self.sent = list(statements), []
        self.state, self.others = state, list(others)
        self.fail_update = self.lose_first = self.ignore = False

    def attach(self, d):
        d.identity.list_policies.side_effect = lambda tenancy: dry.page(self.policy(), *self.others)
        d.identity.get_policy.side_effect = lambda policy_id: NS(data=self.policy())
        d.identity.update_policy.side_effect = self.update
        return d

    def policy(self):
        return NS(id=POLICY_ID, name=deploy.POLICY_NAME, statements=list(self.statements),
                  lifecycle_state=self.state)

    def update(self, policy_id, details):
        self.sent.append((policy_id, list(details.statements)))
        if self.fail_update:
            raise TimeoutError("no answer")
        if not self.ignore:
            self.statements = list(details.statements)
        if self.lose_first and len(self.sent) == 1:
            raise TimeoutError("answer lost")
        return NS(data=self.policy())


def prepared(tenancy=None):
    import oci

    tenancy = tenancy or Tenancy()
    d = tenancy.attach(dry.fake())
    return d, tenancy, oci


def run(tenancy=None, approved="plan"):
    d, tenancy, oci = prepared(tenancy)
    if approved == "plan":
        probe_d, _, _ = prepared(Tenancy(tenancy.statements, tenancy.state, tenancy.others))
        approved = deploy.fix_policy(probe_d, oci)[1]
    with patch.object(deploy, "write_guard") as guard:
        code, digest = deploy.fix_policy(d, oci, approved)
    return NS(d=d, tenancy=tenancy, code=code, digest=digest, report=dry.text(d), guard=guard)


class PlanTests(unittest.TestCase):
    def test_dry_run_shows_before_and_after_masked_and_changes_nothing(self):
        d, tenancy, oci = prepared()
        code, digest = deploy.fix_policy(d, oci)
        report = dry.text(d)
        self.assertEqual(code, 0, report)
        self.assertRegex(digest, r"^[0-9a-f]{64}$")
        self.assertEqual(report.count("교체 전 "), 2)
        self.assertEqual(report.count("교체 후 "), 1)
        self.assertIn("교체 후 1 · Allow dynamic-group oci-retry-micro to manage orm-jobs in tenancy "
                      "where any {target.job.operation = 'PLAN', target.job.operation = 'APPLY'}", report)
        self.assertIn("그대로 두는 문장 · 10개 · 계획과 글자 단위로 같음", report)
        self.assertIn("문장 수 · 12개 → 11개", report)
        self.assertNotIn(dry.STACK, report)
        self.assertEqual(tenancy.sent, [])
        d.identity.update_policy.assert_not_called()

    def test_hash_binds_the_registered_statements_and_the_code(self):
        _, _, oci = prepared()
        first = deploy.fix_policy(prepared()[0], oci)[1]
        other = [s.replace(dry.STACK, dry.STACK[:-1]) for s in BROKEN]
        self.assertNotEqual(deploy.fix_policy(prepared(Tenancy(other))[0], oci)[1], first)
        with patch.object(deploy, "code_digests", return_value={"x": "y"}):
            self.assertNotEqual(deploy.fix_policy(prepared()[0], oci)[1], first)

    def test_refused_unless_only_the_job_statements_differ(self):
        _, _, oci = prepared()
        cases = {
            "another statement differs": [s.replace("inspect tenancies", "manage all-resources")
                                          for s in BROKEN],
            "another statement was removed": BROKEN[1:],
            "a statement was added": BROKEN + ["Allow group x to manage all-resources in tenancy"],
            "an extra statement that is not a job statement": PLANNED[:7] + PLANNED[8:] + [
                "Allow group x to use orm-stacks in tenancy"],
            "a kept statement is duplicated": BROKEN + [BROKEN[0]],
        }
        for name, statements in cases.items():
            d, tenancy, _ = prepared(Tenancy(statements))
            code, digest = deploy.fix_policy(d, oci)
            self.assertEqual((code, digest), (1, None), name)
            self.assertIn("교체 조건이 아닙니다", dry.text(d), name)
        for tenancy in (Tenancy(state="INACTIVE"),
                        Tenancy(others=[NS(id="p2", name=deploy.POLICY_NAME, statements=BROKEN,
                                           lifecycle_state="ACTIVE")])):
            d, _, _ = prepared(tenancy)
            self.assertEqual(deploy.fix_policy(d, oci), (1, None))

    def test_nothing_to_do_once_the_policy_equals_the_plan(self):
        """One use: after the replacement the mode stops by itself."""
        for approved in (None, "a" * 64):
            d, tenancy, oci = prepared(Tenancy(PLANNED))
            self.assertEqual(deploy.fix_policy(d, oci, approved), (0, None))
            self.assertIn("교체할 것 없음", dry.text(d))
            self.assertEqual(tenancy.sent, [])
        self.assertIn("다시 쓰려면 새 승인이 필요", (ROOT / "deploy/README.md").read_text())


class RunTests(unittest.TestCase):
    def test_replaces_the_job_statements_and_verifies_all_eleven(self):
        done = run()
        self.assertEqual(done.code, 0, done.report)
        self.assertEqual(done.tenancy.statements, PLANNED)
        self.assertEqual(done.tenancy.sent, [(POLICY_ID, PLANNED)])        # one request, 11 statements
        self.assertEqual(len(done.tenancy.statements), 11)
        self.assertIn("교체 · 확인 · 등록된 11문장이 계획과 글자 단위로 같음", done.report)
        self.assertIn("되돌리기용 기록 · 현재 12문장", done.report)
        self.assertNotIn(dry.STACK, done.report)
        self.assertEqual(done.guard.call_args_list[-1].args[1], {})        # writes closed again

    def test_other_hash_changes_nothing(self):
        done = run(approved="b" * 64)
        self.assertEqual(done.code, 1)
        self.assertEqual(done.tenancy.sent, [])
        self.assertIn("승인 해시와 다릅니다 · 아무것도 바꾸지 않음", done.report)
        changed = Tenancy()
        d, _, oci = prepared()
        approved = deploy.fix_policy(d, oci)[1]
        changed.statements = [s.replace(dry.STACK, dry.STACK[:-2]) for s in BROKEN]   # edited since approval
        self.assertEqual(run(changed, approved).tenancy.sent, [])

    def test_unconfirmed_replacement_puts_the_recorded_statements_back(self):
        ignored = Tenancy()
        ignored.ignore = True                      # accepted but not applied
        done = run(ignored)
        self.assertEqual(done.code, 1)
        self.assertIn("원래 문장 그대로임(교체가 적용되지 않음)", done.report)
        self.assertEqual(ignored.statements, BROKEN)
        self.assertEqual(len(ignored.sent), 1)     # nothing sent a second time

        class Half(Tenancy):
            def update(self, policy_id, details):
                self.sent.append((policy_id, list(details.statements)))
                self.statements = list(details.statements)
                if len(self.sent) == 1:
                    self.statements = self.statements[:-1] + ["tampered"]
                return NS(data=self.policy())
        half = Half()
        done = run(half)
        self.assertEqual(done.code, 1)
        self.assertEqual(half.sent, [(POLICY_ID, PLANNED), (POLICY_ID, BROKEN)])
        self.assertEqual(half.statements, BROKEN)
        self.assertIn("원래 문장으로 복구 확인", done.report)

    def test_lost_answer_is_resolved_by_reading_not_by_sending_again(self):
        lost = Tenancy()
        lost.lose_first = True                     # applied, but the answer never arrived
        done = run(lost)
        self.assertEqual(done.code, 0, done.report)
        self.assertEqual(lost.sent, [(POLICY_ID, PLANNED)])    # read back, not sent again
        self.assertEqual(lost.statements, PLANNED)
        self.assertIn("응답 확인 실패", done.report)
        failed = Tenancy()
        failed.fail_update = True
        done = run(failed)
        self.assertEqual((done.code, failed.statements), (1, BROKEN))
        self.assertEqual(len(failed.sent), 1)
        self.assertIn("원래 문장 그대로임", done.report)


class GuardTests(unittest.TestCase):
    """The validator the run installs, against the real SDK clients."""

    def test_only_this_policys_statements_can_be_written(self):
        import oci

        d, tenancy, _ = prepared()
        approved = deploy.fix_policy(prepared()[0], oci)[1]
        captured = {}
        real_guard = deploy.write_guard

        def keep(oci_module, allowed):
            if allowed:
                captured.update(allowed)
            return real_guard(oci_module, allowed)
        sent = Mock(return_value=NS(data=NS(id="ok")))
        patcher = patch.object(oci.base_client.BaseClient, "call_api",
                               lambda client, *a, **k: sent(*a, **k))
        patcher.start()
        self.addCleanup(patcher.stop)
        with patch.object(deploy, "write_guard", side_effect=keep):
            deploy.fix_policy(d, oci, approved)
        self.assertEqual(set(captured), {"update_policy"})
        deploy.write_guard(oci, captured)
        self.addCleanup(lambda: deploy.write_guard(oci, {}))
        signer = Mock(spec=oci.auth.signers.SecurityTokenSigner)
        options = {"signer": signer, "retry_strategy": oci.retry.NoneRetryStrategy()}
        identity = oci.identity.IdentityClient({"region": retry.REGION}, **options)
        models = oci.identity.models
        identity.update_policy(POLICY_ID, models.UpdatePolicyDetails(statements=PLANNED))
        identity.update_policy(POLICY_ID, models.UpdatePolicyDetails(statements=BROKEN))  # restore
        self.assertEqual(sent.call_count, 2)
        refused = (
            lambda: identity.update_policy("ocid1.policy.oc1..other",
                                           models.UpdatePolicyDetails(statements=PLANNED)),
            lambda: identity.update_policy(POLICY_ID, models.UpdatePolicyDetails(statements=PLANNED[:-1])),
            lambda: identity.update_policy(POLICY_ID, models.UpdatePolicyDetails(
                statements=PLANNED + ["Allow group x to manage all-resources in tenancy"])),
            lambda: identity.update_policy(POLICY_ID, models.UpdatePolicyDetails(
                statements=PLANNED, description="other")),
            lambda: identity.delete_policy(POLICY_ID),
            lambda: identity.create_policy(models.CreatePolicyDetails(
                compartment_id="c", name="n", description="d", statements=PLANNED)),
            lambda: identity.update_dynamic_group("g", models.UpdateDynamicGroupDetails(matching_rule="x")),
            lambda: identity.update_user("u", models.UpdateUserDetails(description="x")),
            lambda: identity.add_user_to_group(models.AddUserToGroupDetails(user_id="u", group_id="g")),
        )
        for write in refused:
            with self.assertRaises(probe.ReadOnlyViolation):
                write()
        self.assertEqual(sent.call_count, 2)

    def test_request_file_needs_a_hash_and_dry_run_is_read_only(self):
        def main(text):
            with tempfile.NamedTemporaryFile("w", suffix=".request") as handle:
                handle.write(text)
                handle.flush()
                with patch("builtins.print") as out:
                    code = deploy.main(["request", handle.name], env={})
            return code, " ".join(str(c.args[0]) for c in out.call_args_list if c.args)
        code, output = main("mode=fix-policy\n")
        self.assertEqual(code, 2)
        self.assertIn("plan_sha256이 필요", output)


if __name__ == "__main__":
    unittest.main()
