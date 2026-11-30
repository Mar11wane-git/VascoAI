"""
A tiny stand-in for an Ollama server, for end-to-end tests without any real AI (no key, no quota, same
answer every time). Speaks the two endpoints Vasco uses:

    GET  /api/tags                 -> one installed model, "vasco-e2e"
    POST /v1/chat/completions      -> streamed (SSE) OpenAI-style answer:
         first turn: a calculator tool call (6*7); once a tool result is in the conversation: the answer.

    python scripts/fake_llm.py 11500      # then OLLAMA_BASE_URL=http://127.0.0.1:11500
"""
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODEL = "vasco-e2e:latest"
ANSWER = "Le résultat est 42."


def _chunk(delta, finish=None):
    return {"id": "e2e", "object": "chat.completion.chunk", "model": MODEL,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # quiet
        pass

    def _json(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/tags":
            return self._json({"models": [{"name": MODEL, "size": 1_000_000, "capabilities": ["completion", "tools"]}]})
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            return self._json({"error": "not found"}, 404)
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        has_result = any(m.get("role") == "tool" for m in body.get("messages", []))
        if has_result or not body.get("tools"):
            chunks = [_chunk({"role": "assistant", "content": "Le résultat "}), _chunk({"content": "est 42."}),
                      _chunk({}, "stop")]
        else:
            chunks = [_chunk({"role": "assistant", "tool_calls": [{"index": 0, "id": "call_e2e", "type": "function",
                                                                   "function": {"name": "calculator",
                                                                                "arguments": '{"expression": "6*7"}'}}]}),
                      _chunk({}, "tool_calls")]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for c in chunks:
            self.wfile.write(f"data: {json.dumps(c)}\n\n".encode())
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 11500
    print(f"fake LLM on http://127.0.0.1:{port}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
