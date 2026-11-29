#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd -P)"
PROJECT_ID="$(printf '%s' "$PROJECT_DIR" | sha256sum)"
SESSION_NAME="DC_sounder-${PROJECT_ID:0:12}"
LOG_DIR="$PROJECT_DIR/logs"
LOG_FILE="$LOG_DIR/dc_sounder.log"

session_exists() {
    screen -ls 2>/dev/null | grep -qE "[0-9]+\.${SESSION_NAME}[[:space:]]"
}

start_bot() {
    if session_exists; then
        echo "DC Sounder 已在 screen 工作階段 ${SESSION_NAME} 中執行。"
        status_bot
        return 0
    fi

    mkdir -p "$LOG_DIR"
    touch "$LOG_FILE"
    screen -L -Logfile "$LOG_FILE" -dmS "$SESSION_NAME" \
        bash -c 'cd "$1" && exec ./run.sh' bash "$PROJECT_DIR" 9>&-
    sleep 2

    if ! session_exists; then
        echo "DC Sounder 啟動失敗，最近的記錄如下：" >&2
        tail -n 50 "$LOG_FILE" >&2
        return 1
    fi

    echo "DC Sounder 工作階段已啟動；請使用 $0 health 確認雙 Bot 就緒。"
    status_bot
}

stop_bot() {
    if ! session_exists; then
        echo "DC Sounder 目前沒有執行。"
        return 0
    fi

    screen -S "$SESSION_NAME" -X stuff $'\003'
    for _ in {1..60}; do
        if ! session_exists; then
            echo "DC Sounder 已停止。"
            return 0
        fi
        sleep 1
    done

    echo "等待逾時，保留工作階段供檢查；尚未停止完成，不會啟動第二份機器人。" >&2
    return 1
}

status_bot() {
    if session_exists; then
        echo "狀態：執行中"
        screen -ls | grep -E "[0-9]+\.${SESSION_NAME}[[:space:]]" || true
    else
        echo "狀態：已停止"
        return 1
    fi
}

attach_bot() {
    if ! session_exists; then
        echo "DC Sounder 目前沒有執行，請先使用 $0 start。" >&2
        return 1
    fi
    exec screen -r "$SESSION_NAME"
}

show_logs() {
    mkdir -p "$LOG_DIR"
    touch "$LOG_FILE"
    tail -n 100 -f "$LOG_FILE"
}

COMMAND="${1:-start}"
case "$COMMAND" in
    start|stop|restart|update)
        for dependency in screen flock; do
            if ! command -v "$dependency" >/dev/null 2>&1; then
                echo "缺少必要指令：$dependency" >&2
                exit 1
            fi
        done
        mkdir -p "$LOG_DIR"
        exec 9>"$LOG_DIR/dc_sounder.control.lock"
        if ! flock -n 9; then
            echo "另一個啟停操作正在執行，請稍後重試。" >&2
            exit 75
        fi
        ;;
esac

case "$COMMAND" in
    start)
        start_bot
        ;;
    stop)
        stop_bot
        ;;
    restart)
        stop_bot
        start_bot
        ;;
    update)
        shift
        source "$PROJECT_DIR/deploy/update_public.sh"
        update_public "$@"
        ;;
    status)
        status_bot
        ;;
    attach)
        attach_bot
        ;;
    logs)
        show_logs
        ;;
    check)
        exec "$PROJECT_DIR/run.sh" --check
        ;;
    health)
        exec "$PROJECT_DIR/run.sh" --health
        ;;
    *)
        echo "用法：$0 {start|stop|restart|status|attach|logs|check|health|update [--check]}" >&2
        exit 2
        ;;
esac
