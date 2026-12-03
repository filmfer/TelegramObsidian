#!/usr/bin/env bash
# =============================================================================
# fixsync.sh — Diagnose, back up and repair the vault -> Google Drive chain.
#
#   sudo bash fixsync.sh          # diagnose + backup only (changes nothing)
#   sudo bash fixsync.sh --fix    # backup, then repair and verify
#
# Failure it targets: after a reboot (or an rclone crash, e.g. during a large
# /organize) the container keeps writing to the LOCAL folder hidden under the
# rclone mount point, so notes never reach Google Drive while the bot looks OK.
#
# --fix does, in order (every step is logged; nothing is deleted):
#   1. backs up the container's vault view, the emergency export and any notes
#      stranded under the mount point into /root/obsidian-backups/rescue-<ts>/
#   2. stops the bot, clears a dead FUSE mount, moves stranded files aside
#   3. (re)starts the rclone mount service and waits for it
#   4. uploads stranded notes + emergency export to Drive (--ignore-existing:
#      never overwrites what is already on Drive)
#   5. makes Docker start only after the rclone mount (systemd drop-in)
#   6. rebuilds/starts the bot and verifies a test file reaches Drive
# =============================================================================
set -uo pipefail

FIX=0; [ "${1:-}" = "--fix" ] && FIX=1
CONTAINER="obsidian-agent"
REMOTE="gdrive"
EXPECTED_FOLDER_ID="1JOOY7ld6mGiw2mGXPQ0C5IithM8GpC5y"   # setup_rclone.sh
STAMP="$(date +%Y%m%d_%H%M%S)"
RESCUE="/root/obsidian-backups/rescue-$STAMP"
LOG="$RESCUE/fixsync.log"

G='\033[0;32m'; R='\033[0;31m'; Y='\033[1;33m'; B='\033[1;34m'; N='\033[0m'
mkdir -p "$RESCUE"
say()  { echo -e "$*" | tee -a "$LOG"; }
ok()   { say "${G}OK${N}   $*"; }
bad()  { say "${R}FAIL${N} $*"; }
warn() { say "${Y}WARN${N} $*"; }
step() { say "\n${B}== $* ==${N}"; }

[ "$(id -u)" -eq 0 ] || { echo "Run as root: sudo bash $0 ${1:-}"; exit 1; }

# ---------------------------------------------------------------- discover --
step "1. Discover"
BOT_DIR="$(docker inspect -f '{{ index .Config.Labels "com.docker.compose.project.working_dir" }}' "$CONTAINER" 2>/dev/null || true)"
[ -n "$BOT_DIR" ] || BOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
[ -f "$BOT_DIR/docker-compose.yml" ] && ok "bot dir: $BOT_DIR" || bad "docker-compose.yml not found in $BOT_DIR"

HOST_VAULT="$(grep -E '^OBSIDIAN_VAULT_HOST_PATH=' "$BOT_DIR/.env" 2>/dev/null | tail -1 | cut -d= -f2- | sed 's/[[:space:]]*#.*//; s/^["'\'']//; s/["'\'']$//')"
HOST_VAULT="${HOST_VAULT:-/srv/obsidian-vault}"
say "     .env OBSIDIAN_VAULT_HOST_PATH -> $HOST_VAULT"

CT_SRC="$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data/vault"}}{{.Source}}{{end}}{{end}}' "$CONTAINER" 2>/dev/null || true)"
if [ -z "$CT_SRC" ]; then
  warn "container $CONTAINER not found or has no /data/vault mount"
elif [ "$CT_SRC" = "$HOST_VAULT" ]; then
  ok "container mounts $CT_SRC"
else
  bad "container mounts $CT_SRC but .env says $HOST_VAULT"
fi

# Several rclone units may exist (old setups). Pick the one whose ExecStart
# mounts the bot's vault path, preferring an active one, then an enabled one.
mount_point_of() {
  systemctl show -p ExecStart --value "$1" 2>/dev/null | grep -oE 'argv\[\]=[^;]*' | head -1 \
    | awk '{for(i=1;i<=NF;i++) if($i=="mount"){print $(i+2); exit}}'
}
SVC=""; UNIT_MP=""; FALLBACK=""
for unit in $(systemctl list-unit-files --type=service --no-legend 2>/dev/null | awk '{print $1}' | grep -E '^rclone.*\.service$'); do
  u="${unit%.service}"; mp="$(mount_point_of "$u")"
  say "     rclone unit $u: mounts '${mp:-?}' ($(systemctl is-active "$u" 2>/dev/null), $(systemctl is-enabled "$u" 2>/dev/null))"
  [ "$mp" = "$HOST_VAULT" ] || continue
  if systemctl is-active -q "$u"; then SVC="$u"; break; fi
  if [ -z "$FALLBACK" ] || systemctl is-enabled -q "$u"; then FALLBACK="$u"; fi
done
SVC="${SVC:-$FALLBACK}"
if [ -n "$SVC" ]; then
  UNIT_MP="$HOST_VAULT"
  SVC_USER="$(systemctl show -p User --value "$SVC" 2>/dev/null)"
  ok "using rclone unit $SVC for $HOST_VAULT"
