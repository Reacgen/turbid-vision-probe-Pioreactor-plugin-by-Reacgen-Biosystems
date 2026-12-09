#!/usr/bin/env bash
set -eu

if command -v systemd-run >/dev/null 2>&1; then
  sudo systemd-run --quiet --collect \
    --unit="turbidvision-plugin-web-restart-$$" --on-active=3s \
    /bin/systemctl restart pioreactor-web.target
fi
