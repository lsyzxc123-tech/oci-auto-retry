"""Step B-2 recovery: console-history facts, chunked reads, ownership and the inspect mode."""

import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
import console_history as ch  # noqa: E402
import oci_deploy as deploy  # noqa: E402
import oci_probe as probe  # noqa: E402
import oci_retry as retry  # noqa: E402
from deploy_remote import parse_host_keys  # noqa: E402
from test_oci_deploy import fake, page, text  # noqa: E402

ED = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI" + "B" * 43
EC = "ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBB" + "C" * 87
CLOUD_BLOCK = (f"-----BEGIN SSH HOST KEY KEYS-----\n{EC} root@oci-retry-micro\n"
               f"{ED} root@oci-retry-micro\n-----END SSH HOST KEY KEYS-----\n")
FINISHED = ("Cloud-init v. 25.1.4-0ubuntu0~24.04.1 finished at Thu, 26 Nov 2026 11:21:07 +0000. "
            "Datasource DataSourceOracle.  Up 2201.53 seconds\n")


def at(hour, minute):
    return datetime(2026, 11, 26, hour, minute, tzinfo=timezone.utc)


MICRO = NS(id="ocid1.instance.oc1.ap-osaka-1.amaaaamicro0001", display_name=deploy.MICRO_NAME,
           shape=deploy.MICRO_SHAPE, lifecycle_state="RUNNING", freeform_tags=dict(deploy.TAGS),
           time_created=at(10, 45), availability_domain="AD", metadata={})


def history(n, minute, name=ch.HOSTKEYS_NAME, state="SUCCEEDED", instance=MICRO.id, hour=10):
    return NS(id=f"ocid1.consolehistory.oc1.ap-osaka-1.h{n:04d}", display_name=name,
              lifecycle_state=state, time_created=at(hour, minute), instance_id=instance)


class FactsTests(unittest.TestCase):
    def test_upgrade_still_running(self):
        facts = ch.console_facts(b"[  830.12] x\nSetting up libc6 (2.39)\nUnpacking vim (9)\n")
        self.assertEqual((facts["apt_steps"], facts["finished"], facts["cloud_block"]),
                         (2, None, False))
        self.assertEqual(facts["last_kernel_seconds"], 830.12)

    def test_finished_with_cloud_init_block(self):
        facts = ch.console_facts(("Cloud-init v. 25.1 running 'modules:final' at x\n"
                                  + CLOUD_BLOCK + FINISHED).encode())
        self.assertTrue(facts["cloud_block"] and facts["final_started"])
        self.assertEqual(facts["finished"][2], "2201.53")
        self.assertFalse(facts["ours_block"])

    def test_chunked_read_stops_on_short_chunk_and_is_bounded(self):
        calls = []

        def get(history_id, offset, length):
            calls.append(offset)
            return NS(data=b"x" * (length if offset < 3 * length else 10))

        data = ch.read_content(get, "h", chunk=100, limit=1000)
        self.assertEqual((len(data), calls), (310, [0, 100, 200, 300]))
        calls.clear()
        ch.read_content(lambda h, offset, length: calls.append(offset) or NS(data=b"y" * length),
                        "h", chunk=100, limit=300)
        self.assertEqual(calls, [0, 100, 200, 300])


class OwnershipTests(unittest.TestCase):
    def test_only_our_names_on_our_micro_inside_the_window(self):
        window = ch.B2_WINDOW
        self.assertTrue(ch.owned(history(1, 50), MICRO, window))
        self.assertTrue(ch.created_in(MICRO, window))
        self.assertFalse(ch.owned(history(2, 50, name="console-by-hand"), MICRO, window))
        self.assertFalse(ch.owned(history(3, 50, instance="ocid1.instance.oc1..other"), MICRO, window))
        self.assertFalse(ch.owned(history(4, 30, hour=11), MICRO, window))
        self.assertFalse(ch.owned(history(5, 40), MICRO, window))
        self.assertFalse(ch.owned(NS(**{**vars(history(6, 50)), "time_created": None}), MICRO, window))
        old = NS(**{**vars(MICRO), "time_created": at(9, 0)})
        self.assertFalse(ch.created_in(old, window))


