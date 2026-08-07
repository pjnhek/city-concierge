terraform {
  required_version = ">= 1.5.0"

  required_providers {
    oci = {
      source  = "oracle/oci"
      version = "~> 7.0"
    }
  }

  # State stays local and gitignored (see .gitignore: infra/*.tfstate*).
  #
  # Not in Object Storage on purpose: this configuration MANAGES that bucket,
  # so putting the state inside it means a chicken-and-egg on the first apply
  # and an unrecoverable position if the bucket is ever lost. One operator, one
  # laptop, one state file. If that stops being true, move to an OCI backend
  # with a bucket created outside this configuration.
}

provider "oci" {
  region = var.region

  # Auth comes from ~/.oci/config. The [APIKEY] profile (set up 2026-08-05,
  # fingerprint d7:df:76:..., key at ~/.oci/keys/city_concierge_api.pem) does
  # not expire, which is what makes an unattended run possible.
  #
  # Known limitation, recorded in PROGRESS.md and worth repeating here: that
  # profile authenticates GET requests but returned 401 on the instance-launch
  # POST when scripts/oci_launch_retry.sh used it. If `terraform apply` fails
  # to create the instance while `plan` works, that is this, not a config
  # error -- re-authenticate the session token profile and retry.
  config_file_profile = var.oci_config_profile
}
