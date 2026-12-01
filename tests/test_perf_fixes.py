"""Các sửa đổi hiệu năng đo ngày 2026-12-01 (docs/results/2026-12-01_perf)."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from diacare import factory
from diacare.llm import DemoLLM, OllamaLLM, ipv4_localhost, warm_in_background


def test_localhost_rewritten_to_ipv4():
    assert ipv4_localhost("http://localhost:11434/api/chat") == "http://127.0.0.1:11434/api/chat"
    assert ipv4_localhost("http://localhost/api/chat") == "http://127.0.0.1/api/chat"
    for url in ("https://abc.trycloudflare.com/api/chat", "http://ollama:11434/api/chat",
                "http://127.0.0.1:11434/api/chat", "http://mylocalhost.vn:1/api/chat"):
        assert ipv4_localhost(url) == url


def test_ollama_default_and_env_use_ipv4(monkeypatch):
    assert OllamaLLM().url.startswith("http://127.0.0.1:11434")
    assert OllamaLLM(url="http://localhost:11434/api/chat").url.startswith("http://127.0.0.1:11434")
    monkeypatch.delenv("DIACARE_OLLAMA_URL", raising=False)
    assert factory.make_llm("ollama").url.startswith("http://127.0.0.1:11434")
    monkeypatch.setenv("DIACARE_OLLAMA_URL", "http://localhost:11434")
    assert factory.make_llm("ollama").url.startswith("http://127.0.0.1:11434")


def test_warm_sends_empty_chat_and_ignores_llm_without_warm():
    seen = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            seen.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.handle_request, daemon=True).start()
    llm = OllamaLLM(model="qwen2.5:3b", url=f"http://localhost:{srv.server_port}/api/chat")
    warm_in_background(llm).join(5)
    srv.server_close()
    assert seen == [{"model": "qwen2.5:3b", "messages": [], "keep_alive": llm.keep_alive}]
    assert warm_in_background(DemoLLM()) is None
    assert warm_in_background(None) is None


def test_warm_failure_is_silent():
    llm = OllamaLLM(url="http://127.0.0.1:9/api/chat", timeout=0.5)  # cổng không có gì nghe
    warm_in_background(llm).join(5)  # không ném lỗi ra ngoài
