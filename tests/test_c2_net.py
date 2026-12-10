"""c2_net.py: 22번 판정·형식 변환·중단 조건 (OCI 호출은 가짜)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import c2_net  # noqa: E402

R22 = {"source": "0.0.0.0/0", "protocol": "6", "is-stateless": False, "source-type": "CIDR_BLOCK",
       "tcp-options": {"destination-port-range": {"min": 22, "max": 22}, "source-port-range": None},
       "icmp-options": None, "udp-options": None, "description": None}
ICMP = {"source": "0.0.0.0/0", "protocol": "1", "is-stateless": False, "source-type": "CIDR_BLOCK",
        "icmp-options": {"type": 3, "code": 4}, "tcp-options": None, "udp-options": None, "description": None}
SL = {"id": "ocid1.securitylist.aaa111", "ingress-security-rules": [R22, ICMP]}


class Fake:
    def __init__(self, nsg_on_micro=True, sl=None):
        self.writes, self.sl = [], json.loads(json.dumps(sl or SL))
        self.nsg_on_micro = nsg_on_micro

    def __call__(self, *args, write=False):
        a = list(args)
        if write:
            self.writes.append(a)
            if a[:3] == ["network", "security-list", "update"]:
                self.sl["ingress-security-rules"] = [
                    {k.replace("Options", "-options").replace("isStateless", "is-stateless")
                     .replace("sourceType", "source-type"): v for k, v in r.items()}
                    for r in json.loads(a[a.index("--ingress-security-rules") + 1])]
            return {"data": {"id": "ocid1.nsg.new999"}}
        if a[:3] == ["search", "resource", "structured-search"]:
            name = "micro" if "oci-retry-micro" in a[4] else "a1"
            return {"data": {"items": [{"identifier": f"ocid1.instance.{name}", "compartment-id": "c",
                                        "lifecycle-state": "RUNNING"}]}}
        if a[:3] == ["compute", "instance", "list-vnics"]:
            micro = a[-1].endswith("micro")
            nsgs = ["ocid1.nsg.m"] if micro and self.nsg_on_micro else []
            return {"data": [{"id": "v", "subnet-id": "s", "nsg-ids": nsgs, "public-ip": None}]}
        if a[:3] == ["network", "subnet", "get"]:
            return {"data": {"id": "s", "vcn-id": "vcn", "compartment-id": "c", "security-list-ids": [self.sl["id"]]}}
        if a[:3] == ["network", "security-list", "get"]:
            return {"data": json.loads(json.dumps(self.sl))}
        if a[:3] == ["network", "nsg", "get"]:
            return {"data": {"display-name": c2_net.NSG_NAME}}
        if a[:4] == ["network", "nsg", "rules", "list"]:
            return {"data": [dict(R22, direction="INGRESS")]}
        return {"data": []}


class C2NetTests(unittest.TestCase):
    def setUp(self):
        self.orig = c2_net.oci
        c2_net.time.sleep = lambda s: None
        c2_net.probe = lambda ip: "-"

    def tearDown(self):
        c2_net.oci = self.orig

    def test_covers22(self):
        self.assertEqual(c2_net.covers22(R22), "exact")
        self.assertIsNone(c2_net.covers22(ICMP))
        self.assertEqual(c2_net.covers22({"protocol": "all"}), "wide")
        self.assertEqual(c2_net.covers22({"protocol": "6", "tcp-options": None}), "wide")
        self.assertEqual(c2_net.covers22({"protocol": "6", "tcp-options": {"destination-port-range": {"min": 20, "max": 25}}}), "wide")
        self.assertIsNone(c2_net.covers22({"protocol": "6", "tcp-options": {"destination-port-range": {"min": 443, "max": 443}}}))

    def test_camel_drops_none(self):
        self.assertEqual(c2_net.camel(ICMP), {"source": "0.0.0.0/0", "protocol": "1", "isStateless": False,
                                              "sourceType": "CIDR_BLOCK", "icmpOptions": {"type": 3, "code": 4}})

    def _backup(self):
        f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        json.dump(SL, f)
        f.close()
        return f.name

    def test_close22_keeps_icmp(self):
        fake = Fake()
        c2_net.oci = fake
        c2_net.cmd_close22(self._backup())
        upd = [w for w in fake.writes if w[:3] == ["network", "security-list", "update"]]
        self.assertEqual(len(upd), 1)
        kept = json.loads(upd[0][upd[0].index("--ingress-security-rules") + 1])
        self.assertEqual([r["protocol"] for r in kept], ["1"])

    def test_close22_stops_without_micro_nsg(self):
        fake = Fake(nsg_on_micro=False)
        c2_net.oci = fake
        with self.assertRaises(c2_net.Stop):
            c2_net.cmd_close22(self._backup())
        self.assertEqual(fake.writes, [])

    def test_close22_stops_if_changed_since_backup(self):
        changed = json.loads(json.dumps(SL))
        changed["ingress-security-rules"].append(dict(ICMP, source="10.0.0.0/16"))
        fake = Fake(sl=changed)
        c2_net.oci = fake
        with self.assertRaises(c2_net.Stop):
            c2_net.cmd_close22(self._backup())
        self.assertEqual(fake.writes, [])

    def test_split_stops_on_wide_rule(self):
        wide = {"id": SL["id"], "ingress-security-rules": [{"source": "0.0.0.0/0", "protocol": "all"}]}
        fake = Fake(sl=wide)
        c2_net.oci = fake
        with self.assertRaises(c2_net.Stop):
            c2_net.cmd_split()
        self.assertEqual(fake.writes, [])

    def test_micro_open_replaces_world_rule_with_32(self):
        fake = Fake()
        c2_net.oci = fake
        c2_net.my_ip = lambda: "203.0.113.7"
        orig_rules = c2_net.nsg_rules
        c2_net.nsg_rules = lambda n: [dict(R22, direction="INGRESS", id="r1")]
        try:
            c2_net.cmd_micro("open")
        finally:
            c2_net.nsg_rules = orig_rules
        adds = [w for w in fake.writes if w[:4] == ["network", "nsg", "rules", "add"]]
        rems = [w for w in fake.writes if w[:4] == ["network", "nsg", "rules", "remove"]]
        self.assertEqual(json.loads(adds[0][adds[0].index("--security-rules") + 1])[0]["source"], "203.0.113.7/32")
        self.assertEqual(json.loads(rems[0][rems[0].index("--security-rule-ids") + 1]), ["r1"])
        self.assertLess(fake.writes.index(adds[0]), fake.writes.index(rems[0]))

    def test_micro_close_adds_nothing(self):
        fake = Fake()
        c2_net.oci = fake
        orig_rules = c2_net.nsg_rules
        c2_net.nsg_rules = lambda n: [dict(R22, direction="INGRESS", id="r1")]
        try:
            c2_net.cmd_micro("close")
        finally:
            c2_net.nsg_rules = orig_rules
        self.assertFalse([w for w in fake.writes if w[:4] == ["network", "nsg", "rules", "add"]])
        self.assertEqual(len([w for w in fake.writes if w[:4] == ["network", "nsg", "rules", "remove"]]), 1)

    def test_a1_open_rejects_private_or_bad_ip(self):
        c2_net.oci = Fake()
        for bad in ("10.0.0.5", "0.0.0.0", "abc", "192.168.1.2"):
            with self.assertRaises(c2_net.Stop):
                c2_net.cmd_a1("open", bad)

    def test_a1_open_adds_single_32_and_removes_others(self):
        fake = Fake()
        c2_net.oci = fake
        orig_rules = c2_net.nsg_rules
        c2_net.nsg_rules = lambda n: [dict(R22, direction="INGRESS", id="old", source="198.51.100.1/32")]
        try:
            c2_net.cmd_a1("open", "8.8.4.4")
        finally:
            c2_net.nsg_rules = orig_rules
        adds = [w for w in fake.writes if w[:4] == ["network", "nsg", "rules", "add"]]
        self.assertEqual(json.loads(adds[0][adds[0].index("--security-rules") + 1])[0]["source"], "8.8.4.4/32")
        rems = [w for w in fake.writes if w[:4] == ["network", "nsg", "rules", "remove"]]
        self.assertEqual(json.loads(rems[0][rems[0].index("--security-rule-ids") + 1]), ["old"])
        self.assertFalse([w for w in fake.writes if w[:3] == ["network", "security-list", "update"]])

    def test_a1_close_without_nsg_stops_without_writes(self):
        fake = Fake()
        c2_net.oci = fake
        with self.assertRaises(c2_net.Stop):
            c2_net.cmd_a1("close")
        self.assertEqual(fake.writes, [])

    def test_no_forbidden_operations(self):
        text = (Path(c2_net.__file__)).read_text()
        for bad in ('"terminate"', '"action"', "instance-action", '"stack"', "iam\", \"policy", "dynamic-group",
                    "\"instance\", \"update\"", "detach", "\"delete\""):
            self.assertNotIn(bad, text)


if __name__ == "__main__":
    unittest.main()
