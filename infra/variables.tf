variable "region" {
  description = "OCI region. The tenancy's home region and the only one anything is provisioned in."
  type        = string
  default     = "us-sanjose-1"
}

variable "oci_config_profile" {
  description = "Profile in ~/.oci/config. APIKEY does not expire; DEFAULT is the session token."
  type        = string
  default     = "APIKEY"
}

variable "tenancy_ocid" {
  description = "Tenancy OCID. Needed to list availability domains and shapes."
  type        = string
}

variable "compartment_ocid" {
  description = "The city-concierge compartment. Created by hand in phase 00 and imported, not created here."
  type        = string
  default     = "ocid1.compartment.oc1..aaaaaaaaqlal5iati3yzpmmoxritqchxzzjbzlng6ct33reysox4xfvt366q"
}

variable "availability_domain" {
  description = <<-EOT
    The single AD in us-sanjose-1. Hardcoded rather than read from a data
    source because the AD name is part of the capacity problem: A1 capacity is
    per-AD, and a config that silently moved to a different AD would be
    changing the one variable this project has been blocked on since phase 00.
  EOT
  type        = string
  default     = "xWHq:US-SANJOSE-1-AD-1"
}

variable "ssh_public_key_path" {
  description = "Public half of ~/.ssh/city_concierge_oracle. No passphrase, because CI deploys over SSH."
  type        = string
  default     = "~/.ssh/city_concierge_oracle.pub"
}

variable "instance_ocpus" {
  description = <<-EOT
    A1.Flex cores. Always Free was HALVED to 2 OCPU / 12 GB on 2026-06-15 in a
    silent docs edit; this tenancy is Pay As You Go, so 4 OCPUs would bill
    roughly $25-30/month rather than being refused. Raising this is a spending
    decision, not a sizing one.
  EOT
  type        = number
  default     = 2

  validation {
    condition     = var.instance_ocpus <= 2
    error_message = "More than 2 OCPUs leaves the Always Free allowance and bills on this PAYG tenancy. Raise the bound deliberately if that is intended."
  }
}

variable "instance_memory_gb" {
  description = "A1.Flex memory. The free allowance is 6 GB per OCPU."
  type        = number
  default     = 12

  validation {
    condition     = var.instance_memory_gb <= 12
    error_message = "More than 12 GB leaves the Always Free allowance on this PAYG tenancy."
  }
}

variable "boot_volume_gb" {
  description = <<-EOT
    50, not 100. The slimmed database is ~1 GB with place_relations kept and
    ~350 MB without, and 47 GB of the 200 GB free block-storage allowance is
    already spent on the pre-existing poc-scraper instance.
  EOT
  type        = number
  default     = 50
}

variable "allow_ssh_from" {
  description = <<-EOT
    Source CIDR for port 22. Defaults to the whole internet because the box is
    reached from a laptop on changing networks and from GitHub Actions, whose
    runner addresses are not stable. Key-only auth is the control. Narrow this
    if you ever get a static address.
  EOT
  type        = string
  default     = "0.0.0.0/0"
}
