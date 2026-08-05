#!/usr/bin/env bash
# Retry the Ampere A1 instance launch until Oracle has capacity.
#
# "Out of host capacity" (HTTP 500, code InternalError) is the normal, expected
# response for Always Free A1 shapes in a busy region. It clears on its own,
# sometimes in minutes, sometimes in days. This just keeps asking.
#
#   ./scripts/oci_launch_retry.sh                # preferred shape only
#   ./scripts/oci_launch_retry.sh --allow-fallback   # accept 1 OCPU / 6 GB after 2h
#
# Run it detached so it outlives your terminal (and any Claude session):
#   nohup ./scripts/oci_launch_retry.sh --allow-fallback > /tmp/a1-launch.log 2>&1 &
#   tail -f /tmp/a1-launch.log
#
# Auth: uses the APIKEY profile in ~/.oci/config, which is API-key based and does
# NOT expire. The DEFAULT profile is browser-session based and dies after ~1h,
# which is useless for a multi-day capacity wait.

set -uo pipefail

export OCI_CLI_PROFILE=${OCI_CLI_PROFILE:-APIKEY}
export OCI_CLI_AUTH=${OCI_CLI_AUTH:-api_key}
export SUPPRESS_LABEL_WARNING=True

COMPARTMENT="ocid1.compartment.oc1..aaaaaaaaqlal5iati3yzpmmoxritqchxzzjbzlng6ct33reysox4xfvt366q"
SUBNET="ocid1.subnet.oc1.us-sanjose-1.aaaaaaaan237zepvopttqhirt3mkn5e7oplx36k3jvnqs3jfo5mn4trqodda"
IMAGE="ocid1.image.oc1.us-sanjose-1.aaaaaaaat56ph7yqibdlehk4rygbmo27i5g37uezts5uhihoiis6nln2r6sq"
AD="xWHq:US-SANJOSE-1-AD-1"
SSH_KEY="$HOME/.ssh/city_concierge_oracle.pub"
NAME="city-concierge"
BOOT_GB=50
INTERVAL=${INTERVAL:-120}

ALLOW_FALLBACK=false
[ "${1:-}" = "--allow-fallback" ] && ALLOW_FALLBACK=true
FALLBACK_AFTER=$((2 * 3600 / INTERVAL))   # ~2 hours of attempts

log() { printf '%s  %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$1"; }

# Idempotence: never launch a second box.
existing=$(oci compute instance list --compartment-id "$COMPARTMENT" --all \
  --query "data[?\"display-name\"=='$NAME' && \"lifecycle-state\"!='TERMINATED'].id" \
  --raw-output 2>/dev/null)
if [ -n "$existing" ] && [ "$existing" != "[]" ]; then
  log "instance '$NAME' already exists — nothing to do"
  exit 0
fi

attempt=0
while true; do
  attempt=$((attempt + 1))

  if $ALLOW_FALLBACK && [ "$attempt" -gt "$FALLBACK_AFTER" ]; then
    OCPUS=1; MEM=6
  else
    OCPUS=2; MEM=12
  fi

  out=$(oci compute instance launch \
    --compartment-id "$COMPARTMENT" --availability-domain "$AD" \
    --shape VM.Standard.A1.Flex --shape-config "{\"ocpus\":$OCPUS,\"memoryInGBs\":$MEM}" \
    --image-id "$IMAGE" --subnet-id "$SUBNET" --display-name "$NAME" \
    --boot-volume-size-in-gbs "$BOOT_GB" --assign-public-ip true \
    --ssh-authorized-keys-file "$SSH_KEY" \
    --wait-for-state RUNNING --query 'data.id' --raw-output 2>&1)

  if printf '%s' "$out" | grep -q '^ocid1.instance'; then
    id=$(printf '%s' "$out" | grep '^ocid1.instance')
    log "LAUNCHED ${OCPUS} OCPU / ${MEM} GB — $id"
    ip=$(oci compute instance list-vnics --instance-id "$id" \
      --query 'data[0]."public-ip"' --raw-output 2>/dev/null)
    log "public IP: $ip"
    log "ssh -i ~/.ssh/city_concierge_oracle ubuntu@$ip"
    exit 0
  fi

  if printf '%s' "$out" | grep -q 'Out of host capacity'; then
    reason="out of host capacity"
  elif printf '%s' "$out" | grep -q 'QuotaExceeded'; then
    reason="quota exceeded (check the quota policy)"
  elif printf '%s' "$out" | grep -qi 'expired\|NotAuthenticated'; then
    log "attempt $attempt: AUTH FAILED — check the APIKEY profile in ~/.oci/config"
    exit 1
  else
    reason=$(printf '%s' "$out" | grep -oE '"message": "[^"]*"' | head -1)
  fi

  log "attempt $attempt (${OCPUS}/${MEM}): $reason — retrying in ${INTERVAL}s"
  sleep "$INTERVAL"
done
