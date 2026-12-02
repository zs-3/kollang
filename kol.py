#!/usr/bin/env python3
import sys
import os
import subprocess
import shutil
from typing import List, Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from compiler.lexer import Lexer
from compiler.parser import Parser
from compiler.codegen import Codegen
from compiler.analyser import Analyser
from compiler.errors import KolError
from compiler.ast_nodes import ASTNode, FunctionDecl, Program, ScriptProgram, UseStmt
from compiler.packages import PackageContext

KOL_VERSION = "0.1.0-alpha"

try:
    from compiler.feature_guards import check_unimplemented_features
except ImportError:
    check_unimplemented_features = None

TARGET_COMPILERS = {
    "linux-x86_64": ("gcc", []),
    "linux-arm64": ("aarch64-linux-gnu-gcc", []),
    "macos-x86_64": ("clang", ["-arch", "x86_64"]),
    "macos-arm64": ("clang", ["-arch", "arm64"]),
}

def get_c_compiler() -> str:
    for cc in ["gcc", "clang", "tcc"]:
        if shutil.which(cc):
            return cc
    raise RuntimeError("No suitable C compiler (gcc, clang, tcc) found in PATH.")

def resolve_imports_and_parse(filepath: str, visited: set, pkg_ctx=None) -> List[ASTNode]:
    # pkg_ctx: PackageContext from `kit` (packages installed for this project),
    # consulted for `use <package>[.module]` after local files and std.
    abs_path = os.path.abspath(filepath)
    if abs_path in visited:
        return []
    visited.add(abs_path)

    if not os.path.exists(filepath):
        if os.path.exists(filepath + ".kol"):
            filepath = filepath + ".kol"
        else:
            return []

    with open(filepath, "r", encoding="utf-8") as f:
        source = f.read()

    lexer = Lexer(filepath, source)
    tokens = lexer.tokenize()

    parser = Parser(tokens, filepath)
    ast = parser.parse()

    nodes = []
    stmts_or_decls = []
    if isinstance(ast, ScriptProgram):
        stmts_or_decls = ast.statements
    elif isinstance(ast, Program):
        stmts_or_decls = ast.declarations

    for stmt in stmts_or_decls:
        if isinstance(stmt, UseStmt) and stmt.path:
            import_path = stmt.path
            dir_path = os.path.dirname(filepath)
            stmt_loc = getattr(stmt, 'location', None)

            resolved_file = None
            tried_paths = []
            pkg_detail = None
            pkg_hint = None

            if import_path.startswith("./") or import_path.startswith("../"):
                target_file = os.path.join(dir_path, import_path)
                if os.path.exists(target_file) and os.path.isfile(target_file):
                    resolved_file = target_file
                elif os.path.exists(target_file + ".kol") and os.path.isfile(target_file + ".kol"):
                    resolved_file = target_file + ".kol"
                else:
                    tried_paths = [target_file, target_file + ".kol"]
            else:
                local_target = os.path.join(dir_path, import_path)
                if os.path.exists(local_target) and os.path.isfile(local_target):
                    resolved_file = local_target
                elif os.path.exists(local_target + ".kol") and os.path.isfile(local_target + ".kol"):
                    resolved_file = local_target + ".kol"
                else:
                    parts = import_path.split(".")
                    if len(parts) == 2 and parts[0] == "std":
                        std_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "std"))
                        std_target = os.path.join(std_dir, f"{parts[1]}.kol")
                        if os.path.exists(std_target) and os.path.isfile(std_target):
                            resolved_file = std_target
                        else:
                            tried_paths = [std_target]
                    else:
                        tried_paths = [local_target, local_target + ".kol"]
                        if pkg_ctx is not None:
                            pkg_file, pkg_detail, pkg_hint = pkg_ctx.resolve(import_path, filepath)
                            if pkg_file:
                                resolved_file = pkg_file
                        else:
                            pkg_hint = (f"if '{import_path.split('.')[0]}' is a package, install it with "
                                        f"`kit add {import_path.split('.')[0]}` inside a project, "
                                        f"or `kit install -g {import_path.split('.')[0]}` for scripts")

            if resolved_file:
                imported_nodes = resolve_imports_and_parse(resolved_file, visited, pkg_ctx)

                if stmt.imports:
                    # Selective import: keep only the requested top-level
                    # declarations (by original name), and rename any that
                    # were given an alias via `name as alias`.
                    wanted = set(stmt.imports)
                    found = set()
                    filtered = []
                    for n in imported_nodes:
                        decl_name = getattr(n, "name", None)
                        if decl_name is not None and decl_name in wanted:
                            found.add(decl_name)
                            alias = stmt.aliases.get(decl_name)
                            if alias:
                                n.name = alias
                            filtered.append(n)
                        elif isinstance(n, UseStmt):
                            # Transitive imports from the target file itself
                            # still need to be pulled in so the selected
                            # declarations' own dependencies resolve.
                            filtered.append(n)
                    missing = wanted - found
                    if missing:
                        raise KolError(
                            f"'{', '.join(sorted(missing))}' not found in '{import_path}' "
                            f"(requested via selective import)",
                            location=stmt_loc,
                        )
                    nodes.extend(filtered)
                else:
                    nodes.extend(imported_nodes)
            else:
                tried_str = ", ".join(tried_paths)
                message = f"Cannot resolve import '{import_path}'. Tried: {tried_str}"
                if pkg_detail:
                    message += f"\n  {pkg_detail}"
                raise KolError(message, location=stmt_loc, hint=pkg_hint)
        else:
            nodes.append(stmt)

    return nodes

