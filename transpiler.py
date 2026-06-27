"""
EngToCpp Core Transpiler Engine - v3 ("Production Build")
Project Architect: Vishal C B
Refactored by: AI Compiler Architect

Architecture
============
The pipeline is split into six isolated phases.  Each phase operates on
the output of the previous one, making it easy to test and debug in
isolation.

    Lexer  ->  Validator  ->  Translator  ->  Assembler
                                                  |
                                           ErrorInterceptor
                                                  |
                                          AIErrorExplainer (opt.)
                                                  |
                                               Runner

Source-Map Contract
-------------------
Every line of generated C++ carries the .eng line number that produced
it (via the `MappedLine` dataclass).  The Assembler builds a final
`Dict[int, int]`  (cpp_line -> eng_line) which the ErrorInterceptor
uses to translate raw GCC/Clang errors into friendly, line-accurate
messages that reference the *original* .eng source.

AI Error-Explainer
------------------
When regex-based error matching fails (or for runtime crashes like
segfaults), the ErrorInterceptor can optionally forward the error
context to Google Gemini for a plain-English, tutor-style explanation.

To enable:  set  Gemini_key = YOUR_KEY  in a .env file next to your
.eng source, and pass  --ai-help  on the CLI.
"""

import os
import re
import sys
import json
import shlex
import shutil
import difflib
import platform
import subprocess
import argparse
import urllib.request
from dataclasses import dataclass, field
from typing import List, Dict, Tuple, Optional, Set


# =====================================================================
# DATA STRUCTURES
# =====================================================================

@dataclass
class SourceLine:
    """A single tokenised line from the .eng source file."""
    number: int           # 1-indexed line number in the original .eng file
    tokens: List[str]     # whitespace-split tokens (colons stripped)
    raw:    str            # original untouched line text (stripped)


@dataclass
class MappedLine:
    """
    One line of generated C++ paired with the .eng line that created it.
    eng_line == 0 means 'boilerplate / no mapping'.
    This is the atom of the Source Map.
    """
    code:     str
    eng_line: int = 0


class EngSyntaxError(Exception):
    """Raised for any problem we can explain in plain English."""
    pass


# =====================================================================
# PHASE 1: LEXER
# Reads the .eng file, strips comments and blanks, tokenises each line
# with shlex, and strips trailing colons from non-quoted tokens so that
# downstream code never has to worry about punctuation sugar.
# =====================================================================

def run_lexer(file_path: str) -> List[SourceLine]:
    if not os.path.exists(file_path):
        raise EngSyntaxError(f"Could not find source file '{file_path}'.")

    lines: List[SourceLine] = []
    with open(file_path, "r") as f:
        for i, raw in enumerate(f, start=1):
            clean = raw.strip()
            if not clean or clean.startswith("#"):
                continue
            try:
                tokens = shlex.split(clean, posix=False)
            except ValueError as e:
                raise EngSyntaxError(
                    f"Line {i}: this line has a quoting problem ({e}).\n"
                    f"          -> {clean}"
                )
            # Strip trailing colons from non-quoted tokens.
            # Colons are purely syntactic sugar in .eng (block openers).
            tokens = [
                t[:-1] if t.endswith(":") and not t.startswith('"') and not t.startswith("'") else t
                for t in tokens
            ]
            tokens = [t for t in tokens if t]  # drop lone ":" remnants
            if tokens:
                lines.append(SourceLine(number=i, tokens=tokens, raw=clean))
    return lines


# =====================================================================
# SHARED VOCABULARY
# =====================================================================

TYPE_MAP: Dict[str, str] = {
    "number":  "int",
    "decimal": "double",
    "text":    "std::string",
    "flag":    "bool",
    "letter":  "char",
}

BLOCK_OPENERS = {
    "blueprint", "if", "while", "repeat", "for", "do",
    "setup", "cleanup", "action",
}

KNOWN_COMMANDS = {
    "create", "push", "pop", "peek", "add", "remove", "connect",
    "link", "set", "show", "ask", "repeat", "if", "otherwise", "while",
    "for", "do", "break", "stop", "continue", "skip", "blueprint",
    "setup", "cleanup", "action", "give", "run", "finish",
    "public", "private", "protected", "insert",
}


# ----- tiny helpers -----

def _strip_colon(s: str) -> str:
    """Legacy safety-net; lexer now strips colons."""
    return s[:-1] if s.endswith(":") else s


def _split_args(text: str) -> List[str]:
    """Split a comma-separated argument string into trimmed parts."""
    text = text.strip()
    if not text:
        return []
    parts = [p.strip().rstrip(",") for p in text.split(",")]
    return [p for p in parts if p]


def _parse_typed_params(text: str) -> List[Tuple[str, str]]:
    """Parse 'number x, text y' -> [('int','x'), ('std::string','y')]."""
    params: List[Tuple[str, str]] = []
    for chunk in _split_args(text):
        words = chunk.split()
        if len(words) < 2:
            raise EngSyntaxError(
                f"Could not understand parameter '{chunk}'. "
                f"Expected '<type> <name>', e.g. 'number x'."
            )
        type_word, name = words[0], words[-1]
        cpp_type = TYPE_MAP.get(type_word)
        if cpp_type is None:
            raise EngSyntaxError(
                f"Unknown parameter type '{type_word}' in '{chunk}'. "
                f"Valid types: {', '.join(TYPE_MAP)}."
            )
        params.append((cpp_type, name))
    return params


def fix_show_concatenation(expr_tokens: List[str]) -> str:
    """
    Treat '+' inside a `show` as a print-separator and chain with '<<'.
    This avoids the C++ bug where "string literal" + variable is pointer
    arithmetic instead of concatenation.
    """
    joined = " ".join(expr_tokens)
    parts: List[str] = []
    current: List[str] = []
    in_string = False
    for ch in joined:
        if ch == '"':
            in_string = not in_string
            current.append(ch)
        elif ch == "+" and not in_string:
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
    parts.append("".join(current).strip())
    parts = [p for p in parts if p]
    return " << ".join(parts) if parts else '""'


# =====================================================================
# HELPER C++ CODE TEMPLATES
# These are injected at the top of global scope when the corresponding
# DSA construct is used.  Each line becomes a MappedLine(eng_line=0).
# =====================================================================

LINKED_LIST_HELPER = """\
struct ListNode {
    int data;
    ListNode* next;
    ListNode(int d) : data(d), next(nullptr) {}
};

void __list_push_back(ListNode*& head, int value) {
    ListNode* node = new ListNode(value);
    if (!head) { head = node; return; }
    ListNode* cur = head;
    while (cur->next) cur = cur->next;
    cur->next = node;
}

void __list_print(ListNode* head) {
    ListNode* cur = head;
    while (cur) { std::cout << cur->data << " "; cur = cur->next; }
    std::cout << std::endl;
}"""

BINARY_TREE_HELPER = """\
struct TreeNode {
    int data;
    TreeNode* left;
    TreeNode* right;
    TreeNode(int d) : data(d), left(nullptr), right(nullptr) {}
};

TreeNode* __bst_insert(TreeNode* root, int value) {
    if (!root) return new TreeNode(value);
    if (value < root->data) root->left = __bst_insert(root->left, value);
    else root->right = __bst_insert(root->right, value);
    return root;
}

void __bst_inorder(TreeNode* root) {
    if (!root) return;
    __bst_inorder(root->left);
    std::cout << root->data << " ";
    __bst_inorder(root->right);
}

void __bst_preorder(TreeNode* root) {
    if (!root) return;
    std::cout << root->data << " ";
    __bst_preorder(root->left);
    __bst_preorder(root->right);
}

void __bst_postorder(TreeNode* root) {
    if (!root) return;
    __bst_postorder(root->left);
    __bst_postorder(root->right);
    std::cout << root->data << " ";
}

void __bst_bfs(TreeNode* root) {
    if (!root) return;
    std::queue<TreeNode*> q; q.push(root);
    while (!q.empty()) {
        TreeNode* cur = q.front(); q.pop();
        std::cout << cur->data << " ";
        if (cur->left) q.push(cur->left);
        if (cur->right) q.push(cur->right);
    }
}"""

