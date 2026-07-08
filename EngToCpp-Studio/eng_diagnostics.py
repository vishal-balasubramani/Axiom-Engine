"""
EngToCpp Studio - structured diagnostics engine.

Turns raw g++ stderr and process exit info into a list of Diagnostic
records that both a terminal (render_text) and a web UI (as_json) can
consume. Entirely offline: every hint is a static lookup table reused
from engtocpp.ErrorInterceptor (or a small local extension of it) -- no
network call, no model call.
"""

import re
import sys
from dataclasses import dataclass, asdict
from typing import Dict, List, Optional, Tuple

from engtocpp import ErrorInterceptor

# =====================================================================
# Extend (never mutate) engtocpp's static signal table with two more
# resource-limit signals the driver actively guards against.
# =====================================================================

_SIGNAL_INFO_EXT: Dict[int, Tuple[str, str]] = dict(ErrorInterceptor._SIGNAL_INFO)
_SIGNAL_INFO_EXT[24] = (
    "CPU Time Limit Exceeded (SIGXCPU)",
    "Your program used more CPU time than allowed. This almost always means "
    "an infinite loop -- a 'while'/'repeat'/'do ... finish until' condition "
    "that never becomes true, or a recursive action with no stopping case.",
)
_SIGNAL_INFO_EXT[25] = (
    "File Size Limit Exceeded (SIGXFSZ)",
    "Your program tried to write a file larger than allowed. Check a "
    "'write ...' statement inside a loop that never stops, growing the "
    "output file without bound.",
)

# Windows has no POSIX signals -- an uncaught crash there surfaces as a raw
# NTSTATUS exit code instead. Covered only as a graceful fallback for local
# Windows development; the deployed target (see Dockerfile) is Linux, where
# the POSIX signal table above is what actually fires.
_WINDOWS_NTSTATUS_INFO: Dict[int, Tuple[str, str]] = {
    0xC0000005: ("Segmentation Fault (Access Violation)",
                 "The program tried to access memory that doesn't belong to it. "
                 "Common causes: a pointer set to 'empty' (null), reading/writing "
                 "past the end of a list, or a recursive action that never stops."),
    0xC000001D: ("Illegal Instruction",
                 "The CPU hit an invalid instruction -- often an uncaught C++ "
                 "exception (e.g. from 'convert ... into ...' on bad input) "
                 "aborting the process, or memory corruption."),
    0xC00000FD: ("Stack Overflow",
                 "The call stack ran out of space -- almost always a recursive "
                 "action that never reaches its 'give back' / stopping condition."),
    0xC0000094: ("Integer Divide By Zero",
                 "This is almost always an integer division or modulo by zero."),
    0xC0000090: ("Float Divide By Zero",
                 "A floating-point division by zero occurred."),
    0xC0000374: ("Heap Corruption",
                 "Something wrote past the end of a dynamically allocated block."),
}

_SANITIZE_TIP = (
    "Tip: re-run with sanitizers enabled (--sanitize on the CLI, or the "
    "sanitize option in the API) to pinpoint the exact line."
)

# Greedy '.*' so a Windows drive-letter colon ('C:\...') in the path
# doesn't get mistaken for the line:col separator -- it backtracks to the
# rightmost 'line:col: severity:' in the string, which is always the real one.
_ERROR_LINE_RE = re.compile(r'^(.*):(\d+):(\d+):\s*(error|warning|note):\s*(.*)$')

# Matches the "Line N: message" format every EngSyntaxError raised across
# the lexer/validator/translator uses, so a single helper can turn any of
# them into a Diagnostic (see Diagnostics.from_eng_syntax_error).
_ENG_ERR_RE = re.compile(r"^Line (\d+): (.*)$", re.DOTALL)

_STAGE_HINTS = {
    "lexer_error": "Check the line for a quoting or 'import' problem.",
    "validator_error": "Check that every block opener ('if'/'while'/'blueprint'/...) "
                        "has a matching 'finish' (or 'finish blueprint'/'finish check'/"
                        "'finish attempt'/'finish space').",
    "translator_error": "Check the command's syntax against the language reference.",
}

# Matches a quoted symbol name in a compiler message, accepting either
# straight ASCII quotes ('name') or GCC's typographic Unicode quotes
# (‘name’) -- GCC picks one or the other depending on locale/
# terminal capability, and matching only one silently drops the caret.
_QUOTED_RE = re.compile(r"[‘']([^‘’']+)[’']")


@dataclass
class Diagnostic:
    severity: str            # "error" | "warning" | "crash"
    eng_line: int
    eng_text: str
    caret_col: int
    caret_len: int
    problem: str
    suggestion: str
    raw: str
    cpp_line: int = 0
    fix_first: bool = False


