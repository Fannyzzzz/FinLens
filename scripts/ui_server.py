#!/usr/bin/env python3
"""Small loopback-only FinLens research console (stdlib only)."""
import json
import os
import sys
import importlib.util
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
UI_DIR = ROOT / "ui"
REAL_DATA = ROOT / "runs" / "real" / "corpus.json"
DEMO_DATA = ROOT / "finlens" / "data" / "corpus.json"
MAX_BODY = 32_000

sys.path.insert(0, str(ROOT))


def options():
    from finlens.credentials import load_credentials
    from finlens.tools import Corpus

    result = {
        "datasets": [],
        "credentials_file_found": (ROOT / "api_key.txt").is_file(),
        "model_environment_ready": all(os.environ.get(k) for k in
                                        ("FINLENS_API_BASE", "FINLENS_API_KEY", "FINLENS_MODEL")),
        "web_search_providers": ["bocha", "doubao", "anysearch"],
        "web_search_default": "ensemble",
        "bocha_search_ready": bool(os.environ.get("FINLENS_SEARCH_KEY") or (ROOT / "api_key.txt").is_file()),
        "anysearch_anonymous_supported": True,
        "hybrid_ready": all(importlib.util.find_spec(name) is not None
                             for name in ("chromadb", "sentence_transformers")),
    }
    for name, path, synthetic in (("demo", DEMO_DATA, True), ("real", REAL_DATA, False)):
        if path.is_file():
            corpus = Corpus(path)
            result["datasets"].append({"id": name, "label": "模拟演示语料" if synthetic else "真实资料快照",
                                       "synthetic": synthetic, "as_of": corpus.as_of,
                                       "companies": list(corpus.companies), "documents": len(corpus.documents)})
    return result


class Handler(BaseHTTPRequestHandler):
    server_version = "FinLensLocal/1.0"

    def log_message(self, fmt, *args):
        # Do not log request bodies, query text, or credentials.
        sys.stderr.write("FinLens UI %s - %s\n" % (self.log_date_time_string(), fmt % args))

    def send_json(self, status, value):
        payload = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        route = urlparse(self.path).path
        if route == "/api/options":
            try:
                self.send_json(200, options())
            except Exception as exc:
                self.send_json(500, {"error": "读取项目配置失败（%s）" % type(exc).__name__})
            return
        files = {"/": "index.html", "/app.js": "app.js", "/style.css": "style.css"}
        name = files.get(route)
        if not name:
            self.send_error(404)
            return
        content = (UI_DIR / name).read_bytes()
        mime = "text/html; charset=utf-8" if name.endswith(".html") else "text/javascript; charset=utf-8" if name.endswith(".js") else "text/css; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self'; script-src 'self'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'self'")
        self.end_headers()
        self.wfile.write(content)

    def do_POST(self):
        if urlparse(self.path).path != "/api/run":
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 1 <= length <= MAX_BODY:
                raise ValueError("请求体大小无效")
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            answer = self.run_agent(payload)
            self.send_json(200, answer)
        except ValueError as exc:
            self.send_json(400, {"error": str(exc)})
        except Exception as exc:
            # Error text from provider/network libraries may contain sensitive data.
            self.send_json(500, {"error": "运行失败（%s）；请检查本地配置和终端日志。" % type(exc).__name__})

    @staticmethod
    def run_agent(payload):
        from finlens.agent import FinLens
        from finlens.config import Config
        from finlens.credentials import load_credentials
        from finlens.model import CompatibleChatModel, DemoModel

        if not isinstance(payload, dict):
            raise ValueError("请求格式无效")
        question = payload.get("question")
        if not isinstance(question, str) or not question.strip() or len(question) > 1500:
            raise ValueError("请输入 1–1500 个字符的问题")
        dataset = payload.get("dataset", "demo")
        data_path = {"demo": DEMO_DATA, "real": REAL_DATA}.get(dataset)
        if data_path is None or not data_path.is_file():
            raise ValueError("所选语料不可用，请刷新页面")
        mode = payload.get("mode", "demo")
        if mode not in ("demo", "live"):
            raise ValueError("模型模式无效")
        retrieval = payload.get("retrieval", "bm25")
        if retrieval not in ("bm25", "hybrid"):
            raise ValueError("检索模式无效")
        try:
            max_steps = int(payload.get("max_steps", 3))
        except (TypeError, ValueError):
            raise ValueError("循环上限无效") from None
        if not 1 <= max_steps <= 6:
            raise ValueError("循环上限必须在 1–6 之间")

        if mode == "live":
            credentials_path = (ROOT / "api_key.txt").resolve()
            if credentials_path.is_file():
                load_credentials(credentials_path)
            if payload.get("append_v1"):
                base = os.environ.get("FINLENS_API_BASE", "").rstrip("/")
                if not base:
                    raise ValueError("未找到模型 API 地址；请检查 api_key.txt")
                suffix = "/v3" if base.endswith("/api/plan") else "/v1"
                os.environ["FINLENS_API_BASE"] = base if base.endswith(("/v1", "/v3")) else base + suffix
            os.environ["FINLENS_MODEL"] = "deepseek-v4.1-flash-economy"
            model = CompatibleChatModel()
        else:
            model = DemoModel()

        config = Config(data_path=data_path,
                        state_dir=ROOT / ".finlens" / "ui",
                        trace_dir=ROOT / "runs" / "ui-traces",
                        max_steps=max_steps,
                        live_news=bool(payload.get("live_news")),
                        retrieval_mode=retrieval,
                        vector_dir=ROOT / ".finlens" / "chroma")
        agent = FinLens(config, model)
        result = agent.ask(question, session="local-ui")
        trace = json.loads(Path(result.trace_path).read_text(encoding="utf-8"))
        return {"answer": result.text, "company": result.company, "route": result.route,
                "status": result.status, "sources": result.sources,
                "conflicts": result.conflicts, "metrics": result.metrics,
                "trace_path": result.trace_path, "trace": trace}


def main():
    import argparse
    parser = argparse.ArgumentParser(description="启动 FinLens 本地研究界面")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("端口范围为 1–65535")
    server = HTTPServer(("127.0.0.1", args.port), Handler)
    print("FinLens UI: http://127.0.0.1:%d (仅本机访问；Ctrl+C 退出)" % args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nFinLens UI 已停止")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
