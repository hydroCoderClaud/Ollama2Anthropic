#!/bin/bash
# 本地 LLM 代理管理脚本
# 替代 LiteLLM，直接使用 Python 标准库

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PID_FILE="${TMPDIR:-/tmp}/local-llm-proxy.pid"
LOG_FILE="${TMPDIR:-/tmp}/local-llm-proxy.log"
LOG_FILE="/tmp/local-llm-proxy.log"
PROXY_SCRIPT="$SCRIPT_DIR/anthropic_ollama_proxy.py"

start() {
    if [ -f "$PID_FILE" ]; then
        PID=$(cat "$PID_FILE")
        if ps -p "$PID" > /dev/null 2>&1; then
            echo "❌ 代理已经在运行 (PID: $PID)"
            return 1
        else
            rm "$PID_FILE"
        fi
    fi

    echo "🚀 启动本地 LLM 代理..."
    nohup python3 "$PROXY_SCRIPT" > "$LOG_FILE" 2>&1 &
    echo $! > "$PID_FILE"

    sleep 2

    if curl -s http://localhost:8000/health > /dev/null 2>&1; then
        echo "✅ 代理已启动"
        echo "   PID: $(cat $PID_FILE)"
        echo "   访问: http://localhost:8000"
        echo "   日志: $LOG_FILE"
    else
        echo "❌ 代理启动失败"
        cat "$LOG_FILE"
    fi
}

stop() {
    if [ ! -f "$PID_FILE" ]; then
        echo "❌ 代理未运行"
        return 1
    fi

    PID=$(cat "$PID_FILE")
    if ps -p "$PID" > /dev/null 2>&1; then
        echo "🛑 停止代理 (PID: $PID)..."
        kill "$PID"
        sleep 1

        if ps -p "$PID" > /dev/null 2>&1; then
            echo "   强制停止..."
            kill -9 "$PID"
        fi

        rm "$PID_FILE"
        echo "✅ 代理已停止"
    else
        echo "❌ 进程不存在"
        rm "$PID_FILE"
    fi
}

status() {
    echo "=== 服务状态 ==="

    # Ollama
    if curl -s http://localhost:11434/api/tags > /dev/null 2>&1; then
        echo "✅ Ollama: 运行中 (localhost:11434)"
    else
        echo "❌ Ollama: 未运行"
    fi

    # 代理
    if [ -f "$PID_FILE" ]; then
        PID=$(cat "$PID_FILE")
        if ps -p "$PID" > /dev/null 2>&1; then
            echo "✅ 代理: 运行中 (PID: $PID, localhost:8000)"
        else
            echo "❌ 代理: 进程不存在"
            rm "$PID_FILE"
        fi
    else
        echo "❌ 代理: 未运行"
    fi
}

logs() {
    if [ -f "$LOG_FILE" ]; then
        tail -f "$LOG_FILE"
    else
        echo "❌ 日志文件不存在"
    fi
}

case "$1" in
    start)
        start
        ;;
    stop)
        stop
        ;;
    restart)
        stop
        sleep 1
        start
        ;;
    status)
        status
        ;;
    logs)
        logs
        ;;
    *)
        echo "用法: $0 {start|stop|restart|status|logs}"
        exit 1
        ;;
esac