GRAPH_HELPER = """\
void __graph_bfs(std::unordered_map<int, std::vector<int>>& g, int start) {
    std::unordered_map<int, bool> visited;
    std::queue<int> q; q.push(start); visited[start] = true;
    while (!q.empty()) {
        int cur = q.front(); q.pop();
        std::cout << cur << " ";
        for (int nxt : g[cur]) {
            if (!visited[nxt]) { visited[nxt] = true; q.push(nxt); }
        }
    }
    std::cout << std::endl;
}"""


# =====================================================================
# PHASE 2: VALIDATOR
# Pre-translation structural checks.  Catches mismatched blocks,
# `otherwise` without `if`, `give back` outside a function, etc.
# Runs BEFORE the Translator so errors reference original .eng lines.
# =====================================================================

class Validator:
    def __init__(self):
        self.block_stack: List[Tuple[str, int]] = []

    def validate(self, lines: List[SourceLine]) -> None:
        for line in lines:
            tokens = line.tokens
            cmd = tokens[0].lower()

            if cmd == "blueprint":
                self.block_stack.append(("class", line.number))
            elif cmd in ("setup", "cleanup"):
                self._require_inside("class", cmd, line.number,
                                     "must appear inside a 'blueprint' block")
                self.block_stack.append(("ctor_dtor", line.number))
            elif cmd == "action" or (
                cmd in TYPE_MAP and len(tokens) > 1 and tokens[1].lower() == "action"
            ):
                self.block_stack.append(("function", line.number))
            elif cmd == "if":
                self.block_stack.append(("if", line.number))
            elif cmd == "while":
                self.block_stack.append(("while", line.number))
            elif cmd == "repeat":
                if len(tokens) > 1 and tokens[1].lower() != "until":
                    self.block_stack.append(("repeat", line.number))
            elif cmd == "for":
                self.block_stack.append(("foreach", line.number))
            elif cmd == "do":
                self.block_stack.append(("do", line.number))
            elif cmd == "otherwise":
                if not self.block_stack or self.block_stack[-1][0] != "if":
                    raise EngSyntaxError(
                        f"Line {line.number}: 'otherwise' has no matching 'if'. "
                        f"Make sure an 'if' block is open above this line."
                    )
            elif cmd == "give":
                if len(tokens) > 1 and tokens[1].lower() == "back":
                    if not any(k in ("function", "ctor_dtor") for k, _ in self.block_stack):
                        raise EngSyntaxError(
                            f"Line {line.number}: 'give back' used outside of an "
                            f"'action' block. Return statements must be inside functions."
                        )
            elif cmd == "finish":
                sub = tokens[1].lower() if len(tokens) > 1 else ""
                if sub == "blueprint":
                    self._pop_frame("class", line.number)
                elif sub == "until":
                    self._pop_frame("do", line.number)
                else:
                    if not self.block_stack:
                        raise EngSyntaxError(
                            f"Line {line.number}: 'finish' found but there is no "
                            f"open block to close."
                        )
                    top_kind = self.block_stack[-1][0]
                    if top_kind == "do":
                        raise EngSyntaxError(
                            f"Line {line.number}: a 'do' block must be closed with "
                            f"'finish until <condition>', not plain 'finish'."
                        )
                    self.block_stack.pop()

        if self.block_stack:
            kind, opened_at = self.block_stack[-1]
            raise EngSyntaxError(
                f"End of file reached but a '{kind}' block opened at line "
                f"{opened_at} was never closed with 'finish'."
            )

    def _require_inside(self, required_kind: str, cmd: str,
                        line_no: int, message: str) -> None:
        if not any(k == required_kind for k, _ in self.block_stack):
            raise EngSyntaxError(f"Line {line_no}: '{cmd}' {message}.")

    def _pop_frame(self, expected_kind: str, line_no: int) -> None:
        if not self.block_stack:
            raise EngSyntaxError(
                f"Line {line_no}: 'finish' found but there is no open block to close."
            )
        top_kind, top_line = self.block_stack[-1]
        if top_kind != expected_kind:
            raise EngSyntaxError(
                f"Line {line_no}: expected to close a '{expected_kind}' block, "
                f"but the innermost open block is '{top_kind}' (opened at line {top_line})."
            )
        self.block_stack.pop()


# =====================================================================
# PHASE 3: TRANSLATOR
#
# KEY ARCHITECTURAL FIX (v3):
# ---------------------------
# v2 had a critical bug where class bodies were emitted to global_lines
# while class braces went to main_lines, producing invalid C++.
#
# v3 uses a **class body buffer** (`class_bodies` dict).  While inside
# a `blueprint`, ALL emitted code goes into `class_bodies[class_name]`.
# When `finish blueprint` is hit, the entire class (header + body +
# closing brace) is flushed to `global_lines` as a single unit.
#
# Output routing (see `_current_target`):
#   1. Class frame on stack?  -> class body buffer
#   2. Function frame on stack (no class)?  -> global_lines (free func)
#   3. Otherwise  -> main_lines
#
# Indentation is computed dynamically from the frame stack depth, with
# +1 for main_lines (since they sit inside `int main() {}`).
#
# Every `Frame` stores `opener_indent` so closing braces always align
# with their opening line regardless of stack mutations.
# =====================================================================

@dataclass
class Frame:
    kind: str                           # "class","function","ctor","dtor","if","while","repeat","foreach","do"
    class_name: Optional[str] = None    # only for kind=="class"
    opener_indent: str = ""             # indent string of the { line


