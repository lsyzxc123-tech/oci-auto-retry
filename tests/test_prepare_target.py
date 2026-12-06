import io
import sys
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import prepare_target as prep

GOOD = '''
variable "instance_ocpus" { default = 2 }
variable "instance_memory_gbs" { default = 12 }
resource "oci_core_instance" "arm" {
  shape = "VM.Standard.A1.Flex"
  shape_config { ocpus = var.instance_ocpus
                 memory_in_gbs = var.instance_memory_gbs }
}
'''


def zipped(text):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        z.writestr("main.tf", text)
    return buffer.getvalue()


class PrepareTests(unittest.TestCase):
    def test_good_config_has_no_problems(self):
        self.assertEqual(prep.inspect_config(zipped(GOOD)), [])

    def test_missing_variables_and_fault_domain_reported(self):
        bad = GOOD.replace("var.instance_ocpus", "2").replace(
            'shape = "VM', 'fault_domain = "FAULT-DOMAIN-1"\n  shape = "VM')
        problems = prep.inspect_config(zipped(bad))
        self.assertTrue(any("instance_ocpus" in p for p in problems))
        self.assertTrue(any("fault_domain" in p for p in problems))


if __name__ == "__main__":
    unittest.main()
