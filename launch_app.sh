#!/usr/bin/env bash
# Launch / manage the ORB paper bot (main.py) and the web HUD (web_hud.py) in
# detached tmux sessions, so they keep running after the terminal is closed.
#
# Usage:  ./launch_app.sh [start|stop|restart|status|update|logs]
#   start    start the bot and HUD (default; skips anything already running)
#   stop     stop both (Ctrl+C, so the bot exits cleanly)
#   restart  stop, then start
#   status   show what is running
#   update   stop, git pull, run dry_run_test.py, start again
#   logs     follow both log files (Ctrl+C to quit)
#   install-autostart    start bot + HUD automatically at every boot (systemd, needs sudo)
#   uninstall-autostart  remove the boot service again
#
# Attach to a session:  tmux attach -t orb-rk-bot   |   tmux attach -t orb-rk-hud
# Detach again:         Ctrl+B, then D

set -euo pipefail

BOT_SESSION="orb-rk-bot"
HUD_SESSION="orb-rk-hud"
HUD_PORT=8052
SERVICE_NAME="orb-ranked-hub"
OANDA_HOST="api-fxpractice.oanda.com"

# Always run from the folder this script lives in (the repo root)
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"
APP_DIR="$(pwd)"
PY="$APP_DIR/.venv/bin/python"
LOG_DIR="$APP_DIR/logs"

die() { echo "ERROR: $*" >&2; exit 1; }

preflight() {
    command -v tmux >/dev/null 2>&1 || die "tmux is not installed. Run: sudo apt install tmux"
    [ -x "$PY" ] || die "No Python venv at $PY. Run: python3 -m venv .venv && .venv/bin/python -m pip install -r requirements.txt"
    [ -f "$APP_DIR/.env" ] || die "Missing $APP_DIR/.env (OANDA token/account). Copy it over first."
    mkdir -p "$LOG_DIR"
}

session_running() { tmux has-session -t "$1" 2>/dev/null; }

# At boot the network can come up after us; main.py exits if it can't reach OANDA
# on startup, so wait (up to ~2 min) until the OANDA host resolves.
wait_for_network() {
    local i
    for i in $(seq 1 60); do
        getent hosts "$OANDA_HOST" >/dev/null 2>&1 && return 0
        [ "$i" -eq 1 ] && echo "  waiting for network ($OANDA_HOST)..."
        sleep 2
    done
    echo "  WARNING: $OANDA_HOST still not reachable - starting anyway"
}

# PIDs of python processes running <script> from this folder, however they were
# started (by this script, or by hand as ".venv/bin/python main.py").
stray_pids() {
    local pid
    for pid in $(pgrep -f "python[0-9.]* (.*/)?$1( |$)" || true); do
        if [ "$(readlink -f "/proc/$pid/cwd" 2>/dev/null)" = "$APP_DIR" ] \
            || tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -q "$APP_DIR/$1"; then
            echo "$pid"
        fi
    done
}

start_one() {
    local session="$1" script="$2" log="$3"
    if session_running "$session"; then
        echo "  $script already running (tmux session '$session')"
        return
    fi
    local stray
    stray="$(stray_pids "$script")"
    if [ -n "$stray" ]; then
        echo "  $script is already running outside tmux (PID $stray) - not starting a second copy."
        echo "  Stop it with: kill $stray   then run this script again."
        return
    fi
    tmux new-session -d -s "$session" -c "$APP_DIR" \
        "'$PY' '$APP_DIR/$script' 2>&1 | tee -a '$LOG_DIR/$log'; echo; echo '[$script exited - press Enter to close]'; read -r"
    echo "  started $script  (tmux session '$session', log: logs/$log)"
}

stop_one() {
    local session="$1" script="$2"
    if ! session_running "$session"; then
        echo "  $script not running"
        return
    fi
    tmux send-keys -t "$session" C-c
    for _ in $(seq 1 20); do
        [ -z "$(stray_pids "$script")" ] && break
        sleep 0.5
    done
    tmux kill-session -t "$session" 2>/dev/null || true
    echo "  stopped $script"
}