class Translator:
    def __init__(self):
        # --- output buffers ---
        self.global_lines: List[MappedLine] = []
        self.main_lines:   List[MappedLine] = []
        self.class_bodies: Dict[str, List[MappedLine]] = {}
        self.class_headers: Dict[str, Tuple[str, Optional[str], int]] = {}  # name -> (name, parent, eng_line)

        # --- state ---
        self.stack: List[Frame] = []
        self.line_no: int = 0
        self.container_types: Dict[str, str] = {}   # variable -> "stack"|"queue"|"heap"|...
        self._loop_counter: int = 0                  # unique loop-var suffix

        # --- DSA helper flags ---
        self.need_linked_list: bool = False
        self.need_binary_tree: bool = False
        self.need_graph:       bool = False

    # ---- output routing ----

    def _current_target(self) -> List[MappedLine]:
        """Decide where emitted code goes based on the frame stack."""
        for f in self.stack:
            if f.kind == "class":
                return self.class_bodies[f.class_name]
        for f in self.stack:
            if f.kind in ("function", "ctor", "dtor"):
                return self.global_lines
        return self.main_lines

    def emit(self, code: str):
        """Emit with auto-indent and source mapping."""
        self._current_target().append(MappedLine(self._indent() + code, self.line_no))

    def emit_raw(self, code: str):
        """Emit with caller-controlled formatting."""
        self._current_target().append(MappedLine(code, self.line_no))

    def _indent(self) -> str:
        """Calculate indentation from the frame stack depth."""
        depth = sum(1 for f in self.stack if f.kind in
                    ("class", "function", "ctor", "dtor",
                     "if", "while", "repeat", "foreach", "do"))
        # +1 when targeting main_lines (code sits inside int main(){})
        if not any(f.kind in ("class", "function", "ctor", "dtor") for f in self.stack):
            depth += 1
        return "    " * depth

    def err(self, msg: str):
        raise EngSyntaxError(f"Line {self.line_no}: {msg}")

    # ---- frame stack ----

    def _push(self, frame: Frame):
        self.stack.append(frame)

    def _pop(self, *expected) -> Frame:
        if not self.stack:
            self.err("'finish' with no open block to close.")
        frame = self.stack[-1]
        if expected and frame.kind not in expected:
            self.err(
                f"expected to close a '{'/'.join(expected)}' block, "
                f"but the innermost open block is '{frame.kind}'."
            )
        return self.stack.pop()

    def _current_class(self) -> Optional[str]:
        for f in reversed(self.stack):
            if f.kind == "class":
                return f.class_name
        return None

    # ---- helper injection ----

    def _inject_helpers(self):
        helpers: List[MappedLine] = []
        if self.need_linked_list:
            for line in LINKED_LIST_HELPER.split("\n"):
                helpers.append(MappedLine(line, 0))
            helpers.append(MappedLine("", 0))
        if self.need_binary_tree:
            for line in BINARY_TREE_HELPER.split("\n"):
                helpers.append(MappedLine(line, 0))
            helpers.append(MappedLine("", 0))
        if self.need_graph:
            for line in GRAPH_HELPER.split("\n"):
                helpers.append(MappedLine(line, 0))
            helpers.append(MappedLine("", 0))
        self.global_lines = helpers + self.global_lines

    def _compute_includes(self) -> Set[str]:
        inc: Set[str] = {"<iostream>", "<string>"}
        src = "\n".join(ml.code for ml in self.global_lines + self.main_lines)
        if "std::vector" in src:          inc.add("<vector>")
        if "std::stack" in src:           inc.add("<stack>")
        if "std::queue" in src or self.need_binary_tree or self.need_graph:
            inc.add("<queue>")
        if "std::deque" in src:           inc.add("<deque>")
        if "std::unordered_map" in src or self.need_graph:
            inc.add("<unordered_map>")
        if "std::priority_queue" in src:  inc.add("<queue>")
        return inc

    # ---- main entry ----

    def translate(self, lines: List[SourceLine]) -> Tuple[
            List[MappedLine], List[MappedLine], Set[str], Dict[int, str]]:
        """
        Returns (global_lines, main_lines, includes, source_raw_map).
        source_raw_map: eng_line_no -> original text (for error display).
        """
        source_raw: Dict[int, str] = {l.number: l.raw for l in lines}
        for line in lines:
            self.line_no = line.number
            self._dispatch(line.tokens)

        if self.stack:
            f = self.stack[-1]
            self.err(f"end of file with unclosed '{f.kind}' block.")

        self._inject_helpers()
        includes = self._compute_includes()
        return self.global_lines, self.main_lines, includes, source_raw

    def _dispatch(self, tokens: List[str]):
        command = tokens[0].lower()
        handler = getattr(self, f"_cmd_{command}", None)
        if handler is None:
            close = difflib.get_close_matches(command, KNOWN_COMMANDS, n=1)
            hint = f" Did you mean '{close[0]}'?" if close else ""
            self.err(f"unknown command '{command}'.{hint}")
        handler(tokens)

    # ================================================================
    #  CREATE  — the biggest handler; covers scalars, containers, DSA
    # ================================================================

    def _cmd_create(self, tokens: List[str]):
        if len(tokens) < 2:
            self.err("'create' needs at least a type and a name.")
        kind = tokens[1].lower()

        # --- scalar with init: create <type> <name> is/= <value> ---
        if kind in TYPE_MAP and len(tokens) >= 5 and tokens[3].lower() in ("is", "="):
            self.emit(f"{TYPE_MAP[kind]} {tokens[2]} = {' '.join(tokens[4:])};")
            return

        # --- scalar no init: create <type> <name> ---
        if kind in TYPE_MAP and len(tokens) == 3:
            self.emit(f"{TYPE_MAP[kind]} {tokens[2]}{{}};")
            return

        # --- typed list: create <type> list <name> [is/= [...]] ---
        if kind in TYPE_MAP and len(tokens) >= 4 and tokens[2].lower() == "list":
            et = TYPE_MAP[kind]; name = tokens[3]
            self.container_types[name] = "list"
            if len(tokens) >= 6 and tokens[4].lower() in ("is", "="):
                elems = " ".join(tokens[5:]).replace("[", "{").replace("]", "}")
                self.emit(f"std::vector<{et}> {name} = {elems};")
            else:
                self.emit(f"std::vector<{et}> {name};")
            return

        # --- untyped list: create list <name> ---
        if kind == "list":
            name = tokens[2]; self.container_types[name] = "list"
            if len(tokens) >= 5 and tokens[3].lower() in ("is", "="):
                elems = " ".join(tokens[4:]).replace("[", "{").replace("]", "}")
                self.emit(f"std::vector<int> {name} = {elems};")
            else:
                self.emit(f"std::vector<int> {name};")
            return

        # --- grid: create [<type>] grid <name> ... [R][C] ---
        if kind == "grid" or (kind in TYPE_MAP and len(tokens) > 2 and tokens[2].lower() == "grid"):
            if kind == "grid":
                et, name = "int", tokens[2]
            else:
                et, name = TYPE_MAP[kind], tokens[3]
            dim_tok = tokens[-1]
            dims = dim_tok.replace("[", " ").replace("]", " ").split()
            if len(dims) != 2:
                self.err(f"'create grid' needs [rows][cols], got '{dim_tok}'.")
            self.emit(
                f"std::vector<std::vector<{et}>> {name}"
                f"({dims[0]}, std::vector<{et}>({dims[1]}, {et}()));"
            )
            return

        # --- pointer map ---
        if kind == "pointer" and len(tokens) >= 4 and tokens[2].lower() == "map":
            name = tokens[3]; self.container_types[name] = "map"
            key_t, val_t = self._parse_map_types(tokens)
            self.emit(f"std::unordered_map<{key_t}, {val_t}*> {name};")
            return

        # --- map ---
        if kind == "map":
            name = tokens[2]; self.container_types[name] = "map"
            lower = [t.lower() for t in tokens]
            if "of" in lower and "and" in lower:
                of_i, and_i = lower.index("of"), lower.index("and")
                key_t = TYPE_MAP.get(tokens[of_i+1].lower(), "std::string")
                val_t = TYPE_MAP.get(tokens[and_i+1].lower(), "int")
                self.emit(f"std::unordered_map<{key_t}, {val_t}> {name};")
            else:
                self.emit(f"std::unordered_map<std::string, int> {name};")
            return

        # --- stack / queue / deque ---
        if kind in ("stack", "queue", "deque") or (
            kind in TYPE_MAP and len(tokens) > 2 and tokens[2].lower() in ("stack", "queue", "deque")
        ):
            if kind in ("stack", "queue", "deque"):
                et, container, name = "int", kind, tokens[2]
            else:
                et, container, name = TYPE_MAP[kind], tokens[2].lower(), tokens[3]
            self.container_types[name] = container
            self.emit(f"std::{container}<{et}> {name};")
            return

        # --- heap (FIX: correct name extraction) ---
        if "heap" in [t.lower() for t in tokens]:
            lower = [t.lower() for t in tokens]
            is_min = "min" in lower
            # Name = last token that isn't a keyword
            skip = {"heap", "min", "max", "create"} | set(TYPE_MAP.keys())
            candidates = [t for i, t in enumerate(tokens) if i > 0 and t.lower() not in skip]
            if not candidates:
                self.err("'create heap' needs a name.")
            name = candidates[-1]
            self.container_types[name] = "heap"
            heap_idx = lower.index("heap")
            type_cands = [t.lower() for t in tokens[1:heap_idx] if t.lower() in TYPE_MAP]
            et = TYPE_MAP[type_cands[0]] if type_cands else "int"
            if is_min:
                self.emit(f"std::priority_queue<{et}, std::vector<{et}>, std::greater<{et}>> {name};")
            else:
                self.emit(f"std::priority_queue<{et}> {name};")
            return

        # --- linked list ---
        if kind == "linked" and len(tokens) >= 4 and tokens[2].lower() == "list":
            self.need_linked_list = True
            name = tokens[3]; self.container_types[name] = "linked_list"
            self.emit(f"ListNode* {name} = nullptr;")
            return

        # --- binary tree ---
        if kind == "tree":
            self.need_binary_tree = True
            name = tokens[2]; self.container_types[name] = "tree"
            self.emit(f"TreeNode* {name} = nullptr;")
            return

        # --- graph ---
        if kind == "graph":
            self.need_graph = True
            name = tokens[2]; self.container_types[name] = "graph"
            self.emit(f"std::unordered_map<int, std::vector<int>> {name};")
            return

        # --- fallback: object instantiation  create ClassName name [with args] ---
        if len(tokens) >= 3:
            class_type, name = tokens[1], tokens[2]
            if len(tokens) > 3 and tokens[3].lower() == "with":
                args = ", ".join(_split_args(" ".join(tokens[4:])))
                self.emit(f"{class_type} {name}({args});")
            else:
                self.emit(f"{class_type} {name};")
            return

        self.err(f"could not understand 'create {' '.join(tokens[1:])}'.")

    def _parse_map_types(self, tokens: List[str]) -> Tuple[str, str]:
        lower = [t.lower() for t in tokens]
        if "of" in lower and "and" in lower:
            of_i, and_i = lower.index("of"), lower.index("and")
            key_t = TYPE_MAP.get(tokens[of_i+1].lower(), "char")
            val_t = tokens[and_i+1]
            return key_t, val_t
        return "char", "void"

    # ================================================================
    #  CONTAINER OPERATIONS
    # ================================================================

    def _cmd_push(self, tokens: List[str]):
        lower = [t.lower() for t in tokens]
        if "front" in lower and "of" in lower:
            name = tokens[lower.index("of") + 1]
            value = " ".join(tokens[1:lower.index("to")])
            self.emit(f"{name}.push_front({value});")
        elif "back" in lower and "of" in lower:
            name = tokens[lower.index("of") + 1]
            value = " ".join(tokens[1:lower.index("to")])
            self.emit(f"{name}.push_back({value});")
        elif len(tokens) >= 4 and lower[2] == "to":
            self.emit(f"{tokens[3]}.push({tokens[1]});")
        else:
            self.err("expected 'push <value> to <container>'.")

    def _cmd_pop(self, tokens: List[str]):
        lower = [t.lower() for t in tokens]
        if "front" in lower and "of" in lower:
            self.emit(f"{tokens[lower.index('of') + 1]}.pop_front();")
        elif "back" in lower and "of" in lower:
            self.emit(f"{tokens[lower.index('of') + 1]}.pop_back();")
        elif len(tokens) >= 3 and lower[1] == "from":
            self.emit(f"{tokens[2]}.pop();")
        else:
            self.err("expected 'pop from <container>'.")

    def _cmd_peek(self, tokens: List[str]):
        if len(tokens) < 4 or tokens[2].lower() != "into":
            self.err("expected 'peek <container> into <variable>'.")
        name, var = tokens[1], tokens[3]
        ct = self.container_types.get(name)
        if ct in ("stack", "heap"):
            self.emit(f"{var} = {name}.top();")
        else:
            self.emit(f"{var} = {name}.front();")

    def _cmd_add(self, tokens: List[str]):
        lower = [t.lower() for t in tokens]
        if "of" not in lower or "to" not in lower:
            self.err("expected 'add <value> to front/back of <list>'.")
        name = tokens[lower.index("of") + 1]
        value = " ".join(tokens[1:lower.index("to")])
        if "front" in lower:
            self.emit(f"{{ ListNode* __n = new ListNode({value}); "
                      f"__n->next = {name}; {name} = __n; }}")
        else:
            self.emit(f"__list_push_back({name}, {value});")

    def _cmd_remove(self, tokens: List[str]):
        self.err("'remove' is not supported yet for linked lists.")

    def _cmd_insert(self, tokens: List[str]):
        lower = [t.lower() for t in tokens]
        if "into" not in lower:
            self.err("expected 'insert <value> into <tree>'.")
        name = tokens[lower.index("into") + 1]
        value = " ".join(tokens[1:lower.index("into")])
        self.emit(f"{name} = __bst_insert({name}, {value});")

    def _cmd_connect(self, tokens: List[str]):
        lower = [t.lower() for t in tokens]
        if "in" not in lower:
            self.err("expected 'connect A and B in <graph>'.")
        name = tokens[lower.index("in") + 1]
        if "and" in lower:
            a, b = tokens[1], tokens[lower.index("and") + 1]
            self.emit(f"{name}[{a}].push_back({b}); {name}[{b}].push_back({a});")
        elif "to" in lower:
            a, b = tokens[1], tokens[lower.index("to") + 1]
            self.emit(f"{name}[{a}].push_back({b});")
        else:
            self.err("expected 'connect A and B in <graph>' or 'connect A to B in <graph>'.")

    # ================================================================
    #  POINTERS / LINKS
    # ================================================================

    def _cmd_link(self, tokens: List[str]):
        if len(tokens) < 5:
            self.err("expected 'link <Type> <name> is <value|empty>'.")
        value = " ".join(tokens[4:]).replace("empty", "nullptr")
        self.emit(f"{tokens[1]}* {tokens[2]} = {value};")

    # ================================================================
    #  SET  (FIX: supports both 'set X to Y' and 'set X = Y')
    # ================================================================

    def _cmd_set(self, tokens: List[str]):
        if len(tokens) < 4:
            self.err("expected 'set <name> to/= <value>'.")
        name = tokens[1]
        # Accept both 'to' and '=' as separator
        if tokens[2].lower() in ("to", "="):
            value_tokens = tokens[3:]
        else:
            self.err("expected 'set <name> to <value>' or 'set <name> = <value>'.")
            return
        value = " ".join(value_tokens)
        # Handle object instantiation: set X to/= new ClassName [with args]
        if value_tokens[0].lower() == "new" and len(value_tokens) >= 2:
            class_name = value_tokens[1]
            lower_vt = [t.lower() for t in value_tokens]
            if "with" in lower_vt:
                wi = lower_vt.index("with")
                args = ", ".join(_split_args(" ".join(value_tokens[wi+1:])))
            else:
                args = ""
            self.emit(f"{name} = new {class_name}({args});")
            return
        self.emit(f"{name} = {value};")

    # ================================================================
    #  I/O
    # ================================================================

    def _cmd_show(self, tokens: List[str]):
        if len(tokens) < 2:
            self.err("'show' needs something to print.")
        expr = fix_show_concatenation(tokens[1:])
        self.emit(f"std::cout << {expr} << std::endl;")

    def _cmd_ask(self, tokens: List[str]):
        if len(tokens) < 3 or tokens[1].lower() != "for":
            self.err("expected 'ask for <variable>'.")
        self.emit(f"std::cin >> {tokens[2]};")

    # ================================================================
    #  CONTROL FLOW
    # ================================================================

    def _cmd_repeat(self, tokens: List[str]):
        if len(tokens) < 2:
            self.err("expected 'repeat <count>'.")
        count = tokens[1]
        var = f"__i{self._loop_counter}"; self._loop_counter += 1
        indent = self._indent()
        self.emit_raw(indent + f"for (int {var} = 0; {var} < {count}; {var}++) {{")
        self._push(Frame(kind="repeat", opener_indent=indent))

    def _cmd_for(self, tokens: List[str]):
        lower = [t.lower() for t in tokens]
        if len(tokens) < 5 or lower[1] != "each" or lower[3] != "in":
            self.err("expected 'for each <item> in <list>'.")
        item, container = tokens[2], tokens[4]
        indent = self._indent()
        self.emit_raw(indent + f"for (auto& {item} : {container}) {{")
        self._push(Frame(kind="foreach", opener_indent=indent))

    def _cmd_do(self, tokens: List[str]):
        indent = self._indent()
        self.emit_raw(indent + "do {")
        self._push(Frame(kind="do", opener_indent=indent))

    def _cmd_if(self, tokens: List[str]):
        condition = self._translate_condition(tokens[1:])
        indent = self._indent()
        self.emit_raw(indent + f"if ({condition}) {{")
        self._push(Frame(kind="if", opener_indent=indent))

    def _cmd_while(self, tokens: List[str]):
        condition = self._translate_condition(tokens[1:])
        indent = self._indent()
        self.emit_raw(indent + f"while ({condition}) {{")
        self._push(Frame(kind="while", opener_indent=indent))

    def _cmd_otherwise(self, tokens: List[str]):
        if not self.stack or self.stack[-1].kind != "if":
            self.err("'otherwise' has no matching 'if' block.")
        old_frame = self.stack.pop()
        target = self._current_target()
        if len(tokens) > 1 and tokens[1].lower() == "if":
            cond = self._translate_condition(tokens[2:])
            target.append(MappedLine(
                old_frame.opener_indent + f"}} else if ({cond}) {{", self.line_no))
        else:
            target.append(MappedLine(
                old_frame.opener_indent + "} else {", self.line_no))
        self._push(Frame(kind="if", opener_indent=old_frame.opener_indent))

    def _translate_condition(self, tokens: List[str]) -> str:
        """Convert English condition phrases to C++ operators."""
        condition = " ".join(tokens)
        # Order matters: longest phrases first to avoid partial matches.
        for phrase, op in [
            ("is greater than or equal to", ">="),
            ("is less than or equal to",    "<="),
            ("is greater than",             ">"),
            ("is less than",                "<"),
            ("is not equal to",             "!="),
            ("is equal to",                 "=="),
            (" is not ",                    " != "),
            (" is ",                        " == "),
            (" and ",                       " && "),
            (" or ",                        " || "),
        ]:
            condition = condition.replace(phrase, op)
        return condition

    def _cmd_break(self, tokens):    self.emit("break;")
    def _cmd_stop(self, tokens):     self.emit("break;")
    def _cmd_continue(self, tokens): self.emit("continue;")
    def _cmd_skip(self, tokens):     self.emit("continue;")

    # ================================================================
    #  OOP  (FIX: class body buffer model)
    # ================================================================

    def _cmd_blueprint(self, tokens: List[str]):
        if len(tokens) < 2:
            self.err("expected 'blueprint <ClassName>'.")
        name = tokens[1]
        parent = None
        if len(tokens) >= 4 and tokens[2].lower() == "extends":
            parent = tokens[3]
        self.class_bodies[name] = [MappedLine("  public:", 0)]
        self.class_headers[name] = (name, parent, self.line_no)
        self._push(Frame(kind="class", class_name=name))

    def _cmd_public(self, tokens):
        self._current_target().append(MappedLine("  public:", self.line_no))
    def _cmd_private(self, tokens):
        self._current_target().append(MappedLine("  private:", self.line_no))
    def _cmd_protected(self, tokens):
        self._current_target().append(MappedLine("  protected:", self.line_no))

    def _cmd_setup(self, tokens: List[str]):
        """Constructor: 'setup [with <type> <name>, ...]'."""
        cls = self._current_class()
        if cls is None:
            self.err("'setup' must be inside a 'blueprint' block.")
        params: List[Tuple[str, str]] = []
        if len(tokens) > 1 and tokens[1].lower() == "with":
            params = _parse_typed_params(" ".join(tokens[2:]))
        param_str = ", ".join(f"{t} {n}" for t, n in params)
        indent = self._indent()
        # If this class extends a parent, forward all params via initializer list
        _, parent, _ = self.class_headers.get(cls, (cls, None, 0))
        if parent and params:
            arg_fwd = ", ".join(n for _, n in params)
            self.emit_raw(indent + f"{cls}({param_str}) : {parent}({arg_fwd}) {{")
        else:
            self.emit_raw(indent + f"{cls}({param_str}) {{")
        self._push(Frame(kind="ctor", opener_indent=indent))

    def _cmd_cleanup(self, tokens: List[str]):
        """Destructor: 'cleanup'."""
        cls = self._current_class()
        if cls is None:
            self.err("'cleanup' must be inside a 'blueprint' block.")
        indent = self._indent()
        self.emit_raw(indent + f"~{cls}() {{")
        self._push(Frame(kind="dtor", opener_indent=indent))

    # ================================================================
    #  FUNCTIONS / ACTIONS
    # ================================================================

    def _cmd_action(self, tokens: List[str]):
        self._open_action(tokens, return_type="void")

    def _open_action(self, tokens: List[str], return_type: str):
        """
        Parse action name and parameters from either syntax:
          action foo(number x, text y)     <- parenthetical
          action foo with number x, text y <- keyword
          action foo                       <- no params
        """
        lower = [t.lower() for t in tokens]
        action_idx = lower.index("action") if "action" in lower else 0
        if action_idx + 1 >= len(tokens):
            self.err("expected 'action <name> [with <params>]'.")

        rest = " ".join(tokens[action_idx + 1:])
        params: List[Tuple[str, str]] = []

        if "(" in rest and ")" in rest:
            name = rest[:rest.index("(")]
            pstr = rest[rest.index("(") + 1:rest.rindex(")")]
            if pstr.strip():
                params = _parse_typed_params(pstr)
        elif "with" in lower[action_idx + 1:]:
            name = tokens[action_idx + 1]
            wi = lower.index("with", action_idx + 1)
            params = _parse_typed_params(" ".join(tokens[wi + 1:]))
        else:
            name = tokens[action_idx + 1]

        name = re.sub(r'[^a-zA-Z0-9_.]', '', name)
        cpp_params = ", ".join(f"{t} {n}" for t, n in params)

        in_class = self._current_class() is not None
        opener_indent = self._indent() if in_class else ""

        # Push FIRST so _current_target routes correctly
        self._push(Frame(kind="function", opener_indent=opener_indent))
        self._current_target().append(MappedLine(
            opener_indent + f"{return_type} {name}({cpp_params}) {{", self.line_no
        ))

    def _cmd_give(self, tokens: List[str]):
        if len(tokens) < 2 or tokens[1].lower() != "back":
            self.err("expected 'give back [value]'.")
        value = " ".join(tokens[2:])
        self.emit(f"return {value};" if value else "return;")

    def _cmd_run(self, tokens: List[str]):
        if len(tokens) < 2:
            self.err("'run' needs something to call.")
        lower = [t.lower() for t in tokens]
        if "with" in lower:
            wi = lower.index("with")
            target = " ".join(tokens[1:wi])
            args = ", ".join(_split_args(" ".join(tokens[wi + 1:])))
            self.emit(f"{target}({args});")
        else:
            target = " ".join(tokens[1:])
            self.emit(f"{target};" if target.endswith(")") else f"{target}();")

    # ================================================================
    #  FINISH  — closes all block types
    # ================================================================

    def _cmd_finish(self, tokens: List[str]):
        lower = [t.lower() for t in tokens]

        # ---- finish blueprint ----
        if len(lower) > 1 and lower[1] == "blueprint":
            if not self.stack or self.stack[-1].kind != "class":
                self.err("'finish blueprint' but no class is open.")
            class_name = self.stack[-1].class_name
            self._pop("class")
            self._flush_class(class_name)
            return

        # ---- finish until <condition>  (do-while) ----
        if len(lower) > 1 and lower[1] == "until":
            target = self._current_target()
            frame = self._pop("do")
            cond = self._translate_condition(tokens[2:])
            target.append(MappedLine(
                frame.opener_indent + f"}} while ({cond});", self.line_no))
            return

        # ---- generic finish ----
        if not self.stack:
            self.err("'finish' with no open block to close.")
        frame = self.stack[-1]
        if frame.kind == "do":
            self.err("a 'do' block must be closed with 'finish until <condition>'.")
        if frame.kind == "class":
            self.err("a 'blueprint' must be closed with 'finish blueprint'.")

        target = self._current_target()
        self._pop()
        target.append(MappedLine(frame.opener_indent + "}", self.line_no))

    def _flush_class(self, name: str):
        """Emit a completed class as a self-contained unit to global_lines."""
        class_name, parent, bp_line = self.class_headers[name]
        header = f"class {class_name} : public {parent} {{" if parent else f"class {class_name} {{"
        self.global_lines.append(MappedLine(header, bp_line))
        self.global_lines.extend(self.class_bodies[name])
        self.global_lines.append(MappedLine("};", self.line_no))
        self.global_lines.append(MappedLine("", 0))


