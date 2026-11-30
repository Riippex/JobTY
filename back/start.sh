#!/bin/bash
set -e

# Virtual framebuffer — display :99, 1366×768, 24-bit colour
Xvfb :99 -screen 0 1366x768x24 -ac +extension GLX +render -noreset &
sleep 1

# VNC server — localhost-only inside container; optional password via VNC_PASSWORD
if [ -n "${VNC_PASSWORD:-}" ]; then
  VNC_PASSWD_FILE="/tmp/.jobty_vnc_passwd"
  x11vnc -storepasswd "${VNC_PASSWORD}" "${VNC_PASSWD_FILE}" >/dev/null 2>&1
  chmod 600 "${VNC_PASSWD_FILE}"
  x11vnc -display :99 -rfbauth "${VNC_PASSWD_FILE}" -localhost -listen 127.0.0.1 -xkb -forever -quiet &
else
  x11vnc -display :99 -nopw -localhost -listen 127.0.0.1 -xkb -forever -quiet &
fi

# noVNC web proxy — Docker Compose publishes 6080 strictly on 127.0.0.1:6080
/usr/share/novnc/utils/novnc_proxy --vnc 127.0.0.1:5900 --listen 6080 &

export DISPLAY=:99

echo ">>> noVNC ready at http://localhost:6080/vnc.html"
exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
