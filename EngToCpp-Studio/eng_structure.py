"""
EngToCpp Studio - offline visualizer data.

build(source) -> dict runs the pure-Python part of the pipeline (lex,
validate, translate, assemble) to get the transpiler's own source_map,
then derives everything the web IDE's Translation tab needs from it.
It never invokes a C++ compiler, so it stays fast and safe to call on
every keystroke.
"""

import os
import tempfile
from collections import defaultdict
from typing import Dict, List

import eng_extensions  # noqa: F401  (activates monkeypatches on import)
import engtocpp
from eng_diagnostics import Diagnostics

# Command -> (validator block-kind, display kind) for lines that OPEN a
# block. Mirrors engtocpp.Validator.validate()'s classification exactly,
# so the tree/indentation this module derives matches what the base
# transpiler would actually accept.
_OPENER_BLOCK_KIND = {
    "blueprint": "class",
    "setup": "ctor_dtor",
    "cleanup": "ctor_dtor",
    "if": "if",
    "while": "while",
    "do": "do",
    "attempt": "attempt",
    "space": "namespace",
}

# Which validator block-kind a 'continue' line requires to be sitting on
# top of the stack, and what happens to it (it does not push/pop).
_CONTINUE_REQUIRES = {
    "otherwise": "if",
    "rescue": "attempt",
    "case": "switch",
    "default": "switch",
}

# 'finish <word>' -> validator block-kind it closes.
_FINISH_KIND = {
    "blueprint": "class",
    "until": "do",
    "check": "switch",
    "attempt": "attempt",
    "space": "namespace",
}


def _classify(line, stack_kinds: List[str]):
    """Return (role, block_kind_or_None) for one lexed line, given the
    validator block-kinds currently open (top of stack = stack_kinds[-1])."""
    tokens = line.tokens
    cmd = tokens[0].lower()

    if cmd == "blueprint":
        return "open", "class"
    if cmd in ("setup", "cleanup"):
        return "open", "ctor_dtor"
    if cmd == "action" or (
        len(tokens) > 1 and tokens[1].lower() == "action" and cmd not in ("virtual", "abstract")
    ):
        return "open", "function"
    if cmd == "virtual":
        return "open", "function"
    if cmd == "abstract":
        return "stmt", None
    if cmd == "if":
        return "open", "if"
    if cmd == "while":
        return "open", "while"
    if cmd == "repeat":
        if len(tokens) > 1 and tokens[1].lower() != "until":
            return "open", "repeat"
        return "stmt", None
    if cmd == "for":
        return "open", "foreach"
    if cmd == "do":
        return "open", "do"
    if cmd == "check":
        lower_tok = [t.lower() for t in tokens]
        is_file_check = (
            len(tokens) > 1 and lower_tok[1] == "if" and "file" in lower_tok
            and "exists" in lower_tok and "into" in lower_tok
        )
        return ("stmt", None) if is_file_check else ("open", "switch")
    if cmd == "attempt":
        return "open", "attempt"
    if cmd == "space":
        return "open", "namespace"
    if cmd == "rescue":
        return "continue", "attempt"
    if cmd == "otherwise":
        return "continue", "if"
    if cmd == "case":
        return "continue", "switch"
    if cmd == "default":
        return "continue", "switch"
    if cmd == "finish":
        sub = tokens[1].lower() if len(tokens) > 1 else ""
        return "close", _FINISH_KIND.get(sub, stack_kinds[-1] if stack_kinds else None)

    return "stmt", None


