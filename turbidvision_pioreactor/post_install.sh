#!/usr/bin/env bash
set -eu

# The web server loads plugins only when it starts. Defer the restart so an
# install started from the UI can finish first.
if command -v systemd-run >/dev/null 2>&1; then
  sudo systemd-run --quiet --collect \
    --unit="turbidvision-plugin-web-restart-$$" --on-active=3s \
    /bin/systemctl restart pioreactor-web.target
fi
