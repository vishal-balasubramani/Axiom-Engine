"""
EngToCpp Core Transpiler Engine - v6 ("Zero-Cost Diagnostics Build")
Project Architect: Vishal C B
Extended by: AI Compiler Architect
"""

import os
import re
import sys
import shlex
import shutil
import difflib
import platform
import subprocess
import argparse
from dataclasses import dataclass, field
from typing import List, Dict, Tuple, Optional, Set


# =====================================================================
# DATA STRUCTURES
# =====================================================================

@dataclass
class SourceLine:
    number: int
    tokens: List[str]
    raw: str


@dataclass
class MappedLine:
    code: str
    eng_line: int = 0


class EngSyntaxError(Exception):
    pass


# =====================================================================
# PHASE 1: LEXER  (now with 'import "other.eng"' support)
# =====================================================================

def run_lexer(file_path: str, _visited: Optional[Set[str]] = None,
              _depth: int = 0) -> List[SourceLine]:
    if _visited is None:
        _visited = set()
    if not os.path.exists(file_path):
        raise EngSyntaxError(f"Could not find source file '{file_path}'.")

    abs_path = os.path.abspath(file_path)
    if abs_path in _visited:
        raise EngSyntaxError(f"Circular import detected involving '{file_path}'.")
    visited = _visited | {abs_path}
    base_dir = os.path.dirname(abs_path)

    lines: List[SourceLine] = []
    with open(file_path, "r") as f:
        for i, raw in enumerate(f, start=1):
            clean = raw.strip()
            if not clean or clean.startswith("#"):
                continue

            if clean.lower().startswith("import "):
                try:
                    parts = shlex.split(clean, posix=True)
                except ValueError as e:
                    raise EngSyntaxError(f"Line {i}: bad import statement ({e}).")
                if len(parts) < 2:
                    raise EngSyntaxError(
                        f"Line {i}: expected 'import \"file.eng\"'.")
                import_path = os.path.join(base_dir, parts[1])
                imported = run_lexer(import_path, visited, _depth + 1)
                offset = (_depth + 1) * 1_000_000 + i * 1000
                for sl in imported:
                    lines.append(SourceLine(number=sl.number + offset,
                                             tokens=sl.tokens, raw=sl.raw))
                continue

            try:
                tokens = shlex.split(clean, posix=False)
            except ValueError as e:
                raise EngSyntaxError(
                    f"Line {i}: this line has a quoting problem ({e}).\n"
                    f"          -> {clean}"
                )
            tokens = [
                t[:-1] if t.endswith(":") and not t.startswith('"') and not t.startswith("'") else t
                for t in tokens
            ]
            tokens = [t for t in tokens if t]
            if tokens:
                lines.append(SourceLine(number=i, tokens=tokens, raw=clean))
    return lines


# =====================================================================
# SHARED VOCABULARY
# =====================================================================

TYPE_MAP: Dict[str, str] = {
    "number":  "int",
    "int":     "int",
    "integer": "int",
    "short":   "short",
    "long":    "long long",
    "decimal": "double",
    "double":  "double",
    "float":   "float",
    "text":    "std::string",
    "string":  "std::string",
    "flag":    "bool",
    "boolean": "bool",
    "bool":    "bool",
    "letter":  "char",
    "char":    "char",
}

BLOCK_OPENERS = {
    "blueprint", "if", "while", "repeat", "for", "do",
    "setup", "cleanup", "action", "check", "attempt", "virtual",
}

KNOWN_COMMANDS = {
    "create", "push", "pop", "peek", "add", "remove", "connect",
    "link", "set", "show", "ask", "repeat", "if", "otherwise", "while",
    "for", "do", "break", "stop", "continue", "skip", "blueprint",
    "setup", "cleanup", "action", "give", "run", "finish",
    "public", "private", "protected", "insert",
    "destroy", "get", "sort", "search", "reverse", "check", "case",
    "default", "increase", "decrease", "attempt", "rescue", "raise",
    "enum", "static", "virtual", "abstract", "open", "close", "import",
    "raw", "write", "read",
    "space", "use", "start", "measure", "sum", "find", "next",
    "wait", "lock", "unlock",
}

_MATH_UNARY_FUNCS = {
    "square root of": "sqrt",
    "cube root of":   "cbrt",
    "absolute value of": "fabs",
    "sine of": "sin",
    "cosine of": "cos",
    "tangent of": "tan",
    "natural log of": "log",
    "log base 10 of": "log10",
    "floor of": "floor",
    "ceiling of": "ceil",
    "round of": "round",
}

_MATH_WORD_OPS = [
    (r'\bmodulo\b', '%'),
    (r'\bmod\b', '%'),
    (r'\bdivided by\b', '/'),
    (r'\bmultiplied by\b', '*'),
    (r'\btimes\b', '*'),
    (r'\bplus\b', '+'),
    (r'\bminus\b', '-'),
]

_POWER_RE = re.compile(
    r'([\w".\[\]]+(?:\s+[\w".\[\]]+)*?)\s+to the power of\s+([\w".\[\]]+(?:\s+[\w".\[\]]+)*)'
)


def translate_math_expr(expr: str) -> str:
    """Translate natural-language math phrases into C++ expressions."""
    if not expr:
        return expr

    expr = _POWER_RE.sub(lambda m: f"pow({m.group(1)}, {m.group(2)})", expr)

    changed = True
    while changed:
        changed = False
        for phrase, func in _MATH_UNARY_FUNCS.items():
            pattern = re.compile(rf'{phrase}\s+(-?[\w".\[\]\(\)]+)')
            new_expr, n = pattern.subn(lambda m: f"{func}({m.group(1)})", expr)
            if n:
                expr = new_expr
                changed = True

    for pattern, sym in _MATH_WORD_OPS:
        expr = re.sub(pattern, sym, expr)

    return expr


# ----- tiny helpers -----

def _strip_colon(s: str) -> str:
    return s[:-1] if s.endswith(":") else s


def _split_args(text: str) -> List[str]:
    text = text.strip()
    if not text:
        return []
    parts = [p.strip().rstrip(",") for p in text.split(",")]
    return [p for p in parts if p]


def _parse_typed_params(text: str) -> List[Tuple[str, str]]:
    """
    Parse 'number x, text y' -> [('int','x'), ('std::string','y')].
    A leading 'ref' marks the parameter as a C++ reference, e.g.
    'ref number x' -> ('int&', 'x'), so callees can mutate the caller's
    variable in place instead of only getting a copy.
    """
    params: List[Tuple[str, str]] = []
    for chunk in _split_args(text):
        words = chunk.split()
        if len(words) < 2:
            raise EngSyntaxError(
                f"Could not understand parameter '{chunk}'. "
                f"Expected '<type> <name>', e.g. 'number x'."
            )
        if words[0].lower() == "ref" and len(words) >= 3:
            type_word, name = words[1], words[-1]
            cpp_type = TYPE_MAP.get(type_word, type_word) + "&"
        else:
            type_word, name = words[0], words[-1]
            cpp_type = TYPE_MAP.get(type_word, type_word)
        params.append((cpp_type, name))
    return params


def fix_show_concatenation(expr_tokens: List[str]) -> List[str]:
    joined = " ".join(expr_tokens)
    segments: List[str] = []
    current: List[str] = []
    in_string = False

    def _flush_other(text: str, strip_leading: bool, strip_trailing: bool):
        text = text.strip()
        if strip_trailing and text.endswith("+"):
            text = text[:-1].strip()
        if strip_leading and text.startswith("+"):
            text = text[1:].strip()
        if text:
            segments.append(text)

    for ch in joined:
        if ch == '"':
            if not in_string:
                _flush_other("".join(current), strip_leading=True, strip_trailing=True)
                current = [ch]
                in_string = True
            else:
                current.append(ch)
                segments.append("".join(current))
                current = []
                in_string = False
        else:
            current.append(ch)

    if current:
        _flush_other("".join(current), strip_leading=True, strip_trailing=False)

    return segments if segments else ['""']


# =====================================================================
# HELPER C++ CODE TEMPLATES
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