def check_duplicate_functions(nodes: List[ASTNode]) -> None:
    """Imports are flat, so two modules (or packages) defining the same top-level
    function would otherwise surface as an unreadable C redefinition error."""
    seen = {}
    for node in nodes:
        if not isinstance(node, FunctionDecl) or not node.name:
            continue
        loc = getattr(node, "location", None)
        if node.name in seen:
            first = seen[node.name]
            first_where = f"{first.filename}:{first.line}" if first else "another file"
            raise KolError(
                f"function '{node.name}' is defined twice: also defined at {first_where}",
                location=loc,
                hint="imports are flat, so every function name must be unique across all imported "
                     "modules and packages; import selectively with `use pkg: (name as other)` "
                     "to rename one of them",
            )
        seen[node.name] = loc


def compile_kol_to_c(kol_filepath: str, release_mode: bool = False, target: str = None, codegen_capture: Optional[List[Codegen]] = None) -> str:
    visited = set()
    pkg_ctx = PackageContext.find(kol_filepath)
    all_nodes = resolve_imports_and_parse(kol_filepath, visited, pkg_ctx)

    check_duplicate_functions(all_nodes)

    has_main = False
    for node in all_nodes:
        if hasattr(node, 'name') and getattr(node, 'name', '') == 'main':
            has_main = True
            break

    if has_main:
        combined_ast = Program(declarations=all_nodes)
    else:
        combined_ast = ScriptProgram(statements=all_nodes)

    if check_unimplemented_features is not None:
        errors = check_unimplemented_features(combined_ast)
        if errors:
            source_code = None
            if os.path.exists(kol_filepath):
                try:
                    with open(kol_filepath, "r", encoding="utf-8") as f:
                        source_code = f.read()
                except Exception:
                    pass
            raise errors[0]

    analyser = Analyser(kol_filepath)
    analyser.analyse(combined_ast)

    codegen = Codegen(kol_filepath, release_mode=release_mode, target=target)
    c_code = codegen.generate(combined_ast, release_mode=release_mode)
    if codegen_capture is not None:
        codegen_capture.append(codegen)
    return c_code

