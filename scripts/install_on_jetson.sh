#!/bin/bash
set -e

# Kept so the command older guides and personal notes still use keeps
# working: ./scripts/install_on_jetson.sh
#
# The real installers are install_on_jetson_jp4.sh (JetPack 4.6, L4T r32) and
# install_on_jetson_jp6.sh (JetPack 6, L4T r36). This shim picks by the
# board's own release, defaulting to the JetPack 4.6 one.
here=$(dirname "$0")

l4t_major=32
if [ -r /etc/nv_tegra_release ]; then
  l4t_major=$(sed -n 's/^# R\([0-9][0-9]*\).*/\1/p' /etc/nv_tegra_release)
fi

case "${l4t_major:-32}" in
  36) exec "$here/install_on_jetson_jp6.sh" "$@" ;;
  *)  exec "$here/install_on_jetson_jp4.sh" "$@" ;;
esac
