#!/usr/bin/env bash
#
# Reconcile this configuration with the hand-built box. Run this INSTEAD of a
# first `terraform apply`.
#
#   cd infra && ./import.sh
#
# Why import rather than apply: the compartment holds the only live copy of a
# database that took a billing rescue to recover in phase 01, and A1 capacity is
# a lottery -- destroying a running instance to prove a config would risk not
# getting one back. A clean `terraform plan` against imported infrastructure is
# also the stronger claim: it says the config matches reality, where a
# greenfield apply says only that it creates something.
#
# Each import is skipped if the address is already in state, so this is safe to
# rerun after a partial failure.

set -euo pipefail

command -v terraform >/dev/null || { echo "terraform not found" >&2; exit 1; }
[ -f terraform.tfvars ] || { echo "missing terraform.tfvars -- copy terraform.tfvars.example" >&2; exit 1; }

# Fill these from the OCI console (or `oci ... list`) before running.
: "${VCN_OCID:?export VCN_OCID=ocid1.vcn.oc1...}"
: "${IGW_OCID:?export IGW_OCID=ocid1.internetgateway.oc1...}"
: "${ROUTE_TABLE_OCID:?export ROUTE_TABLE_OCID=ocid1.routetable.oc1...}"
: "${SECURITY_LIST_OCID:?export SECURITY_LIST_OCID=ocid1.securitylist.oc1...}"
: "${SUBNET_OCID:?export SUBNET_OCID=ocid1.subnet.oc1...}"
: "${INSTANCE_OCID:?export INSTANCE_OCID=ocid1.instance.oc1...}"
: "${OS_NAMESPACE:?export OS_NAMESPACE=<your object storage namespace>}"

terraform init -input=false

import_one() {
	local address="$1" id="$2"
	if terraform state show "${address}" >/dev/null 2>&1; then
		echo "  already in state: ${address}"
	else
		echo "  importing: ${address}"
		terraform import -input=false "${address}" "${id}"
	fi
}

echo "==> Importing the hand-built infrastructure"
import_one oci_core_vcn.main "${VCN_OCID}"
import_one oci_core_internet_gateway.main "${IGW_OCID}"
import_one oci_core_route_table.public "${ROUTE_TABLE_OCID}"
import_one oci_core_security_list.public "${SECURITY_LIST_OCID}"
import_one oci_core_subnet.public "${SUBNET_OCID}"
import_one oci_core_instance.app "${INSTANCE_OCID}"
import_one oci_objectstorage_bucket.backups "n/${OS_NAMESPACE}/b/city-concierge-backups"
import_one oci_objectstorage_object_lifecycle_policy.backups "n/${OS_NAMESPACE}/b/city-concierge-backups/l"

echo
echo "==> The actual test. This must report: No changes."
echo "    Anything else is a real difference between this config and the box;"
echo "    fix the CONFIG to match reality, never apply to make reality match."
terraform plan -input=false -detailed-exitcode && echo "    clean" || {
	code=$?
	[ "${code}" -eq 2 ] && echo "    DRIFT: plan proposes changes. Reconcile the config above." >&2
	exit "${code}"
}
