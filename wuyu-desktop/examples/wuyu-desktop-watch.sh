#!/usr/bin/env bash
# Install this script only on the Muse side. The runtime provides wake and silent.
set -euo pipefail
umask 077
if [[ ${1:-} != --sync-only ]]; then
  source "${HATCH_HOOK_RUNTIME:?Muse Hook runtime required}"
fi
# The Muse runtime may execute a temporary copy of this script.
helper="$HOME/hooks/scripts/muse_persona.py"
if [[ ! -f "$helper" ]]; then
  helper="$(dirname -- "$0")/muse_persona.py"
fi
vm() {
  if [[ -x "$HOME/workspace/wuyu-service/vm_ssh.sh" ]]; then
    "$HOME/workspace/wuyu-service/vm_ssh.sh" "$1"
  else
    ssh -o BatchMode=yes -o ConnectTimeout=5 wuyu-vm "$1"
  fi
}
memory_version() {
  local v
  v="$(python3 -B "$helper" --version)" || v=none
  if [[ "$v" =~ ^[0-9a-f]{16}$ ]]; then echo "$v"; else echo none; fi
}
known="$(memory_version)"
sync_cmd='cd "$HOME/wuyu-desktop" && python3 -B service/persona.py --sync'
if [[ ${1:-} == --sync-only ]]; then
  # Manual setup checks the receipt immediately, without polling or waking a worker.
  offer="$(vm "$sync_cmd $known")"
  if [[ "$offer" == 'WUYU_PERSONA '* ]]; then
    python3 -B "$helper" --install "$known" <<< "${offer#WUYU_PERSONA }" >/dev/null
    known="$(memory_version)"
    offer="$(vm "$sync_cmd $known")"
  fi
  [[ "$known" != none && "$offer" == "WUYU_VERIFIED $known" ]] || exit 1
  echo "Muse memory verified: $known"
  exit 0
fi

# One SSH call and one Python startup on current VMs. Older pollers do not
# recognize --sync-known and still need the standalone sync before polling.
if ! out="$(vm "cd \"\$HOME/wuyu-desktop\" || exit 1
  if grep -q -- '--sync-known' service/poll_loop.py; then
    exec timeout 52 python3 -B service/poll_loop.py --sync-known $known
  fi
  python3 -B service/persona.py --sync $known || echo 'memory sync unavailable' >&2
  exec timeout 52 python3 -B service/poll_loop.py")"; then
  echo "Could not complete the VM poll" >&2
  silent "ssh_error" '{}'
  exit 0
fi
if [[ "$out" == 'WUYU_VERIFIED '*$'\n'* ]]; then
  out="${out#*$'\n'}"
elif [[ "$out" == 'WUYU_PERSONA '*$'\n'* ]]; then
  offer="${out%%$'\n'*}"
  out="${out#*$'\n'}"
  python3 -B "$helper" --install "$known" <<< "${offer#WUYU_PERSONA }" >/dev/null ||
    echo "Muse memory not verified, retrying on next poll" >&2
fi
case "$out" in
  'WAKE new_messages '*)
    events="${out#WAKE new_messages }"
    # Optional local timing only. Never send chat data via argv or let a
    # missing, outdated or stalled helper suppress the actual wake.
    recorder="${helper%/*}/reply.py"
    if [[ -f "$recorder" ]]; then
      timeout -k 1 1 python3 -B "$recorder" --record-wake <<< "$events" >/dev/null 2>&1 || :
    fi
    wake "wuyu_new_messages" "{\"events\": $events}" ;;
  'WAKE login_abnormal '*)
    wake "wuyu_login_abnormal" "{\"detail\": ${out#WAKE login_abnormal }}" ;;
  SILENT*) silent "no_change" '{}' ;;
  *) echo "Unexpected VM response" >&2; silent "invalid_response" '{}' ;;
esac