# ---- Register typed-action handlers (number action, text action, etc.) ----

def _typed_leading_word_handler(cpp_type: str):
    def handler(self, tokens):
        if len(tokens) > 1 and tokens[1].lower() == "action":
            self._open_action([tokens[1]] + tokens[2:], return_type=cpp_type)
        else:
            self.err(f"'{tokens[0]}' on its own is not a command -- "
                     f"did you mean 'create {tokens[0]} ...' or '{tokens[0]} action ...'?")
    return handler

for _kw, _cpp in TYPE_MAP.items():
    setattr(Translator, f"_cmd_{_kw}", _typed_leading_word_handler(_cpp))


# =====================================================================
# PHASE 4: ASSEMBLER  (with Source Map)
#
# Stitches global_lines and main_lines into a complete C++ translation
# unit.  Builds the Source Map: Dict[cpp_line_no, eng_line_no] which
# the ErrorInterceptor uses to trace errors back to .eng source.
# =====================================================================

class Assembler:
    def __init__(self, global_lines: List[MappedLine],
                 main_lines: List[MappedLine],
                 includes: Set[str],
                 source_raw: Dict[int, str]):
        self.global_lines = global_lines
        self.main_lines   = main_lines
        self.includes     = includes
        self.source_raw   = source_raw        # eng_line -> raw text

    def assemble(self) -> Tuple[str, Dict[int, int], Dict[int, str]]:
        """
        Returns:
            cpp_source  - the complete C++ source string
            source_map  - {cpp_line_no: eng_line_no}  (1-indexed)
            source_raw  - {eng_line_no: raw .eng text}
        """
        parts: List[str] = []
        source_map: Dict[int, int] = {}
        cpp_line = 1

        for inc in sorted(self.includes):
            parts.append(f"#include {inc}"); cpp_line += 1
        parts.append(""); cpp_line += 1

        for ml in self.global_lines:
            parts.append(ml.code)
            if ml.eng_line > 0:
                source_map[cpp_line] = ml.eng_line
            cpp_line += 1
        if self.global_lines:
            parts.append(""); cpp_line += 1

        parts.append("int main() {"); cpp_line += 1
        for ml in self.main_lines:
            parts.append(ml.code)
            if ml.eng_line > 0:
                source_map[cpp_line] = ml.eng_line
            cpp_line += 1
        parts.append("    return 0;"); cpp_line += 1
        parts.append("}"); parts.append("")

        return "\n".join(parts), source_map, self.source_raw


