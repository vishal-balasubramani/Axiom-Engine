"""
SemantiC++ Playground Server
Zero-dependency Python server (uses only stdlib).
Serves the playground UI and provides API endpoints for:
  - Real-time transpilation via transpiler.py
  - AI error explanations via Gemini API

Usage:  python server.py
Then open http://localhost:8080 in your browser.
"""

import os
import sys
import json
import subprocess
import urllib.request
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path

PORT = 8080
BASE_DIR = Path(__file__).parent


def load_gemini_key():
    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        return None
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            key, _, value = line.partition("=")
            if key.strip().lower().replace("_", "").replace("-", "") in (
                "geminikey", "geminiapikey", "gemini_key"
            ):
                return value.strip()
    return None


GEMINI_KEY = load_gemini_key()


def run_transpiler(code):
    tmp = BASE_DIR / "__playground_temp.eng"
    try:
        tmp.write_text(code, encoding="utf-8")
        result = subprocess.run(
            [sys.executable, str(BASE_DIR / "transpiler.py"), str(tmp)],
            capture_output=True, text=True, timeout=30,
        )
        return {
            "success": result.returncode == 0,
            "output": result.stdout,
            "error": result.stderr,
        }
    except Exception as e:
        return {"success": False, "output": "", "error": str(e)}
    finally:
        tmp.unlink(missing_ok=True)
        for f in ("__playground_temp.cpp", "__playground_temp.exe"):
            (BASE_DIR / f).unlink(missing_ok=True)


def call_gemini(eng_code, error_msg):
    if not GEMINI_KEY:
        return None
    prompt = (
        "You are a warm, encouraging coding tutor helping a beginner who uses "
        "a Simple English programming syntax called .eng. They got an error.\n\n"
        f"Their code:\n```\n{eng_code[:2000]}\n```\n\n"
        f"Error:\n```\n{error_msg[:1000]}\n```\n\n"
        "Respond ONLY with a JSON object (no markdown fences) with these keys:\n"
        '"misstep": one-sentence jargon-free summary of what broke\n'
        '"analogy": a fun real-world analogy for the error\n'
        '"fix": the corrected .eng code snippet (just the relevant lines)\n'
    )
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.3, "maxOutputTokens": 512},
    }).encode()
    req = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/"
        f"models/gemini-2.0-flash:generateContent?key={GEMINI_KEY}",
        data=body, headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            result = json.loads(resp.read().decode())
            text = result["candidates"][0]["content"]["parts"][0]["text"].strip()
            if text.startswith("```"):
                text = text.split("```")[1]
                if text.startswith("json"):
                    text = text[4:]
            return json.loads(text.strip())
    except Exception as e:
        return {"misstep": f"AI unavailable: {e}", "analogy": "", "fix": ""}

def call_gemini_visualize(eng_code):
    if not GEMINI_KEY:
        return None
    prompt = (
        "You are an expert algorithm visualizer. The user has written this Simple English code:\n\n"
        f"```\n{eng_code[:2000]}\n```\n\n"
        "Return a JSON array of execution steps to visualize this code. Each step object MUST have:\n"
        '- "line": the line number (integer)\n'
        '- "desc": a short description of what happens\n'
        '- "svg": a complete, clean, dark-themed SVG string (width="100%" height="100%" viewBox="0 0 500 350") that visually represents the state of the data structures at this step. Use #0d1117 for background if needed, #58a6ff for accents, and #8b949e for text.\n'
        "Make the SVG beautiful and educational. Respond ONLY with the JSON array. Do not include markdown fences like ```json."
    )
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 2048},
    }).encode()
    req = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/"
        f"models/gemini-2.0-flash:generateContent?key={GEMINI_KEY}",
        data=body, headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read().decode())
            text = result["candidates"][0]["content"]["parts"][0]["text"].strip()
            if text.startswith("```"):
                text = text.split("```")[1]
                if text.startswith("json"):
                    text = text[4:]
            return json.loads(text.strip())
    except Exception as e:
        return {"error": f"AI unavailable: {e}"}

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path in ("/", "/index.html", "/playground.html"):
            self._serve_file(BASE_DIR / "playground.html", "text/html")
        else:
            self.send_error(404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length)) if length else {}
        if self.path == "/api/run":
            self._send_json(run_transpiler(body.get("code", "")))
        elif self.path == "/api/ai-explain":
            result = call_gemini(body.get("code", ""), body.get("error", ""))
            self._send_json(result or {})
        elif self.path == "/api/visualize":
            result = call_gemini_visualize(body.get("code", ""))
            self._send_json(result or {})
        else:
            self.send_error(404)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def _serve_file(self, path, ctype):
        try:
            data = Path(path).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", f"{ctype}; charset=utf-8")
            self.send_header("Content-Length", len(data))
            self.end_headers()
            self.wfile.write(data)
        except FileNotFoundError:
            self.send_error(404, "playground.html not found")

    def _send_json(self, obj):
        data = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", len(data))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    print(f"\n  SemantiC++ Playground Server")
    print(f"  ----------------------------")
    print(f"  URL:        http://localhost:{PORT}")
    print(f"  Gemini AI:  {'enabled' if GEMINI_KEY else 'disabled (no key in .env)'}")
    print(f"  Press Ctrl+C to stop.\n")
    try:
        HTTPServer(("", PORT), Handler).serve_forever()
    except KeyboardInterrupt:
        print("\n  Server stopped.")