class InspectTests(unittest.TestCase):
    def micro_fake(self, histories, content=b""):
        d = fake()
        d.compute.list_instances.return_value = page(MICRO)
        d.compute.get_instance.return_value.data = NS(**{**vars(MICRO), "metadata": {
            "ssh_authorized_keys": f"{ED} oci-retry-onetime-45804031040",
            "user_data": deploy.user_data()}})
        d.storage.list_boot_volumes.return_value = page(NS(size_in_gbs=50, lifecycle_state="AVAILABLE"))
        d.limits.get_resource_availability.return_value.data = NS(used=1, available=1)
        d.limits.list_limit_definitions.return_value = page(NS(name="vm-standard-e2-1-micro-count",
                                                              scope_type="AD"))
        d.compute.list_console_histories.return_value = page(*histories)
        d.compute.get_console_history_content.return_value = NS(data=content)
        return d

    def test_report_without_writes(self):
        d = self.micro_fake([history(1, 47, state="FAILED"), history(2, 49), history(3, 58)],
                            b"Setting up a\n" + CLOUD_BLOCK.encode() + FINISHED.encode())
        self.assertEqual(deploy.inspect(d), 0, text(d))
        report = text(d)
        self.assertIn("3개 · FAILED 1, SUCCEEDED 2", report)
        self.assertIn("정리 대상(B-2 소유 확인) · 3개 / 전체 3개", report)
        self.assertIn("oci-retry 없음 · cloud-init 있음", report)
        self.assertEqual(report.count("호스트 키 지문"), 2)
        self.assertIn("finished · Up 2201.53초", report)
        self.assertIn("oci-retry-onetime-45804031040", report)
        self.assertIn("현재 deploy/cloud-init.yaml과 같음", report)
        self.assertIn("콘솔 기록 관련 항목 없음", report)
        self.assertNotIn(ED.split()[1], report)
        self.assertNotIn("ocid1.", report)
        d.compute.get_console_history_content.assert_called_once()
        self.assertEqual(d.compute.get_console_history_content.call_args.args[0], history(3, 58).id)
        for name in ("capture_console_history", "delete_console_history", "update_instance",
                     "launch_instance"):
            getattr(d.compute, name).assert_not_called()

    def test_no_micro_stops(self):
        d = fake()
        self.assertEqual(deploy.inspect(d), 1)
        self.assertIn("1대로 확인할 수 없습니다", text(d))


class ConsoleGuardTests(unittest.TestCase):
    """Console writes checked against real SDK request construction."""

    def setUp(self):
        import oci

        self.oci = oci
        self.sent = Mock(return_value=NS(data=NS(id="new-capture", lifecycle_state="SUCCEEDED")))
        sent = self.sent
        patcher = patch.object(oci.base_client.BaseClient, "call_api",
                               lambda client, *a, **k: sent(*a, **k))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.deletable = {"b2-history"}
        deploy.write_guard(oci, deploy.console_allowlist(oci, {MICRO.id}, self.deletable, captures=1))
        signer = Mock(spec=oci.auth.signers.SecurityTokenSigner)
        self.compute = oci.core.ComputeClient({"region": retry.REGION}, signer=signer,
                                              retry_strategy=oci.retry.NoneRetryStrategy())

    def capture(self, instance=MICRO.id, name=ch.INSPECT_NAME):
        return self.compute.capture_console_history(self.oci.core.models.CaptureConsoleHistoryDetails(
            instance_id=instance, display_name=name))

    def test_one_capture_of_our_micro_and_owned_deletes_only(self):
        self.compute.delete_console_history("b2-history")
        self.capture()
        for write in (self.capture,  # second capture: over the per-run limit
                      lambda: self.compute.delete_console_history("someone-elses-history"),
                      lambda: self.compute.terminate_instance(MICRO.id),
                      lambda: self.compute.launch_instance(self.oci.core.models.LaunchInstanceDetails(
                          shape=deploy.MICRO_SHAPE))):
            with self.assertRaises(probe.ReadOnlyViolation):
                write()
        self.assertEqual([c.kwargs["operation_name"] for c in self.sent.call_args_list],
                         ["delete_console_history", "capture_console_history"])

    def test_capture_of_other_instance_or_name_is_refused(self):
        for kwargs in ({"instance": "ocid1.instance.oc1..other"}, {"name": "by-hand"}):
            with self.assertRaises(probe.ReadOnlyViolation):
                self.capture(**kwargs)
        self.sent.assert_not_called()


