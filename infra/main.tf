# City Concierge v2 infrastructure on OCI.
#
# Written AFTER the box was designed by hand, and meant to be reconciled with a
# running instance via `terraform import` rather than applied greenfield. See
# infra/README.md and infra/import.sh. A clean `terraform plan` against
# imported hand-built infrastructure is the proof this config is correct; a
# successful greenfield apply proves only that it creates *something*.
#
# The compartment is deliberately NOT managed here. It was created in phase 00
# and holds the only copy of a database that took a billing rescue to recover;
# a `terraform destroy` that could take it out is not a risk worth the tidiness.

# --- Network -----------------------------------------------------------------

resource "oci_core_vcn" "main" {
  compartment_id = var.compartment_ocid
  display_name   = "city-concierge-vcn"
  dns_label      = "ccvcn"

  # 10.1.0.0/16 deliberately, NOT 10.0.0.0/16: the pre-existing poc-scraper-vcn
  # uses 10.0.0.0/16, and overlapping ranges foreclose ever peering them.
  cidr_blocks = ["10.1.0.0/16"]
}

resource "oci_core_internet_gateway" "main" {
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.main.id
  display_name   = "city-concierge-igw"
  enabled        = true
}

resource "oci_core_route_table" "public" {
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.main.id
  display_name   = "city-concierge-public-rt"

  route_rules {
    destination       = "0.0.0.0/0"
    destination_type  = "CIDR_BLOCK"
    network_entity_id = oci_core_internet_gateway.main.id
  }
}

resource "oci_core_security_list" "public" {
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.main.id
  display_name   = "city-concierge-public-sl"

  egress_security_rules {
    destination = "0.0.0.0/0"
    protocol    = "all"
  }

  ingress_security_rules {
    protocol = "6" # TCP
    source   = var.allow_ssh_from
    tcp_options {
      min = 22
      max = 22
    }
  }

  ingress_security_rules {
    protocol = "6"
    source   = "0.0.0.0/0"
    tcp_options {
      min = 80
      max = 80
    }
  }

  ingress_security_rules {
    protocol = "6"
    source   = "0.0.0.0/0"
    tcp_options {
      min = 443
      max = 443
    }
  }

  # ICMP type 3 code 4: "fragmentation needed". Without it, path-MTU discovery
  # black-holes and large responses hang rather than fail -- which for an SSE
  # stream looks exactly like the app being slow.
  ingress_security_rules {
    protocol = "1"
    source   = "0.0.0.0/0"
    icmp_options {
      type = 3
      code = 4
    }
  }

  # There is deliberately NO rule for 5432. The database is reachable on the
  # compose network and from nowhere else; deploy/docker-compose.yml also
  # publishes no port for it. Two independent controls, so adding one back by
  # accident does not expose Postgres on its own.
}

resource "oci_core_subnet" "public" {
  compartment_id             = var.compartment_ocid
  vcn_id                     = oci_core_vcn.main.id
  display_name               = "city-concierge-public"
  dns_label                  = "ccpub"
  cidr_block                 = "10.1.0.0/24"
  route_table_id             = oci_core_route_table.public.id
  security_list_ids          = [oci_core_security_list.public.id]
  prohibit_public_ip_on_vnic = false
}

# --- Instance ----------------------------------------------------------------

# Resolved rather than hardcoded: image OCIDs are region-specific and Oracle
# republishes Ubuntu images regularly, so a pinned OCID rots into an apply-time
# 404. `most_recent` on a filtered list is stable enough for a box that is
# rebuilt from a dump anyway.
data "oci_core_images" "ubuntu_arm" {
  compartment_id           = var.compartment_ocid
  operating_system         = "Canonical Ubuntu"
  operating_system_version = "22.04"
  shape                    = "VM.Standard.A1.Flex"
  sort_by                  = "TIMECREATED"
  sort_order               = "DESC"
}

resource "oci_core_instance" "app" {
  compartment_id      = var.compartment_ocid
  availability_domain = var.availability_domain
  display_name        = "city-concierge"
  shape               = "VM.Standard.A1.Flex"

  shape_config {
    ocpus         = var.instance_ocpus
    memory_in_gbs = var.instance_memory_gb
  }

  source_details {
    source_type             = "image"
    source_id               = data.oci_core_images.ubuntu_arm.images[0].id
    boot_volume_size_in_gbs = var.boot_volume_gb
  }

  create_vnic_details {
    subnet_id        = oci_core_subnet.public.id
    assign_public_ip = true
    hostname_label   = "cc"
  }

  metadata = {
    ssh_authorized_keys = file(pathexpand(var.ssh_public_key_path))
  }

  # Everything above defines the machine. Making it useful is deploy/provision.sh
  # and deploy/deploy.sh, deliberately outside Terraform: software on the box
  # changes daily and infrastructure does not, so mixing them means `plan` is
  # never clean and stops being a signal.
  lifecycle {
    ignore_changes = [
      # Oracle republishes Ubuntu images; a new one appearing must not propose
      # replacing a running instance that holds the database.
      source_details[0].source_id,
      metadata,
    ]
  }
}

# --- Backups -----------------------------------------------------------------

data "oci_objectstorage_namespace" "ns" {
  compartment_id = var.compartment_ocid
}

resource "oci_objectstorage_bucket" "backups" {
  compartment_id = var.compartment_ocid
  namespace      = data.oci_objectstorage_namespace.ns.namespace
  name           = "city-concierge-backups"
  access_type    = "NoPublicAccess"
  storage_tier   = "Standard"
  versioning     = "Enabled"

  # The phase-01 rescue found a Cloud SQL instance suspended with zero backups.
  # Versioning plus a retention rule is the cheap insurance against the same
  # shape of surprise: a bad nightly dump cannot overwrite the last good one.
}

resource "oci_objectstorage_object_lifecycle_policy" "backups" {
  bucket    = oci_objectstorage_bucket.backups.name
  namespace = data.oci_objectstorage_namespace.ns.namespace

  rules {
    name        = "expire-old-dumps"
    action      = "DELETE"
    time_amount = 30
    time_unit   = "DAYS"
    is_enabled  = true
    target      = "objects"
  }

  rules {
    name        = "expire-old-versions"
    action      = "DELETE"
    time_amount = 7
    time_unit   = "DAYS"
    is_enabled  = true
    target      = "previous-object-versions"
  }
}
