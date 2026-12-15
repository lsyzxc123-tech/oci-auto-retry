"""requirements.txt 는 모든 패키지를 정확한 버전과 파일 해시로 고정한다 (공급망 방어)."""
import re
import unittest
from pathlib import Path

TEXT = (Path(__file__).resolve().parents[1] / "requirements.txt").read_text(encoding="utf-8")


def entries():
    """줄 이음(\\)을 합친 요구 사항 한 개씩."""
    joined = re.sub(r"\\\n", " ", TEXT)
    return [line.strip() for line in joined.splitlines() if line.strip() and not line.strip().startswith("#")]


class RequirementsTests(unittest.TestCase):
    def test_every_package_is_pinned_with_hashes(self):
        items = entries()
        self.assertGreaterEqual(len(items), 20)
        for item in items:
            self.assertRegex(item, r"^[A-Za-z0-9_.-]+==[A-Za-z0-9_.!+-]+ ", item[:40])
            hashes = re.findall(r"--hash=sha256:([0-9a-f]+)", item)
            self.assertTrue(hashes and all(len(h) == 64 for h in hashes), item[:40])

    def test_no_options_that_widen_the_source(self):
        for bad in ("--index-url", "--extra-index-url", "--find-links", "--trusted-host", "git+", "http://", "https://"):
            self.assertNotIn(bad, TEXT)

    def test_sdk_stays_in_the_list(self):
        self.assertTrue(any(item.startswith("oci==") for item in entries()))


if __name__ == "__main__":
    unittest.main()