# =====================================================================
# PHASE 5: ERROR INTERCEPTOR
#
# Parses raw compiler stderr (GCC / Clang format), maps C++ line numbers
# back to .eng source lines via the Source Map, matches against known
# error patterns, and produces a friendly, jargon-free error report.
#
# If the standard regex match fails, optionally invokes the AI Error
# Explainer for a tutor-style explanation.
# =====================================================================

# (regex, plain-English hint, plain-English suggestion)
_COMPILER_HINTS: List[Tuple[re.Pattern, str, str]] = [
    (re.compile(r"was not declared in this scope"),
     "A variable or function was used before it was created.",
     "Add a 'create' statement for this name above the line that uses it."),

    (re.compile(r"no match for 'operator<<'"),
     "You tried to 'show' a value whose type cannot be printed directly.",
     "Make sure it is a number, decimal, text, flag, or letter."),

    (re.compile(r"no viable overloaded '='"),
     "A 'set' assignment failed because the types don't match.",
     "Check that both sides of 'set ... to ...' are the same type."),

    (re.compile(r"expected ';' before"),
     "A statement has a syntax error.",
     "Check the 'set' or 'create' statement on this line for typos."),

    (re.compile(r"use of undeclared identifier"),
     "A name was used that hasn't been defined.",
     "Add a 'create' statement or check for a typo in the name."),

    (re.compile(r"too few arguments"),
     "A function was called with fewer arguments than it expects.",
     "Check the 'run ... with ...' statement and add the missing values."),

    (re.compile(r"too many arguments"),
     "A function was called with more arguments than it expects.",
     "Check the 'run ... with ...' statement for extra values."),

    (re.compile(r"undefined reference to `main'"),
     "No main block was generated.",
     "Make sure your .eng file has at least one top-level statement."),

    (re.compile(r"control reaches end of non-void function"),
     "A typed 'action' is missing a 'give back' on some code paths.",
     "Add 'give back <value>' at the end of the action block."),

    (re.compile(r"redefinition of"),
     "A name was defined more than once.",
     "Make sure each 'create' / 'blueprint' / 'action' uses a unique name."),

    (re.compile(r"no matching function for call"),
     "A function or constructor was called with wrong argument types.",
     "Check the types of the values you are passing with 'run' or 'create'."),

    (re.compile(r"cannot convert"),
     "A type mismatch occurred.",
     "You may be passing a text value where a number is expected, or vice versa."),
]

