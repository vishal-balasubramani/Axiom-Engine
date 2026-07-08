#!/usr/bin/env python
"""
EngToCpp Studio - command-line interface.

Thin argparse wrapper around eng_driver.run_source() / eng_structure.build()
so the same pipeline the web UI uses is also available from a terminal.

Examples:
    python eng.py hello.eng                  # compile and run
    python eng.py hello.eng --emit           # print the generated C++
    python eng.py hello.eng --tree           # print the block structure
    python eng.py hello.eng --sanitize       # run with ASan/UBSan enabled
"""

import argparse
import sys

import eng_driver
import eng_structure
from eng_diagnostics import Diagnostics


def _print_tree(nodes, indent=0):
    for node in nodes:
        print("  " * indent + f"[{node['role']}] {node['kind']} (line {node['n']}): {node['label']}")
        _print_tree(node["children"], indent + 1)


def cmd_tree(source: str) -> int:
    result = eng_structure.build(source)
    if not result["ok"]:
        diags = Diagnostics()
        for d in result["diagnostics"]:
            diags.items.append(_dict_to_diag(d))
        print(diags.render_text(), file=sys.stderr)
        return 1
    if not result["tree"]:
        print("(no blocks -- this program has no blueprint/if/while/etc. structure)")
        return 0
    _print_tree(result["tree"])
    return 0


def cmd_emit(source: str) -> int:
    # Transpile only -- never shells out to a compiler, so this works even
    # without g++ installed and returns instantly.
    result = eng_driver.transpile_source(source)
    if result.ok:
        print(result.cpp)
        return 0
    diags = Diagnostics()
    for d in result.diagnostics:
        diags.items.append(_dict_to_diag(d))
    print(diags.render_text(), file=sys.stderr)
    return 1


def cmd_run(source: str, args: argparse.Namespace) -> int:
    stdin_data = ""
    if args.stdin:
        with open(args.stdin, "r", encoding="utf-8") as f:
            stdin_data = f.read()

    result = eng_driver.run_source(
        source,
        stdin_data=stdin_data,
        sanitize=args.sanitize,
        run_timeout=args.run_timeout,
        compile_timeout=args.compile_timeout,
    )

    if result.stdout:
        sys.stdout.write(result.stdout)

    if result.ok:
        if args.verbose:
            print(f"[EngToCpp] {result.text_report}", file=sys.stderr)
        return 0

    use_color = not args.no_color
    diags = Diagnostics()
    for d in result.diagnostics:
        diags.items.append(_dict_to_diag(d))
    diags.hidden = result.hidden
    print(diags.render_text(use_color=use_color), file=sys.stderr)
    return 1


def _dict_to_diag(d: dict):
    from eng_diagnostics import Diagnostic
    return Diagnostic(
        severity=d.get("severity", "error"),
        eng_line=d.get("eng_line", 0),
        eng_text=d.get("eng_text", ""),
        caret_col=d.get("caret_col", 0),
        caret_len=d.get("caret_len", 0),
        problem=d.get("problem", ""),
        suggestion=d.get("suggestion", ""),
        raw=d.get("raw", ""),
        cpp_line=d.get("cpp_line", 0),
        fix_first=d.get("fix_first", False),
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="eng",
        description="EngToCpp Studio - transpile plain-English .eng source to C++ and run it.",
    )
    parser.add_argument("source", help="Path to the .eng source file.")
    parser.add_argument("--emit", action="store_true",
                        help="Print the generated C++ and exit (does not compile or run).")
    parser.add_argument("--tree", action="store_true",
                        help="Print the block structure map and exit (does not compile or run).")
    parser.add_argument("--sanitize", action="store_true",
                        help="Compile the run with -fsanitize=address,undefined -g.")
    parser.add_argument("--stdin", metavar="FILE",
                        help="Feed this file's contents to the program's stdin.")
    parser.add_argument("--run-timeout", type=int, default=8, metavar="SECONDS",
                        help="Abort the running program after this many seconds (default: 8).")
    parser.add_argument("--compile-timeout", type=int, default=20, metavar="SECONDS",
                        help="Abort compilation after this many seconds (default: 20).")
    parser.add_argument("--no-color", action="store_true",
                        help="Disable ANSI color in diagnostic output.")
    parser.add_argument("--verbose", action="store_true",
                        help="Print a one-line status after a successful run.")

    args = parser.parse_args()

    try:
        with open(args.source, "r", encoding="utf-8") as f:
            source = f.read()
    except OSError as e:
        print(f"Could not read '{args.source}': {e}", file=sys.stderr)
        return 1

    if args.emit:
        return cmd_emit(source)
    if args.tree:
        return cmd_tree(source)
    return cmd_run(source, args)


if __name__ == "__main__":
    raise SystemExit(main())
