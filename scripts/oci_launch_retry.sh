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
# Auth: the [APIKEY] profile, which DOES NOT EXPIRE. That is the whole point --
# this loop runs for days and the thing it is waiting for arrives without
# warning, so every hour it spends unauthenticated is an hour of not asking.
#
# This used to default to the DEFAULT browser-session-token profile, because an
# earlier note recorded API keys as unusable: "authenticates GET requests fine
# but returns 401 NotAuthenticated on the instance-launch POST". **That was
# wrong, and it cost days.** Re-tested 2026-08-10: the launch POST under
# [APIKEY] returns `InternalError / Out of host capacity` -- the same answer the
# session token gets, which is proof the request authenticated and authorized
# fine. The original 401 was almost certainly the key's propagation delay, which
# PROGRESS.md documents as ~1 minute and which nobody re-tested afterwards.
#
# The session-token path was also worse than advertised. Its header claimed
# refreshes work "for up to 24h"; measured, it died after **8 hours** (10:41 ->
# 18:40 on 2026-08-07, refreshing every 20 min the whole time), and the run
# before it died the same day too. That meant re-authenticating roughly three
# times a day, and in practice meant 2.5 days of the loop not running at all.
#
# To go back to the session token for one run:
#   OCI_CLI_PROFILE=DEFAULT OCI_CLI_AUTH=security_token ./scripts/oci_launch_retry.sh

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
# Wall-clock, not attempt count: each cycle is INTERVAL plus a ~60s API call, so
# counting attempts made the fallback fire at ~3.6h when it advertised ~2h.
FALLBACK_AFTER_SEC=${FALLBACK_AFTER_SEC:-$((2 * 3600))}
STARTED_AT=$(date +%s)

