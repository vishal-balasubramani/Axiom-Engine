"""
EngToCpp Studio - language extensions.

Drop-in module that imports engtocpp and monkeypatches new _cmd_* handlers
onto Translator, plus two small fixes to the base language (constructor
inheritance forwarding, and 'check' on a string). engtocpp.py itself is
never edited -- everything here is attached with setattr.

Importing this module is enough to activate the extensions: just make sure
it is imported once (e.g. by eng_driver.py) before any .eng source is
translated.
"""

import engtocpp
from engtocpp import (
    Translator, Frame, MappedLine, TYPE_MAP, KNOWN_COMMANDS,
    translate_math_expr,
)

# =====================================================================
# New vocabulary
# =====================================================================

KNOWN_COMMANDS.update({
    "size", "count", "largest", "smallest", "average", "clear",
    "convert", "uppercase", "lowercase", "slice",
})


def _cmd_size(self, tokens):
    lower = [t.lower() for t in tokens]
    if len(tokens) < 5 or lower[1] != "of" or "into" not in lower:
        self.err("expected 'size of <container> into <var>'.")
    into_i = lower.index("into")
    container = tokens[2]
    var = tokens[into_i + 1]
    self.emit(f"{var} = static_cast<int>({container}.size());")


def _cmd_count(self, tokens):
    lower = [t.lower() for t in tokens]
    if "in" not in lower or "into" not in lower:
        self.err("expected 'count <value> in <list> into <var>'.")
    in_i = lower.index("in")
    into_i = lower.index("into")
    value = translate_math_expr(" ".join(tokens[1:in_i]))
    container = tokens[in_i + 1]
    var = tokens[into_i + 1]
    self.need_algorithm = True
    self.emit(
        f"{var} = static_cast<int>(std::count({container}.begin(), "
        f"{container}.end(), {value}));"
    )


def _cmd_largest(self, tokens):
    lower = [t.lower() for t in tokens]
    if len(tokens) < 5 or lower[1] != "of" or "into" not in lower:
        self.err("expected 'largest of <list> into <var>'.")
    into_i = lower.index("into")
    container = tokens[2]
    var = tokens[into_i + 1]
    self.need_algorithm = True
    self.emit(f"{var} = *std::max_element({container}.begin(), {container}.end());")


def _cmd_smallest(self, tokens):
    lower = [t.lower() for t in tokens]
    if len(tokens) < 5 or lower[1] != "of" or "into" not in lower:
        self.err("expected 'smallest of <list> into <var>'.")
    into_i = lower.index("into")
    container = tokens[2]
    var = tokens[into_i + 1]
    self.need_algorithm = True
    self.emit(f"{var} = *std::min_element({container}.begin(), {container}.end());")


def _cmd_average(self, tokens):
    lower = [t.lower() for t in tokens]
    if len(tokens) < 5 or lower[1] != "of" or "into" not in lower:
        self.err("expected 'average of <list> into <var>'.")
    into_i = lower.index("into")
    container = tokens[2]
    var = tokens[into_i + 1]
    self.need_numeric = True
    self.emit(
        f"{var} = {container}.empty() ? 0.0 : "
        f"std::accumulate({container}.begin(), {container}.end(), 0.0) / {container}.size();"
    )


def _cmd_clear(self, tokens):
    if len(tokens) < 2:
        self.err("expected 'clear <container>'.")
    self.emit(f"{tokens[1]}.clear();")


_CONVERT_TARGETS = {
    "number": "int", "int": "int", "integer": "int",
    "decimal": "double", "double": "double", "float": "double",
    "text": "std::string", "string": "std::string",
}


def _cmd_convert(self, tokens):
    lower = [t.lower() for t in tokens]
    if "into" not in lower or "to" not in lower:
        self.err("expected 'convert <expr> to number/decimal/text into <var>'.")
    into_i = lower.index("into")
    if into_i < 2 or lower[into_i - 2] != "to":
        self.err("expected 'convert <expr> to number/decimal/text into <var>'.")
    type_word = lower[into_i - 1]
    var = tokens[into_i + 1]
    expr = translate_math_expr(" ".join(tokens[1:into_i - 2]))
    if not expr:
        self.err("'convert' needs a value before 'to'.")
    if type_word not in _CONVERT_TARGETS:
        self.err(f"unknown convert target '{type_word}'. Use number, decimal, or text.")
    kind = _CONVERT_TARGETS[type_word]
    if kind == "int":
        self.emit(f"{var} = std::stoi({expr});")
    elif kind == "double":
        self.emit(f"{var} = std::stod({expr});")
    else:
        self.emit(f"{var} = std::to_string({expr});")