def cmd_run(args: List[str]):
    if not args:
        print("Error: expected file argument for 'kol run'")
        sys.exit(1)
    file_path = args[0]
    c_code = compile_kol_to_c(file_path)

    base_name = os.path.splitext(os.path.basename(file_path))[0]
    c_file = f"/tmp/{base_name}.c"
    bin_file = f"/tmp/{base_name}"

    with open(c_file, "w", encoding="utf-8") as f:
        f.write(c_code)

    cc = get_c_compiler()
    runtime_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "runtime"))

    sanitize = os.environ.get("KOL_SANITIZE", "").strip().lower()
    sanitize_flags = (["-fsanitize=address", "-fno-omit-frame-pointer", "-g"]
                      if sanitize in ("1", "address", "asan") else
                      ["-fsanitize=thread", "-fno-omit-frame-pointer", "-g"]
                      if sanitize in ("thread", "tsan") else [])
    comp_cmd = [cc, *sanitize_flags, "-I", runtime_dir, c_file, "-o", bin_file, "-lm", "-lpthread"]
    res = subprocess.run(comp_cmd, capture_output=True, text=True)
    if res.returncode != 0:
        print("C Compilation Error:")
        print(res.stderr)
        sys.exit(1)

    exec_res = subprocess.run([bin_file, *args[1:]], capture_output=False)
    sys.exit(exec_res.returncode)

def cmd_build(args: List[str]):
    if not args:
        print("Error: expected file argument for 'kol build'")
        sys.exit(1)
    release = False
    target = None
    file_path = ""

    i = 0
    while i < len(args):
        a = args[i]
        if a == "--release":
            release = True
        elif a == "--target":
            if i + 1 < len(args):
                target = args[i + 1]
                i += 1
            else:
                print("Error: --target requires a target name")
                sys.exit(1)
        elif a.startswith("--target="):
            target = a.split("=", 1)[1]
        else:
            file_path = a
        i += 1

    extra_flags = []
    cc = get_c_compiler()

    base_name = os.path.splitext(os.path.basename(file_path))[0]
    out_bin = f"./{base_name}"

    if target:
        if target not in TARGET_COMPILERS:
            print(f"Unknown target: {target}")
            print("Valid targets are:", ", ".join(sorted(TARGET_COMPILERS.keys())))
            sys.exit(1)

        target_cc, target_flags = TARGET_COMPILERS[target]
        if not shutil.which(target_cc):
            print(f"Cross compiler not found: {target_cc}")
            print(f"Please install {target_cc} to build for target {target}.")
            sys.exit(1)

        cc = target_cc
        extra_flags = target_flags
        out_bin = f"./{base_name}-{target}"

    c_code = compile_kol_to_c(file_path, release_mode=release, target=target)
    c_file = f"{base_name}.c"

    with open(c_file, "w", encoding="utf-8") as f:
        f.write(c_code)

    runtime_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "runtime"))
    sanitize = os.environ.get("KOL_SANITIZE", "").strip().lower()
    sanitize_flags = (["-fsanitize=address", "-fno-omit-frame-pointer", "-g"]
                      if sanitize in ("1", "address", "asan") else
                      ["-fsanitize=thread", "-fno-omit-frame-pointer", "-g"]
                      if sanitize in ("thread", "tsan") else [])
    if release:
        comp_cmd = [cc] + extra_flags + sanitize_flags + ["-O3", "-I", runtime_dir, "-o", out_bin, c_file, "-lm", "-lpthread"]
    else:
        comp_cmd = [cc] + extra_flags + sanitize_flags + ["-O2", "-I", runtime_dir, "-o", out_bin, c_file, "-lm", "-lpthread"]

    res = subprocess.run(comp_cmd, capture_output=True, text=True)
    if res.returncode != 0:
        print("C Compilation Error:")
        print(res.stderr)
        sys.exit(1)
    print(f"Built binary: {out_bin}")

