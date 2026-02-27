#!/usr/bin/env python3 -u
"""
简单的 HTTP 代理：Anthropic API -> Ollama
使用标准库，无需额外依赖
-u 参数启用 unbuffered 模式，立即输出日志
"""

import sys
from http.server import HTTPServer, BaseHTTPRequestHandler
import json
import urllib.request
import urllib.parse

# 确保立即刷新输出
sys.stdout = sys.stdout
sys.stderr = sys.stderr

OLLAMA_BASE = "http://localhost:11434"

MODEL_MAPPING = {
    "claude-sonnet-4-6": "gemma3:4b",
    "claude-opus-4-6": "gemma3:4b",
    "claude-haiku-4-5": "gemma3:4b",
    # 直接映射 Ollama 模型名
    "gemma3:4b": "gemma3:4b",
    "deepseek-v3.1:671b-cloud": "deepseek-v3.1:671b-cloud",
}

# 默认模型（MODEL_MAPPING 中找不到时使用）
DEFAULT_MODEL = "gemma3:4b"

class ProxyHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        # count_tokens 必须在 messages 之前匹配（都以 /v1/messages 开头）
        if self.path == "/v1/messages/count_tokens":
            self.handle_count_tokens()
        elif self.path.startswith("/v1/messages"):
            self.handle_messages()
        else:
            self.send_error(404)

    def do_GET(self):
        if self.path == "/v1/models":
            self.handle_models()
        elif self.path == "/health":
            self.handle_health()
        else:
            self.send_error(404)

    def _parse_request(self):
        """解析请求体并转换为 Ollama 格式"""
        content_length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(content_length)
        data = json.loads(body)

        print(f"收到请求: {json.dumps(data, ensure_ascii=False)[:300]}")

        is_stream = data.get("stream", False)

        # 移除不支持的参数
        data.pop("thinking", None)
        data.pop("stream", None)

        # 处理 system 参数（Anthropic 格式 -> Ollama 格式）
        messages = data.get("messages", [])
        system_param = data.pop("system", None)

        if system_param:
            system_text = ""
            if isinstance(system_param, list):
                for item in system_param:
                    if isinstance(item, dict) and item.get("type") == "text":
                        system_text += item.get("text", "")
            elif isinstance(system_param, str):
                system_text = system_param

            if system_text:
                messages.insert(0, {"role": "system", "content": system_text})
                print(f"添加 system 消息: {system_text[:100]}")

        # 转换消息格式：Anthropic 数组格式 -> Ollama 字符串格式
        ollama_messages = []
        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content", "")

            if isinstance(content, list):
                text_parts = []
                for item in content:
                    if isinstance(item, dict) and item.get("type") == "text":
                        text_parts.append(item.get("text", ""))
                content = "".join(text_parts)

            ollama_messages.append({"role": role, "content": content})

        # 映射模型
        original_model = data.get("model", "")
        model = MODEL_MAPPING.get(original_model, DEFAULT_MODEL)
        print(f"映射模型: {original_model} -> {model}")

        return data, is_stream, ollama_messages, model, original_model

    def _send_sse_event(self, event_type, data):
        """发送一个 SSE 事件"""
        self.wfile.write(f"event: {event_type}\n".encode())
        self.wfile.write(f"data: {json.dumps(data)}\n\n".encode())
        self.wfile.flush()

    def _generate_msg_id(self):
        """生成消息 ID"""
        import time
        return f"msg_local_{int(time.time() * 1000)}"

    def handle_messages(self):
        try:
            data, is_stream, ollama_messages, model, original_model = self._parse_request()
            msg_id = self._generate_msg_id()
            input_tokens = sum(len(m.get("content", "")) for m in ollama_messages) // 4

            print(f"发送到 Ollama: {OLLAMA_BASE}/api/chat (client_stream={is_stream})")
            print(f"消息数量: {len(ollama_messages)}")

            if is_stream:
                self._handle_stream(data, ollama_messages, model, original_model, msg_id, input_tokens)
            else:
                self._handle_non_stream(data, ollama_messages, model, original_model, msg_id, input_tokens)

        except Exception as e:
            print(f"❌ 错误: {e}")
            import traceback
            traceback.print_exc()
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            error_response = {"error": {"message": str(e), "type": "api_error"}}
            self.wfile.write(json.dumps(error_response).encode())

    def _handle_stream(self, data, ollama_messages, model, original_model, msg_id, input_tokens):
        """端到端流式：Ollama stream -> Anthropic SSE"""
        # Ollama 侧也用流式
        ollama_request = {
            "model": model,
            "messages": ollama_messages,
            "stream": True,
            "options": {"num_predict": data.get("max_tokens", 4096)}
        }

        req = urllib.request.Request(
            f"{OLLAMA_BASE}/api/chat",
            data=json.dumps(ollama_request).encode(),
            headers={"Content-Type": "application/json"}
        )

        # 先发送 SSE 头
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")  # SSE 完成后关闭连接，SDK 才知道流结束
        self.end_headers()
        self.close_connection = True  # 强制 BaseHTTPRequestHandler 关闭连接

        # 1. message_start
        self._send_sse_event("message_start", {
            "type": "message_start",
            "message": {
                "id": msg_id,
                "type": "message",
                "role": "assistant",
                "content": [],
                "model": original_model or model,
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": input_tokens, "output_tokens": 0}
            }
        })

        # 2. content_block_start
        self._send_sse_event("content_block_start", {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""}
        })

        # 3. 逐块读取 Ollama 流式响应，实时转发为 SSE
        output_tokens = 0
        with urllib.request.urlopen(req, timeout=300) as response:
            for line in response:
                line = line.strip()
                if not line:
                    continue
                try:
                    chunk_data = json.loads(line)
                except json.JSONDecodeError:
                    continue

                # Ollama 流式每行: {"message":{"content":"token"},"done":false}
                token_text = chunk_data.get("message", {}).get("content", "")
                is_done = chunk_data.get("done", False)

                if token_text:
                    output_tokens += 1
                    self._send_sse_event("content_block_delta", {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": token_text}
                    })

                if is_done:
                    # Ollama 最后一条带 eval_count 等统计
                    eval_count = chunk_data.get("eval_count", output_tokens)
                    output_tokens = eval_count if eval_count else output_tokens
                    break

        # 4. content_block_stop
        self._send_sse_event("content_block_stop", {
            "type": "content_block_stop",
            "index": 0
        })

        # 5. message_delta
        self._send_sse_event("message_delta", {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": output_tokens}
        })

        # 6. message_stop
        self._send_sse_event("message_stop", {
            "type": "message_stop"
        })

        print(f"✅ 端到端流式完成 (output_tokens≈{output_tokens})")

    def _handle_non_stream(self, data, ollama_messages, model, original_model, msg_id, input_tokens):
        """非流式：Ollama 完整响应 -> Anthropic JSON"""
        ollama_request = {
            "model": model,
            "messages": ollama_messages,
            "stream": False,
            "options": {"num_predict": data.get("max_tokens", 4096)}
        }

        req = urllib.request.Request(
            f"{OLLAMA_BASE}/api/chat",
            data=json.dumps(ollama_request).encode(),
            headers={"Content-Type": "application/json"}
        )

        with urllib.request.urlopen(req, timeout=300) as response:
            ollama_data = json.loads(response.read())

        print(f"Ollama 响应: {json.dumps(ollama_data, ensure_ascii=False)[:200]}")

        content_text = ollama_data.get("message", {}).get("content", "")
        output_tokens = len(content_text) // 4

        anthropic_response = {
            "id": msg_id,
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": content_text}],
            "model": original_model or model,
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens}
        }

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(anthropic_response).encode())

        print(f"✅ JSON 响应完成")

    def handle_models(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        models = {"data": [{"id": k, "object": "model"} for k in MODEL_MAPPING.keys()]}
        self.wfile.write(json.dumps(models).encode())

    def handle_health(self):
        """健康检查：验证代理 + Ollama + 模型是否全部可用"""
        status = {"proxy": "ok", "ollama": "unknown", "model": "unknown", "default_model": DEFAULT_MODEL}
        all_ok = True

        # 检查 Ollama 连通性
        try:
            req = urllib.request.Request(f"{OLLAMA_BASE}/api/tags")
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read())
                available_models = [m["name"] for m in data.get("models", [])]
                status["ollama"] = "ok"
                status["available_models"] = available_models

                # 检查默认模型是否已安装
                if DEFAULT_MODEL in available_models:
                    status["model"] = "ok"
                else:
                    status["model"] = f"not found: {DEFAULT_MODEL}"
                    all_ok = False
        except Exception as e:
            status["ollama"] = f"error: {str(e)}"
            status["model"] = "unavailable"
            all_ok = False

        status["status"] = "ok" if all_ok else "degraded"
        self.send_response(200 if all_ok else 503)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(status, ensure_ascii=False).encode())

    def handle_count_tokens(self):
        content_length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(content_length)
        data = json.loads(body)
        text = json.dumps(data.get("messages", []))
        tokens = len(text) // 4
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"token_count": tokens}).encode())

    def log_message(self, format, *args):
        print(f"{self.address_string()} - {format % args}")

if __name__ == "__main__":
    server = HTTPServer(("0.0.0.0", 8000), ProxyHandler)
    print("🚀 代理服务器启动在 http://localhost:8000")
    print("   支持 SSE 流式 + JSON 响应，转发到 Ollama")
    print(f"   默认模型: {DEFAULT_MODEL}")
    print(f"   模型映射: {MODEL_MAPPING}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n服务器已停止")
