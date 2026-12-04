#!/bin/bash
set -e
# Kept so the command older guides and notes still use keeps working:
# ./scripts/install_on_jetson.sh just runs the JetPack 4.6 installer, whose
# release check forwards JetPack 6 boards to install_on_jetson_jp6.sh.
exec "$(dirname "$0")/install_on_jetson_jp4.sh" "$@"