ListNode* __list_remove(ListNode* head, int value) {
    ListNode dummy(0); dummy.next = head;
    ListNode* cur = &dummy;
    while (cur->next) {
        if (cur->next->data == value) {
            ListNode* tmp = cur->next;
            cur->next = tmp->next;
            delete tmp;
        } else {
            cur = cur->next;
        }
    }
    return dummy.next;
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

TreeNode* __bst_remove(TreeNode* root, int value) {
    if (!root) return nullptr;
    if (value < root->data) { root->left = __bst_remove(root->left, value); return root; }
    if (value > root->data) { root->right = __bst_remove(root->right, value); return root; }
    if (!root->left) { TreeNode* r = root->right; delete root; return r; }
    if (!root->right) { TreeNode* l = root->left; delete root; return l; }
    TreeNode* succ = root->right;
    while (succ->left) succ = succ->left;
    root->data = succ->data;
    root->right = __bst_remove(root->right, succ->data);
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
}

void __graph_remove_node(std::unordered_map<int, std::vector<int>>& g, int node) {
    g.erase(node);
    for (auto& kv : g) {
        auto& vec = kv.second;
        vec.erase(std::remove(vec.begin(), vec.end(), node), vec.end());
    }
}"""

RANDOM_HELPER = """\
int __eng_rand(int lo, int hi) {
    static std::mt19937 __eng_rng(std::random_device{}());
    std::uniform_int_distribution<int> __eng_dist(lo, hi);
    return __eng_dist(__eng_rng);
}"""


# =====================================================================
# PHASE 2: VALIDATOR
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
                len(tokens) > 1 and tokens[1].lower() == "action"
                and cmd not in ("virtual", "abstract")
            ):
                self.block_stack.append(("function", line.number))
            elif cmd == "virtual":
                self.block_stack.append(("function", line.number))
            elif cmd == "abstract":
                pass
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
            elif cmd == "check":
                lower_tok = [t.lower() for t in tokens]
                is_file_check = (
                    len(tokens) > 1 and lower_tok[1] == "if" and "file" in lower_tok
                    and "exists" in lower_tok and "into" in lower_tok
                )
                if not is_file_check:
                    self.block_stack.append(("switch", line.number))
            elif cmd == "attempt":
                self.block_stack.append(("attempt", line.number))
            elif cmd == "space":
                self.block_stack.append(("namespace", line.number))
            elif cmd == "rescue":
                if not self.block_stack or self.block_stack[-1][0] != "attempt":
                    raise EngSyntaxError(
                        f"Line {line.number}: 'rescue' has no matching 'attempt'.")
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
                elif sub == "check":
                    self._pop_frame("switch", line.number)
                elif sub == "attempt":
                    self._pop_frame("attempt", line.number)
                elif sub == "space":
                    self._pop_frame("namespace", line.number)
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
                    if top_kind in ("switch", "attempt", "namespace"):
                        close_word = {"switch": "check", "attempt": "attempt",
                                      "namespace": "space"}[top_kind]
                        raise EngSyntaxError(
                            f"Line {line.number}: a '{top_kind}' block must be closed "
                            f"with 'finish {close_word}'."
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
# =====================================================================

@dataclass
class Frame:
    kind: str
    class_name: Optional[str] = None
    opener_indent: str = ""
    in_case: bool = False
    catch_bound: bool = False


class Translator:
    def __init__(self):
        self.global_lines: List[MappedLine] = []
        self.main_lines:   List[MappedLine] = []
        self.class_bodies: Dict[str, List[MappedLine]] = {}
        self.class_headers: Dict[str, Tuple[str, List[str], int, Optional[str]]] = {}
        self.enum_lines: List[MappedLine] = []

        self.stack: List[Frame] = []
        self.line_no: int = 0
        self.current_raw: str = ""
        self.container_types: Dict[str, str] = {}
        self._loop_counter: int = 0
        # name -> number of params in that class's declared 'setup' (ctor).
        # A class with no recorded entry has no explicit 'setup' and therefore
        # only an implicit, zero-argument default constructor.
        self.class_ctor_arity: Dict[str, int] = {}

        self.need_linked_list: bool = False
        self.need_binary_tree: bool = False
        self.need_graph:       bool = False
        self.need_args:        bool = False
        self.need_iomanip:     bool = False
        self.need_random:      bool = False
        self.need_filesystem:  bool = False
        self.need_chrono:      bool = False
        self.need_thread:      bool = False
        self.need_numeric:     bool = False
        self.need_memory:      bool = False
        # Raw '#include's requested via 'use library ...', passed straight
        # through to the generated C++ (angle-bracket or quoted form).
        self.extra_includes: Set[str] = set()
        # Stack of global_lines insertion points for open 'space' (namespace)
        # blocks, so 'finish space' can wrap everything declared since the
        # matching 'space' opened in a 'namespace X { ... }' block.
        self._namespace_starts: List[int] = []

    def _current_target(self) -> List[MappedLine]:
        for f in self.stack:
            if f.kind == "class":
                return self.class_bodies[f.class_name]
        for f in self.stack:
            if f.kind in ("function", "ctor", "dtor"):
                return self.global_lines
        return self.main_lines

    def emit(self, code: str):
        self._current_target().append(MappedLine(self._indent() + code, self.line_no))

    def emit_raw(self, code: str):
        self._current_target().append(MappedLine(code, self.line_no))

    def _indent(self) -> str:
        depth = sum(1 for f in self.stack if f.kind in
                    ("class", "function", "ctor", "dtor",
                     "if", "while", "repeat", "foreach", "do",
                     "switch", "attempt"))
        if not any(f.kind in ("class", "function", "ctor", "dtor") for f in self.stack):
            depth += 1
        return "    " * depth

    def err(self, msg: str):
        raise EngSyntaxError(f"Line {self.line_no}: {msg}")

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

    def _inject_helpers(self):
        helpers: List[MappedLine] = []
        if self.enum_lines:
            helpers.extend(self.enum_lines)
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
        if self.need_random:
            for line in RANDOM_HELPER.split("\n"):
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
        if any(f"{fn}(" in src for fn in (
                "sqrt", "cbrt", "fabs", "sin", "cos", "tan", "log", "log10",
                "floor", "ceil", "round", "pow")):
            inc.add("<cmath>")
        if "std::sort(" in src or "std::find(" in src or "std::reverse(" in src or "std::remove(" in src:
            inc.add("<algorithm>")
        if "std::ifstream" in src or "std::ofstream" in src:
            inc.add("<fstream>")
        if "runtime_error" in src:
            inc.add("<stdexcept>")
        if self.need_iomanip or any(f"{fn}(" in src for fn in
                                     ("setprecision", "setw", "setfill")):
            inc.add("<iomanip>")
        if "std::set<" in src or "std::multiset<" in src:
            inc.add("<set>")
        if "std::map<" in src:
            inc.add("<map>")
        if "std::pair<" in src or "std::make_pair(" in src:
            inc.add("<utility>")
        if "std::tuple" in src or "std::make_tuple(" in src or "std::get<" in src:
            inc.add("<tuple>")
        if (self.need_numeric or "std::accumulate(" in src):
            inc.add("<numeric>")
        if (self.need_memory or "std::unique_ptr" in src or "std::shared_ptr" in src
                or "make_unique" in src or "make_shared" in src):
            inc.add("<memory>")
        if self.need_random or "__eng_rand" in src:
            inc.add("<random>")
        if self.need_filesystem or "std::filesystem" in src:
            inc.add("<filesystem>")
        if self.need_chrono or "std::chrono" in src:
            inc.add("<chrono>")
        if self.need_thread or "std::thread" in src:
            inc.add("<thread>")
        if self.need_thread or "std::mutex" in src or ".lock()" in src or ".unlock()" in src:
            inc.add("<mutex>")
        inc |= self.extra_includes
        return inc

    def translate(self, lines: List[SourceLine]) -> Tuple[
            List[MappedLine], List[MappedLine], Set[str], Dict[int, str], bool]:
        source_raw: Dict[int, str] = {l.number: l.raw for l in lines}
        for line in lines:
            self.line_no = line.number
            self.current_raw = line.raw
            self._dispatch(line.tokens)

        if self.stack:
            f = self.stack[-1]
            self.err(f"end of file with unclosed '{f.kind}' block.")

        self._inject_helpers()
        includes = self._compute_includes()
        return self.global_lines, self.main_lines, includes, source_raw, self.need_args

    def _dispatch(self, tokens: List[str]):
        command = tokens[0].lower()
        handler = getattr(self, f"_cmd_{command}", None)
        if handler is None:
            if len(tokens) > 1 and tokens[1].lower() == "action":
                self._open_action(tokens, return_type=tokens[0])
                return
            close = difflib.get_close_matches(command, KNOWN_COMMANDS, n=1)
            hint = f" Did you mean '{close[0]}'?" if close else ""
            self.err(f"unknown command '{command}'.{hint}")
        handler(tokens)

    # ================================================================
    #  CREATE
    # ================================================================

    def _cmd_create(self, tokens: List[str]):
        if len(tokens) < 2:
            self.err("'create' needs at least a type and a name.")
        kind = tokens[1].lower()

        if kind == "constant":
            if len(tokens) < 6:
                self.err("expected 'create constant <type> <name> is <value>'.")
            ctype = tokens[2].lower()
            cpp_type = TYPE_MAP.get(ctype, tokens[2])
            name = tokens[3]
            if tokens[4].lower() not in ("is", "="):
                self.err("expected 'create constant <type> <name> is <value>'.")
            value = translate_math_expr(" ".join(tokens[5:]))
            self.emit(f"const {cpp_type} {name} = {value};")
            return

        if kind in TYPE_MAP and len(tokens) >= 5 and tokens[3].lower() in ("is", "="):
            value = translate_math_expr(" ".join(tokens[4:]))
            self.emit(f"{TYPE_MAP[kind]} {tokens[2]} = {value};")
            return

        if kind in TYPE_MAP and len(tokens) == 3:
            self.emit(f"{TYPE_MAP[kind]} {tokens[2]}{{}};")
            return

        if kind in TYPE_MAP and len(tokens) >= 4 and tokens[2].lower() == "list":
            et = TYPE_MAP[kind]; name = tokens[3]
            self.container_types[name] = "list"
            if len(tokens) >= 6 and tokens[4].lower() in ("is", "="):
                elems = self._to_brace_init(" ".join(tokens[5:]))
                self.emit(f"std::vector<{et}> {name} = {elems};")
            else:
                self.emit(f"std::vector<{et}> {name};")
            return

        if kind == "list":
            name = tokens[2]; self.container_types[name] = "list"
            if len(tokens) >= 5 and tokens[3].lower() in ("is", "="):
                elems = self._to_brace_init(" ".join(tokens[4:]))
                self.emit(f"std::vector<int> {name} = {elems};")
            else:
                self.emit(f"std::vector<int> {name};")
            return

        if kind == "grid" or (kind in TYPE_MAP and len(tokens) > 2 and tokens[2].lower() == "grid"):
            if kind == "grid":
                et, name = "int", tokens[2]
            else:
                et, name = TYPE_MAP[kind], tokens[3]
            dim_tok = tokens[-1]
            dims = dim_tok.replace("[", " ").replace("]", " ").split()
            if len(dims) < 2:
                self.err(f"'create grid' needs at least [rows][cols], got '{dim_tok}'.")
            cpp_type = et
            init = f"{et}()"
            for d in reversed(dims):
                init = f"std::vector<{cpp_type}>({d}, {init})"
                cpp_type = f"std::vector<{cpp_type}>"
            self.emit(f"{cpp_type} {name} = {init};")
            return

        if kind == "pointer" and len(tokens) >= 4 and tokens[2].lower() == "map":
            name = tokens[3]; self.container_types[name] = "map"
            key_t, val_t = self._parse_map_types(tokens)
            self.emit(f"std::unordered_map<{key_t}, {val_t}*> {name};")
            return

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

        # Ordered set: 'create set <name>' or 'create <type> set <name>'.
        # Unlike a list, a set keeps elements unique and (for the built-in
        # std::set) sorted, which is why it gets its own container kind
        # instead of reusing the vector-backed 'list'.
        if kind == "set" or (
            kind in TYPE_MAP and len(tokens) > 2 and tokens[2].lower() == "set"
        ):
            if kind == "set":
                et, name = "int", tokens[2]
            else:
                et, name = TYPE_MAP[kind], tokens[3]
            self.container_types[name] = "set"
            self.emit(f"std::set<{et}> {name};")
            return

        # Ordered map: 'create ordered map <name> of <K> and <V>'. Kept
        # distinct from the unordered 'map' kind above since it compiles
        # to std::map, which iterates in key order and needs <map>.
        if kind == "ordered" and len(tokens) >= 4 and tokens[2].lower() == "map":
            name = tokens[3]
            self.container_types[name] = "ordered_map"
            key_t, val_t = self._parse_map_types(tokens)
            self.emit(f"std::map<{key_t}, {val_t}> {name};")
            return

        # 'create pair <name> is <a> and <b>' -> std::pair via make_pair,
        # letting a function bundle two values together without a
        # full 'blueprint' just to return/store a 2-tuple.
        if kind == "pair":
            if len(tokens) < 6 or tokens[3].lower() not in ("is", "="):
                self.err("expected 'create pair <name> is <a> and <b>'.")
            name = tokens[2]
            rest = " ".join(tokens[4:])
            lower_rest = rest.lower()
            if " and " not in lower_rest:
                self.err("expected 'create pair <name> is <a> and <b>'.")
            idx = lower_rest.index(" and ")
            a = translate_math_expr(rest[:idx].strip())
            b = translate_math_expr(rest[idx + 5:].strip())
            self.container_types[name] = "pair"
            self.emit(f"auto {name} = std::make_pair({a}, {b});")
            return

        # 'create tuple <name> is <a>, <b>, <c>, ...' -> std::tuple via
        # make_tuple. Access individual elements with 'get element N of
        # <name> into <var>'.
        if kind == "tuple":
            if len(tokens) < 5 or tokens[3].lower() not in ("is", "="):
                self.err("expected 'create tuple <name> is <a>, <b>, ...'.")
            name = tokens[2]
            values = _split_args(" ".join(tokens[4:]))
            if len(values) < 2:
                self.err("'create tuple' needs at least two comma-separated values.")
            values = [translate_math_expr(v) for v in values]
            self.container_types[name] = "tuple"
            self.emit(f"auto {name} = std::make_tuple({', '.join(values)});")
            return

        # 'create auto <name> is <expr>' lets modern type deduction pick
        # the type, instead of always spelling one out.
        if kind == "auto":
            if len(tokens) < 5 or tokens[3].lower() not in ("is", "="):
                self.err("expected 'create auto <name> is <value>'.")
            name = tokens[2]
            value = translate_math_expr(" ".join(tokens[4:]))
            self.emit(f"auto {name} = {value};")
            return

        # Smart pointers: 'create unique <ClassName> <name> [with <args>]'
        # and 'create shared <ClassName> <name> [with <args>]' replace the
        # raw new/delete pattern ('set X to new Y' / 'destroy X') with
        # automatic, leak-free ownership.
        if kind in ("unique", "shared"):
            if len(tokens) < 4:
                self.err(f"expected 'create {kind} <ClassName> <name> [with <args>]'.")
            class_type, name = tokens[2], tokens[3]
            args = ""
            if len(tokens) > 4 and tokens[4].lower() == "with":
                args = ", ".join(_split_args(" ".join(tokens[5:])))
            maker = "std::make_unique" if kind == "unique" else "std::make_shared"
            self.container_types[name] = "unique_ptr" if kind == "unique" else "shared_ptr"
            self.need_memory = True
            self.emit(f"auto {name} = {maker}<{class_type}>({args});")
            return

        # 'create random number <name> between <lo> and <hi>' -> a
        # properly seeded std::mt19937-backed random int, instead of the
        # legacy, poorly-distributed rand().
        if kind == "random" and len(tokens) >= 3 and tokens[2].lower() == "number":
            lower = [t.lower() for t in tokens]
            if len(tokens) < 4 or "between" not in lower or "and" not in lower:
                self.err("expected 'create random number <name> between <lo> and <hi>'.")
            name = tokens[3]
            bi, ai = lower.index("between"), lower.index("and")
            lo = translate_math_expr(" ".join(tokens[bi + 1:ai]))
            hi = translate_math_expr(" ".join(tokens[ai + 1:]))
            self.need_random = True
            self.emit(f"int {name} = __eng_rand({lo}, {hi});")
            return

        # 'create directory <path>' -> std::filesystem::create_directory.
        if kind == "directory":
            if len(tokens) < 3:
                self.err("expected 'create directory <path>'.")
            path = " ".join(tokens[2:])
            self.need_filesystem = True
            self.emit(f"std::filesystem::create_directory({path});")
            return

        # 'create lock <name>' -> a std::mutex, paired with the top-level
        # 'lock <name>' / 'unlock <name>' commands below for basic
        # multithreaded critical sections.
        if kind == "lock":
            if len(tokens) < 3:
                self.err("expected 'create lock <name>'.")
            name = tokens[2]
            self.container_types[name] = "mutex"
            self.need_thread = True
            self.emit(f"std::mutex {name};")
            return

        if "heap" in [t.lower() for t in tokens]:
            lower = [t.lower() for t in tokens]
            is_min = "min" in lower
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

        if kind == "linked" and len(tokens) >= 4 and tokens[2].lower() == "list":
            self.need_linked_list = True
            name = tokens[3]; self.container_types[name] = "linked_list"
            self.emit(f"ListNode* {name} = nullptr;")
            return

        if kind == "tree":
            self.need_binary_tree = True
            name = tokens[2]; self.container_types[name] = "tree"
            self.emit(f"TreeNode* {name} = nullptr;")
            return

        if kind == "graph":
            self.need_graph = True
            name = tokens[2]; self.container_types[name] = "graph"
            self.emit(f"std::unordered_map<int, std::vector<int>> {name};")
            return

        # Generic instantiation: create <Class> of <TypeArg> <name> [with <args>]
        # Mirrors the 'blueprint X of T' declaration phrasing, e.g.
        # 'create Box of int b with 5' -> 'Box<int> b(5);'. (Writing raw C++
        # angle brackets, 'create Box<int> b with 5', also works via the
        # plain fallback below.)
        if len(tokens) >= 5 and tokens[2].lower() == "of":
            class_type, type_arg, name = tokens[1], tokens[3], tokens[4]
            full_type = f"{class_type}<{type_arg}>"
            if len(tokens) > 5 and tokens[5].lower() == "with":
                args = ", ".join(_split_args(" ".join(tokens[6:])))
                self.emit(f"{full_type} {name}({args});")
            else:
                self.emit(f"{full_type} {name};")
            return

        if len(tokens) >= 3:
            class_type, name = tokens[1], tokens[2]
            if len(tokens) > 3 and tokens[3].lower() == "with":
                args = ", ".join(_split_args(" ".join(tokens[4:])))
                self.emit(f"{class_type} {name}({args});")
            else:
                self.emit(f"{class_type} {name};")
            return

        self.err(f"could not understand 'create {' '.join(tokens[1:])}'.")

    @staticmethod
    def _to_brace_init(elems: str) -> str:
        """
        Normalise a list-literal initializer into a valid C++ brace-init
        list, whether the user wrote square brackets ('[1, 2, 3]') or just
        bare comma-separated values ('1, 2, 3'). Without this, bare values
        translate to an invalid comma-expression assignment instead of a
        std::vector initializer list.
        """
        elems = elems.strip()
        if elems.startswith("[") and elems.endswith("]"):
            return "{" + elems[1:-1] + "}"
        return "{" + elems + "}"

    def _parse_map_types(self, tokens: List[str]) -> Tuple[str, str]:
        lower = [t.lower() for t in tokens]
        if "of" in lower and "and" in lower:
            of_i, and_i = lower.index("of"), lower.index("and")
            key_t = TYPE_MAP.get(tokens[of_i+1].lower(), "char")
            # Map built-in type words (e.g. 'number' -> 'int') but leave
            # anything else (a class name, for a map of pointers) as-is.
            val_t = TYPE_MAP.get(tokens[and_i+1].lower(), tokens[and_i+1])
            return key_t, val_t
        return "char", "void"

    # ================================================================
    #  CONTAINER OPERATIONS
    # ================================================================

    def _cmd_push(self, tokens: List[str]):
        lower = [t.lower() for t in tokens]
        if "front" in lower and "of" in lower:
            name = tokens[lower.index("of") + 1]
            value = translate_math_expr(" ".join(tokens[1:lower.index("to")]))
            self.emit(f"{name}.push_front({value});")
        elif "back" in lower and "of" in lower:
            name = tokens[lower.index("of") + 1]
            value = translate_math_expr(" ".join(tokens[1:lower.index("to")]))
            self.emit(f"{name}.push_back({value});")
        elif len(tokens) >= 4 and lower[2] == "to":
            self.emit(f"{tokens[3]}.push({translate_math_expr(tokens[1])});")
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
        value = translate_math_expr(" ".join(tokens[1:lower.index("to")]))
        if "front" in lower:
            self.emit(f"{{ ListNode* __n = new ListNode({value}); "
                      f"__n->next = {name}; {name} = __n; }}")
        else:
            self.emit(f"__list_push_back({name}, {value});")

    def _cmd_remove(self, tokens: List[str]):
        lower = [t.lower() for t in tokens]
        if "front" in lower and "of" in lower:
            name = tokens[lower.index("of") + 1]
            ct = self.container_types.get(name)
            if ct == "linked_list":
                self.need_linked_list = True
                self.emit(f"if ({name}) {{ ListNode* __tmp = {name}; "
                          f"{name} = {name}->next; delete __tmp; }}")
            elif ct == "deque":
                self.emit(f"{name}.pop_front();")
            else:
                self.emit(f"{name}.pop();")
            return
        if "back" in lower and "of" in lower:
            name = tokens[lower.index("of") + 1]
            self.emit(f"{name}.pop_back();")
            return
        if "from" in lower:
            from_i = lower.index("from")
            name = tokens[from_i + 1]
            value = translate_math_expr(" ".join(tokens[1:from_i]))
            ct = self.container_types.get(name)
            if ct in ("map", "ordered_map", "set"):
                self.emit(f"{name}.erase({value});")
            elif ct == "tree":
                self.need_binary_tree = True
                self.emit(f"{name} = __bst_remove({name}, {value});")
            elif ct == "linked_list":
                self.need_linked_list = True
                self.emit(f"{name} = __list_remove({name}, {value});")
            elif ct == "graph":
                self.need_graph = True
                self.emit(f"__graph_remove_node({name}, {value});")
            else:
                self.emit(f"{name}.erase(std::remove({name}.begin(), {name}.end(), "
                          f"{value}), {name}.end());")
            return
        self.err("expected 'remove <value> from <container>' or "
                  "'remove front/back of <container>'.")

    def _cmd_destroy(self, tokens: List[str]):
        if len(tokens) < 2:
            self.err("expected 'destroy <pointer>'.")
        name = tokens[1]
        self.emit(f"delete {name}; {name} = nullptr;")

    def _cmd_insert(self, tokens: List[str]):
        lower = [t.lower() for t in tokens]
        if "into" not in lower:
            self.err("expected 'insert <value> into <tree/set>'.")
        name = tokens[lower.index("into") + 1]
        value = translate_math_expr(" ".join(tokens[1:lower.index("into")]))
        ct = self.container_types.get(name)
        if ct == "set":
            self.emit(f"{name}.insert({value});")
        else:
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
    #  INDEXED ACCESS / SORT / SEARCH / REVERSE
    # ================================================================

    def _parse_index_expr(self, idx_tok: str) -> str:
        if "[" in idx_tok:
            dims = idx_tok.replace("[", " ").replace("]", " ").split()
            return "".join(f"[{d}]" for d in dims)
        return f"[{idx_tok}]"

    def _cmd_get(self, tokens: List[str]):
        lower = [t.lower() for t in tokens]
        if len(tokens) > 1 and lower[1] in ("first", "second") and "of" in lower and "into" in lower:
            of_i, into_i = lower.index("of"), lower.index("into")
            container = tokens[of_i + 1]
            var = tokens[into_i + 1]
            field = lower[1]
            self.emit(f"{var} = {container}.{field};")
            return
        if len(tokens) > 1 and lower[1] == "element" and "of" in lower and "into" in lower:
            of_i, into_i = lower.index("of"), lower.index("into")
            n = " ".join(tokens[2:of_i])
            container = tokens[of_i + 1]
            var = tokens[into_i + 1]
            self.emit(f"{var} = std::get<{n}>({container});")
            return
        if len(tokens) > 1 and lower[1] == "argument":
            if "into" not in lower:
                self.err("expected 'get argument <n> into <var>'.")
            into_i = lower.index("into")
            n = " ".join(tokens[2:into_i])
            var = tokens[into_i + 1]
            self.need_args = True
            self.emit(f"{var} = argv[{n}];")
            return
        if len(tokens) > 1 and lower[1] == "item":
            if "at" not in lower or "from" not in lower or "into" not in lower:
                self.err("expected 'get item at <index> from <container> into <var>'.")
            at_i, from_i, into_i = lower.index("at"), lower.index("from"), lower.index("into")
            idx = " ".join(tokens[at_i + 1:from_i])
            container = tokens[from_i + 1]
            var = tokens[into_i + 1]
            self.emit(f"{var} = {container}{self._parse_index_expr(idx)};")
            return
        self.err("expected 'get item at <index> from <container> into <var>' "
                  "or 'get argument <n> into <var>'.")

    def _cmd_set(self, tokens: List[str]):
        lower = [t.lower() for t in tokens]
        if len(tokens) > 1 and lower[1] == "precision":
            if len(tokens) < 4 or lower[2] not in ("to", "="):
                self.err("expected 'set precision to <n>'.")
            n = translate_math_expr(" ".join(tokens[3:]))
            self.need_iomanip = True
            self.emit(f"std::cout << std::fixed << std::setprecision({n});")
            return
        if len(tokens) > 1 and lower[1] == "item":
            if "at" not in lower or "of" not in lower or "to" not in lower:
                self.err("expected 'set item at <index> of <container> to <value>'.")
            at_i, of_i, to_i = lower.index("at"), lower.index("of"), lower.index("to")
            idx = " ".join(tokens[at_i + 1:of_i])
            container = tokens[of_i + 1]
            value = translate_math_expr(" ".join(tokens[to_i + 1:]))
            self.emit(f"{container}{self._parse_index_expr(idx)} = {value};")
            return

        if len(tokens) < 4:
            self.err("expected 'set <name> to/= <value>'.")
        name = tokens[1]
        if tokens[2].lower() in ("to", "="):
            value_tokens = tokens[3:]
        else:
            self.err("expected 'set <name> to <value>' or 'set <name> = <value>'.")
            return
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
        value = translate_math_expr(" ".join(value_tokens))
        self.emit(f"{name} = {value};")

    def _cmd_sort(self, tokens: List[str]):
        if len(tokens) < 2:
            self.err("expected 'sort <list> [descending]' or "
                      "'sort <list> using <a> <b> is <condition>'.")
        name = tokens[1]
        lower = [t.lower() for t in tokens]
        if "using" in lower:
            # 'sort <list> using <a> <b> is <condition>' compiles to a
            # custom comparator lambda, e.g. 'sort people using a b is
            # a.age is less than b.age' for a stable custom ordering that
            # a plain ascending/descending sort can't express.
            using_i = lower.index("using")
            if len(tokens) < using_i + 4 or lower[using_i + 3] != "is":
                self.err("expected 'sort <list> using <a> <b> is <condition>'.")
            a, b = tokens[using_i + 1], tokens[using_i + 2]
            condition = self._translate_condition(tokens[using_i + 4:])
            self.emit(
                f"std::sort({name}.begin(), {name}.end(), "
                f"[](const auto& {a}, const auto& {b}) {{ return {condition}; }});"
            )
            return
        if "descending" in lower:
            self.emit(f"std::sort({name}.rbegin(), {name}.rend());")
        else:
            self.emit(f"std::sort({name}.begin(), {name}.end());")

    def _cmd_reverse(self, tokens: List[str]):
        if len(tokens) < 2:
            self.err("expected 'reverse <list>'.")
        name = tokens[1]
        self.emit(f"std::reverse({name}.begin(), {name}.end());")

    def _cmd_search(self, tokens: List[str]):
        lower = [t.lower() for t in tokens]
        if "for" not in lower or "into" not in lower:
            self.err("expected 'search <container> for <value> into <var>'.")
        for_i, into_i = lower.index("for"), lower.index("into")
        container = tokens[1]
        value = translate_math_expr(" ".join(tokens[for_i + 1:into_i]))
        var = tokens[into_i + 1]
        ct = self.container_types.get(container)
        if ct in ("set", "map", "ordered_map"):
            # Sets/maps have their own O(log n) or O(1) lookup; using
            # std::find on them would only work by accident (and be slow),
            # so route to .find() instead of the generic linear scan below.
            self.emit(
                f"{var} = ({container}.find({value}) != {container}.end()) ? 1 : -1;"
            )
        else:
            self.emit(
                f"{{ auto __it = std::find({container}.begin(), {container}.end(), {value}); "
                f"{var} = (__it != {container}.end()) ? "
                f"std::distance({container}.begin(), __it) : -1; }}"
            )

    # ================================================================
    #  POINTERS / LINKS
    # ================================================================

    def _cmd_link(self, tokens: List[str]):
        if len(tokens) < 5:
            self.err("expected 'link <Type> <name> is <value|empty>'.")
        cpp_type = TYPE_MAP.get(tokens[1].lower(), tokens[1])
        value = " ".join(tokens[4:]).replace("empty", "nullptr")
        self.emit(f"{cpp_type}* {tokens[2]} = {value};")

    # ================================================================
    #  I/O  (console + files)
    # ================================================================

    def _cmd_show(self, tokens: List[str]):
        if len(tokens) < 2:
            self.err("'show' needs something to print.")
        segments = fix_show_concatenation(tokens[1:])
        segments = [seg if seg.startswith('"') else translate_math_expr(seg)
                    for seg in segments]
        expr = " << ".join(segments)
        self.emit(f"std::cout << {expr} << std::endl;")

    def _cmd_ask(self, tokens: List[str]):
        if len(tokens) < 3 or tokens[1].lower() != "for":
            self.err("expected 'ask for <variable>'.")
        self.emit(f"std::cin >> {tokens[2]};")

    def _cmd_open(self, tokens: List[str]):
        lower = [t.lower() for t in tokens]
        if "file" not in lower or "into" not in lower:
            self.err("expected 'open file <path> for reading/writing/appending into <var>'.")
        file_i, into_i = lower.index("file"), lower.index("into")
        path = tokens[file_i + 1]
        var = tokens[into_i + 1]
        if "reading" in lower:
            self.container_types[var] = "ifstream"
            self.emit(f"std::ifstream {var}({path});")
        elif "appending" in lower:
            self.container_types[var] = "ofstream"
            self.emit(f"std::ofstream {var}({path}, std::ios::app);")
        else:
            self.container_types[var] = "ofstream"
            self.emit(f"std::ofstream {var}({path});")

    def _cmd_close(self, tokens: List[str]):
        lower = [t.lower() for t in tokens]
        if "file" in lower:
            var = tokens[lower.index("file") + 1]
        elif len(tokens) > 1:
            var = tokens[1]
        else:
            self.err("expected 'close file <var>'.")
            return
        self.emit(f"{var}.close();")

    def _cmd_read(self, tokens: List[str]):
        lower = [t.lower() for t in tokens]
        if "line" not in lower or "from" not in lower or "into" not in lower:
            self.err("expected 'read line from <file var> into <var>'.")
        from_i, into_i = lower.index("from"), lower.index("into")
        src = tokens[from_i + 1]
        dest = tokens[into_i + 1]
        self.emit(f"std::getline({src}, {dest});")

    def _cmd_write(self, tokens: List[str]):
        lower = [t.lower() for t in tokens]
        if "to" not in lower:
            self.err("expected 'write <value> to <file var>'.")
        to_i = lower.index("to")
        segments = fix_show_concatenation(tokens[1:to_i])
        segments = [seg if seg.startswith('"') else translate_math_expr(seg)
                    for seg in segments]
        expr = " << ".join(segments)
        dest = tokens[to_i + 1]
        self.emit(f"{dest} << {expr};")

    # ================================================================
    #  CONTROL FLOW
    # ================================================================

    def _cmd_repeat(self, tokens: List[str]):
        if len(tokens) < 2:
            self.err("expected 'repeat <count>'.")
        count = translate_math_expr(tokens[1])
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

    def _cmd_check(self, tokens: List[str]):
        lower = [t.lower() for t in tokens]
        if (len(tokens) > 1 and lower[1] == "if" and "file" in lower
                and "exists" in lower and "into" in lower):
            file_i = lower.index("file")
            exists_i = lower.index("exists")
            into_i = lower.index("into")
            path = " ".join(tokens[file_i + 1:exists_i])
            var = tokens[into_i + 1]
            self.need_filesystem = True
            self.emit(f"{var} = std::filesystem::exists({path});")
            return
        if len(tokens) < 2:
            self.err("expected 'check <variable>' or "
                      "'check if file <path> exists into <var>'.")
        indent = self._indent()
        self.emit_raw(indent + f"switch ({tokens[1]}) {{")
        self._push(Frame(kind="switch", opener_indent=indent))

    def _cmd_case(self, tokens: List[str]):
        if not self.stack or self.stack[-1].kind != "switch":
            self.err("'case' must be inside a 'check' block.")
        if len(tokens) < 2:
            self.err("expected 'case <value>'.")
        frame = self.stack[-1]
        target = self._current_target()
        if frame.in_case:
            target.append(MappedLine(frame.opener_indent + "    break;", self.line_no))
        target.append(MappedLine(frame.opener_indent + f"case {tokens[1]}:", self.line_no))
        frame.in_case = True

    def _cmd_default(self, tokens: List[str]):
        if not self.stack or self.stack[-1].kind != "switch":
            self.err("'default' must be inside a 'check' block.")
        frame = self.stack[-1]
        target = self._current_target()
        if frame.in_case:
            target.append(MappedLine(frame.opener_indent + "    break;", self.line_no))
        target.append(MappedLine(frame.opener_indent + "default:", self.line_no))
        frame.in_case = True

    def _cmd_attempt(self, tokens: List[str]):
        indent = self._indent()
        self.emit_raw(indent + "try {")
        self._push(Frame(kind="attempt", opener_indent=indent))

    def _cmd_rescue(self, tokens: List[str]):
        if not self.stack or self.stack[-1].kind != "attempt":
            self.err("'rescue' has no matching 'attempt'.")
        old_frame = self.stack.pop()
        target = self._current_target()
        lower = [t.lower() for t in tokens]
        bind_var = None
        if "into" in lower:
            bind_var = tokens[lower.index("into") + 1]
        target.append(MappedLine(
            old_frame.opener_indent + "} catch (const std::exception& __e) {", self.line_no))
        new_frame = Frame(kind="attempt", opener_indent=old_frame.opener_indent)
        self._push(new_frame)
        if bind_var:
            self.emit(f"std::string {bind_var} = __e.what();")

    def _cmd_raise(self, tokens: List[str]):
        if len(tokens) < 2:
            self.err("expected 'raise \"<message>\"'.")
        message = " ".join(tokens[1:])
        self.emit(f"throw std::runtime_error({message});")

    def _translate_condition(self, tokens: List[str]) -> str:
        condition = translate_math_expr(" ".join(tokens))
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
        condition = re.sub(r'\bnot\s+', '!', condition)
        return condition

    def _cmd_break(self, tokens):    self.emit("break;")
    def _cmd_stop(self, tokens):     self.emit("break;")
    def _cmd_continue(self, tokens): self.emit("continue;")
    def _cmd_skip(self, tokens):     self.emit("continue;")

    def _cmd_increase(self, tokens: List[str]):
        lower = [t.lower() for t in tokens]
        if len(tokens) < 2 or "by" not in lower:
            self.err("expected 'increase <var> by <value>'.")
        var = tokens[1]
        value = translate_math_expr(" ".join(tokens[lower.index("by") + 1:]))
        self.emit(f"{var} += {value};")

    def _cmd_decrease(self, tokens: List[str]):
        lower = [t.lower() for t in tokens]
        if len(tokens) < 2 or "by" not in lower:
            self.err("expected 'decrease <var> by <value>'.")
        var = tokens[1]
        value = translate_math_expr(" ".join(tokens[lower.index("by") + 1:]))
        self.emit(f"{var} -= {value};")

    # ================================================================
    #  OOP
    # ================================================================

    def _cmd_blueprint(self, tokens: List[str]):
        if len(tokens) < 2:
            self.err("expected 'blueprint <ClassName>'.")
        name = tokens[1]
        lower = [t.lower() for t in tokens]
        parents: List[str] = []
        template_param: Optional[str] = None
        if "extends" in lower:
            ei = lower.index("extends")
            end = lower.index("of") if "of" in lower and lower.index("of") > ei else len(tokens)
            parents = _split_args(" ".join(tokens[ei + 1:end]))
        if "of" in lower:
            oi = lower.index("of")
            template_param = tokens[oi + 1]
        header_lines = [MappedLine("  public:", 0)]
        self.class_bodies[name] = header_lines
        self.class_headers[name] = (name, parents, self.line_no, template_param)
        self._push(Frame(kind="class", class_name=name))

    def _cmd_public(self, tokens):
        self._current_target().append(MappedLine("  public:", self.line_no))
    def _cmd_private(self, tokens):
        self._current_target().append(MappedLine("  private:", self.line_no))
    def _cmd_protected(self, tokens):
        self._current_target().append(MappedLine("  protected:", self.line_no))

    def _cmd_static(self, tokens: List[str]):
        cls = self._current_class()
        if cls is None:
            self.err("'static' must be inside a 'blueprint' block.")
        if len(tokens) < 3:
            self.err("expected 'static <type> <name> [is <value>]'.")
        type_word = tokens[1].lower()
        cpp_type = TYPE_MAP.get(type_word, tokens[1])
        name = tokens[2]
        if len(tokens) >= 5 and tokens[3].lower() in ("is", "="):
            value = translate_math_expr(" ".join(tokens[4:]))
            self._current_target().append(
                MappedLine(f"  inline static {cpp_type} {name} = {value};", self.line_no))
        else:
            self._current_target().append(
                MappedLine(f"  inline static {cpp_type} {name}{{}};", self.line_no))

    def _cmd_enum(self, tokens: List[str]):
        if len(tokens) < 4 or tokens[2].lower() not in ("is", "are"):
            self.err("expected 'enum <Name> is <Value1>, <Value2>, ...'.")
        name = tokens[1]
        values = _split_args(" ".join(tokens[3:]))
        if not values:
            self.err("'enum' needs at least one value.")
        self.enum_lines.append(
            MappedLine(f"enum class {name} {{ {', '.join(values)} }};", self.line_no))
        self.enum_lines.append(MappedLine("", 0))

    def _cmd_setup(self, tokens: List[str]):
        cls = self._current_class()
        if cls is None:
            self.err("'setup' must be inside a 'blueprint' block.")
        params: List[Tuple[str, str]] = []
        if len(tokens) > 1 and tokens[1].lower() == "with":
            params = _parse_typed_params(" ".join(tokens[2:]))
        param_str = ", ".join(f"{t} {n}" for t, n in params)
        indent = self._indent()
        _, parents, _, _ = self.class_headers.get(cls, (cls, [], 0, None))
        self.class_ctor_arity[cls] = len(params)

        # Only auto-forward constructor arguments to the first parent if that
        # parent has its OWN explicit 'setup' whose arity matches -- e.g. an
        # abstract base class with no 'setup' only has an implicit, no-arg
        # default constructor, and forwarding to it would fail to compile.
        parent_arity = self.class_ctor_arity.get(parents[0]) if parents else None
        if parents and params and parent_arity == len(params):
            arg_fwd = ", ".join(n for _, n in params)
            self.emit_raw(indent + f"{cls}({param_str}) : {parents[0]}({arg_fwd}) {{")
        else:
            self.emit_raw(indent + f"{cls}({param_str}) {{")
        self._push(Frame(kind="ctor", opener_indent=indent))

    def _cmd_cleanup(self, tokens: List[str]):
        cls = self._current_class()
        if cls is None:
            self.err("'cleanup' must be inside a 'blueprint' block.")
        indent = self._indent()
        _, parents, _, _ = self.class_headers.get(cls, (cls, [], 0, None))
        virtual_kw = "virtual " if parents else ""
        self.emit_raw(indent + f"{virtual_kw}~{cls}() {{")
        self._push(Frame(kind="dtor", opener_indent=indent))

    # ================================================================
    #  FUNCTIONS / ACTIONS
    # ================================================================

    def _cmd_action(self, tokens: List[str]):
        self._open_action(tokens, return_type="void")

    def _cmd_virtual(self, tokens: List[str]):
        lower = [t.lower() for t in tokens]
        if len(tokens) > 1 and lower[1] == "action":
            self._open_action(tokens[1:], return_type="void", virtual=True)
        elif len(tokens) > 2 and lower[1] in TYPE_MAP and lower[2] == "action":
            self._open_action(tokens[1:], return_type=TYPE_MAP[lower[1]], virtual=True)
        else:
            self.err("expected 'virtual action <name> ...' or 'virtual <type> action <name> ...'.")

    def _cmd_abstract(self, tokens: List[str]):
        lower = [t.lower() for t in tokens]
        if len(tokens) > 1 and lower[1] == "action":
            self._open_action(tokens[1:], return_type="void", abstract=True)
        elif len(tokens) > 2 and lower[1] in TYPE_MAP and lower[2] == "action":
            self._open_action(tokens[1:], return_type=TYPE_MAP[lower[1]], abstract=True)
        else:
            self.err("expected 'abstract action <name> ...' or 'abstract <type> action <name> ...'.")

    def _open_action(self, tokens: List[str], return_type: str,
                      virtual: bool = False, abstract: bool = False):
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
        prefix = "virtual " if (virtual or abstract) else ""

        in_class = self._current_class() is not None
        opener_indent = self._indent() if in_class else ""

        if abstract:
            self._current_target().append(MappedLine(
                opener_indent + f"{prefix}{return_type} {name}({cpp_params}) = 0;",
                self.line_no))
            return

        self._push(Frame(kind="function", opener_indent=opener_indent))
        self._current_target().append(MappedLine(
            opener_indent + f"{prefix}{return_type} {name}({cpp_params}) {{", self.line_no
        ))

    def _cmd_give(self, tokens: List[str]):
        if len(tokens) < 2 or tokens[1].lower() != "back":
            self.err("expected 'give back [value]'.")
        value = translate_math_expr(" ".join(tokens[2:]))
        self.emit(f"return {value};" if value else "return;")

    def _cmd_run(self, tokens: List[str]):
        if len(tokens) < 2:
            self.err("'run' needs something to call.")
        lower = [t.lower() for t in tokens]
        if "in" in lower and "background" in lower and "into" in lower:
            # 'run <action> [with <args>] in background into <var>' spins
            # the call off on a std::thread; pair with 'wait for <var>' to
            # join it later.
            bg_i, into_i = lower.index("in"), lower.index("into")
            target_tokens = tokens[1:bg_i]
            var = tokens[into_i + 1]
            lower_t = [t.lower() for t in target_tokens]
            if "with" in lower_t:
                wi = lower_t.index("with")
                fn = " ".join(target_tokens[:wi])
                args = _split_args(" ".join(target_tokens[wi + 1:]))
            else:
                fn = " ".join(target_tokens)
                args = []
            self.container_types[var] = "thread"
            self.need_thread = True
            all_args = ", ".join([fn] + args)
            self.emit(f"std::thread {var}({all_args});")
            return
        if "with" in lower:
            wi = lower.index("with")
            target = " ".join(tokens[1:wi])
            args = ", ".join(_split_args(" ".join(tokens[wi + 1:])))
            self.emit(f"{target}({args});")
        else:
            target = " ".join(tokens[1:])
            self.emit(f"{target};" if target.endswith(")") else f"{target}();")

    def _cmd_raw(self, tokens: List[str]):
        raw = self.current_raw.strip()
        if raw.lower().startswith("raw"):
            raw = raw[3:].strip()
        if raw.startswith(":"):
            raw = raw[1:].strip()
        self.emit_raw(self._indent() + raw)

    # ================================================================
    #  LIBRARY / SYSTEM FEATURES
    #  (raw #include passthrough, namespaces, timing, filesystem,
    #   extra <algorithm>/<numeric> ops, and basic multithreading)
    # ================================================================

    def _cmd_use(self, tokens: List[str]):
        """'use library <header>' passes an arbitrary #include through to
        the generated C++, e.g. 'use library cmath' -> #include <cmath>,
        or 'use library "myheader.h"' -> #include "myheader.h" for a
        local project header. This is the escape hatch for any external
        or standard header the built-in vocabulary doesn't cover
        (Boost, cURL, a project's own .h files, etc.)."""
        lower = [t.lower() for t in tokens]
        if len(tokens) < 3 or lower[1] != "library":
            self.err("expected 'use library <header>', e.g. "
                      "'use library cmath' or 'use library \"myheader.h\"'.")
        header = " ".join(tokens[2:]).strip()
        if header.startswith('"') and header.endswith('"') and len(header) >= 2:
            inc = f'"{header[1:-1]}"'
        else:
            inc = f"<{header.strip('<>')}>"
        self.extra_includes.add(inc)

    def _cmd_space(self, tokens: List[str]):
        """'space <Name>' opens a namespace, closed with 'finish space'.
        Anything declared (actions, blueprints) between the two gets
        wrapped in 'namespace <Name> { ... }' in the generated C++, to
        avoid dumping every symbol into the global namespace."""
        if len(tokens) < 2:
            self.err("expected 'space <Name>'.")
        name = tokens[1]
        self._namespace_starts.append(len(self.global_lines))
        self._push(Frame(kind="namespace", class_name=name))

    def _cmd_start(self, tokens: List[str]):
        """'start timer <name>' captures a high_resolution_clock timestamp;
        pair with 'measure elapsed time since <name> into <var>'."""
        lower = [t.lower() for t in tokens]
        if len(tokens) < 3 or lower[1] != "timer":
            self.err("expected 'start timer <name>'.")
        name = tokens[2]
        self.container_types[name] = "timer"
        self.need_chrono = True
        self.emit(f"auto {name} = std::chrono::high_resolution_clock::now();")

    def _cmd_measure(self, tokens: List[str]):
        """'measure elapsed time since <timer> into <var>' stores the
        elapsed milliseconds (as a decimal) since 'start timer <timer>'."""
        lower = [t.lower() for t in tokens]
        if "since" not in lower or "into" not in lower:
            self.err("expected 'measure elapsed time since <timer> into <var>'.")
        since_i, into_i = lower.index("since"), lower.index("into")
        timer = tokens[since_i + 1]
        var = tokens[into_i + 1]
        self.need_chrono = True
        self.emit(
            f"{var} = std::chrono::duration<double, std::milli>("
            f"std::chrono::high_resolution_clock::now() - {timer}).count();"
        )

    def _cmd_sum(self, tokens: List[str]):
        """'sum of <list> into <var>' -> std::accumulate."""
        lower = [t.lower() for t in tokens]
        if len(tokens) < 4 or lower[1] != "of" or "into" not in lower:
            self.err("expected 'sum of <list> into <var>'.")
        into_i = lower.index("into")
        container = tokens[2]
        var = tokens[into_i + 1]
        self.need_numeric = True
        self.emit(f"{var} = std::accumulate({container}.begin(), {container}.end(), 0);")

    def _cmd_find(self, tokens: List[str]):
        """'find lower/upper bound of <value> in <sorted list> into <var>'
        -> std::lower_bound / std::upper_bound, giving the found index."""
        lower = [t.lower() for t in tokens]
        if len(tokens) > 2 and lower[1] == "lower" and lower[2] == "bound":
            fn = "lower_bound"
        elif len(tokens) > 2 and lower[1] == "upper" and lower[2] == "bound":
            fn = "upper_bound"
        else:
            self.err("expected 'find lower bound of ...' or 'find upper bound of ...'.")
            return
        if "of" not in lower or "in" not in lower or "into" not in lower:
            self.err(f"expected 'find {lower[1]} bound of <value> in <list> into <var>'.")
        of_i, in_i, into_i = lower.index("of"), lower.index("in"), lower.index("into")
        value = translate_math_expr(" ".join(tokens[of_i + 1:in_i]))
        container = tokens[in_i + 1]
        var = tokens[into_i + 1]
        self.emit(
            f"{var} = std::distance({container}.begin(), "
            f"std::{fn}({container}.begin(), {container}.end(), {value}));"
        )

    def _cmd_next(self, tokens: List[str]):
        """'next permutation of <list> into <var>' -> std::next_permutation,
        storing whether a next permutation existed (a flag)."""
        lower = [t.lower() for t in tokens]
        if len(tokens) < 3 or lower[1] != "permutation" or "of" not in lower or "into" not in lower:
            self.err("expected 'next permutation of <list> into <var>'.")
        of_i, into_i = lower.index("of"), lower.index("into")
        container = tokens[of_i + 1]
        var = tokens[into_i + 1]
        self.emit(f"{var} = std::next_permutation({container}.begin(), {container}.end());")

    def _cmd_wait(self, tokens: List[str]):
        """'wait for <thread>' -> <thread>.join()."""
        lower = [t.lower() for t in tokens]
        if len(tokens) < 3 or lower[1] != "for":
            self.err("expected 'wait for <thread>'.")
        self.emit(f"{tokens[2]}.join();")

    def _cmd_lock(self, tokens: List[str]):
        """'lock <name>' locks a mutex created with 'create lock <name>'."""
        if len(tokens) < 2:
            self.err("expected 'lock <name>'.")
        self.emit(f"{tokens[1]}.lock();")

    def _cmd_unlock(self, tokens: List[str]):
        """'unlock <name>' releases a mutex locked with 'lock <name>'."""
        if len(tokens) < 2:
            self.err("expected 'unlock <name>'.")
        self.emit(f"{tokens[1]}.unlock();")

    # ================================================================
    #  FINISH
    # ================================================================

    def _cmd_finish(self, tokens: List[str]):
        lower = [t.lower() for t in tokens]

        if len(lower) > 1 and lower[1] == "blueprint":
            if not self.stack or self.stack[-1].kind != "class":
                self.err("'finish blueprint' but no class is open.")
            class_name = self.stack[-1].class_name
            self._pop("class")
            self._flush_class(class_name)
            return

        if len(lower) > 1 and lower[1] == "until":
            target = self._current_target()
            frame = self._pop("do")
            cond = self._translate_condition(tokens[2:])
            target.append(MappedLine(
                frame.opener_indent + f"}} while ({cond});", self.line_no))
            return

        if len(lower) > 1 and lower[1] == "check":
            if not self.stack or self.stack[-1].kind != "switch":
                self.err("'finish check' but no 'check' block is open.")
            target = self._current_target()
            frame = self._pop("switch")
            if frame.in_case:
                target.append(MappedLine(frame.opener_indent + "    break;", self.line_no))
            target.append(MappedLine(frame.opener_indent + "}", self.line_no))
            return

        if len(lower) > 1 and lower[1] == "attempt":
            if not self.stack or self.stack[-1].kind != "attempt":
                self.err("'finish attempt' but no 'attempt' block is open.")
            target = self._current_target()
            frame = self._pop("attempt")
            target.append(MappedLine(frame.opener_indent + "}", self.line_no))
            return

        if len(lower) > 1 and lower[1] == "space":
            if not self.stack or self.stack[-1].kind != "namespace":
                self.err("'finish space' but no 'space' block is open.")
            frame = self.stack.pop()
            start = self._namespace_starts.pop()
            self.global_lines.insert(
                start, MappedLine(f"namespace {frame.class_name} {{", self.line_no))
            self.global_lines.append(MappedLine("}", self.line_no))
            self.global_lines.append(MappedLine("", 0))
            return

        if not self.stack:
            self.err("'finish' with no open block to close.")
        frame = self.stack[-1]
        if frame.kind == "do":
            self.err("a 'do' block must be closed with 'finish until <condition>'.")
        if frame.kind == "class":
            self.err("a 'blueprint' must be closed with 'finish blueprint'.")
        if frame.kind == "switch":
            self.err("a 'check' block must be closed with 'finish check'.")
        if frame.kind == "attempt":
            self.err("an 'attempt' block must be closed with 'finish attempt'.")
        if frame.kind == "namespace":
            self.err("a 'space' block must be closed with 'finish space'.")

        target = self._current_target()
        self._pop()
        target.append(MappedLine(frame.opener_indent + "}", self.line_no))

    def _flush_class(self, name: str):
        class_name, parents, bp_line, template_param = self.class_headers[name]
        if parents:
            bases = ", ".join(f"public {p}" for p in parents)
            header = f"class {class_name} : {bases} {{"
        else:
            header = f"class {class_name} {{"
        if template_param:
            self.global_lines.append(MappedLine(f"template<typename {template_param}>", bp_line))
        self.global_lines.append(MappedLine(header, bp_line))
        self.global_lines.extend(self.class_bodies[name])
        self.global_lines.append(MappedLine("};", self.line_no))
        self.global_lines.append(MappedLine("", 0))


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
# PHASE 4: ASSEMBLER
# =====================================================================

class Assembler:
    def __init__(self, global_lines: List[MappedLine],
                 main_lines: List[MappedLine],
                 includes: Set[str],
                 source_raw: Dict[int, str],
                 need_args: bool = False):
        self.global_lines = global_lines
        self.main_lines   = main_lines
        self.includes     = includes
        self.source_raw   = source_raw
        self.need_args    = need_args

    def assemble(self) -> Tuple[str, Dict[int, int], Dict[int, str]]:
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

        main_sig = "int main(int argc, char* argv[]) {" if self.need_args else "int main() {"
        parts.append(main_sig); cpp_line += 1
        for ml in self.main_lines:
            parts.append(ml.code)
            if ml.eng_line > 0:
                source_map[cpp_line] = ml.eng_line
            cpp_line += 1
        parts.append("    return 0;"); cpp_line += 1
        parts.append("}"); parts.append("")

        return "\n".join(parts), source_map, self.source_raw


# =====================================================================
# PHASE 5: ERROR INTERCEPTOR  (zero-cost, fully local diagnostics --
# no network calls, no AI model, no API key. Every explanation below is
# a static, hand-curated mapping from a compiler/runtime message pattern
# to a beginner-friendly explanation + a concrete .eng-level fix.)
# =====================================================================

# Each entry: (pattern, "what went wrong", "what to do about it").
# Patterns are checked in order; the first match wins, so more specific
# patterns are listed before more general ones that could also match.
_COMPILER_HINTS: List[Tuple[re.Pattern, str, str]] = [
    # ---- names / scope ------------------------------------------------
    (re.compile(r"was not declared in this scope"),
     "A variable or function was used before it was created.",
     "Add a 'create' statement for this name above the line that uses it, "
     "or check for a typo."),
    (re.compile(r"use of undeclared identifier"),
     "A name was used that hasn't been defined.",
     "Add a 'create' statement or check for a typo in the name."),
    (re.compile(r"'\S+' does not name a type"),
     "A type or class name wasn't recognized.",
     "Check the spelling of the type ('number', 'text', 'flag', etc.) or "
     "make sure the 'blueprint' defining that class appears earlier in the file."),
    (re.compile(r"redefinition of|previous definition (?:is here|of)|"
                r"redeclared as different kind of (?:symbol|entity)"),
     "A name was defined more than once.",
     "Make sure each 'create' / 'blueprint' / 'action' uses a unique name."),
    (re.compile(r"conflicting declaration|conflicting types for"),
     "The same name was declared twice with different types.",
     "Give the two variables/actions different names, or make their types match."),
    (re.compile(r"reference to '\S+' is ambiguous"),
     "Two different things with the same name could both match here.",
     "Rename one of them, or fully qualify it (e.g. with a namespace prefix)."),

    # ---- printing / streaming ------------------------------------------
    (re.compile(r"no match for 'operator<<'"),
     "You tried to 'show' or 'write' a value whose type cannot be printed directly.",
     "Make sure it is a number, decimal, text, flag, or letter -- or a container "
     "you loop over with 'for each' instead of printing directly."),
    (re.compile(r"no match for 'operator>>'"),
     "An 'ask for' statement can't read directly into that variable's type.",
     "Make sure the variable was created as text, number, or decimal."),

    # ---- assignment / conversion ---------------------------------------
    (re.compile(r"no viable overloaded '='|invalid use of void expression"),
     "A 'set' assignment failed because the types don't match.",
     "Check that both sides of 'set ... to ...' are the same type."),
    (re.compile(r"cannot convert '.*?' to '.*?'|invalid conversion from|"
                r"no viable conversion"),
     "A type mismatch occurred -- one type can't automatically become another.",
     "You may be passing a text value where a number is expected, or vice versa. "
     "Check the values in your 'create', 'set', or 'run ... with ...' statement."),
    (re.compile(r"invalid operands to binary expression|invalid operands of types"),
     "You tried to combine two values whose types don't support that operation.",
     "Check that both sides of the math or comparison are numbers (or both text)."),
    (re.compile(r"narrowing conversion"),
     "A value was squeezed into a smaller type and could lose data (e.g. decimal -> number).",
     "Use a type that can hold the value, or round/convert it explicitly."),
    (re.compile(r"comparison (?:of integers of different signs|between signed and unsigned)"),
     "A comparison mixed a number that can be negative with one that can't (e.g. a list size).",
     "This is usually harmless, but double check your 'is less than' / 'is greater than' logic."),
    (re.compile(r"discards qualifiers|assignment of read-only (?:variable|location|member)"),
     "Code tried to change something that was declared as unchangeable (const).",
     "Check for a 'constant' you're trying to 'set', or a reference parameter that "
     "should be a plain (non-const) reference."),

    # ---- functions / calls ----------------------------------------------
    (re.compile(r"too few arguments to function|"
                r"candidate function not viable: requires \d+ argument"),
     "A function was called with fewer arguments than it expects.",
     "Check the 'run ... with ...' statement and add the missing values."),
    (re.compile(r"too many arguments to function|"
                r"candidate function not viable: requires at most"),
     "A function was called with more arguments than it expects.",
     "Check the 'run ... with ...' statement for extra values."),
    (re.compile(r"no matching function for call|no matching member function for call|"
                r"no matching constructor for initialization"),
     "A function, method, or constructor was called with arguments it doesn't accept.",
     "Check the number and types of values you are passing with 'run', 'create', "
     "or 'setup with'."),
    (re.compile(r"call of overloaded '\S+' is ambiguous"),
     "More than one version of a function could match this call.",
     "Make the argument types more specific, e.g. use whole numbers vs decimals consistently."),
    (re.compile(r"cannot call member function .* without object|"
                r"invalid use of member function"),
     "A class action was called like a plain function instead of on an object.",
     "Call it as 'run <object>.<action>' or 'run <object>-><action>' for a pointer."),
    (re.compile(r"control reaches end of non-void function"),
     "A typed 'action' is missing a 'give back' on some code paths.",
     "Add 'give back <value>' at the end of the action block (and in every 'if'/'otherwise' branch)."),
    (re.compile(r"void value not ignored as it ought to be|void-returning"),
     "Code tried to use the result of an action that doesn't return a value.",
     "Only 'get ... into <var>' from actions declared with a typed return, "
     "e.g. 'number action ...', not a plain 'action ...'."),

    # ---- classes / OOP --------------------------------------------------
    (re.compile(r"has no member named|no member named '\S+' in"),
     "Code tried to use a field or action that the class doesn't have.",
     "Check the spelling, or make sure that field/action is declared inside the "
     "matching 'blueprint ... finish blueprint' block."),
    (re.compile(r"is private within this context|is a private member of"),
     "Code outside the class tried to use something declared 'private'.",
     "Mark that field or action 'public' inside the blueprint, or add an action "
     "that accesses it on the class's behalf."),
    (re.compile(r"cannot declare (?:variable|field) .* to be of abstract type|"
                r"cannot instantiate abstract class|"
                r"pure virtual function .* has no overrider"),
     "Code tried to directly create an object of a class that has an 'abstract action'.",
     "Only create objects of a class that extends this one and implements every "
     "'abstract action' with its own 'action' or 'virtual action'."),
    (re.compile(r"pure virtual method called|pure virtual function call"),
     "At runtime, an abstract action was called with no implementation to run.",
     "Make sure every subclass overrides every 'abstract action' from its parent blueprint."),
    (re.compile(r"request for member .* in .* which is of (?:pointer|non-class) type|"
                r"member reference base type .* is not a structure or union"),
     "Code used '.' on something that is actually a pointer (or not an object at all).",
     "Use '->' instead of '.' when the left-hand side is a raw/unique/shared pointer."),
    (re.compile(r"base class .* has (?:private|protected) destructor|"
                r"no matching function for call to destructor"),
     "The class hierarchy has a problem with how objects get destroyed.",
     "Make sure 'cleanup' in a base 'blueprint' isn't marked private, and that "
     "any parent class you 'extends' can actually be destroyed normally."),

    # ---- templates / STL --------------------------------------------------
    (re.compile(r"no type named .* in|invalid use of incomplete type|"
                r"implicit instantiation of undefined template"),
     "A generic/templated type was used before it was fully defined.",
     "Make sure the class or container is fully declared ('create ...') before it's used, "
     "and that any 'blueprint X of T' class is defined above where it's instantiated."),
    (re.compile(r"static assertion failed|static_assert failed"),
     "A library-level check failed at compile time (usually a type requirement).",
     "This is often caused by using a container operation (like sorting) on a type "
     "that doesn't support the needed comparison -- check the element type."),
    (re.compile(r"no viable overloaded operator\[\]|"
                r"subscripted value is neither array nor pointer"),
     "You tried to index into something that isn't a list, grid, or map.",
     "Double check the container was created with 'create list/grid/map ...', and "
     "that the variable name is spelled correctly."),

    # ---- syntax ------------------------------------------------------------
    (re.compile(r"expected ';' before|expected unqualified-id before|"
                r"expected primary-expression before"),
     "A statement has a syntax error -- the compiler expected the line to end sooner.",
     "Check the 'set', 'create', or 'show' statement on this line for typos, "
     "extra words, or a missing 'to'/'is'."),
    (re.compile(r"expected '\}'|expected declaration before '\}' token"),
     "A block is missing its closing brace in the generated code.",
     "This usually means a 'finish' is missing, misplaced, or closing the wrong "
     "block -- check that every 'if'/'while'/'repeat'/'action'/'blueprint' etc. "
     "has a matching 'finish' (or 'finish blueprint'/'finish check'/'finish attempt')."),
    (re.compile(r"expected '\)'|expected '\(' before"),
     "A parenthesis didn't match up in the generated code.",
     "Check that a 'run ... with ...' call or math expression isn't missing a value "
     "or has stray punctuation."),
    (re.compile(r"stray '\\' in program|stray '.' in program"),
     "An unexpected character slipped into the generated code.",
     "Check the .eng line for stray punctuation or an unescaped quote."),
    (re.compile(r"ISO C\+\+ forbids declaration .* with no type"),
     "A value was created without a recognizable type.",
     "Check that 'create <type> <name>' uses a valid type keyword "
     "(number, decimal, text, flag, letter) or a known 'blueprint' class name."),
    (re.compile(r"lambda-expression in unevaluated context|"
                r"cannot convert '.*?lambda.*?' to"),
     "A custom sort comparator's lambda doesn't match what 'sort ... using' expects.",
     "Make sure 'sort <list> using <a> <b> is <condition>' compares the same type "
     "the list holds, e.g. 'a is less than b'."),

    # ---- headers / linking -----------------------------------------------
    (re.compile(r"fatal error: (.*): No such file or directory"),
     "A header file the generated code needs could not be found.",
     "If you used 'use library <header>', check the spelling/path; system headers "
     "like <vector> are added automatically, so this is usually a typo in a "
     "'use library \"...\"' local file path."),
    (re.compile(r"undefined reference to `main'"),
     "No main block was generated.",
     "Make sure your .eng file has at least one top-level statement outside "
     "any 'blueprint' or 'action' block."),
    (re.compile(r"undefined reference to"),
     "Something was declared but never actually defined anywhere.",
     "Check that every 'action' you 'run' has a matching body somewhere in the file "
     "(or an imported file), and that class methods aren't only declared 'abstract'."),
    (re.compile(r"multiple definition of"),
     "The same function or variable ended up defined twice in the final program.",
     "This can happen with 'import' cycles -- make sure you're not importing the "
     "same .eng file's definitions from two different places."),
    (re.compile(r"undefined reference to .*vtable for"),
     "A class with 'virtual'/'abstract' actions is missing at least one implementation.",
     "Make sure every 'virtual action' declared has a real body (not just 'abstract "
     "action') somewhere in the class or a subclass."),

    # ---- misc numeric / array -----------------------------------------------
    (re.compile(r"division by zero|integer division by zero"),
     "The compiler noticed a division that would always divide by zero.",
     "Check the divisor in your math expression -- make sure it can't be zero."),
    (re.compile(r"array subscript is above array bounds|"
                r"array subscript .* is outside array bounds"),
     "The compiler noticed an index that always goes past the end of a fixed-size grid.",
     "Double-check the index used in 'get item at ...' / 'set item at ...' against "
     "the grid's declared size."),
    (re.compile(r"format '%\S' expects .* but argument"),
     "A raw formatted-print call's placeholder doesn't match the value's type.",
     "If you used 'raw' to write custom C++ output formatting, check the format string."),
]

_ERROR_LINE_RE = re.compile(r'([^:]+):(\d+):(\d+):\s*(error|warning|note):\s*(.*)')

# Fallback keyword categories for compiler messages that don't match any
# hint above. Still zero-cost/local -- just a coarser, best-effort guess
# so the person gets *something* actionable instead of only a raw dump.
_FALLBACK_CATEGORIES: List[Tuple[re.Pattern, str]] = [
    (re.compile(r"template|instantiat"),
     "This looks like a generic/template mismatch -- likely a container or "
     "'blueprint X of T' class being used with the wrong type."),
    (re.compile(r"std::"),
     "This involves a standard library container or operation -- check that the "
     "container was created with the right 'create <type> list/set/map ...' form."),
    (re.compile(r"virtual|override|abstract"),
     "This involves inheritance -- check 'extends', 'virtual action', and "
     "'abstract action' usage between the parent and child 'blueprint'."),
    (re.compile(r"const|qualifier"),
     "This involves something being unexpectedly unchangeable -- check for "
     "'constant' values or 'ref' parameters."),
    (re.compile(r"pointer|reference|nullptr"),
     "This involves a pointer or reference -- check 'link', 'create unique/shared', "
     "'set ... to new ...', and that nothing 'empty' (null) is being used."),
]


class ErrorInterceptor:
    """Turns raw g++/clang++ stderr into .eng-level explanations, entirely
    offline: every hint below is a static lookup table, not a model call."""

    def __init__(self, stderr: str, source_path: str, cpp_path: str,
                 source_map: Dict[int, int],
                 eng_lines: Dict[int, str],
                 cpp_source: str = ""):
        self.stderr      = stderr
        self.source_path = source_path
        self.cpp_path    = cpp_path
        self.source_map  = source_map
        self.eng_lines   = eng_lines
        self.cpp_source  = cpp_source

    @staticmethod
    def _best_hint(message: str) -> Tuple[Optional[str], Optional[str]]:
        for pattern, hint, sug in _COMPILER_HINTS:
            if pattern.search(message):
                return hint, sug
        return None, None

    @staticmethod
    def _fallback_category(message: str) -> Optional[str]:
        for pattern, note in _FALLBACK_CATEGORIES:
            if pattern.search(message):
                return note
        return None

    def format(self) -> str:
        if not self.stderr.strip():
            return ""

        sep = "-" * 60
        matched_errors = 0
        matched_warnings = 0
        unmatched = 0
        body: List[str] = []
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
                continue
            if eng_line:
                seen_eng_lines.add(eng_line)

            hint_text, suggestion = self._best_hint(message)
            tag = "ERROR" if severity == "error" else "WARNING"
            if severity == "error":
                matched_errors += 1
            else:
                matched_warnings += 1

            if eng_line:
                eng_text = self.eng_lines.get(eng_line, "<unknown>")
                body.append(f"  [{tag}] Line {eng_line} of {os.path.basename(self.source_path)}")
                body.append(f"     Your code:    {eng_text}")
            else:
                body.append(f"  [{tag}] (generated C++ line {cpp_line_no})")

            if hint_text:
                body.append(f"     Problem:      {hint_text}")
                body.append(f"     Suggestion:   {suggestion}")
            else:
                unmatched += 1
                body.append(f"     Raw error:    {message}")
                category = self._fallback_category(message)
                if category:
                    body.append(f"     Likely cause: {category}")
            body.append("")

        total = matched_errors + matched_warnings
        output: List[str] = [f"\n{sep}", "[X] BUILD FAILED", sep, ""]
        if total:
            summary = f"  {matched_errors} error(s)"
            if matched_warnings:
                summary += f", {matched_warnings} warning(s)"
            if unmatched:
                summary += f"  ({unmatched} without a specific tip below)"
            output.append(summary)
            output.append("")
        output.extend(body)

        if not seen_eng_lines and total == 0:
            output.append("  Could not map errors to your .eng source.")
            output.append(f"  Raw output:\n{self.stderr}")

        output.append(sep)
        return "\n".join(output)

    # ------------------------------------------------------------------
    # Runtime crash analysis -- also fully local: signal numbers and
    # known C++ standard-library exception names are matched against a
    # static table, no network access or model call involved.
    # ------------------------------------------------------------------

    _SIGNAL_INFO: Dict[int, Tuple[str, str]] = {
        4:  ("Illegal Instruction (SIGILL)",
             "The CPU tried to run an invalid instruction. This usually points to "
             "memory corruption elsewhere (e.g. writing past the end of a list) "
             "rather than the crash site itself."),
        5:  ("Trace/Breakpoint Trap (SIGTRAP)",
             "Often raised by a failed low-level assertion or a debugger hook. "
             "Check for any 'raw' C++ you inserted directly."),
        6:  ("Aborted (SIGABRT)",
             "The program called abort(), which typically means an uncaught "
             "exception, a failed assertion, or corrupted memory (e.g. from an "
             "out-of-bounds list write) was detected."),
        7:  ("Bus Error (SIGBUS)",
             "The program accessed memory in a way the hardware rejected -- almost "
             "always misaligned or invalid pointer use."),
        8:  ("Floating Point Exception (SIGFPE)",
             "This is almost always an integer division or modulo by zero."),
        9:  ("Killed (SIGKILL)",
             "The operating system forcibly killed the process -- often due to "
             "using too much memory (e.g. an infinite 'repeat' that keeps growing a list)."),
        11: ("Segmentation Fault (SIGSEGV)",
             "The program tried to access memory that doesn't belong to it. Common "
             "causes: using a pointer set to 'empty' (null), reading/writing past "
             "the end of a list, or a recursive action that never stops."),
        13: ("Broken Pipe (SIGPIPE)",
             "The program tried to write to a file/stream that was already closed."),
    }

    # (pattern, explanation) for well-known glibc / libstdc++ crash banners
    # that appear on stderr even without a debugger attached.
    _CRASH_BANNERS: List[Tuple[re.Pattern, str]] = [
        (re.compile(r"stack smashing detected"),
         "A buffer was written past its end, overwriting protected memory. Check "
         "any fixed-size 'grid' or raw array access for an index that goes too far."),
        (re.compile(r"double free or corruption|free\(\): invalid pointer|"
                    r"corrupted double-linked list"),
         "The same memory was 'destroy'-ed (deleted) twice, or a pointer was "
         "corrupted before being destroyed. Make sure every pointer created with "
         "'set ... to new ...' is 'destroy'-ed at most once."),
        (re.compile(r"malloc\(\): invalid size|munmap_chunk\(\): invalid pointer"),
         "Memory allocation bookkeeping was corrupted, usually by writing past "
         "the end of a dynamically-sized container earlier in the program."),
        (re.compile(r"stack overflow", re.IGNORECASE),
         "The call stack ran out of space -- almost always a recursive action "
         "that never reaches its 'give back' / stopping condition."),
    ]

    # (exception type substring, explanation) for common uncaught
    # std::exception-derived types, parsed out of libstdc++'s
    # "terminate called after throwing an instance of '<type>'" banner.
    _EXCEPTION_INFO: List[Tuple[str, str]] = [
        ("std::out_of_range",
         "Code accessed a container (list, map, etc.) at a position that doesn't "
         "exist. Double check the index in 'get item at ...' against the "
         "container's actual size."),
        ("std::bad_alloc",
         "The program ran out of memory trying to grow a container. Check for an "
         "unbounded 'repeat'/'while' loop that keeps 'push'-ing or 'add'-ing values."),
        ("std::length_error",
         "A container was asked to grow larger than it's allowed to."),
        ("std::invalid_argument",
         "A value passed to a library function wasn't in a format it accepts."),
        ("std::bad_cast",
         "A conversion between two unrelated class types failed at runtime."),
        ("std::bad_function_call",
         "Code tried to call through an empty function reference/pointer."),
        ("std::bad_optional_access",
         "Code tried to read a value that was never actually set."),
        ("std::filesystem::filesystem_error",
         "A file/directory operation failed -- check the path passed to 'open file', "
         "'create directory', or 'check if file ... exists'."),
        ("std::regex_error",
         "A regular expression used internally by a library call was invalid."),
        ("std::overflow_error",
         "A calculation exceeded the range a number can represent."),
        ("std::underflow_error",
         "A calculation produced a value too small (near zero) to represent accurately."),
        ("std::range_error",
         "A calculation produced a result outside the type's valid range."),
        ("std::runtime_error",
         "Your own 'raise \"...\"' statement threw this and nothing caught it -- "
         "wrap the risky code in 'attempt ... rescue ... finish attempt'."),
        ("std::logic_error",
         "A logic precondition was violated -- often from misusing a container "
         "(e.g. popping from an empty stack/queue)."),
    ]

    _TERMINATE_RE = re.compile(
        r"terminate called after throwing an instance of '([^']+)'"
        r"(?:\s*\n\s*what\(\):\s*(.*))?"
    )

    @staticmethod
    def format_runtime_error(returncode: int, stderr_text: str,
                             eng_source: str = "",
                             cpp_source: str = "") -> str:
        sep = "-" * 60
        lines = [f"\n{sep}", "[!] RUNTIME CRASH", sep, ""]
        stderr_lower = stderr_text.lower()

        # 1) An uncaught C++ exception -- most specific, so check first.
        term_match = ErrorInterceptor._TERMINATE_RE.search(stderr_text)
        if term_match:
            exc_type = term_match.group(1)
            what_msg = (term_match.group(2) or "").strip()
            lines.append(f"  Your program crashed from an unhandled error ({exc_type}).")
            if what_msg:
                lines.append(f"  Details: {what_msg}")
            lines.append("")
            explained = False
            for substr, note in ErrorInterceptor._EXCEPTION_INFO:
                if substr in exc_type:
                    lines.append(f"  {note}")
                    explained = True
                    break
            if not explained:
                lines.append("  This error type isn't in the built-in list, but it's a "
                              "standard C++ exception that nothing 'rescue'-d in time.")
            lines.append("")
            lines.append("  Fix: wrap the risky code in 'attempt ... rescue into <var> "
                          "... finish attempt' so it fails gracefully instead of crashing.")
            lines.extend(["", sep])
            return "\n".join(lines)

        # 2) A known glibc/libstdc++ memory-corruption banner.
        for pattern, note in ErrorInterceptor._CRASH_BANNERS:
            if pattern.search(stderr_text):
                lines.append(f"  {note}")
                lines.extend(["", sep])
                return "\n".join(lines)

        # 3) A raw OS signal (SIGSEGV, SIGABRT, SIGFPE, ...).
        signum = None
        if returncode < 0:
            signum = -returncode
        elif 128 < returncode < 160:
            # Shells/subprocess sometimes report 128+signal instead of -signal.
            signum = returncode - 128
        if signum and signum in ErrorInterceptor._SIGNAL_INFO:
            name, note = ErrorInterceptor._SIGNAL_INFO[signum]
            lines.append(f"  Your program crashed with a {name}.")
            lines.append("")
            lines.append(f"  {note}")
        elif "segmentation fault" in stderr_lower:
            name, note = ErrorInterceptor._SIGNAL_INFO[11]
            lines.append(f"  Your program crashed with a {name}.")
            lines.append("")
            lines.append(f"  {note}")
        elif "abort" in stderr_lower:
            name, note = ErrorInterceptor._SIGNAL_INFO[6]
            lines.append(f"  Your program was forcefully stopped ({name}).")
            lines.append("")
            lines.append(f"  {note}")
        else:
            lines.append(f"  Your program exited with error code {returncode}.")
            if stderr_text.strip():
                lines.append(f"  Details: {stderr_text.strip()[:500]}")

        lines.extend(["", sep])
        return "\n".join(lines)


# =====================================================================
# PHASE 6: RUNNER
# =====================================================================

class Runner:
    def __init__(
        self,
        source_path: str,
        output_dir: str = ".",
        run_after_compile: bool = True,
        compiler: Optional[str] = None,
        extra_flags: Optional[List[str]] = None,
        program_args: Optional[List[str]] = None,
        compile_timeout: int = 60,
        run_timeout: int = 30,
    ):
        self.source_path       = source_path
        self.output_dir        = output_dir
        self.run_after_compile = run_after_compile
        self.extra_flags       = extra_flags or []
        self.program_args      = program_args or []
        self.compile_timeout   = compile_timeout
        self.run_timeout       = run_timeout

        if compiler:
            self.compiler = compiler
        elif shutil.which("g++"):
            self.compiler = "g++"
        elif shutil.which("clang++"):
            self.compiler = "clang++"
        else:
            self.compiler = "g++"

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
        try:
            return self._run()
        except KeyboardInterrupt:
            print("\n[EngToCpp] Cancelled.")
            return 130
        except Exception as e:
            # Last-resort safety net: an unexpected bug in the transpiler
            # itself should never surface as a raw Python traceback. This
            # is deliberately generic (no model call, no lookup table --
            # just "something we didn't anticipate went wrong").
            print(f"\n[EngToCpp] Internal error while processing "
                  f"'{self.source_path}': {type(e).__name__}: {e}")
            print("[EngToCpp] This is likely a transpiler bug rather than a "
                  "mistake in your .eng file. Please report it with the "
                  "source file attached.")
            return 1

    def _run(self) -> int:
        print(f"[EngToCpp] Compiling '{self.source_path}' ...")

        try:
            source_lines = run_lexer(self.source_path)
        except EngSyntaxError as e:
            print(f"\n[Lexer Error]\n{e}"); return 1
        except (PermissionError, IsADirectoryError, UnicodeDecodeError) as e:
            print(f"\n[EngToCpp] Could not read '{self.source_path}': "
                  f"{type(e).__name__}: {e}")
            return 1

        if not source_lines:
            print("[EngToCpp] Warning: source file is empty or comments-only.")
            return 0

        try:
            Validator().validate(source_lines)
        except EngSyntaxError as e:
            print(f"\n[Validator Error]\n{e}"); return 1

        try:
            translator = Translator()
            global_lines, main_lines, includes, source_raw, need_args = \
                translator.translate(source_lines)
        except EngSyntaxError as e:
            print(f"\n[Translator Error]\n{e}"); return 1

        assembler = Assembler(global_lines, main_lines, includes, source_raw, need_args)
        cpp_source, source_map, eng_lines = assembler.assemble()

        try:
            os.makedirs(self.output_dir, exist_ok=True)
            with open(self.cpp_path, "w") as f:
                f.write(cpp_source)
        except (PermissionError, OSError) as e:
            print(f"\n[EngToCpp] Could not write generated C++ to "
                  f"'{self.cpp_path}': {type(e).__name__}: {e}")
            print("[EngToCpp] Check that the output directory exists and is writable, "
                  "or pass a different one with --out.")
            return 1
        print(f"[EngToCpp] Generated C++: {self.cpp_path}")

        compile_cmd = [
            self.compiler, "-std=c++17", "-Wall", "-Wextra",
            "-o", self.binary_path, self.cpp_path,
        ] + self.extra_flags

        try:
            result = subprocess.run(compile_cmd, capture_output=True, text=True,
                                     timeout=self.compile_timeout)
        except FileNotFoundError:
            print(f"\n[EngToCpp] Could not find compiler '{self.compiler}'.\n"
                  f"Please install g++ or clang++ and make sure it is on your PATH.")
            return 1
        except PermissionError:
            print(f"\n[EngToCpp] Found compiler '{self.compiler}' but do not have "
                  f"permission to run it.")
            return 1
        except subprocess.TimeoutExpired:
            print(f"\n[EngToCpp] Compilation did not finish within "
                  f"{self.compile_timeout}s and was aborted. This usually means "
                  f"the generated C++ is enormous (a very large or deeply "
                  f"'import'-nested .eng program) rather than a bug in one line.")
            return 1

        if result.returncode != 0:
            interceptor = ErrorInterceptor(
                result.stderr, self.source_path, self.cpp_path,
                source_map, eng_lines, cpp_source=cpp_source,
            )
            print(interceptor.format())
            return result.returncode

        print(f"[EngToCpp] Compiled successfully: {self.binary_path}")

        if self.run_after_compile:
            sep = "-" * 60
            print(f"[EngToCpp] Running '{self.binary_path}' ...\n{sep}")
            try:
                run_result = subprocess.run(
                    [self.binary_path] + self.program_args,
                    capture_output=True, text=True, timeout=self.run_timeout,
                )
                if run_result.stdout:
                    print(run_result.stdout, end="")
                print(sep)

                if run_result.returncode != 0:
                    print(ErrorInterceptor.format_runtime_error(
                        run_result.returncode,
                        run_result.stderr,
                        eng_source="\n".join(
                            f"  {ln}: {eng_lines[ln]}" for ln in sorted(eng_lines.keys())
                        ),
                        cpp_source=cpp_source,
                    ))
                    return run_result.returncode

                print(f"[EngToCpp] Program exited with code 0.")
            except subprocess.TimeoutExpired:
                print(f"{sep}\n[EngToCpp] Program timed out after "
                      f"{self.run_timeout}s (infinite loop?).")
                print("[EngToCpp] Check any 'while'/'repeat'/'do ... finish until' "
                      "block for a condition that never becomes true, or a "
                      "recursive action with no stopping case.")
                return 1
            except PermissionError:
                print(f"\n[EngToCpp] Compiled binary '{self.binary_path}' is not "
                      f"executable (permission denied).")
                return 1
            return 0

        return 0


# =====================================================================
# CLI ENTRY POINT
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
    parser.add_argument("--verbose", action="store_true",
                        help="Show the source map alongside generated C++.")
    parser.add_argument("--flag", action="append", dest="flags", default=[],
                        metavar="FLAG",
                        help="Extra compiler flag (repeatable, e.g. --flag -O2).")
    parser.add_argument("--compile-timeout", type=int, default=60, metavar="SECONDS",
                        help="Abort compilation after this many seconds (default: 60).")
    parser.add_argument("--run-timeout", type=int, default=30, metavar="SECONDS",
                        help="Abort the compiled program after this many seconds (default: 30).")
    parser.add_argument("--args", nargs=argparse.REMAINDER, default=[],
                        help="Remaining args are passed through to the compiled program.")

    args = parser.parse_args()

    if args.emit_only:
        try:
            source_lines = run_lexer(args.source)
            Validator().validate(source_lines)
            translator = Translator()
            gl, ml, inc, sr, need_args = translator.translate(source_lines)
            asm = Assembler(gl, ml, inc, sr, need_args)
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
        except Exception as e:
            print(f"Internal error: {type(e).__name__}: {e}", file=sys.stderr)
            raise SystemExit(1)
        return

    runner = Runner(
        source_path=args.source,
        output_dir=args.out,
        run_after_compile=not args.no_run,
        compiler=args.compiler,
        extra_flags=args.flags,
        program_args=args.args,
        compile_timeout=args.compile_timeout,
        run_timeout=args.run_timeout,
    )
    raise SystemExit(runner.run())


if __name__ == "__main__":
    main()