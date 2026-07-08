# EngToCpp Studio

A web IDE for `.eng` — a plain-English language that transpiles to C++.
Write `.eng` code, run it, and watch it translate line-by-line into the C++
it becomes.

## File map

| File | Purpose |
|---|---|
| `engtocpp.py` | The core transpiler (lexer, validator, translator, assembler, error interceptor, CLI runner). Unmodified upstream engine — nothing here edits it. |
| `eng_extensions.py` | New `.eng` commands (`size of`, `count`, `largest`, `smallest`, `average`, `clear`, `convert`, `uppercase`, `lowercase`, `slice`, numeric `for ... from ... to ...`) and two base-language fixes (constructor-forwarding inheritance, `check` on a string), all attached to `engtocpp.Translator` via `setattr` — `engtocpp.py` itself is never edited. |
| `eng_diagnostics.py` | `Diagnostic` / `Diagnostics`: turns raw g++ stderr and process exit codes into capped, deduplicated, plain-English diagnostic cards with a caret pointing at the offending word. Entirely offline (static lookup tables reused from `engtocpp.ErrorInterceptor`, extended with SIGXCPU/SIGXFSZ and a Windows-NTSTATUS fallback for local dev). |
| `eng_driver.py` | `run_source()` / `transpile_source()`: runs the full pipeline in a scratch temp directory and returns a structured `Result` instead of printing to stdout. Applies the compile/run timeouts and POSIX resource limits. Both `eng.py` and `server.py` call this so the pipeline logic lives in one place. |
| `eng_structure.py` | `build()`: derives the block-nesting tree and English↔C++ line linkage from the transpiler's own `source_map`, without ever invoking a compiler. Powers the Translation tab. |
| `eng.py` | CLI: `python eng.py program.eng [--emit \| --tree \| --sanitize \| ...]`. |
| `server.py` | FastAPI backend: `/api/run`, `/api/visualize`, `/api/health`, and serves `static/index.html`. |
| `static/index.html` | The web IDE itself — one self-contained HTML file, no build step, no CDN. |
| `Dockerfile` | Container image for deployment. |

## Running locally

Requires Python 3.9+ and a C++17 compiler (`g++` or `clang++`) on `PATH`.

```bash
pip install -r requirements.txt
python server.py
# open http://localhost:8000
```

Or from the command line, without the web UI:

```bash
python eng.py program.eng                # compile and run
python eng.py program.eng --emit         # print the generated C++ (no compiler needed)
python eng.py program.eng --tree         # print the block structure
python eng.py program.eng --sanitize     # run with -fsanitize=address,undefined
```

If your compiler isn't named `g++`/`clang++` or isn't on `PATH`, point
`ENGTOCPP_GXX` at it directly:

```bash
ENGTOCPP_GXX=/path/to/g++ python server.py
```

## Running in Docker

```bash
docker build -t engtocpp-studio .
docker run --rm -p 8000:8000 \
  --network none \
  --read-only --tmpfs /tmp \
  --pids-limit 64 --memory 512m --cpus 1 \
  --security-opt no-new-privileges \
  engtocpp-studio
```

(`--network none` means the container itself can't reach the outside world;
you still reach *it* from the host via the published port, since that
routing happens at the Docker network bridge before the container's own
`--network none` namespace applies.)

## Security model

`/api/run` compiles and executes arbitrary, untrusted C++ generated from
whatever `.eng` source a client submits. That's inherently risky, so the
defenses are layered — no single one is trusted alone:

1. **`eng_driver.py`** — a wall-clock timeout on both compilation and
   execution, plus, on POSIX, `RLIMIT_CPU` / `RLIMIT_AS` / `RLIMIT_FSIZE`
   applied to the *running* program via `preexec_fn` before `exec`. A
   busy-loop gets killed by the kernel (`SIGXCPU`) even if it never
   allocates enough memory or writes enough output to trip the other
   limits.
2. **The container** — runs as a non-root user (`runner`), so a compiled
   program can't do anything the image itself doesn't already permit.
3. **`docker run` flags** (see the Dockerfile and the command above) — no
   network access, a read-only filesystem outside of `/tmp`, and
   container-wide `pids`/`memory`/`cpus` ceilings. This is what actually
   stops something layer 1 doesn't, e.g. a fork bomb that stays within its
   own `RLIMIT_*` but tries to spawn enough processes to exhaust the host.

`/api/visualize` never invokes a compiler at all (see `eng_structure.py`),
so it carries none of the above risk and is safe to call on every
keystroke.

Both endpoints also clamp input size and `run_timeout` server-side
(`server.py`), independent of whatever a client requests.
