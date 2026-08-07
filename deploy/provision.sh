#!/usr/bin/env bash
#
# Turn a bare Ubuntu 22.04 aarch64 A1 instance into something deploy.sh can run
# on. Run ONCE, as the `ubuntu` user, over SSH:
#
#   scp deploy/provision.sh ubuntu@<ip>:~ && ssh ubuntu@<ip> 'bash ~/provision.sh'
#
# Deliberately NOT Terraform's job. Terraform makes the box; this makes it
# useful. Keeping provisioning out of the state file is what lets `terraform
# plan` stay clean while the software on the box changes daily.
#
# Idempotent: safe to rerun after a rebuild or a partial failure.

set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/pjnhek/city-concierge.git}"
APP_DIR="${HOME}/app"

log() { printf '\n==> %s\n' "$*"; }

log "Installing Docker Engine and the compose plugin"
if ! command -v docker >/dev/null 2>&1; then
	sudo apt-get update
	sudo apt-get install -y ca-certificates curl gnupg git
	sudo install -m 0755 -d /etc/apt/keyrings
	curl -fsSL https://download.docker.com/linux/ubuntu/gpg \
		| sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
	sudo chmod a+r /etc/apt/keyrings/docker.gpg
	# shellcheck disable=SC1091  # /etc/os-release exists on the box, not in CI
	codename="$(. /etc/os-release && echo "${VERSION_CODENAME}")"
	echo "deb [arch=arm64 signed-by=/etc/apt/keyrings/docker.gpg] \
https://download.docker.com/linux/ubuntu ${codename} stable" \
		| sudo tee /etc/apt/sources.list.d/docker.list >/dev/null
	sudo apt-get update
	sudo apt-get install -y docker-ce docker-ce-cli containerd.io \
		docker-buildx-plugin docker-compose-plugin
	sudo usermod -aG docker "${USER}"
	echo "    NOTE: log out and back in (or run 'newgrp docker') before deploy.sh"
else
	echo "    docker already installed"
fi

log "Installing Node.js 22 (the frontend is built on the box)"
if ! command -v node >/dev/null 2>&1; then
	curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
	sudo apt-get install -y nodejs
else
	echo "    node $(node --version) already installed"
fi

log "Opening 80 and 443 in the host firewall"
# Ubuntu's OCI images ship iptables rules that drop everything except 22, which
# is INDEPENDENT of the VCN security list. Opening the security list alone
# leaves Caddy unreachable and the symptom is an indistinguishable timeout --
# this is the single most common way an OCI deploy looks broken.

# Install the persistence package FIRST rather than assuming it is present.
# The rules below survive a reboot only if something saves them, and the
# fallback path (writing /etc/iptables/rules.v4 by hand) needs both the
# directory and the package's boot-time restore hook to exist. Preseeded
# because iptables-persistent otherwise opens an interactive dialog and hangs
# an unattended provision run.
if ! dpkg -s iptables-persistent >/dev/null 2>&1; then
	echo iptables-persistent iptables-persistent/autosave_v4 boolean false \
		| sudo debconf-set-selections
	echo iptables-persistent iptables-persistent/autosave_v6 boolean false \
		| sudo debconf-set-selections
	sudo DEBIAN_FRONTEND=noninteractive apt-get install -y iptables-persistent
fi
sudo install -d -m 755 /etc/iptables

sudo iptables -C INPUT -p tcp --dport 80 -j ACCEPT 2>/dev/null \
	|| sudo iptables -I INPUT 6 -p tcp --dport 80 -j ACCEPT
sudo iptables -C INPUT -p tcp --dport 443 -j ACCEPT 2>/dev/null \
	|| sudo iptables -I INPUT 6 -p tcp --dport 443 -j ACCEPT

# Persist. netfilter-persistent ships with the package installed above, so the
# fallback should be unreachable; it stays as a belt-and-braces path for an
# image that provides the directory but not the command.
if command -v netfilter-persistent >/dev/null 2>&1; then
	sudo netfilter-persistent save
else
	sudo iptables-save | sudo tee /etc/iptables/rules.v4 >/dev/null
fi

log "Cloning the repo to ${APP_DIR}"
if [ -d "${APP_DIR}/.git" ]; then
	git -C "${APP_DIR}" pull --ff-only
else
	git clone "${REPO_URL}" "${APP_DIR}"
fi

log "Next steps (manual, they need secrets)"
cat <<'EOF'
  1. cp ~/app/deploy/stack.env.example ~/app/deploy/.env
  2. edit ~/app/deploy/.env  -- POSTGRES_PASSWORD, OPENAI_API_KEY,
     VITE_GOOGLE_MAPS_API_KEY, and SITE_ADDRESS if you have a domain
  3. restore the phase-01 dump into the db service (see rebuild_plan/02-oracle-box-and-db.md)
  4. ~/app/deploy/deploy.sh
EOF
