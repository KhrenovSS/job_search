#!/usr/bin/env bash
# One-time step for the OWNER: LightDM logs this user into the desktop at boot without a password, so that Firefox
# (autostarted by scripts/setup_firefox.sh) comes back by itself after a power cut. Decision #94.
# Trade-off: whoever switches the computer on gets the desktop and the browser.
# Usage:  sudo bash scripts/setup_autologin.sh            Undo:  sudo bash scripts/setup_autologin.sh --remove
# LightDM is not restarted here: that would close an open desktop. The setting works from the next boot.
set -euo pipefail
DST="/etc/lightdm/lightdm.conf.d/50-hh-scout-autologin.conf"

if [[ $EUID -ne 0 ]]; then
  echo "Нужен sudo: sudo bash scripts/setup_autologin.sh" >&2; exit 1
fi
if [[ "${1:-}" == "--remove" ]]; then
  rm -f "$DST"
  echo "Удалён $DST — со следующей загрузки снова нужен пароль."
  exit 0
fi
if [[ $# -gt 0 ]]; then
  echo "Неизвестный аргумент: $1 (есть только --remove)" >&2; exit 1
fi
USER_NAME="${SUDO_USER:-}"
if [[ -z "$USER_NAME" || "$USER_NAME" == "root" ]]; then
  echo "Не понял, кого пускать: запустите через sudo от имени обычного пользователя" >&2; exit 1
fi

mkdir -p "$(dirname "$DST")"
printf '[Seat:*]\nautologin-user=%s\nautologin-user-timeout=0\n' "$USER_NAME" > "$DST"
chmod 644 "$DST"
echo "Создан $DST: вход пользователя $USER_NAME без пароля со следующей загрузки."
echo "Проверить сейчас, если на экране окно входа: sudo systemctl restart lightdm (открытый рабочий стол закроется!)."