else
  bad "no rclone unit mounts $HOST_VAULT  <-- nothing brings Drive back after a reboot"
fi

rc() { if [ -n "${SVC_USER:-}" ] && [ "$SVC_USER" != "root" ]; then sudo -u "$SVC_USER" rclone "$@"; else rclone "$@"; fi; }
count_md() { tar -tzf "$1" 2>/dev/null | grep -c '\.md$' || true; }

# Read /proc/self/mountinfo directly: findmnt may miss FUSE mounts.
fstype_of()         { awk -v mp="$1" '$5==mp{for(i=7;i<=NF;i++) if($i=="-"){print $(i+1); exit}}' /proc/self/mountinfo | tail -1; }
is_rclone_mounted() { [ "$(fstype_of "$1")" = "fuse.rclone" ]; }
is_dead_mount()     { [ -n "$(fstype_of "$1")" ] && ! timeout 10 ls "$1" >/dev/null 2>&1; }

if is_rclone_mounted "$HOST_VAULT"; then
  if is_dead_mount "$HOST_VAULT"; then bad "$HOST_VAULT: rclone mount is DEAD (transport endpoint not connected)"
  else ok "$HOST_VAULT is a live rclone mount"; fi
else
  bad "$HOST_VAULT is NOT an rclone mount  <-- the bot writes to local disk, Drive never sees it"
fi

CT_FS="$(docker exec "$CONTAINER" sh -c 'awk "\$2==\"/data/vault\"{print \$3}" /proc/mounts' 2>/dev/null || true)"
[ "$CT_FS" = "fuse.rclone" ] && ok "container sees the Drive mount at /data/vault" \
                              || bad "container sees '${CT_FS:-nothing}' at /data/vault (should be fuse.rclone)"

FOLDER_ID="$(rc config show "$REMOTE" 2>/dev/null | awk -F' = ' '/^root_folder_id/{print $2}')"
if [ "$FOLDER_ID" = "$EXPECTED_FOLDER_ID" ]; then ok "rclone root_folder_id = $FOLDER_ID"
else warn "rclone root_folder_id = '${FOLDER_ID:-unset}' (repo expects $EXPECTED_FOLDER_ID) — check it is the folder your devices open"; fi

# ------------------------------------------------------------------ backup --
step "2. Backup -> $RESCUE"
if docker exec "$CONTAINER" true 2>/dev/null; then
  timeout 600 docker exec "$CONTAINER" tar -C /data/vault --exclude=./.git -czf - . > "$RESCUE/container-vault.tgz" 2>>"$LOG" \
    && ok "container vault view: $(count_md "$RESCUE/container-vault.tgz") notes" \
    || warn "container vault backup incomplete (dead mount?) — see emergency export below"
  timeout 600 docker exec "$CONTAINER" sh -c 'cd /app/data 2>/dev/null && [ -d emergency_export ] && tar -czf - emergency_export' > "$RESCUE/emergency-export.tgz" 2>>"$LOG" \
    && ok "emergency export: $(count_md "$RESCUE/emergency-export.tgz") notes" \
    || warn "no emergency export in the container yet"
else
  warn "container not running — skipping container backups"
fi

# Notes hidden UNDER the mount point: a non-recursive bind of / shows them.
PEEK="$(mktemp -d)"
STRANDED=0
if mount --bind / "$PEEK" 2>>"$LOG"; then
  if [ -d "$PEEK$HOST_VAULT" ]; then
    STRANDED="$(find "$PEEK$HOST_VAULT" -type f ! -path '*/.git/*' 2>/dev/null | wc -l)"
    if [ "$STRANDED" -gt 0 ]; then
      tar -C "$PEEK$HOST_VAULT" --exclude=./.git -czf "$RESCUE/stranded-under-mount.tgz" . 2>>"$LOG"
      warn "$STRANDED files stranded on local disk under $HOST_VAULT (saved to stranded-under-mount.tgz)"
      say "     newest:"; find "$PEEK$HOST_VAULT" -type f -name '*.md' ! -path '*/.git/*' -printf '%TY-%Tm-%Td %TH:%TM  %P\n' 2>/dev/null | sort -r | head -8 | sed 's/^/       /' | tee -a "$LOG"
    else
      ok "nothing stranded under the mount point"
    fi
  fi
  umount "$PEEK"
fi
rmdir "$PEEK" 2>/dev/null

if [ "$FIX" -eq 0 ]; then
  step "Diagnosis done (nothing changed). Backups in $RESCUE"
  say "To repair:  sudo bash $0 --fix"
  exit 0
fi

# --------------------------------------------------------------------- fix --
step "3. Repair"
[ -n "$SVC" ] || { bad "no rclone service to start — run setup_rclone.sh first"; exit 1; }
# Mount point must match what the bot uses.
if [ -n "${UNIT_MP:-}" ] && [ "$UNIT_MP" != "$HOST_VAULT" ]; then
  bad "rclone service mounts $UNIT_MP, bot expects $HOST_VAULT. Set OBSIDIAN_VAULT_HOST_PATH=$UNIT_MP in $BOT_DIR/.env and re-run (nothing was changed)."
  exit 1