def _walk(lines: List["engtocpp.SourceLine"]):
    """Produce (eng_records, tree_roots) in one pass, mirroring the
    validator's block-open/close semantics plus depth/tree bookkeeping."""
    eng_records: List[dict] = []
    tree_roots: List[dict] = []

    # Parallel to the validator's block_stack, but each entry also carries
    # the tree-insertion point new child nodes should attach to.
    stack: List[dict] = []   # entries: {"kind": "opener"|"continue", "block_kind": str, "children": list}
    depth = 0

    def current_children():
        return stack[-1]["children"] if stack else tree_roots

    def block_kinds():
        return [e["block_kind"] for e in stack]

    for line in lines:
        role, block_kind = _classify(line, block_kinds())
        label = line.raw

        if role == "open":
            record_depth = depth
            node = {"n": line.number, "label": label, "kind": line.tokens[0].lower(),
                    "role": "open", "children": []}
            current_children().append(node)
            stack.append({"kind": "opener", "block_kind": block_kind, "children": node["children"]})
            depth += 1

        elif role == "continue":
            # Pop a pending continue-branch for the same construct (if any)
            # so this new branch becomes its sibling, not its child.
            if stack and stack[-1]["kind"] == "continue":
                stack.pop()
            if not stack or stack[-1]["block_kind"] != block_kind:
                # Malformed input (e.g. 'otherwise' with no open 'if'); treat
                # as a plain statement rather than raising here -- that's the
                # validator's job, and this module must never invoke it in a
                # way that blocks visualization of a slightly-off draft.
                eng_records.append({"n": line.number, "text": label, "depth": depth,
                                     "role": "stmt", "kind": line.tokens[0].lower(),
                                     "cpp_lines": []})
                continue
            record_depth = depth - 1
            node = {"n": line.number, "label": label, "kind": line.tokens[0].lower(),
                    "role": "continue", "children": []}
            stack[-1]["children"].append(node)
            stack.append({"kind": "continue", "block_kind": block_kind, "children": node["children"]})

        elif role == "close":
            if stack and stack[-1]["kind"] == "continue":
                stack.pop()
            if stack:
                stack.pop()
            depth = max(0, depth - 1)
            record_depth = depth

        else:  # stmt
            record_depth = depth

        eng_records.append({
            "n": line.number,
            "text": label,
            "depth": record_depth,
            "role": role,
            "kind": line.tokens[0].lower(),
            "cpp_lines": [],
        })

    return eng_records, tree_roots


def build(source: str) -> dict:
    with tempfile.TemporaryDirectory(prefix="engstruct_") as tmpdir:
        eng_path = os.path.join(tmpdir, "source.eng")
        with open(eng_path, "w", encoding="utf-8") as f:
            f.write(source)

        try:
            source_lines = engtocpp.run_lexer(eng_path)
        except engtocpp.EngSyntaxError as e:
            diags = Diagnostics.from_eng_syntax_error(e, {}, "lexer_error")
            return {"ok": False, "diagnostics": diags.as_json()}

        if not source_lines:
            return {"ok": True, "eng": [], "cpp": [], "tree": [], "eng_to_cpp": {}}

        source_raw = {l.number: l.raw for l in source_lines}

        try:
            engtocpp.Validator().validate(source_lines)
        except engtocpp.EngSyntaxError as e:
            diags = Diagnostics.from_eng_syntax_error(e, source_raw, "validator_error")
            return {"ok": False, "diagnostics": diags.as_json()}

        try:
            translator = engtocpp.Translator()
            global_lines, main_lines, includes, source_raw2, need_args = \
                translator.translate(source_lines)
        except engtocpp.EngSyntaxError as e:
            diags = Diagnostics.from_eng_syntax_error(e, source_raw, "translator_error")
            return {"ok": False, "diagnostics": diags.as_json()}

        assembler = engtocpp.Assembler(global_lines, main_lines, includes,
                                        source_raw2, need_args)
        cpp_source, source_map, eng_lines = assembler.assemble()

        eng_records, tree_roots = _walk(source_lines)

        eng_to_cpp: Dict[int, List[int]] = defaultdict(list)
        for cpp_ln, eng_ln in source_map.items():
            eng_to_cpp[eng_ln].append(cpp_ln)
        for v in eng_to_cpp.values():
            v.sort()

        for rec in eng_records:
            rec["cpp_lines"] = eng_to_cpp.get(rec["n"], [])

        cpp_records = []
        for i, text in enumerate(cpp_source.splitlines(), start=1):
            cpp_records.append({"n": i, "text": text, "eng_line": source_map.get(i, 0) or None})

        return {
            "ok": True,
            "eng": eng_records,
            "cpp": cpp_records,
            "tree": tree_roots,
            "eng_to_cpp": {str(k): v for k, v in eng_to_cpp.items()},
        }
