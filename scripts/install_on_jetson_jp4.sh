#!/bin/bash
set -e

# For a board on JetPack 4.6 (L4T r32) only. For JetPack 6 use
# install_on_jetson_jp6.sh. JetPack 5 (r35) is not supported yet.
#
# It builds ml_api on the default arm64 base, an L4T r32 (JetPack 4.6) rootfs.
# From JetPack 5 on, the NVIDIA runtime no longer mounts CUDA from the host
# into containers, and that base relies on the mount — on a JetPack 5 board
# the GPU darknet would silently fall back to CPU while ml_api still reports
# healthy. Refuse instead of installing something that half-works.
if [ -r /etc/nv_tegra_release ]; then
  l4t_major=$(sed -n 's/^# R\([0-9][0-9]*\).*/\1/p' /etc/nv_tegra_release)
  case "${l4t_major:-32}" in
    32) ;;
    36) echo "This board runs JetPack 6 (L4T r36) - run scripts/install_on_jetson_jp6.sh instead." >&2; exit 1 ;;
    *)  echo "This board runs L4T r${l4t_major} (JetPack 5), which is not supported yet - the JetPack 4.6 base cannot run on it." >&2; exit 1 ;;
  esac
fi

sudo apt update && sudo apt install -y libhdf5-dev libssl-dev python3-pip
sudo systemctl restart docker
sudo pip3 install --upgrade pip setuptools wheel
sudo pip3 install docker-compose

cat <<EOT >docker-compose.override.yml
version: '2.4'

services:
  ml_api:
    runtime: nvidia
EOT

sudo docker-compose up -d

sudo systemctl enable docker

# printf plus plain `read`, not `read -e -i`: -e and -i are bash readline
# extensions, so running this file with `sh` died at the prompt with
# "read: Illegal option -e". Enter takes the same default of N it used to.
while true; do
  printf "Would you like to configure this Jetson device so it can be addressed by 'obico.local' on your local network? [N/y/d]: "
  read -r ynd || ynd=N
  case ${ynd:-N} in
    [Yy]* ) sudo $(dirname "$0")/avahi_setup_jetson.sh; break;;
    [Nn]* ) break;;
    [Dd]* ) echo "Read More Here: https://www.obico.io/docs/server-guides/configure/";;
    * ) echo "Please answer y, n, or d.";;
  esac
done