def _cmd_uppercase(self, tokens):
    if len(tokens) < 2:
        self.err("expected 'uppercase <text variable>'.")
    var = tokens[1]
    self.need_algorithm = True
    self.need_cctype = True
    self.emit(
        f"std::transform({var}.begin(), {var}.end(), {var}.begin(), "
        f"[](unsigned char c) {{ return std::toupper(c); }});"
    )


def _cmd_lowercase(self, tokens):
    if len(tokens) < 2:
        self.err("expected 'lowercase <text variable>'.")
    var = tokens[1]
    self.need_algorithm = True
    self.need_cctype = True
    self.emit(
        f"std::transform({var}.begin(), {var}.end(), {var}.begin(), "
        f"[](unsigned char c) {{ return std::tolower(c); }});"
    )


def _cmd_slice(self, tokens):
    lower = [t.lower() for t in tokens]
    if "from" not in lower or "to" not in lower or "into" not in lower:
        self.err("expected 'slice <text> from <a> to <b> into <var>'.")
    from_i, to_i, into_i = lower.index("from"), lower.index("to"), lower.index("into")
    text = tokens[1]
    a = translate_math_expr(" ".join(tokens[from_i + 1:to_i]))
    b = translate_math_expr(" ".join(tokens[to_i + 1:into_i]))
    var = tokens[into_i + 1]
    self.emit(f"{var} = {text}.substr({a}, ({b})-({a}));")


# ---- numeric 'for' loops (reuse the 'foreach' frame kind so the existing
# validator/finish logic needs no changes) ---------------------------------

_orig_cmd_for = Translator._cmd_for


def _cmd_for(self, tokens):
    lower = [t.lower() for t in tokens]
    if len(tokens) > 1 and lower[1] == "each":
        return _orig_cmd_for(self, tokens)

    if len(tokens) < 5 or lower[2] != "from":
        self.err(
            "expected 'for each <item> in <list>', 'for <var> from <a> to <b> "
            "[by <step>]', or 'for <var> from <a> down to <b> [by <step>]'."
        )

    var = tokens[1]
    is_down = "down" in lower and lower.index("down") < (
        lower.index("to") if "to" in lower else len(lower)
    )
    if is_down:
        down_i = lower.index("down")
        if down_i + 1 >= len(tokens) or lower[down_i + 1] != "to":
            self.err("expected 'for <var> from <a> down to <b> [by <step>]'.")
        to_i = down_i + 1
        a = translate_math_expr(" ".join(tokens[3:down_i]))
    else:
        if "to" not in lower:
            self.err("expected 'for <var> from <a> to <b> [by <step>]'.")
        to_i = lower.index("to")
        a = translate_math_expr(" ".join(tokens[3:to_i]))

    if "by" in lower:
        by_i = lower.index("by")
        b = translate_math_expr(" ".join(tokens[to_i + 1:by_i]))
        step = translate_math_expr(" ".join(tokens[by_i + 1:]))
    else:
        b = translate_math_expr(" ".join(tokens[to_i + 1:]))
        step = "1"

    if not a or not b:
        self.err("expected 'for <var> from <a> to <b> [by <step>]'.")

    indent = self._indent()
    if is_down:
        self.emit_raw(indent + f"for (int {var} = {a}; {var} >= {b}; {var} -= {step}) {{")
    else:
        self.emit_raw(indent + f"for (int {var} = {a}; {var} < {b}; {var} += {step}) {{")
    self._push(Frame(kind="foreach", opener_indent=indent))


# =====================================================================
# _compute_includes: pull in <algorithm>/<numeric>/<cctype> for the new
# commands, via need_* flags (need_numeric already existed upstream;
# need_algorithm/need_cctype are new, read with getattr so no __init__
# change is required).
# =====================================================================

_orig_compute_includes = Translator._compute_includes


def _compute_includes(self):
    inc = _orig_compute_includes(self)
    if getattr(self, "need_algorithm", False):
        inc.add("<algorithm>")
    if getattr(self, "need_cctype", False):
        inc.add("<cctype>")
    return inc


# =====================================================================
# Fix 1: constructor inheritance. A 'blueprint' that 'extends' a parent
# and declares no 'setup' of its own gets 'using Parent::Parent;' so
# 'create Child x with ...' can reach the parent's constructor.
# =====================================================================

_orig_flush_class = Translator._flush_class


def _flush_class(self, name):
    class_name, parents, bp_line, template_param = self.class_headers[name]
    if parents and name not in self.class_ctor_arity:
        for p in parents:
            if p in self.class_ctor_arity:
                self.class_bodies[name].insert(
                    1, MappedLine(f"  using {p}::{p};", bp_line))
                break
    return _orig_flush_class(self, name)


