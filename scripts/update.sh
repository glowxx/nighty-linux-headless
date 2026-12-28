#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# nighty-linux-headless - Auto-Updater
# Safely pulls the latest updates from GitHub and restarts the bot.
# Supports both Docker and Bare Metal deployments on ARM64 and X64.
# ─────────────────────────────────────────────────────────────────────────────
set -uo pipefail

if [ -n "${BASH_SOURCE[0]:-}" ] && [ "${BASH_SOURCE[0]}" != "bash" ] && [ "${BASH_SOURCE[0]:0:5}" != "/dev/" ]; then
  HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
else
  HERE="${NIGHTY_DOCKER_DIR:-$HOME/nighty-linux-headless}"
fi
cd "$HERE"

if [ -t 1 ]; then B=$'\033[1m'; G=$'\033[32m'; Y=$'\033[33m'; C=$'\033[36m'; R=$'\033[31m'; N=$'\033[0m'; else B=; G=; Y=; C=; R=; N=; fi
ok()   { printf '  %s✓%s %s\n' "$G" "$N" "$*"; }
info() { printf '%s==>%s %s\n' "$C" "$N" "$*"; }
warn() { printf '  %s!%s %s\n' "$Y" "$N" "$*"; }
need() { command -v "$1" >/dev/null 2>&1; }

SUDO=""
if [ "$(id -u)" -ne 0 ] && need sudo; then SUDO="sudo"; fi

printf "\n%s%s============================================================%s\n" "$C" "$B" "$N"
printf " %snighty-linux-headless - auto-updater%s\n" "$B" "$N"
printf "%s%s============================================================%s\n\n" "$C" "$B" "$N"

if ! need git; then
  warn "Git is not installed. Will attempt to update via curl..."
fi

info "Pulling latest updates from GitHub..."

# If it's a git repository, update gracefully using git pull
if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  stashed=0
  OLD_STASH="$(git rev-parse -q --verify refs/stash || true)"
  git stash >/dev/null 2>&1 || true
  NEW_STASH="$(git rev-parse -q --verify refs/stash || true)"
  if [ "$OLD_STASH" != "$NEW_STASH" ]; then
    stashed=1
  fi

  if ! git pull --no-edit origin main; then
      warn "Failed to pull updates from GitHub. Check your network or git status."
      if [ "$stashed" -eq 1 ]; then git stash pop >/dev/null 2>&1 || true; fi
      exit 1
  fi

  if [ "$stashed" -eq 1 ]; then
    git stash pop >/dev/null 2>&1 || true
  fi
else
  # Fallback for users who uploaded via ZIP (no .git folder)
  info "Not a git repository. Fetching latest release via tarball..."
  if ! curl -fsSL https://github.com/glowxx/nighty-linux-headless/archive/refs/heads/main.tar.gz | tar -xz --strip-components=1; then
    warn "Failed to download updates. Check your network."
    exit 1
  fi
fi

ok "Repository updated to latest version"

# Determine deployment type. An installed Docker CLI whose daemon is down or
# inaccessible must NOT fall through to the host installer; only a reachable
# Docker with no 'nighty' container counts as a bare-metal deployment.
is_docker=0
if need docker; then
  docker_names="$(docker ps -a --format '{{.Names}}')"
  docker_rc=$?
  if [ "$docker_rc" -ne 0 ]; then
    warn "Docker is installed but unavailable (daemon not running or permission denied)."
    warn "Refusing to run the bare-metal installer. Fix Docker access and re-run this updater."
    exit 1
  fi
  if printf '%s\n' "$docker_names" | grep -qx nighty; then
    if [ ! -f "$HERE/docker-compose.yml" ]; then
      warn "Docker container 'nighty' exists but docker-compose.yml is missing."
      warn "Refusing to run the bare-metal installer. Restore docker-compose.yml and re-run."
      exit 1
    fi
    is_docker=1
  fi
fi

if [ "$is_docker" -eq 1 ]; then
  info "Detected Docker deployment. Rebuilding the image before replacing the container..."
  if ! docker compose build; then
    warn "Failed to build the Docker image - the existing container was left untouched."
    exit 1
  fi
  if ! docker compose up -d --force-recreate; then
    warn "Failed to replace the Docker container with the rebuilt image."
    exit 1
  fi
  ok "Docker image rebuilt and container replaced!"
else
  info "Detected Bare Metal deployment. Re-running installer for new dependencies..."
  if ! bash scripts/install.sh; then
    warn "install.sh failed - aborting restart."
    exit 1
  fi
  
  info "Restarting Nighty service..."
  if need systemctl && systemctl is-active --quiet nighty.service; then
    if ${SUDO:+$SUDO -n} systemctl restart nighty.service; then
      ok "nighty.service restarted!"
    else
      warn "Failed to restart nighty.service. Start it manually using 'bash scripts/run.sh'."
      exit 1
    fi
  else
    warn "systemd service not active. Please restart Nighty manually using 'bash scripts/run.sh'."
  fi
fi

echo
printf '%sDone.%s Your Nighty installation is now up to date.\n' "$G" "$N"
