#!/usr/bin/env bash
# Install this script only on the Muse side. The runtime provides wake and silent.
set -euo pipefail
source "${HATCH_HOOK_RUNTIME:?Muse Hook runtime required}"
if ! out="$(ssh -o BatchMode=yes -o ConnectTimeout=5 wuyu-vm \
  'cd "$HOME/wuyu-desktop" && timeout 52 python3 -B service/poll_loop.py')"; then
  echo "Could not complete the VM poll" >&2
  silent "ssh_error" '{}'
  exit 0
fi
case "$out" in
  'WAKE new_messages '*)
    wake "wuyu_new_messages" "{\"events\": ${out#WAKE new_messages }}" ;;
  'WAKE login_abnormal '*)
    wake "wuyu_login_abnormal" "{\"detail\": ${out#WAKE login_abnormal }}" ;;
  SILENT*) silent "no_change" '{}' ;;
  *) echo "Unexpected VM response" >&2; silent "invalid_response" '{}' ;;
esac
