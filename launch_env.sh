#!/usr/bin/env bash

export OMP_NUM_THREADS=1
export MKL_NUM_THREADS=1
export NUMEXPR_NUM_THREADS=1
export OPENBLAS_NUM_THREADS=1
export VECLIB_MAXIMUM_THREADS=1

if [ -z "$AGNOS_VERSION" ]; then
  export AGNOS_VERSION="20.8-sunnypilot.1"
fi

export STAGING_ROOT="/data/safe_staging"

# run with the repo's locked dependencies (.venv); OS-only modules (dbus, bluezero, msgpack)
# come from /usr/local/venv via a .pth fallback inside .venv
VENV_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/.venv"
if [ -f "$VENV_DIR/bin/activate" ]; then
  source "$VENV_DIR/bin/activate"
fi

# web UI stream (system/ui/lib/web_remote.py): lighter for viewing through a Cloudflare tunnel
export WEB_REMOTE_QUALITY=50   # JPEG quality (default 75)
export WEB_REMOTE_FPS=15       # stream rate (default: the UI's 30)
export WEB_REMOTE_INFLIGHT=3   # unacked frames per viewer (default 6); fewer = less lag on a slow link
