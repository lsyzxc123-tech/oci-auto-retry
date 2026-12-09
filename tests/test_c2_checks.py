"""C2 점검 스크립트 2개가 읽기 전용인지 확인한다."""
import ast
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WRITE = re.compile(r"\b(create|update|delete|launch|terminate|action|attach|detach|change|apply|put|post)\b", re.I)


class C2CheckTests(unittest.TestCase):
    def test_cloudshell_only_reads(self):
        tree = ast.parse((ROOT / "scripts/c2_cloudshell_check.py").read_text())
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "oci"]
        self.assertGreater(len(calls), 10)
        for call in calls:
            words = [a.value for a in call.args if isinstance(a, ast.Constant) and isinstance(a.value, str)]
            verb = [w for w in words if not w.startswith("-")][:4]
            self.assertTrue(any(v in ("get", "list", "structured-search", "list-vnics",
                                                "get-volume-backup-policy-asset-assignment")
                                for v in verb), verb)
            self.assertFalse(any(WRITE.fullmatch(v) for v in verb), verb)

    def test_dynamic_group_rule_may_be_missing(self):
        text = (ROOT / "scripts/c2_cloudshell_check.py").read_text()
        self.assertIn('g.get("matching-rule") or ""', text)

    def test_host_script_syntax_and_no_writes(self):
        path = ROOT / "scripts/c2_host_check.sh"
        subprocess.run(["bash", "-n", str(path)], check=True)
        text = path.read_text()
        for bad in ("rm ", "systemctl restart", "systemctl stop", "systemctl enable", "systemctl disable",
                    "iptables -A", "iptables -I", "iptables -D", "apt install", "apt-get", "tee ", "shutdown", "systemctl reboot", " > /"):
            self.assertNotIn(bad, text)


if __name__ == "__main__":
    unittest.main()