class FakeConsole:
    """compute client double: histories, capture, delete, content."""

    def __init__(self, stored, content=b"", refuse=None):
        self.stored = {h.id: h for h in stored}
        self.content, self.refuse = content, refuse
        self.calls = []

    def list_console_histories(self, *args, **kwargs):
        return page(*self.stored.values())

    def get_console_history(self, history_id):
        if history_id not in self.stored:
            raise type("E", (Exception,), {"status": 404})()
        return NS(data=self.stored[history_id])

    def capture_console_history(self, details):
        self.calls.append(("capture", details.display_name))
        if self.refuse:
            raise self.refuse
        item = history(99, 0, name=details.display_name, hour=11)
        self.stored[item.id] = item
        return NS(data=NS(id=item.id, lifecycle_state="REQUESTED"))

    def delete_console_history(self, history_id):
        self.calls.append(("delete", history_id))
        self.stored.pop(history_id)

    def get_console_history_content(self, history_id, offset, length):
        return NS(data=self.content[offset:offset + length])


class CleanupTests(unittest.TestCase):
    def run_cleanup(self, stored, content=b"", refuse=None):
        import oci

        d = InspectTests.micro_fake(self, [])
        d.oci = oci  # real request models, fake clients
        console = FakeConsole(stored, content, refuse)
        for name in ("list_console_histories", "get_console_history", "capture_console_history",
                     "delete_console_history", "get_console_history_content"):
            setattr(d.compute, name, getattr(console, name))
        with patch.object(deploy, "write_guard") as guard:
            code = deploy.console_cleanup(d, Mock(), sleep=lambda s: None)
        return d, console, code, guard

    def test_deletes_b2_histories_then_captures_once_and_deletes_it(self):
        b2 = [history(i, 45 + i) for i in range(10)]
        hand = history(50, 30, name="by-hand", hour=11)
        d, console, code, guard = self.run_cleanup(b2 + [hand], CLOUD_BLOCK.encode() + FINISHED.encode())
        self.assertEqual(code, 0, text(d))
        deletes = [h for op, h in console.calls if op == "delete"]
        self.assertEqual(deletes[:10], [h.id for h in b2])
        self.assertEqual(len(deletes), 11)  # plus the inspection capture itself
        self.assertEqual([c for c in console.calls if c[0] == "capture"], [("capture", ch.INSPECT_NAME)])
        self.assertEqual(list(console.stored), [hand.id])
        allowed = guard.call_args.args[1]
        self.assertEqual(set(allowed), {"capture_console_history", "delete_console_history"})
        report = text(d)
        self.assertIn("B-2 소유 확인 10개 · 그 밖 1개(삭제 안 함)", report)
        self.assertIn("호스트 키 지문 · ssh-ed25519 SHA256:", report)
        self.assertIn("최종 콘솔 기록 · 1개", report)

    def test_limit_exceeded_is_reported_once_without_retry(self):
        error = type("ServiceError", (Exception,), {"status": 400, "code": "LimitExceeded",
                                                    "message": "Too many console histories"})()
        d, console, code, _ = self.run_cleanup([history(1, 50)], refuse=error)
        self.assertEqual(code, 1)
        self.assertEqual([c for c in console.calls if c[0] == "capture"], [("capture", ch.INSPECT_NAME)])
        self.assertIn("HTTP 400 LimitExceeded · Too many console histories", text(d))

    def test_micro_not_created_by_b2_is_never_cleaned(self):
        d = InspectTests.micro_fake(self, [])
        old = NS(**{**vars(MICRO), "time_created": at(9, 0)})
        self.assertEqual(deploy.owned_b2(d, old, [history(1, 50)]), [])
        other = NS(**{**vars(MICRO), "freeform_tags": {}})
        self.assertEqual(deploy.owned_b2(d, other, [history(1, 50)]), [])


class HostKeyParseTests(unittest.TestCase):
    def test_cloud_init_block_is_read(self):
        self.assertEqual([k for k, _ in parse_host_keys(CLOUD_BLOCK)],
                         ["ecdsa-sha2-nistp256", "ssh-ed25519"])

    def test_both_blocks_must_agree(self):
        ours = f"-----BEGIN OCI-RETRY SSH HOST KEYS-----\n{ED}\n-----END OCI-RETRY SSH HOST KEYS-----\n"
        self.assertEqual(len(parse_host_keys(CLOUD_BLOCK + ours)), 1)
        other = ours.replace("B" * 43, "D" * 43)
        self.assertEqual(parse_host_keys(CLOUD_BLOCK + other), [])
        self.assertEqual(parse_host_keys(CLOUD_BLOCK.replace(ED, "")), [])


if __name__ == "__main__":
    unittest.main()