do_start() {
    preflight
    echo "Starting from $APP_DIR"
    wait_for_network
    start_one "$BOT_SESSION" main.py bot.log
    if ! session_running "$HUD_SESSION" && command -v ss >/dev/null 2>&1 \
        && ss -ltn "sport = :$HUD_PORT" | grep -q LISTEN; then
        echo "  Port $HUD_PORT is already in use - an old HUD may still be running:"
        ss -ltnp "sport = :$HUD_PORT" 2>/dev/null | tail -n +2 || true
        echo "  Stop it (kill <pid>) and run this script again."
    else
        start_one "$HUD_SESSION" web_hud.py hud.log
    fi
    echo
    echo "HUD:  http://127.0.0.1:$HUD_PORT"
    echo "View: tmux attach -t $BOT_SESSION   (detach: Ctrl+B, then D)"
}

do_stop() {
    echo "Stopping"
    stop_one "$HUD_SESSION" web_hud.py
    stop_one "$BOT_SESSION" main.py
}

do_status() {
    for pair in "$BOT_SESSION:main.py" "$HUD_SESSION:web_hud.py"; do
        local session="${pair%%:*}" script="${pair#*:}"
        if session_running "$session"; then
            echo "  $script: RUNNING (tmux session '$session')"
        elif [ -n "$(stray_pids "$script")" ]; then
            echo "  $script: RUNNING OUTSIDE TMUX (PID $(stray_pids "$script" | tr '\n' ' '))"
        else
            echo "  $script: stopped"
        fi
    done
}

do_update() {
    preflight
    do_stop
    echo "Pulling latest code"
    git pull --ff-only
    echo "Running dry-run tests"
    "$PY" "$APP_DIR/dry_run_test.py" | tail -n 3
    do_start
}

do_install_autostart() {
    preflight
    command -v systemctl >/dev/null 2>&1 || die "systemd (systemctl) not found on this system."
    [ "$(id -u)" -ne 0 ] || die "Run this as your normal user (it uses sudo itself), not with sudo."
    local unit="/etc/systemd/system/$SERVICE_NAME.service"
    echo "Installing boot service $unit (runs as user '$(id -un)' from $APP_DIR)"
    sudo tee "$unit" >/dev/null <<UNIT
[Unit]
Description=Day Trade Dan's Trading Hub (ORB bot + HUD in tmux)
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
User=$(id -un)
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/launch_app.sh start
ExecStop=$APP_DIR/launch_app.sh stop
TimeoutStartSec=180

[Install]
WantedBy=multi-user.target
UNIT
    sudo systemctl daemon-reload
    sudo systemctl enable "$SERVICE_NAME.service"
    echo
    echo "Done. The bot and HUD will start by themselves at every boot (no login needed)."
    echo "Start it now without rebooting:  sudo systemctl start $SERVICE_NAME"
    echo "Check it:                        systemctl status $SERVICE_NAME   |   ./launch_app.sh status"
}

do_uninstall_autostart() {
    command -v systemctl >/dev/null 2>&1 || die "systemd (systemctl) not found on this system."
    local unit="/etc/systemd/system/$SERVICE_NAME.service"
    sudo systemctl disable "$SERVICE_NAME.service" 2>/dev/null || true
    sudo rm -f "$unit"
    sudo systemctl daemon-reload
    echo "Boot service removed. Running sessions were left as they are (./launch_app.sh stop to stop them)."
}

case "${1:-start}" in
    start)   do_start ;;
    stop)    do_stop ;;
    restart) do_stop; do_start ;;
    status)  do_status ;;
    update)  do_update ;;
    logs)    mkdir -p "$LOG_DIR"; touch "$LOG_DIR/bot.log" "$LOG_DIR/hud.log"; tail -f "$LOG_DIR/bot.log" "$LOG_DIR/hud.log" ;;
    install-autostart)   do_install_autostart ;;
    uninstall-autostart) do_uninstall_autostart ;;
    *)       echo "Usage: $0 [start|stop|restart|status|update|logs|install-autostart|uninstall-autostart]"; exit 1 ;;
esac