# =====================================================================
# Fix 2: 'check' on a string. A C++ switch rejects non-integral/enum
# types, so a 'check <var>' whose subject was 'create'd as text compiles
# to an if/else-if chain over its 'case' values instead of a switch.
#
# Type tracking is deliberately simple: it remembers the type most
# recently given to a name by a scalar 'create <type> <name> ...'
# statement (flat, unscoped -- the same simplification the base
# transpiler already uses for container_types).
# =====================================================================

_orig_cmd_create = Translator._cmd_create


def _cmd_create(self, tokens):
    if not hasattr(self, "var_types"):
        self.var_types = {}
    _orig_cmd_create(self, tokens)
    if len(tokens) < 3:
        return
    kind = tokens[1].lower()
    if kind not in TYPE_MAP:
        return
    is_no_value = len(tokens) == 3
    is_with_value = len(tokens) >= 5 and tokens[3].lower() in ("is", "=")
    if is_no_value or is_with_value:
        self.var_types[tokens[2]] = TYPE_MAP[kind]


_orig_cmd_check = Translator._cmd_check
_orig_cmd_case = Translator._cmd_case
_orig_cmd_default = Translator._cmd_default
_orig_cmd_finish = Translator._cmd_finish


def _cmd_check(self, tokens):
    lower = [t.lower() for t in tokens]
    is_file_check = (
        len(tokens) > 1 and lower[1] == "if" and "file" in lower
        and "exists" in lower and "into" in lower
    )
    if is_file_check or len(tokens) < 2:
        return _orig_cmd_check(self, tokens)

    subject = tokens[1]
    subject_type = getattr(self, "var_types", {}).get(subject)
    if subject_type != "std::string":
        return _orig_cmd_check(self, tokens)

    indent = self._indent()
    frame = Frame(kind="switch", opener_indent=indent)
    frame.is_string_switch = True
    frame.string_subject = subject
    frame.case_open = False
    self._push(frame)


def _cmd_case(self, tokens):
    if not self.stack or self.stack[-1].kind != "switch":
        self.err("'case' must be inside a 'check' block.")
    frame = self.stack[-1]
    if not getattr(frame, "is_string_switch", False):
        return _orig_cmd_case(self, tokens)

    if len(tokens) < 2:
        self.err("expected 'case <value>'.")
    target = self._current_target()
    cond = f"{frame.string_subject} == {tokens[1]}"
    if frame.case_open:
        target.append(MappedLine(frame.opener_indent + f"}} else if ({cond}) {{", self.line_no))
    else:
        target.append(MappedLine(frame.opener_indent + f"if ({cond}) {{", self.line_no))
        frame.case_open = True
    frame.in_case = True


def _cmd_default(self, tokens):
    if not self.stack or self.stack[-1].kind != "switch":
        self.err("'default' must be inside a 'check' block.")
    frame = self.stack[-1]
    if not getattr(frame, "is_string_switch", False):
        return _orig_cmd_default(self, tokens)

    target = self._current_target()
    if frame.case_open:
        target.append(MappedLine(frame.opener_indent + "} else {", self.line_no))
    else:
        target.append(MappedLine(frame.opener_indent + "if (true) {", self.line_no))
        frame.case_open = True
    frame.in_case = True


def _cmd_finish(self, tokens):
    lower = [t.lower() for t in tokens]
    if (len(lower) > 1 and lower[1] == "check" and self.stack
            and self.stack[-1].kind == "switch"
            and getattr(self.stack[-1], "is_string_switch", False)):
        target = self._current_target()
        frame = self._pop("switch")
        if frame.case_open:
            target.append(MappedLine(frame.opener_indent + "}", self.line_no))
        return
    return _orig_cmd_finish(self, tokens)


# =====================================================================
# Attach everything
# =====================================================================

for _name, _fn in [
    ("_cmd_size", _cmd_size),
    ("_cmd_count", _cmd_count),
    ("_cmd_largest", _cmd_largest),
    ("_cmd_smallest", _cmd_smallest),
    ("_cmd_average", _cmd_average),
    ("_cmd_clear", _cmd_clear),
    ("_cmd_convert", _cmd_convert),
    ("_cmd_uppercase", _cmd_uppercase),
    ("_cmd_lowercase", _cmd_lowercase),
    ("_cmd_slice", _cmd_slice),
    ("_cmd_for", _cmd_for),
    ("_compute_includes", _compute_includes),
    ("_flush_class", _flush_class),
    ("_cmd_create", _cmd_create),
    ("_cmd_check", _cmd_check),
    ("_cmd_case", _cmd_case),
    ("_cmd_default", _cmd_default),
    ("_cmd_finish", _cmd_finish),
]:
    setattr(Translator, _name, _fn)