def cmd_check(args: List[str]):
    show_copies = "--copies" in args or "--strict-copies" in args
    strict_copies = "--strict-copies" in args
    file_args = [a for a in args if a not in ("--copies", "--strict-copies")]
    if not file_args:
        print("Error: expected file argument for 'kol check'")
        sys.exit(1)
    file_path = file_args[0]
    captured = []
    try:
        compile_kol_to_c(file_path, codegen_capture=captured)
        sites = captured[0].implicit_copy_sites if captured else []
        if show_copies:
            for filename, line, column, type_key in sites:
                print(f"{filename}:{line}:{column}: implicit clone of '{type_key}'")
        if strict_copies and sites:
            print(f"error: --strict-copies rejected {len(sites)} implicit clone(s)")
            sys.exit(1)
        print("Check OK: Syntax and type analysis valid.")
    except KolError as e:
        print(e.format())
        sys.exit(1)

def cmd_test(args: List[str]) -> None:
    if not args:
        print("Usage: kol test <file.kol>")
        return
    filepath = args[0]
    if not os.path.exists(filepath):
        print(f"File not found: {filepath}")
        return

    with open(filepath, "r", encoding="utf-8") as f:
        source = f.read()

    tokens = Lexer(filepath, source).tokenize()
    ast = Parser(tokens, filepath).parse()
    gen = Codegen(filepath)

    c_code = gen.generate_test_runner(ast, source)

    c_file = filepath.replace(".kol", "_test.c")
    bin_file = filepath.replace(".kol", "_test")

    with open(c_file, "w", encoding="utf-8") as f:
        f.write(c_code)

    cc = get_c_compiler()
    runtime_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "runtime"))
    result = subprocess.run(
        [cc, "-O0", "-o", bin_file, c_file, "-I", runtime_dir, "-lm", "-lpthread"],
        capture_output=True, text=True)

    if result.returncode != 0:
        print("Compilation error:")
        print(result.stderr)
        if os.path.exists(c_file):
            os.remove(c_file)
        return

    run = subprocess.run([bin_file], capture_output=True, text=True)
    print(run.stdout)
    if os.path.exists(c_file):
        os.remove(c_file)
    if os.path.exists(bin_file):
        os.remove(bin_file)

def cmd_fmt(args: List[str]):
    if not args:
        print("Usage: kol fmt <file.kol>")
        return
    filepath = args[0]
    if not os.path.exists(filepath):
        print(f"File not found: {filepath}")
        return
    with open(filepath, encoding="utf-8") as f:
        source = f.read()
    lines = source.split("\n")
    output = []
    indent = 0
    INDENT_OPEN = {"fn","if","elif","else","for","while",
                   "loop","match","type","enum","interface",
                   "task","test","arena","system","when","select","case"}
    INDENT_CLOSE = {"end","elif","else","case"}
    for line in lines:
        s = line.strip()
        if not s:
            output.append("")
            continue
        first = s.split()[0] if s.split() else ""
        if first in INDENT_CLOSE:
            indent = max(0, indent - 1)
        output.append("    " * indent + s)
        if first in INDENT_OPEN and not s.endswith("end"):
            indent += 1
    result = "\n".join(output)
    with open(filepath, "w", encoding="utf-8") as f:
        f.write(result)
    print(f"Formatted {filepath}")

def cmd_version():
    print(f"Kol Programming Language v{KOL_VERSION}")

def main():
    if len(sys.argv) < 2:
        print("Usage: kol <command> [options] [file]")
        print("Commands: run, build, check, test, fmt, version")
        sys.exit(1)

    cmd = sys.argv[1]
    args = sys.argv[2:]

    try:
        if cmd == "run":
            cmd_run(args)
        elif cmd == "build":
            cmd_build(args)
        elif cmd == "check":
            cmd_check(args)
        elif cmd == "test":
            cmd_test(args)
        elif cmd == "fmt":
            cmd_fmt(args)
        elif cmd == "version":
            cmd_version()
        else:
            print(f"Unknown command: {cmd}")
            sys.exit(1)
    except KolError as e:
        print(e.format())
        sys.exit(1)

if __name__ == "__main__":
    main()
