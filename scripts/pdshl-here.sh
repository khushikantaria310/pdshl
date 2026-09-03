#!/usr/bin/env bash
# pdshl-here.sh - opens pdshl in a NEW kitty pane instead of your current one.
#
# Usage:
#   pdshl-here.sh somefile.pdf                 # vertical split (default)
#   pdshl-here.sh somefile.pdf --location=hsplit   # horizontal split instead
#   pdshl-here.sh somefile.pdf --location=tab       # new tab instead of a split
#
# Requires kitty's "remote control" feature to be enabled — this needs
# `allow_remote_control yes` in ~/.config/kitty/kitty.conf, since kitty
# disables this by default for security (a remote-control-enabled kitty
# lets ANY program that can reach its socket control the terminal, so it's
# off unless you opt in).

set -euo pipefail

if [ $# -lt 1 ]; then
  echo "Usage: $0 <path-to-pdf> [--location=vsplit|hsplit|tab]"
  exit 1
fi

PDF_PATH="$1"
LOCATION="${2:---location=vsplit}"

if [ ! -f "$PDF_PATH" ]; then
  echo "Error: '$PDF_PATH' does not exist or is not a file."
  exit 1
fi

kitty @ launch "$LOCATION" pdshl "$PDF_PATH"
