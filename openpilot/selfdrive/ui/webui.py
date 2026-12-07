#!/usr/bin/env python3
"""The UI with no display: rendered headless and streamed to browsers (system/ui/lib/web_remote.py).

For boards without a screen, such as the Kommu KA2. Defaults to the big layout at 972x486 and 30 fps, which reads
well on a phone and leaves CPU headroom (1080x540, SCALE=0.5, keeps a core ~95% busy at 30 fps). BIG=0 gives the
small 536x240 layout.
"""
import os

# raylib picks its backend at import, so set these before importing the UI
os.environ["RAYLIB_BACKEND"] = "headless"
os.environ["WEB_REMOTE"] = "1"
os.environ.setdefault("BIG", "1")
os.environ.setdefault("SCALE", "0.45" if os.environ["BIG"] == "1" else "1.0")
os.environ.setdefault("FPS", "30")  # the stream sends every rendered frame, so this is also the stream rate

from openpilot.selfdrive.ui.ui import main

if __name__ == "__main__":
  main()