# Regex to parse GCC/Clang error format: file.cpp:LINE:COL: severity: message
_ERROR_LINE_RE = re.compile(r'([^:]+):(\d+):(\d+):\s*(error|warning|note):\s*(.*)')


class ErrorInterceptor:
    """
    Wraps raw compiler stderr and enriches it with source-mapped,
    beginner-friendly error messages.
    """
    def __init__(self, stderr: str, source_path: str, cpp_path: str,
                 source_map: Dict[int, int],
                 eng_lines: Dict[int, str],
                 ai_explainer: Optional['AIErrorExplainer'] = None,
                 cpp_source: str = ""):
        self.stderr      = stderr
        self.source_path = source_path
        self.cpp_path    = cpp_path
        self.source_map  = source_map
        self.eng_lines   = eng_lines
        self.ai_explainer = ai_explainer
        self.cpp_source  = cpp_source

    def format(self) -> str:
        if not self.stderr.strip():
            return ""

        sep = "-" * 60
        output: List[str] = [f"\n{sep}", "[X] BUILD FAILED", sep, ""]

        unmatched_errors: List[str] = []
        seen_eng_lines: set = set()

        for raw_line in self.stderr.splitlines():
            m = _ERROR_LINE_RE.match(raw_line)
            if not m:
                continue
            cpp_line_no = int(m.group(2))
            severity    = m.group(4)
            message     = m.group(5)

            if severity == "note":
                continue

            eng_line = self.source_map.get(cpp_line_no)
            if eng_line and eng_line in seen_eng_lines:
                continue   # one report per .eng line is enough
            if eng_line:
                seen_eng_lines.add(eng_line)

            # Try regex hint match
            hint_text, suggestion = None, None
            for pattern, hint, sug in _COMPILER_HINTS:
                if pattern.search(message):
                    hint_text, suggestion = hint, sug
                    break

            if eng_line:
                eng_text = self.eng_lines.get(eng_line, "<unknown>")
                output.append(f"  [>] Line {eng_line} of {os.path.basename(self.source_path)}")
                output.append(f"     Your code:    {eng_text}")
            else:
                output.append(f"  [>] (generated C++ line {cpp_line_no})")

            if hint_text:
                output.append(f"     Problem:      {hint_text}")
                output.append(f"     Suggestion:   {suggestion}")
            else:
                output.append(f"     Raw error:    {message}")
                unmatched_errors.append(message)
            output.append("")

        if not seen_eng_lines and not unmatched_errors:
            output.append("  Could not map errors to your .eng source.")
            output.append(f"  Raw output:\n{self.stderr}")

        output.append(sep)

        # AI fallback for unmatched errors
        if unmatched_errors and self.ai_explainer:
            ai_result = self._try_ai_explain(unmatched_errors)
            if ai_result:
                output.extend(["", f"{sep}", "[AI] AI TUTOR SAYS:", sep, "",
                               ai_result, "", sep])

        return "\n".join(output)

    def _try_ai_explain(self, errors: List[str]) -> Optional[str]:
        eng_snippet = "\n".join(
            f"  {ln}: {self.eng_lines[ln]}"
            for ln in sorted(self.eng_lines.keys())
        )
        return self.ai_explainer.explain(
            eng_code=eng_snippet,
            cpp_error="\n".join(errors),
            cpp_snippet=self.cpp_source[:2000],
        )

    @staticmethod
    def format_runtime_error(returncode: int, stderr_text: str,
                             ai_explainer: Optional['AIErrorExplainer'] = None,
                             eng_source: str = "",
                             cpp_source: str = "") -> str:
        """Format a runtime crash (segfault, abort, etc.) in friendly terms."""
        sep = "-" * 60
        lines = [f"\n{sep}", "[!] RUNTIME CRASH", sep, ""]

        stderr_lower = stderr_text.lower()
        if returncode in (-11, 139, 3221225477) or "segmentation fault" in stderr_lower:
            lines.append("  Your program crashed with a Segmentation Fault (memory error).")
            lines.append("")
            lines.append("  This usually means your code tried to access memory that")
            lines.append("  doesn't exist. Common causes:")
            lines.append("    - Using a pointer that was set to 'empty' (null)")
            lines.append("    - Going past the end of a list")
            lines.append("    - A recursive action calling itself too many times")
        elif returncode in (-6, 134) or "abort" in stderr_lower:
            lines.append("  Your program was forcefully stopped (aborted).")
            lines.append("  This can happen from out-of-bounds list access or memory issues.")
        else:
            lines.append(f"  Your program exited with error code {returncode}.")
            if stderr_text.strip():
                lines.append(f"  Details: {stderr_text.strip()[:500]}")

        lines.extend(["", sep])

        if ai_explainer and eng_source:
            result = ai_explainer.explain(
                eng_code=eng_source, cpp_error=stderr_text or f"exit code {returncode}",
                cpp_snippet=cpp_source[:2000])
            if result:
                lines.extend(["", sep, "[AI] AI TUTOR SAYS:", sep, "", result, "", sep])

        return "\n".join(lines)