fi


(cd "$BOT_DIR" && docker compose stop) >>"$LOG" 2>&1 && ok "bot stopped"

LIVE=0
if is_rclone_mounted "$HOST_VAULT" && ! is_dead_mount "$HOST_VAULT"; then
  LIVE=1; ok "Drive mount is live — no unmount needed"
elif grep -q " $HOST_VAULT " /proc/self/mountinfo; then
  systemctl stop "$SVC" 2>>"$LOG"
  fusermount3 -uz "$HOST_VAULT" 2>/dev/null || fusermount -uz "$HOST_VAULT" 2>/dev/null || umount -l "$HOST_VAULT" 2>/dev/null
  grep -q " $HOST_VAULT " /proc/self/mountinfo && { bad "could not unmount $HOST_VAULT (another unit re-mounts it?)"; exit 1; }
fi

mkdir -p "$HOST_VAULT"
[ -n "${SVC_USER:-}" ] && [ "$SVC_USER" != "root" ] && chown "$SVC_USER" "$HOST_VAULT"
if [ "$LIVE" -eq 1 ] && [ -s "$RESCUE/stranded-under-mount.tgz" ]; then
  mkdir -p "$RESCUE/stranded" && tar -xzf "$RESCUE/stranded-under-mount.tgz" -C "$RESCUE/stranded"
  ok "stranded files extracted from backup for upload (left in place under the mount)"
elif [ "$LIVE" -eq 0 ] && [ -n "$(ls -A "$HOST_VAULT" 2>/dev/null)" ]; then
  mkdir -p "$RESCUE/stranded"
  mv "$HOST_VAULT"/* "$HOST_VAULT"/.[!.]* "$RESCUE/stranded/" 2>/dev/null
  ok "stranded files moved to $RESCUE/stranded (mount point is empty again)"
fi

systemctl enable "$SVC" >>"$LOG" 2>&1 && ok "$SVC enabled at boot"
[ "$LIVE" -eq 1 ] || systemctl restart "$SVC"
for _ in $(seq 1 30); do is_rclone_mounted "$HOST_VAULT" && break; sleep 1; done
is_rclone_mounted "$HOST_VAULT" && ok "Google Drive mounted at $HOST_VAULT" \
  || { bad "rclone did not mount — see: journalctl -u $SVC -n 50"; exit 1; }

step "4. Upload rescued notes to Drive (never overwrites)"
for src in "$RESCUE/stranded" ; do
  [ -d "$src" ] || continue
  rc copy "$src" "$REMOTE:" --ignore-existing --exclude '.git/**' --exclude '.obsidian/**' -v 2>>"$LOG" \
    && ok "uploaded $(find "$src" -type f -name '*.md' | wc -l) stranded notes" || bad "upload of stranded notes failed (see $LOG)"
done
if [ -s "$RESCUE/emergency-export.tgz" ]; then
  mkdir -p "$RESCUE/emergency"; tar -xzf "$RESCUE/emergency-export.tgz" -C "$RESCUE/emergency"
  rc copy "$RESCUE/emergency/emergency_export" "$REMOTE:" --ignore-existing -v 2>>"$LOG" \
    && ok "emergency export merged into Drive (missing notes only)" || bad "emergency export upload failed"
fi

step "5. Boot order: Docker waits for the Drive mount"
mkdir -p /etc/systemd/system/docker.service.d
cat > /etc/systemd/system/docker.service.d/10-wait-rclone.conf <<EOF
[Unit]
After=$SVC.service
Wants=$SVC.service
EOF
systemctl daemon-reload && ok "docker.service now starts after $SVC.service"

step "6. Rebuild + start the bot"
(cd "$BOT_DIR" && docker compose up -d --build) >>"$LOG" 2>&1 && ok "bot started" || { bad "docker compose failed (see $LOG)"; exit 1; }
sleep 5
CT_FS="$(docker exec "$CONTAINER" sh -c 'awk "\$2==\"/data/vault\"{print \$3}" /proc/mounts' 2>/dev/null || true)"
[ "$CT_FS" = "fuse.rclone" ] && ok "container sees Google Drive at /data/vault" || bad "container sees '$CT_FS' at /data/vault"

TEST="_sync_check_$STAMP.md"
docker exec "$CONTAINER" sh -c "echo 'sync check $STAMP' > /data/vault/$TEST"
say "     waiting for $TEST to reach Drive (max 90s)..."
FOUND=0
for _ in $(seq 1 18); do
  sleep 5
  rc lsf "$REMOTE:" --files-only --include "$TEST" 2>/dev/null | grep -q . && { FOUND=1; break; }
done
docker exec "$CONTAINER" rm -f "/data/vault/$TEST"
[ "$FOUND" -eq 1 ] && ok "a file written by the bot reached Google Drive" \
                   || bad "test file did not reach Drive in 90s (see journalctl -u $SVC)"

step "Done. Log + backups: $RESCUE"
