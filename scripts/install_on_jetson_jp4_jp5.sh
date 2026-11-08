#!/bin/bash -e

# For a board on JetPack 4.6 or JetPack 5. For JetPack 6 use
# install_on_jetson_jp6.sh.
#
# The name lists the releases it works on, and they share one base: it builds
# ml_api on the default arm64 base, an L4T r32 (JetPack 4.6) rootfs, which runs
# on boards on r32 and on r35 alike. The Jetson guide explains why.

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

while true; do
  read -p "Would you like to configure this Jetson device so it can be addressed by 'obico.local' on your local network? [N/y/d]: " -e -i "N" ynd
  case $ynd in
    [Yy]* ) sudo $(dirname "$0")/avahi_setup_jetson.sh; break;;
    [Nn]* ) break;;
    [Dd]* ) echo "Read More Here: https://www.obico.io/docs/server-guides/configure/";;
  esac
done