log() { printf '%s  %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$1"; }

# Desktop alert, so you don't have to babysit a log file. Silent no-op off macOS.
notify() {  # notify <title> <message> <sound>
  command -v osascript >/dev/null 2>&1 || return 0
  osascript -e "display notification \"$2\" with title \"$1\" sound name \"${3:-Glass}\"" \
    >/dev/null 2>&1 || true
}

# Single-instance lock.
#
# Two copies of this loop is not untidiness, it is money. The idempotence check
# below runs ONCE, before the retry loop, and never again -- so two processes
# started minutes apart both see no instance, both enter the loop, and both can
# win when capacity finally appears. That is 2 x 2 OCPU = 4 OCPU, which on this
# Pay As You Go tenancy BILLS (~$25-30/month) rather than being refused. It
# nearly happened on 2026-08-07: two loops ran for three minutes before being
# caught, and only the ongoing capacity shortage prevented a double launch.
#
# `mkdir` rather than `flock`: flock is util-linux and is absent on macOS, which
# is where this actually runs. mkdir is atomic on every POSIX filesystem.
LOCK_DIR="${TMPDIR:-/tmp}/oci_launch_retry.lock"

if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  holder=$(cat "$LOCK_DIR/pid" 2>/dev/null || true)
  if [ -n "$holder" ] && kill -0 "$holder" 2>/dev/null; then
    log "another retry loop is already running (pid $holder) -- refusing to start a second"
    log "  watch it with: tail -f /tmp/a1-launch.log"
    exit 0
  fi
  # The holder is gone without releasing: kill -9, a crash, or a reboot. The
  # EXIT trap below covers every ordinary ending, so reaching here is rare.
  log "clearing a stale lock left by pid ${holder:-unknown}"
  rm -rf "$LOCK_DIR"
  mkdir "$LOCK_DIR" 2>/dev/null || { log "cannot acquire $LOCK_DIR -- giving up"; exit 1; }
fi

printf '%s\n' "$$" > "$LOCK_DIR/pid"
# Closes the one remaining hole: two processes can both clear the same stale
# lock and both mkdir, because the second's rm -rf removes the first's fresh
# directory. Re-reading after a pause settles who actually owns it. Costs 0.3s
# once, against a loop that runs for hours.
sleep 0.3
if [ "$(cat "$LOCK_DIR/pid" 2>/dev/null || true)" != "$$" ]; then
  log "lost a lock race to another loop -- exiting"
  exit 0
fi

# Release on every ordinary ending, including the `pkill -f oci_launch_retry`
# that is the normal way to stop this.
#
# The signal traps MUST exit. A `trap '<cleanup>' TERM` with no exit swallows
# the signal: bash runs the handler and then carries straight on with the loop,
# so the script becomes unkillable by pkill and only `kill -9` stops it --
# which then skips the cleanup entirely and leaves a stale lock. Adding the
# trap without the exit made this script survive ten minutes of SIGTERM during
# development, which is how it was caught. EXIT is separate because it must not
# recurse.
release_lock() { rm -rf "$LOCK_DIR"; }
trap release_lock EXIT
trap 'release_lock; exit 130' INT
trap 'release_lock; exit 143' TERM

# Idempotence: never launch a second box.
#
# Must fail CLOSED. An earlier version tested "output is non-empty", which a CLI
# error message (e.g. an expired session token printing a re-auth prompt on
# stdout) satisfied — so the script reported "already exists" and exited without
# ever attempting a launch. Require an actual instance OCID, and treat a failed
# list call as fatal rather than as "nothing exists" or "something exists".
if ! existing=$(oci compute instance list --compartment-id "$COMPARTMENT" --all \
  --query "data[?\"display-name\"=='$NAME' && \"lifecycle-state\"!='TERMINATED'].id" \
  --raw-output </dev/null 2>&1); then
  log "cannot list instances — auth or connectivity problem, refusing to guess:"
  printf '%s\n' "$existing" | head -3
  exit 1
fi
if printf '%s' "$existing" | grep -q 'ocid1\.instance'; then
  log "instance '$NAME' already exists — nothing to do"
  exit 0
fi

REFRESH_EVERY=$((20 * 60 / INTERVAL))   # refresh the session token every ~20 min

attempt=0
while true; do
  attempt=$((attempt + 1))

  if [ "$OCI_CLI_AUTH" = "security_token" ] && [ $((attempt % REFRESH_EVERY)) -eq 0 ]; then
    if oci session refresh --profile "$OCI_CLI_PROFILE" >/dev/null 2>&1; then
      log "session token refreshed"
    else
      log "session refresh failed — re-run 'oci session authenticate --region us-sanjose-1 --profile-name DEFAULT'"
    fi
  fi

  # Past the fallback window, alternate: keep asking for the preferred shape on odd
  # attempts, try the smaller one on even. A smaller shape finds capacity more often,
  # and holding ANY box unblocks the next phase — an A1 Flex can be resized up later.
  elapsed=$(( $(date +%s) - STARTED_AT ))
  if $ALLOW_FALLBACK && [ "$elapsed" -gt "$FALLBACK_AFTER_SEC" ] && [ $((attempt % 2)) -eq 0 ]; then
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

    # Durable marker any later session (or you) can read without the log.
    printf 'instance_id=%s\npublic_ip=%s\nocpus=%s\nmemory_gb=%s\nlaunched_at=%s\n' \
      "$id" "$ip" "$OCPUS" "$MEM" "$(date '+%Y-%m-%d %H:%M:%S')" > "$HOME/.city-concierge-instance"
    notify "Oracle A1 is UP" "${OCPUS} OCPU / ${MEM} GB at $ip — phase 02 can start" "Glass"
    exit 0
  fi

  if printf '%s' "$out" | grep -q 'Out of host capacity'; then
    reason="out of host capacity"
  elif printf '%s' "$out" | grep -q 'QuotaExceeded'; then
    reason="quota exceeded (check the quota policy)"
  elif printf '%s' "$out" | grep -qi 'expired\|NotAuthenticated'; then
    # Under the default [APIKEY] profile this should never fire: API keys do not
    # expire. If it does, the key was revoked or removed from the user, and the
    # advice below is wrong -- check the OCI console's API Keys list first.
    if [ "$OCI_CLI_AUTH" = "security_token" ]; then
      log "attempt $attempt: AUTH FAILED — re-run 'oci session authenticate --region us-sanjose-1 --profile-name DEFAULT' then restart this script"
      notify "A1 retry STOPPED" "OCI session expired — re-authenticate and restart the loop" "Basso"
    else
      log "attempt $attempt: AUTH FAILED under the API-key profile — the key was revoked or is no longer on the user. Check API Keys in the console; do NOT just restart."
      printf '%s\n' "$out" | head -5
      notify "A1 retry STOPPED" "API key rejected — check API Keys in the OCI console" "Basso"
    fi
    exit 1
  else
    reason=$(printf '%s' "$out" | grep -oE '"message": "[^"]*"' | head -1)
  fi

  log "attempt $attempt (${OCPUS}/${MEM}): $reason — retrying in ${INTERVAL}s"
  # Backgrounded + `wait` so a signal lands immediately. Bash defers a trap
  # until the current foreground command finishes, so a plain `sleep 120` makes
  # pkill take up to two minutes to be noticed; `wait` is interruptible.
  sleep "$INTERVAL" &
  wait $!
done
