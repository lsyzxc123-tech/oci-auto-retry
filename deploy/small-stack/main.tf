# 1 OCPU / 6 GB fallback for the Osaka A1 retry. One instance only; it uses the subnet of the
# main stack "ai-media-group" and creates no network, volume or other resource.
# Stack display name must be "ai-media-a1-small" and this file must be its only file:
# the AMD Micro runner compares its bytes before every Plan and Apply.
# Variables: compartment_ocid, tenancy_ocid and region are filled by the console; paste the
# same SSH public key as the main stack into ssh_public_key.

variable "compartment_ocid" {}
variable "tenancy_ocid" {}
variable "region" {}
variable "ssh_public_key" {}

provider "oci" {
  region = var.region
}

data "oci_identity_availability_domains" "ads" {
  compartment_id = var.tenancy_ocid
}

data "oci_core_subnets" "main" {
  compartment_id = var.compartment_ocid
  display_name   = "ai-media-subnet"
}

data "oci_core_images" "ubuntu" {
  compartment_id           = var.compartment_ocid
  operating_system         = "Canonical Ubuntu"
  operating_system_version = "24.04 Minimal aarch64"
  shape                    = "VM.Standard.A1.Flex"
  sort_by                  = "TIMECREATED"
  sort_order               = "DESC"
}

resource "oci_core_instance" "small" {
  display_name        = "ai-media-a1-small"
  compartment_id      = var.compartment_ocid
  availability_domain = data.oci_identity_availability_domains.ads.availability_domains[0].name
  shape               = "VM.Standard.A1.Flex"

  shape_config {
    ocpus         = 1
    memory_in_gbs = 6
  }

  source_details {
    source_type             = "image"
    source_id               = data.oci_core_images.ubuntu.images[0].id
    boot_volume_size_in_gbs = 100
  }

  create_vnic_details {
    subnet_id        = data.oci_core_subnets.main.subnets[0].id
    assign_public_ip = true
  }

  metadata = {
    ssh_authorized_keys = var.ssh_public_key
  }
}
