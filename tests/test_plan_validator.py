"""Plan validator against the shape of the Stack's real saved Plan.

The real Plan (2026-11-26) uses the legacy provider address hashicorp/oci and marks optional
computed attributes it does not set as known after apply. Both used to be refused.
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import oci_retry as retry  # noqa: E402
import test_oci_retry as base  # noqa: E402

TARGET = base.TARGET
REAL_UNKNOWN = dict(dict.fromkeys(
    ("extended_metadata", "capacity_reservation_id", "dedicated_vm_host_id", "compute_cluster_id",
     "instance_configuration_id", "launch_volume_attachments", "licensing_configs", "boot_volume_id",
     "id", "public_ip", "private_ip", "state", "time_created"), True),
    create_vnic_details=[{"vlan_id": True, "private_ip": True, "vnic_id": True}],
    source_details=[{"boot_volume_id": True}], shape_config=[{"gpus": True}])


def configured(plan, extra=None, vnic_extra=None):
    """Add the configuration section Terraform writes: only attributes the .tf sets."""
    vnic = {"subnet_id": {"references": ["oci_core_subnet.generated.id"]},
            "assign_public_ip": {"constant_value": True}}
    vnic.update(vnic_extra or {})
    expressions = {"display_name": {"constant_value": "arm"},
                   "shape": {"constant_value": retry.SHAPE},
                   "compartment_id": {"references": ["var.compartment_ocid"]},
                   "availability_domain": {"constant_value": TARGET["ad"]},
                   "metadata": {"constant_value": {"ssh_authorized_keys": base.KEY}},
                   "shape_config": [{"ocpus": {"constant_value": 2},
                                     "memory_in_gbs": {"constant_value": 12}}],
                   "source_details": [{"source_type": {"constant_value": "image"},
                                       "source_id": {"constant_value": TARGET["image"]},
                                       "boot_volume_size_in_gbs": {"constant_value": "100"}}],
                   "create_vnic_details": [vnic]}
    expressions.update(extra or {})
    plan["configuration"] = {"root_module": {"resources": [{
        "address": TARGET["address"], "mode": "managed", "type": "oci_core_instance",
        "name": "arm", "expressions": expressions}]}}
    return plan


class ProviderAddressTests(unittest.TestCase):
    def test_both_oci_provider_addresses_are_accepted_and_nothing_else(self):
        for provider, ok in (("registry.terraform.io/oracle/oci", True),
                             ("registry.terraform.io/hashicorp/oci", True),
                             ("registry.terraform.io/evil/oci", False),
                             ("registry.terraform.io/hashicorp/aws", False), (None, False)):
            with self.subTest(provider=provider):
                plan = base.plan()
                plan["resource_changes"][0]["provider_name"] = provider
                if ok:
                    retry.validate_plan(plan, TARGET)
                else:
                    with self.assertRaisesRegex(retry.Halt, "PLAN_VALIDATION_FAILED"):
                        retry.validate_plan(plan, TARGET)


class ComputedFieldTests(unittest.TestCase):
    def plan(self, unknown, extra=None, vnic_extra=None):
        plan = configured(base.plan(), extra, vnic_extra)
        plan["resource_changes"][0]["change"]["after_unknown"] = unknown
        return plan

    def blocked(self, plan):
        with self.assertRaisesRegex(retry.Halt, "PLAN_VALIDATION_FAILED"):
            retry.validate_plan(plan, TARGET)

    def test_real_plan_shape_passes(self):
        plan = self.plan(REAL_UNKNOWN)
        plan["resource_changes"][0]["provider_name"] = "registry.terraform.io/hashicorp/oci"
        retry.validate_plan(plan, TARGET)

    def test_a_set_but_unknown_field_is_blocked(self):
        reference = {"references": ["oci_core_capacity_reservation.x.id"]}
        self.blocked(self.plan({"capacity_reservation_id": True},
                               {"capacity_reservation_id": reference}))
        self.blocked(self.plan({"create_vnic_details": [{"vlan_id": True}]},
                               vnic_extra={"vlan_id": {"references": ["oci_core_vlan.x.id"]}}))
        self.blocked(self.plan({"source_details": [{"kms_key_id": True}]},
                               {"source_details": [{"kms_key_id": reference}]}))

    def test_required_fields_must_be_known_even_if_unset(self):
        for unknown in ({"display_name": True}, {"metadata": True},
                        {"shape_config": [{"ocpus": True}]},
                        {"source_details": [{"boot_volume_size_in_gbs": True}]},
                        {"create_vnic_details": [{"subnet_id": True}]}):
            with self.subTest(unknown=unknown):
                self.blocked(self.plan(unknown))

    def test_missing_configuration_fails_closed(self):
        plan = self.plan({"capacity_reservation_id": True})
        del plan["configuration"]
        self.blocked(plan)
        plan = self.plan({"capacity_reservation_id": True})
        plan["configuration"]["root_module"]["resources"][0]["address"] = "oci_core_instance.other"
        self.blocked(plan)

    def test_indexed_address_matches_its_configuration(self):
        plan = self.plan({"capacity_reservation_id": True})
        target = dict(TARGET, address=TARGET["address"] + "[0]")
        plan["resource_changes"][0]["address"] = target["address"]
        retry.validate_plan(plan, target)


if __name__ == "__main__":
    unittest.main()
