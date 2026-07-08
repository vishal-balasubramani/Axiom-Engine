"""
EngToCpp Studio - web backend (FastAPI).

Two endpoints do the real work:
  POST /api/run        -- full pipeline: lex/validate/translate/compile/run
  POST /api/visualize   -- structure-only, never compiles, always fast

Security notes (see also the Dockerfile):
  - /api/run compiles and executes arbitrary untrusted C++ generated from
    the user's .eng source. run_timeout is clamped here on top of the
    clamp eng_driver.run_source already applies, and eng_driver further
    guards the *run* step (not compilation) with POSIX RLIMIT_CPU/
    RLIMIT_AS/RLIMIT_FSIZE via preexec_fn, so a compiled fork bomb or
    memory hog is killed by the kernel rather than the wall-clock alone.
  - This process itself should run as an unprivileged, non-root user in
    a container with no network access and a read-only filesystem outside
    of /tmp (see Dockerfile) -- defense in depth on top of the timeouts/
    rlimits, since neither of those stops e.g. a program that just spins
    up more processes within its own limits.
  - /api/visualize never shells out to a compiler at all, so it is safe
    to call on every keystroke without the same blast-radius concerns.
"""

import os
from typing import Optional

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

import eng_driver
import eng_structure

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

MAX_RUN_TIMEOUT = 15
MAX_SOURCE_BYTES = 200_000

app = FastAPI(title="EngToCpp Studio")


class RunRequest(BaseModel):
    source: str
    stdin: str = ""
    sanitize: bool = False
    run_timeout: int = Field(default=8, ge=1, le=MAX_RUN_TIMEOUT)


class VisualizeRequest(BaseModel):
    source: str


def _reject_oversized(source: str) -> Optional[JSONResponse]:
    if len(source.encode("utf-8", errors="ignore")) > MAX_SOURCE_BYTES:
        return JSONResponse(
            status_code=413,
            content={
                "ok": False,
                "diagnostics": [{
                    "severity": "error", "eng_line": 0, "eng_text": "",
                    "caret_col": 0, "caret_len": 0,
                    "problem": f"Source is larger than the {MAX_SOURCE_BYTES // 1000}KB limit.",
                    "suggestion": "Split the program into smaller files with 'import', "
                                  "or trim unused code.",
                    "raw": "", "cpp_line": 0, "fix_first": True,
                }],
            },
        )
    return None


@app.post("/api/run")
def api_run(req: RunRequest):
    oversized = _reject_oversized(req.source)
    if oversized:
        return oversized

    run_timeout = min(req.run_timeout, MAX_RUN_TIMEOUT)
    result = eng_driver.run_source(
        req.source,
        stdin_data=req.stdin,
        sanitize=req.sanitize,
        run_timeout=run_timeout,
    )
    return {
        "ok": result.ok,
        "stage": result.stage,
        "stdout": result.stdout,
        "cpp": result.cpp,
        "source_map": result.source_map,
        "hidden": result.hidden,
        "diagnostics": result.diagnostics,
        "text_report": result.text_report,
    }


@app.post("/api/visualize")
def api_visualize(req: VisualizeRequest):
    oversized = _reject_oversized(req.source)
    if oversized:
        return oversized
    return eng_structure.build(req.source)


@app.get("/api/health")
def api_health():
    return {"ok": True}


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8000)
