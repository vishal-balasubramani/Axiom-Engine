"""
EngToCpp Studio - pipeline driver.

run_source() runs the full lex -> validate -> translate -> assemble ->
compile -> run pipeline against a chunk of .eng source text, entirely in
a scratch temp directory, and returns a structured Result instead of
printing to stdout the way engtocpp.Runner does. Both eng.py (CLI) and
server.py (web API) call this function so the pipeline logic lives in
exactly one place.

Importing this module activates the language extensions (eng_extensions)
as a side effect, so any caller that imports eng_driver automatically
gets the extended vocabulary.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import platform
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import eng_extensions  # noqa: F401  (activates monkeypatches on import)
import engtocpp
from eng_diagnostics import Diagnostic, Diagnostics

try:
    import resource  # POSIX only
    _HAVE_RESOURCE = True
except ImportError:
    _HAVE_RESOURCE = False


@dataclass
class Result:
    ok: bool
    stage: str
    cpp: str = ""
    source_map: Dict[int, int] = field(default_factory=dict)
    eng_lines: Dict[int, str] = field(default_factory=dict)
    stdout: str = ""
    diagnostics: List[dict] = field(default_factory=list)
    hidden: int = 0
    text_report: str = ""


def _subprocess_env(compiler: str) -> Dict[str, str]:
    """Environment for compiler/binary subprocesses. A compiler invoked by
    full path still needs its own directory on PATH so it can find
    co-located tools (the assembler/linker) -- true of MinGW-family
    toolchains in particular."""
    env = dict(os.environ)
    compiler_dir = os.path.dirname(os.path.abspath(compiler)) if os.path.dirname(compiler) else ""
    if compiler_dir:
        env["PATH"] = compiler_dir + os.pathsep + env.get("PATH", "")
    return env


def _detect_compiler(compiler: Optional[str]) -> str:
    if compiler:
        return compiler
    env_override = os.environ.get("ENGTOCPP_GXX")
    if env_override:
        return env_override
    if shutil.which("g++"):
        return "g++"
    if shutil.which("clang++"):
        return "clang++"
    return "g++"


def _transpile(source: str):
    """Run lex -> validate -> translate -> assemble only (no compiler
    involved). Returns either (error_result, None, None, None) or
    (None, cpp_source, source_map, eng_lines)."""
    with tempfile.TemporaryDirectory(prefix="engstruct_") as tmpdir:
        eng_path = os.path.join(tmpdir, "source.eng")
        with open(eng_path, "w", encoding="utf-8") as f:
            f.write(source)

        try:
            source_lines = engtocpp.run_lexer(eng_path)
        except engtocpp.EngSyntaxError as e:
            diags = Diagnostics.from_eng_syntax_error(e, {}, "lexer_error")
            return Result(ok=False, stage="lexer_error",
                          diagnostics=diags.as_json(), hidden=diags.hidden,
                          text_report=diags.render_text(use_color=False)), None, None, None

        source_raw = {l.number: l.raw for l in source_lines}

        if not source_lines:
            return Result(ok=True, stage="ok", cpp="", stdout="",
                          text_report="(empty program -- nothing to run)"), None, None, None

        try:
            engtocpp.Validator().validate(source_lines)
        except engtocpp.EngSyntaxError as e:
            diags = Diagnostics.from_eng_syntax_error(e, source_raw, "validator_error")
            return Result(ok=False, stage="validator_error",
                          diagnostics=diags.as_json(), hidden=diags.hidden,
                          text_report=diags.render_text(use_color=False)), None, None, None

        try:
            translator = engtocpp.Translator()
            global_lines, main_lines, includes, source_raw2, need_args = \
                translator.translate(source_lines)
        except engtocpp.EngSyntaxError as e:
            diags = Diagnostics.from_eng_syntax_error(e, source_raw, "translator_error")
            return Result(ok=False, stage="translator_error",
                          diagnostics=diags.as_json(), hidden=diags.hidden,
                          text_report=diags.render_text(use_color=False)), None, None, None

        assembler = engtocpp.Assembler(global_lines, main_lines, includes,
                                        source_raw2, need_args)
        cpp_source, source_map, eng_lines = assembler.assemble()
        return None, cpp_source, source_map, eng_lines


def transpile_source(source: str) -> Result:
    """Lex/validate/translate/assemble only -- never invokes a compiler.
    Used by 'eng.py --emit' so viewing the generated C++ works even
    without g++ installed, and returns instantly."""
    error_result, cpp_source, source_map, eng_lines = _transpile(source)
    if error_result is not None:
        return error_result
    return Result(ok=True, stage="ok", cpp=cpp_source or "",
                  source_map=source_map or {}, eng_lines=eng_lines or {},
                  text_report="Transpiled successfully (not compiled or run).")


def run_source(
    source: str,
    *,
    stdin_data: str = "",
    do_run: bool = True,
    sanitize: bool = False,
    run_timeout: int = 8,
    compile_timeout: int = 20,
    max_output_bytes: int = 200_000,
    compiler: Optional[str] = None,
    extra_flags: Optional[List[str]] = None,
) -> Result:
    run_timeout = max(1, min(int(run_timeout), 30))
    compile_timeout = max(1, min(int(compile_timeout), 60))
    compiler = _detect_compiler(compiler)
    extra_flags = extra_flags or []

    error_result, cpp_source, source_map, eng_lines = _transpile(source)
    if error_result is not None:
        return error_result

    with tempfile.TemporaryDirectory(prefix="engtocpp_") as tmpdir:
        cpp_path = os.path.join(tmpdir, "source.cpp")
        with open(cpp_path, "w", encoding="utf-8") as f:
            f.write(cpp_source)

        ext = ".exe" if platform.system() == "Windows" else ""
        bin_path = os.path.join(tmpdir, "source" + ext)

        # ---- compile -------------------------------------------------
        compile_cmd = [compiler, "-std=c++17", "-Wall", "-Wextra"]
        if sanitize:
            compile_cmd += ["-fsanitize=address,undefined", "-g"]
        compile_cmd += ["-o", bin_path, cpp_path] + extra_flags

        proc_env = _subprocess_env(compiler)
        try:
            comp = subprocess.run(compile_cmd, capture_output=True, text=True,
                                   timeout=compile_timeout, env=proc_env)
        except FileNotFoundError:
            diag = Diagnostic(
                severity="error", eng_line=0, eng_text="", caret_col=0, caret_len=0,
                problem=f"Could not find the C++ compiler '{compiler}'.",
                suggestion="Install g++ (or clang++) and make sure it is on PATH, "
                           "or point ENGTOCPP_GXX at its full path.",
                raw="", cpp_line=0,
            )
            diags = Diagnostics.from_single(diag)
            return Result(ok=False, stage="compile_error", cpp=cpp_source,
                          source_map=source_map, eng_lines=eng_lines,
                          diagnostics=diags.as_json(), hidden=0,
                          text_report=diags.render_text(use_color=False))
        except subprocess.TimeoutExpired:
            diag = Diagnostic(
                severity="error", eng_line=0, eng_text="", caret_col=0, caret_len=0,
                problem=f"Compilation did not finish within {compile_timeout}s.",
                suggestion="This usually means the generated C++ is enormous "
                           "(a very large or deeply nested program) rather than "
                           "a mistake on one line.",
                raw="", cpp_line=0,
            )
            diags = Diagnostics.from_single(diag)
            return Result(ok=False, stage="compile_timeout", cpp=cpp_source,
                          source_map=source_map, eng_lines=eng_lines,
                          diagnostics=diags.as_json(), hidden=0,
                          text_report=diags.render_text(use_color=False))

        if comp.returncode != 0:
            diags = Diagnostics.from_compiler(comp.stderr, eng_lines, source_map)
            return Result(ok=False, stage="compile_error", cpp=cpp_source,
                          source_map=source_map, eng_lines=eng_lines,
                          diagnostics=diags.as_json(), hidden=diags.hidden,
                          text_report=diags.render_text(use_color=False))

        if not do_run:
            return Result(ok=True, stage="ok", cpp=cpp_source,
                          source_map=source_map, eng_lines=eng_lines,
                          text_report="Compiled successfully (not run).")

        # ---- run, with a wall-clock timeout AND POSIX resource limits ---
        preexec = None
        if _HAVE_RESOURCE and os.name == "posix":
            def _limit_resources():
                cpu_limit = run_timeout
                resource.setrlimit(resource.RLIMIT_CPU, (cpu_limit, cpu_limit))
                mem_bytes = 512 * 1024 * 1024
                resource.setrlimit(resource.RLIMIT_AS, (mem_bytes, mem_bytes))
                fsize_bytes = 20 * 1024 * 1024
                resource.setrlimit(resource.RLIMIT_FSIZE, (fsize_bytes, fsize_bytes))
            preexec = _limit_resources

        try:
            run = subprocess.run(
                [bin_path], input=stdin_data, capture_output=True, text=True,
                timeout=run_timeout + 5, preexec_fn=preexec,
            )
        except subprocess.TimeoutExpired:
            diags = Diagnostics.from_timeout(run_timeout)
            return Result(ok=False, stage="run_timeout", cpp=cpp_source,
                          source_map=source_map, eng_lines=eng_lines,
                          diagnostics=diags.as_json(), hidden=0,
                          text_report=diags.render_text(use_color=False))

        stdout_text = run.stdout or ""
        if len(stdout_text.encode("utf-8", errors="ignore")) > max_output_bytes:
            stdout_text = stdout_text[:max_output_bytes] + "\n...(output truncated)"

        if run.returncode != 0:
            diags = Diagnostics.from_runtime(run.returncode, run.stderr,
                                              sanitize_already_on=sanitize)
            return Result(ok=False, stage="runtime_crash", cpp=cpp_source,
                          source_map=source_map, eng_lines=eng_lines,
                          stdout=stdout_text,
                          diagnostics=diags.as_json(), hidden=diags.hidden,
                          text_report=diags.render_text(use_color=False))

        return Result(ok=True, stage="ok", cpp=cpp_source,
                      source_map=source_map, eng_lines=eng_lines,
                      stdout=stdout_text, text_report="Program exited with code 0.")