class Diagnostics:
    """A capped, deduplicated collection of Diagnostic records."""

    MAX_ITEMS = 5

    def __init__(self):
        self.items: List[Diagnostic] = []
        self.hidden: int = 0

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    @classmethod
    def from_single(cls, diag: Diagnostic) -> "Diagnostics":
        d = cls()
        diag.fix_first = True
        d.items = [diag]
        return d

    @classmethod
    def from_compiler(cls, stderr: str, eng_lines: Dict[int, str],
                       source_map: Dict[int, int],
                       max_items: Optional[int] = None) -> "Diagnostics":
        diags = cls()
        if not stderr or not stderr.strip():
            return diags
        cap = max_items if max_items is not None else cls.MAX_ITEMS

        matched: List[Diagnostic] = []
        seen_eng_lines = set()

        for raw_line in stderr.splitlines():
            m = _ERROR_LINE_RE.match(raw_line)
            if not m:
                continue
            cpp_line_no = int(m.group(2))
            severity_word = m.group(4)
            message = m.group(5)

            if severity_word == "note":
                continue

            eng_line = source_map.get(cpp_line_no, 0)
            if eng_line and eng_line in seen_eng_lines:
                continue
            if eng_line:
                seen_eng_lines.add(eng_line)

            eng_text = eng_lines.get(eng_line, "") if eng_line else ""
            hint, suggestion = ErrorInterceptor._best_hint(message)
            if hint is None:
                hint = message
                category = ErrorInterceptor._fallback_category(message)
                suggestion = category or (
                    "No specific tip is available for this one -- see the raw "
                    "compiler message for detail."
                )

            caret_col, caret_len = cls._locate_caret(eng_text, message)
            severity = "error" if severity_word == "error" else "warning"

            matched.append(Diagnostic(
                severity=severity,
                eng_line=eng_line or 0,
                eng_text=eng_text,
                caret_col=caret_col,
                caret_len=caret_len,
                problem=hint,
                suggestion=suggestion,
                raw=message,
                cpp_line=cpp_line_no,
            ))

        if not matched:
            # Compilation genuinely failed but nothing matched the usual
            # 'file:line:col: error:' shape -- most often a linker error
            # (missing library, unresolved symbol) rather than a compile
            # error tied to one line. Surface the raw message rather than
            # silently reporting "no problems found" for a failed build.
            raw = stderr.strip()[:2000]
            diags.items = [Diagnostic(
                severity="error", eng_line=0, eng_text="", caret_col=0, caret_len=0,
                problem="The compiler or linker reported a problem that isn't tied "
                        "to one specific line.",
                suggestion="See the raw output below. This is often a linker error "
                           "(e.g. a missing library) rather than a mistake in the "
                           ".eng source itself.",
                raw=raw, cpp_line=0, fix_first=True,
            )]
            diags.hidden = 0
            return diags

        diags.items = matched[:cap]
        diags.hidden = max(0, len(matched) - len(diags.items))
        if diags.items:
            diags.items[0].fix_first = True
        return diags

    @classmethod
    def from_runtime(cls, returncode: int, stderr: str,
                      sanitize_already_on: bool = False) -> "Diagnostics":
        diags = cls()
        stderr = stderr or ""
        stderr_lower = stderr.lower()
        raw = stderr.strip()[:2000]

        problem: Optional[str] = None
        suggestion: Optional[str] = None

        term_match = ErrorInterceptor._TERMINATE_RE.search(stderr)
        if term_match:
            exc_type = term_match.group(1)
            what_msg = (term_match.group(2) or "").strip()
            problem = f"Your program crashed from an unhandled error ({exc_type})."
            if what_msg:
                problem += f" Details: {what_msg}"
            explanation = None
            for substr, note in ErrorInterceptor._EXCEPTION_INFO:
                if substr in exc_type:
                    explanation = note
                    break
            suggestion = (explanation or
                          "This error type isn't in the built-in list, but it's a "
                          "standard C++ exception that nothing 'rescue'-d in time.")
            suggestion += (" Fix: wrap the risky code in 'attempt ... rescue into "
                            "<var> ... finish attempt' so it fails gracefully "
                            "instead of crashing.")
        else:
            banner_note = None
            for pattern, note in ErrorInterceptor._CRASH_BANNERS:
                if pattern.search(stderr):
                    banner_note = note
                    break
            if banner_note:
                problem = "Your program corrupted memory while running."
                suggestion = banner_note
            else:
                signum = None
                if returncode < 0:
                    signum = -returncode
                elif 128 < returncode < 160:
                    signum = returncode - 128
                info = _SIGNAL_INFO_EXT.get(signum) if signum else None
                if info is None and "segmentation fault" in stderr_lower:
                    info = _SIGNAL_INFO_EXT.get(11)
                if info is None and "abort" in stderr_lower:
                    info = _SIGNAL_INFO_EXT.get(6)
                if info is None:
                    win_code = returncode & 0xFFFFFFFF
                    info = _WINDOWS_NTSTATUS_INFO.get(win_code)
                if info:
                    name, note = info
                    article = "an" if name[:1].lower() in "aeiou" else "a"
                    problem = f"Your program crashed with {article} {name}."
                    suggestion = note
                else:
                    problem = f"Your program exited with error code {returncode}."
                    suggestion = "Check the details below for more context."

        if not sanitize_already_on:
            suggestion = f"{suggestion} {_SANITIZE_TIP}"

        diag = Diagnostic(
            severity="crash",
            eng_line=0,
            eng_text="",
            caret_col=0,
            caret_len=0,
            problem=problem or "The program did not exit normally.",
            suggestion=suggestion or "",
            raw=raw,
            cpp_line=0,
        )
        return cls.from_single(diag)

    @classmethod
    def from_eng_syntax_error(cls, e: Exception, source_raw: Dict[int, str],
                               stage: str = "translator_error") -> "Diagnostics":
        text = str(e)
        m = _ENG_ERR_RE.match(text)
        eng_line = int(m.group(1)) if m else 0
        problem = m.group(2) if m else text
        eng_text = source_raw.get(eng_line, "")
        diag = Diagnostic(
            severity="error",
            eng_line=eng_line,
            eng_text=eng_text,
            caret_col=0,
            caret_len=len(eng_text) if eng_text else 0,
            problem=problem,
            suggestion=_STAGE_HINTS.get(stage, "Fix the issue described above and try again."),
            raw=text,
            cpp_line=0,
        )
        return cls.from_single(diag)

    @classmethod
    def from_timeout(cls, timeout_seconds: int) -> "Diagnostics":
        diag = Diagnostic(
            severity="crash",
            eng_line=0,
            eng_text="",
            caret_col=0,
            caret_len=0,
            problem=f"Your program did not finish within {timeout_seconds}s and was stopped.",
            suggestion=(
                "This usually means an infinite loop -- a 'while'/'repeat'/"
                "'do ... finish until' condition that never becomes true, or a "
                "recursive action with no stopping case. " + _SANITIZE_TIP
            ),
            raw="",
            cpp_line=0,
        )
        return cls.from_single(diag)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _locate_caret(eng_text: str, message: str) -> Tuple[int, int]:
        if not eng_text:
            return 0, 0
        m = _QUOTED_RE.search(message)
        if not m:
            return 0, 0
        symbol = m.group(1)
        idx = eng_text.find(symbol)
        if idx < 0:
            return 0, 0
        return idx, len(symbol)

    # ------------------------------------------------------------------
    # Output
    # ------------------------------------------------------------------

    def as_json(self) -> List[dict]:
        return [asdict(d) for d in self.items]

    def render_text(self, use_color: Optional[bool] = None) -> str:
        if use_color is None:
            use_color = sys.stdout.isatty()

        RED, YEL, BOLD, DIM, RESET = (
            "\x1b[31m", "\x1b[33m", "\x1b[1m", "\x1b[2m", "\x1b[0m")

        def c(code: str, text: str) -> str:
            return f"{code}{text}{RESET}" if use_color else text

        if not self.items:
            return c(BOLD, "No problems found.")

        out: List[str] = []
        for d in self.items:
            tag = {"error": "ERROR", "warning": "WARNING", "crash": "CRASH"}[d.severity]
            color = YEL if d.severity == "warning" else RED
            header = f"[{tag}]"
            if d.eng_line:
                header += f" Line {d.eng_line}"
            out.append(c(color + BOLD, header) + (
                c(BOLD, "  <- fix this first") if d.fix_first else ""))
            if d.eng_text:
                out.append(f"    {d.eng_text}")
                if d.caret_len:
                    out.append("    " + " " * d.caret_col + c(color, "^" * d.caret_len))
            elif d.raw:
                out.append(f"    {d.raw}")
            out.append(f"    Problem: {d.problem}")
            out.append(f"    Fix:     {d.suggestion}")
            out.append("")

        if self.hidden:
            out.append(c(DIM, f"...and {self.hidden} more problem(s) not shown."))

        return "\n".join(out).rstrip()