# =====================================================================
# PHASE 5b: AI ERROR EXPLAINER  (Google Gemini)
#
# Optional fallback when regex-based error matching fails or a runtime
# crash occurs.  Sends the user's .eng code + C++ error context to
# Gemini and returns a friendly, tutor-style explanation.
#
# Setup:
#   1. Create a file called  .env  next to your .eng source.
#   2. Add the line:  Gemini_key = YOUR_API_KEY_HERE
#   3. Pass  --ai-help  on the command line.
#
# The explainer uses urllib.request (stdlib) — no pip install needed.
# =====================================================================

class AIErrorExplainer:
    """Calls Google Gemini to explain errors in plain English."""

    API_URL = ("https://generativelanguage.googleapis.com/v1beta/"
               "models/gemini-2.0-flash:generateContent")

    def __init__(self, api_key: str):
        self.api_key = api_key

    def explain(self, eng_code: str, cpp_error: str,
                cpp_snippet: str = "") -> Optional[str]:
        """
        Send the error context to Gemini and return a plain-English
        explanation, or None if the call fails.
        """
        prompt = (
            "You are a warm, encouraging coding tutor helping a complete "
            "beginner who is learning programming through a \"Simple English\" "
            "syntax called .eng.  They wrote code that produced an error.\n\n"
            "## Their Simple English code:\n```\n"
            f"{eng_code}\n```\n\n"
            "## The error message:\n```\n"
            f"{cpp_error}\n```\n\n"
        )
        if cpp_snippet:
            prompt += (
                "## Generated C++ (for your reference only — do NOT "
                "mention C++ to the student):\n```cpp\n"
                f"{cpp_snippet}\n```\n\n"
            )
        prompt += (
            "## Your task:\n"
            "1. Explain what went wrong using simple, non-technical language.\n"
            "2. Tell them exactly which line is the problem.\n"
            "3. Give them a corrected version of their .eng code.\n"
            "4. Be warm and encouraging — never make them feel bad.\n"
            "5. Do NOT mention C++, compilers, or technical jargon.\n"
        )

        body = json.dumps({
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.3, "maxOutputTokens": 1024},
        }).encode("utf-8")

        req = urllib.request.Request(
            f"{self.API_URL}?key={self.api_key}",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                result = json.loads(resp.read().decode("utf-8"))
                return result["candidates"][0]["content"]["parts"][0]["text"]
        except Exception as e:
            return f"(AI tutor unavailable: {e})"


def _load_gemini_key(env_dir: str) -> Optional[str]:
    """Read Gemini_key from a .env file (case-insensitive key match)."""
    env_path = os.path.join(env_dir, ".env")
    if not os.path.exists(env_path):
        return None
    with open(env_path, "r") as f:
        for line in f:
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


# =====================================================================
# PHASE 6: RUNNER
# Orchestrates the full pipeline:
#   1. Lex   2. Validate   3. Translate   4. Assemble
#   5. Compile (g++ / clang++)
#   6. Run the binary (optional)
#   7. Intercept and enrich any errors
# =====================================================================

class Runner:
    def __init__(
        self,
        source_path: str,
        output_dir: str = ".",
        run_after_compile: bool = True,
        compiler: Optional[str] = None,
        extra_flags: Optional[List[str]] = None,
        ai_help: bool = False,
    ):
        self.source_path     = source_path
        self.output_dir      = output_dir
        self.run_after_compile = run_after_compile
        self.extra_flags     = extra_flags or []
        self.ai_help         = ai_help

        if compiler:
            self.compiler = compiler
        elif shutil.which("g++"):
            self.compiler = "g++"
        elif shutil.which("clang++"):
            self.compiler = "clang++"
        else:
            self.compiler = "g++"

        # --- AI explainer (optional) ---
        self.ai_explainer: Optional[AIErrorExplainer] = None
        if self.ai_help:
            key = _load_gemini_key(os.path.dirname(os.path.abspath(source_path)))
            if key:
                self.ai_explainer = AIErrorExplainer(key)
            else:
                print("[EngToCpp] Warning: --ai-help requested but no Gemini_key "
                      "found in .env file.  AI tutor disabled.")

    @property
    def _stem(self) -> str:
        return os.path.splitext(os.path.basename(self.source_path))[0]

    @property
    def cpp_path(self) -> str:
        return os.path.join(self.output_dir, f"{self._stem}.cpp")

    @property
    def binary_path(self) -> str:
        ext = ".exe" if platform.system() == "Windows" else ""
        return os.path.join(self.output_dir, f"{self._stem}{ext}")

    def run(self) -> int:
        print(f"[EngToCpp] Compiling '{self.source_path}' ...")

        # --- Phase 1: Lex ---
        try:
            source_lines = run_lexer(self.source_path)
        except EngSyntaxError as e:
            print(f"\n[Lexer Error]\n{e}"); return 1

        if not source_lines:
            print("[EngToCpp] Warning: source file is empty or comments-only.")
            return 0

        # --- Phase 2: Validate ---
        try:
            Validator().validate(source_lines)
        except EngSyntaxError as e:
            print(f"\n[Validator Error]\n{e}"); return 1

        # --- Phase 3: Translate ---
        try:
            translator = Translator()
            global_lines, main_lines, includes, source_raw = \
                translator.translate(source_lines)
        except EngSyntaxError as e:
            print(f"\n[Translator Error]\n{e}"); return 1

        # --- Phase 4: Assemble ---
        assembler = Assembler(global_lines, main_lines, includes, source_raw)
        cpp_source, source_map, eng_lines = assembler.assemble()

        os.makedirs(self.output_dir, exist_ok=True)
        with open(self.cpp_path, "w") as f:
            f.write(cpp_source)
        print(f"[EngToCpp] Generated C++: {self.cpp_path}")

        # --- Phase 5: Compile ---
        compile_cmd = [
            self.compiler, "-std=c++17", "-Wall", "-Wextra",
            "-o", self.binary_path, self.cpp_path,
        ] + self.extra_flags

        try:
            result = subprocess.run(compile_cmd, capture_output=True, text=True)
        except FileNotFoundError:
            print(f"\n[EngToCpp] Could not find compiler '{self.compiler}'.\n"
                  f"Please install g++ or clang++ and make sure it is on your PATH.")
            return 1

        if result.returncode != 0:
            interceptor = ErrorInterceptor(
                result.stderr, self.source_path, self.cpp_path,
                source_map, eng_lines,
                ai_explainer=self.ai_explainer,
                cpp_source=cpp_source,
            )
            print(interceptor.format())
            return result.returncode

        print(f"[EngToCpp] Compiled successfully: {self.binary_path}")

        # --- Phase 6: Run ---
        if self.run_after_compile:
            sep = "-" * 60
            print(f"[EngToCpp] Running '{self.binary_path}' ...\n{sep}")
            try:
                run_result = subprocess.run(
                    [self.binary_path],
                    capture_output=True, text=True, timeout=30,
                )
                if run_result.stdout:
                    print(run_result.stdout, end="")
                print(sep)

                if run_result.returncode != 0:
                    eng_snippet = "\n".join(
                        f"  {ln}: {eng_lines[ln]}" for ln in sorted(eng_lines.keys())
                    )
                    print(ErrorInterceptor.format_runtime_error(
                        run_result.returncode,
                        run_result.stderr,
                        ai_explainer=self.ai_explainer,
                        eng_source=eng_snippet,
                        cpp_source=cpp_source,
                    ))
                    return run_result.returncode

                print(f"[EngToCpp] Program exited with code 0.")
            except subprocess.TimeoutExpired:
                print(f"{sep}\n[EngToCpp] Program timed out after 30s (infinite loop?).")
                return 1
            return 0

        return 0


# =====================================================================
# CLI ENTRY POINT
# Usage:
#   python transpiler.py <source.eng>
#   python transpiler.py <source.eng> --no-run --emit-only
#   python transpiler.py <source.eng> --ai-help
# =====================================================================

def main():
    parser = argparse.ArgumentParser(
        prog="eng_to_cpp",
        description="EngToCpp - transpile plain-English .eng source to C++ and run it.",
    )
    parser.add_argument("source", help="Path to the .eng source file.")
    parser.add_argument("--out", "-o", default=".", metavar="DIR",
                        help="Directory for generated files (default: cwd).")
    parser.add_argument("--no-run", action="store_true",
                        help="Compile but do not execute the binary.")
    parser.add_argument("--compiler", default=None, metavar="CMD",
                        help="C++ compiler (e.g. g++, clang++). Auto-detected if omitted.")
    parser.add_argument("--emit-only", action="store_true",
                        help="Print generated C++ to stdout; do not compile or run.")
    parser.add_argument("--ai-help", action="store_true",
                        help="Enable Gemini AI error explanations (needs Gemini_key in .env).")
    parser.add_argument("--verbose", action="store_true",
                        help="Show the source map alongside generated C++.")
    parser.add_argument("--flag", action="append", dest="flags", default=[],
                        metavar="FLAG",
                        help="Extra compiler flag (repeatable, e.g. --flag -O2).")

    args = parser.parse_args()

    if args.emit_only:
        try:
            source_lines = run_lexer(args.source)
            Validator().validate(source_lines)
            translator = Translator()
            gl, ml, inc, sr = translator.translate(source_lines)
            asm = Assembler(gl, ml, inc, sr)
            cpp_src, smap, _ = asm.assemble()

            if args.verbose:
                for i, line in enumerate(cpp_src.splitlines(), 1):
                    eng = smap.get(i)
                    marker = f"  <- eng:{eng}" if eng else ""
                    print(f"{i:4d} | {line}{marker}")
            else:
                print(cpp_src)
        except EngSyntaxError as e:
            print(f"Error: {e}", file=sys.stderr)
            raise SystemExit(1)
        return

    runner = Runner(
        source_path=args.source,
        output_dir=args.out,
        run_after_compile=not args.no_run,
        compiler=args.compiler,
        extra_flags=args.flags,
        ai_help=args.ai_help,
    )
    raise SystemExit(runner.run())


if __name__ == "__main__":
    main()
