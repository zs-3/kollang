from typing import List, Set, Dict, Optional, Tuple
import platform as _platform
import sys as _sys
from compiler.ast_nodes import *
from compiler.errors import KolError
from compiler.ownership_liveness import OwnershipLiveness
from compiler.ownership import OwnershipAtom, OwnershipMode, OwnershipPlanner, StoreAction, choose_store_action

C_KEYWORDS = {
    "double", "float", "int", "char", "long", "short",
    "void", "auto", "register", "static", "extern",
    "const", "volatile", "signed", "unsigned", "struct",
    "union", "enum", "typedef", "goto", "sizeof",
    "return", "break", "continue", "switch", "case",
    "default", "for", "while", "do", "if", "else"
}

class Codegen:
    def __init__(self, filename: str, release_mode: bool = False, target: Optional[str] = None):
        self.filename = filename
        self.release_mode = release_mode
        self.target = target
        self.code: List[str] = []
        self.global_consts: List[str] = []
        self.type_decls: List[str] = []
        self.proto_decls: List[str] = []
        self.helper_funcs: List[str] = []
        self.indent_level = 0
        self.temp_var_count = 0
        self.lambda_count = 0
        self.var_types: Dict[str, str] = {}
        self.func_ret_types: Dict[str, str] = {}
        self.function_param_decls: Dict[str, List[Param]] = {}
        self.fallible_fns: set = set()
        self.cur_fn_fallible: bool = False
        self.current_fallible_return_key: Optional[str] = None
        self.list_type_hint: Optional[str] = None
        self.struct_fields: Dict[str, List[tuple]] = {}
        self.struct_field_keys: Dict[str, List[Tuple[str, str]]] = {}
        self.enum_field_keys: Dict[str, Dict[str, List[Tuple[str, str]]]] = {}
        self.ownership_type_helpers: Set[str] = set()
        self.ownership_array_helpers: Set[str] = set()
        self.ownership_callback_helpers: Set[str] = set()
        self.ownership_proto_set: Set[str] = set()
        self.ownership_helper_funcs: List[str] = []
        self.nested_type_registry: Dict[str, str] = {}
        self.type_impl_methods: Dict[str, Dict[str, str]] = {}
        self.type_constants: Dict[str, Dict[str, str]] = {}
        self.enum_defs: Dict[str, EnumDecl] = {}
        self.generic_func_defs: Dict[str, FunctionDecl] = {}
        self.generic_instances: Set[Tuple[str, str]] = set()
        self.extern_fns: Dict[str, str] = {}
        self.extern_headers: Set[str] = set()
        self.task_param_names: Dict[str, List[str]] = {}
        self.task_decls: Dict[str, FunctionDecl] = {}
        self.task_wrappers: Set[str] = set()
        self.uses_conc: bool = False
        self.in_system_block: bool = False
        self.current_type_name: Optional[str] = None
        self.defer_stack: List[List[ASTNode]] = []
        self.scope_stack: List[List[Tuple[str, str]]] = [[]]
        self.scope_var_type_stack: List[Dict[str, str]] = []
        self.scope_moved_state_stack: List[Set[str]] = []
        self.scope_binding_names_stack: List[Set[str]] = []
        self.active_arena_vars: List[str] = []
        self.loop_scope_depths: List[int] = []
        self.loop_arena_depths: List[int] = []
        self.last_use_expr_ids: Set[int] = set()
        self.branch_alternative_expr_ids: Set[int] = set()
        self.branch_move_entry_stack: List[Set[str]] = []
        self.moved_owned_vars: Set[str] = set()
        self.fallible_result_context: int = 0
        self.ownership_planner = OwnershipPlanner()
        self.global_mut_vars: Set[str] = set()
        self.mutable_vars: Set[str] = set()
        self.scope_mutability_stack: List[Set[str]] = []
        self.concurrent_callable_keys: Set[str] = set()
        self.current_fn_concurrent: bool = False
        self.current_fn_param_names: Set[str] = set()

    def _push_scope(self):
        self.scope_stack.append([])
        self.scope_mutability_stack.append(set(self.mutable_vars))
        self.scope_var_type_stack.append(dict(self.var_types))
        self.scope_moved_state_stack.append(set(self.moved_owned_vars))
        self.scope_binding_names_stack.append(set())

    def _register_scope_binding(self, name: str):
        if self.scope_binding_names_stack:
            self.scope_binding_names_stack[-1].add(name)
        self.moved_owned_vars.discard(name)
        # A newly introduced binding shadows any moved outer binding with the
        # same spelling. Its own reads start valid; scope exit restores the
        # outer binding's state from the snapshot.
        self.moved_owned_vars.discard(name)

    def _restore_scope_bindings(self, scope_vars: List[Tuple[str, str]]):
        # moved_owned_vars is keyed by source spelling, so any local binding
        # (including a borrowed loop/pattern binding with no destructor) that
        # shadows an outer name must restore the outer moved state at scope exit.
        entry_moved = self.scope_moved_state_stack.pop() if self.scope_moved_state_stack else set()
        entry_mutability = self.scope_mutability_stack.pop() if self.scope_mutability_stack else set()
        binding_names = (
            self.scope_binding_names_stack.pop()
            if self.scope_binding_names_stack else
            {var_name for var_name, _type_key in scope_vars}
        )
        for name in binding_names:
            if name in entry_moved:
                self.moved_owned_vars.add(name)
            else:
                self.moved_owned_vars.discard(name)
        if self.scope_var_type_stack:
            self.var_types = self.scope_var_type_stack.pop()
        self.mutable_vars = entry_mutability

    def _pop_scope_without_cleanup(self):
        if not self.scope_stack:
            return
        scope_vars = self.scope_stack.pop()
        self._restore_scope_bindings(scope_vars)

    def _pop_and_emit_cleanup(self, skip_var: Optional[str] = None):
        if not self.scope_stack:
            return
        scope_vars = self.scope_stack.pop()
        for var_name, type_key in reversed(scope_vars):
            if skip_var and var_name == skip_var:
                continue
            self._emit_cleanup_for(var_name, type_key)
        self._restore_scope_bindings(scope_vars)

    def _emit_all_active_scope_cleanups(self, skip_var: Optional[str] = None):
        for scope_vars in reversed(self.scope_stack):
            for var_name, type_key in reversed(scope_vars):
                if skip_var and var_name == skip_var:
                    continue
                self._emit_cleanup_for(var_name, type_key)
        # Region storage must outlive destructors for locals that refer to it.
        for arena_name in reversed(self.active_arena_vars):
            self._emit(f"kol_arena_free(&{arena_name});")

    def _emit_loop_scope_cleanups(self):
        if not self.loop_scope_depths:
            return
        loop_start_depth = self.loop_scope_depths[-1]
        for scope_vars in reversed(self.scope_stack[loop_start_depth:]):
            for var_name, type_key in reversed(scope_vars):
                self._emit_cleanup_for(var_name, type_key)
        arena_depth = self.loop_arena_depths[-1] if self.loop_arena_depths else len(self.active_arena_vars)
        for arena_name in reversed(self.active_arena_vars[arena_depth:]):
            self._emit(f"kol_arena_free(&{arena_name});")

    # ------------------------------------------------------------------
    # Type keys for the concurrency types
    #   channel(T) -> "channel_<T>"   future(T) -> "future_<T>"
    #   mutex      -> "mutex"          atomic    -> "atomic"
    #   [T]        -> "list_<T>"
    # ------------------------------------------------------------------
    HANDLE_NAMES = ("channel", "future", "mutex", "atomic", "weak")

    def _tkey(self, ta, allow_fallible: bool = False) -> str:
        if ta is None:
            return "int"
        n = ta.name
        if ta.is_fallible and not allow_fallible:
            raise KolError("fallible types are only valid as function return types", ta.location)
        if ta.is_optional:
            optional_keys = {"str": "KolOptStr", "int": "KolOptInt", "float": "KolOptFloat"}
            if n not in optional_keys:
                raise KolError(f"optional values of type '{n}' are not supported", ta.location)
            return optional_keys[n]
        if n in ("channel", "future"):
            inner = self._tkey(ta.generic_args[0]) if ta.generic_args else "int"
            return f"{n}_{inner}"
        if n == "weak":
            if len(ta.generic_args) != 1:
                raise KolError("weak<T> requires exactly one shared-handle type", ta.location)
            inner = self._tkey(ta.generic_args[0])
            if not self._is_handle_key(inner):
                raise KolError("weak<T> can only wrap channel, future, mutex, or atomic", ta.location)
            return f"weak_{inner}"
        if n == "list":
            return f"list_{self._tkey(ta.generic_args[0])}" if ta.generic_args else "list_int"
        if n == "map":
            return "KolMap_si"
        return n

    def _is_handle_key(self, k: str) -> bool:
        return k.startswith("channel_") or k.startswith("future_") or k in ("mutex", "atomic")

    @staticmethod
    def _is_weak_key(k: str) -> bool:
        return k.startswith("weak_")

    def _ctype_of_key(self, k: str) -> str:
        if k == "int": return "int64_t"
        if k == "float": return "double"
        if k == "bool": return "bool"
        if k == "str": return "KolStr"
        if k == "ptr": return "void*"
        if k.startswith("channel_") or k == "channel": return "KolChannel*"
        if k.startswith("future_") or k == "future": return "KolFuture*"
        if k.startswith("weak_") or k == "weak": return "KolWeak"
        if k == "mutex": return "KolMutex*"
        if k == "atomic": return "KolAtomic*"
        if k.startswith("list") or k == "kol_array_t": return "kol_array_t"
        if k in ("map", "KolMap_si"): return "KolMap_si"
        return k

    @staticmethod
    def _nested_list_info(type_key: str):
        """Return (depth, leaf type) for nested scalar arrays, else None."""
        depth = 0
        key = type_key
        while key.startswith("list_"):
            depth += 1
            key = key[5:]
        if depth >= 2 and key in ("str", "int", "float", "bool"):
            return depth, key
        return None

    def _nested_list_call_args(self, type_key: str):
        info = self._nested_list_info(type_key)
        if not info:
            return None
        depth, leaf = info
        leaf_kind = 1 if leaf == "str" else 0
        return depth, leaf_kind

    def _emit_cleanup_for(self, var_name: str, type_key: str):
        if var_name in self.moved_owned_vars:
            return
        # Scope entries normally contain source identifiers. Compiler-owned
        # temporaries already carry their final C name and must not be prefixed
        # with another "_kol_".
        safe_name = var_name if var_name.startswith("_kol_") else self._safe_c_name(var_name)
        for line in self._release_lines(safe_name, type_key):
            self._emit(line)

    @staticmethod
    def _root_binding_name(expr: ASTNode) -> Optional[str]:
        """Return the binding owning a field/index receiver, if any."""
        while isinstance(expr, (FieldAccess, IndexExpr)):
            expr = expr.target
        return expr.name if isinstance(expr, Ident) else None

    def _require_mutable_binding(self, name: str, location, operation: str):
        if name == "self" or name in self.mutable_vars:
            return
        raise KolError(
            f"cannot {operation} through immutable binding '{name}'",
            location,
            hint=f"declare '{name}' with 'mut' or pass it to a 'mut' parameter",
        )

    def _is_borrowed_expr(self, e: ASTNode) -> bool:
        """True when evaluating e yields a value some variable still owns."""
        return isinstance(e, (Ident, IndexExpr, FieldAccess))

    def _is_last_use(self, expr: ASTNode) -> bool:
        return isinstance(expr, Ident) and id(expr) in self.last_use_expr_ids

    def _ownership_atom(self, expr: ASTNode, type_key: str) -> OwnershipAtom:
        if not self._owns_value(type_key):
            mode = OwnershipMode.TRIVIAL
        elif self._is_borrowed_expr(expr):
            # Shared handles retain their runtime sharing class while the atom
            # remains a borrow of someone else's strong owner.
            mode = OwnershipMode.SHARED if self._is_handle_key(type_key) else OwnershipMode.BORROWED
        elif self._is_weak_key(type_key):
            mode = OwnershipMode.OWNED
        elif self._is_handle_key(type_key):
            mode = OwnershipMode.SHARED
        else:
            mode = OwnershipMode.OWNED
        return OwnershipAtom(
            type_key=type_key,
            mode=mode,
            source_name=expr.name if isinstance(expr, Ident) else None,
            last_use=self._is_last_use(expr),
        )

    def _can_move_from_ident(self, expr: ASTNode, target_name: str, type_key: str) -> bool:
        if not isinstance(expr, Ident) or expr.name == target_name:
            return False
        local_owner = expr.name in self.var_types and self._is_local_var(expr.name)
        atom = self._ownership_atom(expr, type_key)
        action = choose_store_action(
            owns_resources=self._owns_value(type_key),
            borrowed=self._is_borrowed_expr(expr),
            local_owner=local_owner,
            last_use=atom.last_use,
        )
        return action == StoreAction.MOVE

    def _zero_moved_source(self, source_name: str, type_key: str):
        source_c = self._safe_c_name(source_name)
        if self._is_handle_key(type_key):
            zero = "NULL"
        else:
            c_type = self._ctype_of_key(type_key)
            zero = f"({c_type}){{0}}"
        self._emit(f"{source_c} = {zero};")
        self.moved_owned_vars.add(source_name)

    def _proto_ret_ctype(self, decl: FunctionDecl) -> str:
        rt = "void"
        if decl.return_type:
            n = decl.return_type.name
            if decl.return_type.is_fallible:
                rt = "KolResult"
            elif decl.return_type.is_optional:
                if n == "str": rt = "KolOptStr"
                elif n == "float": rt = "KolOptFloat"
                else: rt = "KolOptInt"
            elif n in self.HANDLE_NAMES:
                rt = self._ctype_of_key(self._tkey(decl.return_type))
            elif n == "str": rt = "KolStr"
            elif n == "float": rt = "double"
            elif n == "bool": rt = "bool"
            elif n == "int": rt = "int64_t"
            elif n == "list": rt = "kol_array_t"
            elif n == "map": rt = "KolMap_si"
            else: rt = n
        return rt

    def _param_pointer(self, p) -> bool:
        if p.is_mut:
            return True
        if not p.type_annot:
            return False
        key = self._tkey(p.type_annot)
        return self._owns_value(key) and not self._is_handle_key(key) and not self._is_weak_key(key)

    def _proto_param_ctype(self, p) -> str:
        pt = "int64_t"
        if p.type_annot:
            n = p.type_annot.name
            if p.type_annot.is_optional: pt = self._ctype_of_key(self._tkey(p.type_annot))
            elif n in self.HANDLE_NAMES: pt = self._ctype_of_key(self._tkey(p.type_annot))
            elif n == "str": pt = "KolStr"
            elif n == "float": pt = "double"
            elif n == "bool": pt = "bool"
            elif n == "int": pt = "int64_t"
            elif n == "list": pt = "kol_array_t"
            elif n == "map": pt = "KolMap_si"
            else: pt = n
        if self._param_pointer(p):
            return f"{'' if p.is_mut else 'const '}{pt} *"
        return pt

    def _emit(self, line: str):
        indent = "    " * self.indent_level
        self.code.append(f"{indent}{line}")

    def _safe_c_name(self, name: str) -> str:
        if name == "self":
            return "self"
        if name in C_KEYWORDS:
            return f"_kol_var_{name}"
        return f"_kol_{name}"

    def _temp_var(self, prefix: str = "tmp") -> str:
        self.temp_var_count += 1
        return f"_kol_{prefix}_{self.temp_var_count}"

    def _build_ownership_planner(self, nodes: List[ASTNode]):
        type_decls: List[TypeDecl] = []
        enum_decls: List[EnumDecl] = []

        def visit(node):
            if isinstance(node, TypeDecl):
                type_decls.append(node)
                for nested in node.nested_types:
                    visit(nested)
            elif isinstance(node, EnumDecl):
                enum_decls.append(node)
            elif isinstance(node, WhenStmt):
                branch = self._eval_when_branch(node)
                if branch:
                    for child in branch:
                        visit(child)

        for node in nodes:
            visit(node)
        self.ownership_planner = OwnershipPlanner(type_decls, enum_decls)

    def _collect_type_decl(self, decl: TypeDecl, prefix: str = ""):
        effective_name = decl.c_name if decl.c_name else (f"{prefix}{decl.name}" if prefix else decl.name)
        if prefix:
            self.nested_type_registry[f"{prefix[:-1]}.{decl.name}"] = effective_name

        for n_type in decl.nested_types:
            self._collect_type_decl(n_type, prefix=f"{effective_name}_")

        fields = []
        field_keys = []
        field_decls = []
        for f in decl.fields:
            fn = f.name
            fkey = self._tkey(f.type_annot) if f.type_annot else "int"
            ft = self._ctype_of_key(fkey)
            fields.append((fn, ft))
            field_keys.append((fn, fkey))
            field_decls.append(f"    {ft} {fn};")
        self.struct_fields[effective_name] = fields
        self.struct_field_keys[effective_name] = field_keys
        self.type_decls.append(f"typedef struct {{\n" + "\n".join(field_decls) + f"\n}} {effective_name};")

        if effective_name not in self.type_impl_methods:
            self.type_impl_methods[effective_name] = {}
        for m in decl.methods:
            self.type_impl_methods[effective_name][m.name] = m.return_type.name if m.return_type else "void"
        for impl_b in decl.impls:
            for m in impl_b.methods:
                self.type_impl_methods[effective_name][m.name] = m.return_type.name if m.return_type else "void"

        if effective_name not in self.type_constants:
            self.type_constants[effective_name] = {}

        for c in decl.constants:
            c_type = "double" if isinstance(c.value, FloatLit) else ("KolStr" if isinstance(c.value, (StrLit, StrInterp)) else "int64_t")
            if c.type_annot:
                cn = c.type_annot.name
                if cn == "float": c_type = "double"
                elif cn == "str": c_type = "KolStr"
                elif cn == "bool": c_type = "bool"
                elif cn == "int": c_type = "int64_t"
                else: c_type = cn
            val_c = self._gen_expr(c.value)
            const_var = f"_kol_{effective_name}_{c.name}"
            self.type_decls.append(f"static const {c_type} {const_var} = {val_c};")
            self.type_constants[effective_name][c.name] = c_type

    def _gen_proto_decls_for_type(self, decl: TypeDecl):
        for n_type in decl.nested_types:
            self._gen_proto_decls_for_type(n_type)

        effective_name = decl.c_name if decl.c_name else decl.name
        for m in decl.methods:
            rt = "void"
            if m.return_type:
                if m.return_type.name == "str": rt = "KolStr"
                elif m.return_type.name == "float": rt = "double"
                elif m.return_type.name == "bool": rt = "bool"
                elif m.return_type.name == "int": rt = "int64_t"
                else: rt = m.return_type.name

            params_code = [f"{effective_name}* self"]
            for p in m.params:
                pt = "int64_t"
                if p.type_annot:
                    if p.type_annot.name == "str": pt = "KolStr"
                    elif p.type_annot.name == "float": pt = "double"
                    elif p.type_annot.name == "bool": pt = "bool"
                    elif p.type_annot.name == "int": pt = "int64_t"
                    else: pt = p.type_annot.name
                params_code.append(f"{pt} _kol_{p.name}")
            p_str = ", ".join(params_code)
            self.proto_decls.append(f"{rt} _kol_method_{effective_name}_{m.name}({p_str});")

        for impl_b in decl.impls:
            for m in impl_b.methods:
                rt = "void"
                if m.return_type:
                    if m.return_type.name == "str": rt = "KolStr"
                    elif m.return_type.name == "float": rt = "double"
                    elif m.return_type.name == "bool": rt = "bool"
                    elif m.return_type.name == "int": rt = "int64_t"
                    else: rt = m.return_type.name

                params_code = [f"{effective_name}* self"]
                for p in m.params:
                    pt = "int64_t"
                    if p.type_annot:
                        if p.type_annot.name == "str": pt = "KolStr"
                        elif p.type_annot.name == "float": pt = "double"
                        elif p.type_annot.name == "bool": pt = "bool"
                        elif p.type_annot.name == "int": pt = "int64_t"
                        elif p.type_annot.name == "list": pt = "kol_array_t"
                        else: pt = p.type_annot.name
                    params_code.append(f"{pt} _kol_{p.name}")
                p_str = ", ".join(params_code)
                self.proto_decls.append(f"{rt} _kol_impl_{impl_b.interface_name}_{effective_name}_{m.name}({p_str});")
                self.proto_decls.append(f"{rt} _kol_method_{effective_name}_{m.name}({p_str});")

    def _gen_type_decl_methods(self, decl: TypeDecl):
        for n_type in decl.nested_types:
            self._gen_type_decl_methods(n_type)
        effective_name = decl.c_name if decl.c_name else decl.name
        self.current_type_name = effective_name
        for m in decl.methods:
            self._gen_method_decl(effective_name, m)
        for impl_b in decl.impls:
            for m in impl_b.methods:
                self._gen_method_decl(effective_name, m, impl_interface=impl_b.interface_name)
        self.current_type_name = None

    def _host_platform(self) -> str:
        if self.target:
            if self.target.startswith("linux-"): return "linux"
            if self.target.startswith("macos-"): return "macos"
            if self.target.startswith("windows-"): return "windows"
        if _sys.platform.startswith("linux"):
            return "linux"
        if _sys.platform == "darwin":
            return "macos"
        if _sys.platform.startswith(("win32", "cygwin")):
            return "windows"
        return _sys.platform.lower()

    def _host_arch(self) -> str:
        if self.target and self.target.endswith("x86_64"): return "x86_64"
        if self.target and self.target.endswith("arm64"): return "arm64"
        machine = _platform.machine().lower()
        if machine in ("amd64", "x64", "x86_64"):
            return "x86_64"
        if machine in ("aarch64", "arm64"):
            return "arm64"
        if machine in ("i386", "i486", "i586", "i686", "x86"):
            return "x86"
        return machine

    def _eval_when_cond(self, cond: ASTNode) -> bool:
        return bool(self._eval_when_expr(cond))

    def _eval_when_expr(self, expr: ASTNode) -> Any:
        if isinstance(expr, Ident):
            if expr.name == "PLATFORM": return self._host_platform()
            if expr.name == "ARCH": return self._host_arch()
            if expr.name == "RELEASE": return self.release_mode
            if expr.name == "DEBUG": return not self.release_mode
            return expr.name
        if isinstance(expr, StrLit): return expr.value
        if isinstance(expr, BoolLit): return expr.value
        if isinstance(expr, IntLit): return expr.value
        if isinstance(expr, UnaryOp):
            if expr.op in ("not", "!"):
                return not bool(self._eval_when_expr(expr.operand))
            if expr.op == "-":
                return -self._eval_when_expr(expr.operand)
            return None
        if isinstance(expr, BinOp):
            if expr.op == "and":
                return bool(self._eval_when_expr(expr.left)) and bool(self._eval_when_expr(expr.right))
            if expr.op == "or":
                return bool(self._eval_when_expr(expr.left)) or bool(self._eval_when_expr(expr.right))
            left_v = self._eval_when_expr(expr.left)
            right_v = self._eval_when_expr(expr.right)
            if expr.op == "==": return left_v == right_v
            if expr.op == "!=": return left_v != right_v
            return None
        return None

    def _eval_when_branch(self, stmt: WhenStmt) -> List[ASTNode]:
        cond_val = self._eval_when_cond(stmt.condition)
        if cond_val:
            return stmt.then_branch
        elif stmt.else_branch:
            return stmt.else_branch
        return []

    def _collect_declarations(self, nodes: List[ASTNode]):
        for decl in nodes:
            if isinstance(decl, VarDecl) and decl.is_const:
                self._gen_var_decl(decl, global_scope=True)
            elif isinstance(decl, ExternDecl):
                self.extern_fns[decl.name] = decl.name
                if decl.return_type and decl.return_type.is_fallible:
                    self.fallible_fns.add(decl.name)
                if decl.header:
                    self.extern_headers.add(decl.header)
                if decl.return_type:
                    rt_name = decl.return_type.name
                    if rt_name == "float": self.func_ret_types[decl.name] = "float"
                    elif rt_name == "str": self.func_ret_types[decl.name] = "str"
                    elif rt_name == "bool": self.func_ret_types[decl.name] = "bool"
                    elif rt_name in ("list", "map"): self.func_ret_types[decl.name] = self._tkey(decl.return_type, allow_fallible=True)
                    else: self.func_ret_types[decl.name] = rt_name
                else:
                    self.func_ret_types[decl.name] = "void"
            elif isinstance(decl, FunctionDecl):
                self.function_param_decls[decl.name] = list(decl.params)
                if decl.is_task and any(p.is_mut for p in decl.params):
                    raise KolError("task functions cannot take mut parameters; mutable borrows cannot cross task boundaries", decl.location)
                if decl.is_task and decl.return_type and decl.return_type.is_fallible:
                    raise KolError("task functions cannot return fallible values yet; handle errors inside the task", decl.return_type.location)
                self.task_param_names[decl.name] = [p.name for p in decl.params]
                self.task_decls[decl.name] = decl
                if decl.generic_params:
                    self.generic_func_defs[decl.name] = decl
                else:
                    if decl.return_type:
                        rt_name = decl.return_type.name
                        if decl.return_type.is_fallible:
                            self.fallible_fns.add(decl.name)
                        if decl.return_type.is_optional:
                            if rt_name == "str": self.func_ret_types[decl.name] = "KolOptStr"
                            elif rt_name == "float": self.func_ret_types[decl.name] = "KolOptFloat"
                            else: self.func_ret_types[decl.name] = "KolOptInt"
                        elif rt_name in self.HANDLE_NAMES or rt_name in ("list", "map"):
                            self.func_ret_types[decl.name] = self._tkey(decl.return_type, allow_fallible=True)
                        else:
                            self.func_ret_types[decl.name] = rt_name
                    else:
                        self.func_ret_types[decl.name] = "void"
            elif isinstance(decl, EnumDecl):
                self.enum_defs[decl.name] = decl
                self.enum_field_keys[decl.name] = {
                    v.name: [(field.name, self._tkey(field.type_annot) if field.type_annot else "int")
                             for field in v.fields]
                    for v in decl.variants
                }
                has_payload = any(v.fields for v in decl.variants)
                if not has_payload:
                    variants_c = [f"    {decl.name}_{v.name}" for v in decl.variants]
                    self.type_decls.append(f"typedef enum {{\n" + ",\n".join(variants_c) + f"\n}} {decl.name};")
                else:
                    tag_variants = [f"    {decl.name}_{v.name}" for v in decl.variants]
                    tag_enum = f"typedef enum {{\n" + ",\n".join(tag_variants) + f"\n}} {decl.name}Tag;"

                    union_fields = []
                    for v in decl.variants:
                        if v.fields:
                            f_decls = []
                            for f in v.fields:
                                fkey = self._tkey(f.type_annot) if f.type_annot else "int"
                                ft = self._ctype_of_key(fkey)
                                f_decls.append(f"            {ft} {f.name};")
                            union_fields.append(f"        struct {{\n" + "\n".join(f_decls) + f"\n        }} {v.name};")

                    union_str = f"    union {{\n" + "\n".join(union_fields) + f"\n    }} data;" if union_fields else ""
                    struct_enum = f"typedef struct {{\n    {decl.name}Tag tag;\n{union_str}\n}} {decl.name};"
                    self.type_decls.append(f"{tag_enum}\n{struct_enum}")
            elif isinstance(decl, TypeDecl):
                self._collect_type_decl(decl)
            elif isinstance(decl, WhenStmt):
                branch = self._eval_when_branch(decl)
                if branch:
                    self._collect_declarations(branch)

    def generate(self, node: ASTNode, is_test_mode: bool = False, release_mode: bool = False) -> str:
        if release_mode:
            self.release_mode = True
        self.is_test_mode = is_test_mode
        self.uses_conc = False
        self.task_wrappers = set()
        self.code = []
        self.global_consts = []
        self.type_decls = []
        self.proto_decls = []
        self.helper_funcs = []
        self.ownership_helper_funcs = []
        self.ownership_type_helpers.clear()
        self.ownership_array_helpers.clear()
        self.ownership_callback_helpers.clear()
        self.ownership_proto_set.clear()

        all_nodes = []
        if isinstance(node, Program):
            all_nodes = node.declarations
        elif isinstance(node, ScriptProgram):
            all_nodes = node.statements

        self._prepare_concurrent_global_access(all_nodes)
        self.extern_fns = {}
        self.extern_headers = set()
        self.function_param_decls = {}

        # Pre-pass: collect consts, types, enums, functions
        self._collect_declarations(all_nodes)
        self._build_ownership_planner(all_nodes)

        # Forward declarations for functions and methods
        for decl in all_nodes:
            if isinstance(decl, FunctionDecl) and not decl.generic_params and decl.name != "main":
                rt = self._proto_ret_ctype(decl)
                params_code = [f"{self._proto_param_ctype(p)} {p.name}" for p in decl.params]
                p_str = ", ".join(params_code) if params_code else "void"
                prefix = "static inline " if decl.is_pure else ""
                self.proto_decls.append(f"{prefix}{rt} _kol_fn_{decl.name}({p_str});")

            elif isinstance(decl, TypeDecl):
                self._gen_proto_decls_for_type(decl)

        body_code = []
        self.code = body_code

        if isinstance(node, ScriptProgram):
            for stmt in node.statements:
                if isinstance(stmt, FunctionDecl) and not stmt.generic_params:
                    self._gen_function_decl(stmt)

            if not is_test_mode:
                self._emit("int main(int argc, char** argv) {")
                self.indent_level += 1
                self._emit("kol_runtime_set_args(argc, argv);")
                self.indent_level -= 1
                self.indent_level += 1
                self.defer_stack.append([])
                self._push_scope()
                main_statements = [stmt for stmt in node.statements
                                   if not isinstance(stmt, (TypeDecl, EnumDecl, InterfaceDecl, UseStmt, FunctionDecl, TestBlock))]
                liveness = OwnershipLiveness()
                self.last_use_expr_ids = liveness.analyze(main_statements)
                self.branch_alternative_expr_ids = set(liveness.branch_alternative_uses)
                self.moved_owned_vars = set()
                for stmt in main_statements:
                    self._gen_statement(stmt)
                self._emit_defers()
                self._pop_and_emit_cleanup()
                self.defer_stack.pop()
                self._emit("return 0;")
                self.indent_level -= 1
                self._emit("}")
        elif isinstance(node, Program):
            for decl in node.declarations:
                if isinstance(decl, FunctionDecl):
                    if not decl.generic_params:
                        self._gen_function_decl(decl)
                elif isinstance(decl, TypeDecl):
                    self._gen_type_decl_methods(decl)
                elif isinstance(decl, VarDecl):
                    self._gen_var_decl(decl, global_scope=True)
                elif not isinstance(decl, (EnumDecl, InterfaceDecl, UseStmt)):
                    self._gen_statement(decl)

            has_main = any(isinstance(d, FunctionDecl) and d.name == "main" for d in node.declarations)
            if not has_main:
                self._emit("int main(int argc, char** argv) {")
                self.indent_level += 1
                self._emit("kol_runtime_set_args(argc, argv);")
                self.indent_level -= 1
                self._emit("    return 0;")
                self._emit("}")

        extern_inc = "".join(f"#include <{h if h.endswith('.h') else h + '.h'}>\n" for h in sorted(self.extern_headers))
        if extern_inc:
            extern_inc += "\n"
        conc_def = "#define KOL_USE_CONCURRENCY 1\n" if self.uses_conc else ""
        header_inc = conc_def + '#include "kol_runtime.h"\n' + extern_inc
        const_section = "\n".join(self.global_consts) + "\n\n" if self.global_consts else ""
        type_section = "\n".join(self.type_decls) + "\n\n" if self.type_decls else ""
        proto_section = "\n".join(self.proto_decls) + "\n\n" if self.proto_decls else ""
        helpers = self.helper_funcs + self.ownership_helper_funcs
        helper_section = "\n".join(helpers) + "\n\n" if helpers else ""

        full_code = header_inc + const_section + type_section + proto_section + helper_section + "\n".join(body_code)
        return full_code

    def generate_test_runner(self, program: ASTNode, source: str) -> str:
        """Generate C code that runs test blocks."""
        self.code = []
        self.global_consts = []
        self.type_decls = []
        self.proto_decls = []
        self.helper_funcs = []
        self.ownership_helper_funcs = []
        self.ownership_type_helpers.clear()
        self.ownership_array_helpers.clear()
        self.ownership_callback_helpers.clear()
        self.ownership_proto_set.clear()
        self.indent_level = 0
        self.defer_stack = []

        all_nodes = []
        if isinstance(program, Program):
            all_nodes = program.declarations
        elif isinstance(program, ScriptProgram):
            all_nodes = program.statements

        self._prepare_concurrent_global_access(all_nodes)

        # Pre-pass: collect consts, types, enums, functions
        for decl in all_nodes:
            if isinstance(decl, VarDecl) and decl.is_const:
                self._gen_var_decl(decl, global_scope=True)
            elif isinstance(decl, FunctionDecl):
                self.task_param_names[decl.name] = [p.name for p in decl.params]
                self.task_decls[decl.name] = decl
                if decl.generic_params:
                    self.generic_func_defs[decl.name] = decl
                else:
                    if decl.return_type:
                        rt_name = decl.return_type.name
                        if decl.return_type.is_fallible:
                            self.fallible_fns.add(decl.name)
                        if decl.return_type.is_optional:
                            if rt_name == "str": self.func_ret_types[decl.name] = "KolOptStr"
                            elif rt_name == "float": self.func_ret_types[decl.name] = "KolOptFloat"
                            else: self.func_ret_types[decl.name] = "KolOptInt"
                        elif rt_name in self.HANDLE_NAMES or rt_name in ("list", "map"):
                            self.func_ret_types[decl.name] = self._tkey(decl.return_type, allow_fallible=True)
                        else:
                            self.func_ret_types[decl.name] = rt_name
                    else:
                        self.func_ret_types[decl.name] = "void"
            elif isinstance(decl, EnumDecl):
                self.enum_defs[decl.name] = decl
                self.enum_field_keys[decl.name] = {
                    v.name: [(field.name, self._tkey(field.type_annot) if field.type_annot else "int")
                             for field in v.fields]
                    for v in decl.variants
                }
                has_payload = any(v.fields for v in decl.variants)
                if not has_payload:
                    variants_c = [f"    {decl.name}_{v.name}" for v in decl.variants]
                    self.type_decls.append(f"typedef enum {{\n" + ",\n".join(variants_c) + f"\n}} {decl.name};")
                else:
                    tag_variants = [f"    {decl.name}_{v.name}" for v in decl.variants]
                    tag_enum = f"typedef enum {{\n" + ",\n".join(tag_variants) + f"\n}} {decl.name}Tag;"
                    union_fields = []
                    for v in decl.variants:
                        if v.fields:
                            f_decls = []
                            for f in v.fields:
                                fkey = self._tkey(f.type_annot) if f.type_annot else "int"
                                ft = self._ctype_of_key(fkey)
                                f_decls.append(f"            {ft} {f.name};")
                            union_fields.append(f"        struct {{\n" + "\n".join(f_decls) + f"\n        }} {v.name};")
                    union_str = f"    union {{\n" + "\n".join(union_fields) + f"\n    }} data;" if union_fields else ""
                    struct_enum = f"typedef struct {{\n    {decl.name}Tag tag;\n{union_str}\n}} {decl.name};"
                    self.type_decls.append(f"{tag_enum}\n{struct_enum}")
            elif isinstance(decl, TypeDecl):
                self._collect_type_decl(decl)

        self._build_ownership_planner(all_nodes)

        # Forward declarations
        for decl in all_nodes:
            if isinstance(decl, FunctionDecl) and not decl.generic_params and decl.name != "main":
                rt = self._proto_ret_ctype(decl)
                params_code = [f"{self._proto_param_ctype(p)} {p.name}" for p in decl.params]
                p_str = ", ".join(params_code) if params_code else "void"
                prefix = "static inline " if decl.is_pure else ""
                self.proto_decls.append(f"{prefix}{rt} _kol_fn_{decl.name}({p_str});")

            elif isinstance(decl, TypeDecl):
                self._gen_proto_decls_for_type(decl)

        body_code = []
        self.code = body_code

        # First pass: emit non-test declarations
        for node in all_nodes:
            if isinstance(node, FunctionDecl) and not node.generic_params:
                self._gen_function_decl(node)
            elif isinstance(node, TypeDecl):
                self._gen_type_decl_methods(node)

        # Second pass: emit test functions
        test_nodes = [n for n in all_nodes if isinstance(n, TestBlock)]

        for i, test in enumerate(test_nodes):
            self._emit(f'void _kol_test_{i}(void) {{')
            self.indent_level += 1
            self._emit(f'printf("  test \\"{test.name}\\"\\n");')
            for stmt in test.body:
                self._gen_statement(stmt)
            self.indent_level -= 1
            self._emit('}')
            self._emit('')

        # Main entry point
        self._emit('int main(int argc, char** argv) {')
        self.indent_level += 1
        self._emit('kol_runtime_set_args(argc, argv);')
        self._emit(f'printf("Running {len(test_nodes)} test(s)...\\n");')
        for i in range(len(test_nodes)):
            self._emit(f'_kol_test_{i}();')
        self._emit('if (_kol_test_failures == 0)')
        self._emit('    printf("All tests passed.\\n");')
        self._emit('else')
        self._emit('    printf("%d test(s) failed.\\n", _kol_test_failures);')
        self._emit('return _kol_test_failures > 0 ? 1 : 0;')
        self.indent_level -= 1
        self._emit('}')

        conc_def = "#define KOL_USE_CONCURRENCY 1\n" if self.uses_conc else ""
        header_inc = conc_def + '#include <stdio.h>\n#include <stdbool.h>\n#include "kol_runtime.h"\n\nint _kol_test_failures = 0;\n\n'
        const_section = "\n".join(self.global_consts) + "\n\n" if self.global_consts else ""
        type_section = "\n".join(self.type_decls) + "\n\n" if self.type_decls else ""
        proto_section = "\n".join(self.proto_decls) + "\n\n" if self.proto_decls else ""
        helpers = self.helper_funcs + self.ownership_helper_funcs
        helper_section = "\n".join(helpers) + "\n\n" if helpers else ""

        full_code = header_inc + const_section + type_section + proto_section + helper_section + "\n".join(body_code)
        return full_code

    def _emit_defers(self, start: int = 0):
        if self.defer_stack and len(self.defer_stack[-1]) > start:
            for defer_stmt in reversed(self.defer_stack[-1][start:]):
                result_key = self._infer_expr_type(defer_stmt.call)
                expr_c = self._gen_expr(defer_stmt.call)
                if not expr_c:
                    continue
                if self._owns_value(result_key) and not self._is_borrowed_expr(defer_stmt.call):
                    discarded = self._temp_var("defer_result")
                    self._emit(f"{self._ctype_of_key(result_key)} {discarded} = {expr_c};")
                    for line in self._drop_owned_value(discarded, result_key):
                        self._emit(line)
                else:
                    self._emit(f"{expr_c};")

    @staticmethod
    def _walk_ast_nodes(node):
        if isinstance(node, ASTNode):
            yield node
            for value in vars(node).values():
                if isinstance(value, ASTNode):
                    yield from Codegen._walk_ast_nodes(value)
                elif isinstance(value, (list, tuple)):
                    for child in value:
                        if isinstance(child, ASTNode):
                            yield from Codegen._walk_ast_nodes(child)

    @staticmethod
    def _walk_nested_ast(value):
        """Walk AST nodes through dataclass fields, including tuple branches."""
        if isinstance(value, ASTNode):
            yield value
            for child in vars(value).values():
                yield from Codegen._walk_nested_ast(child)
        elif isinstance(value, (list, tuple)):
            for child in value:
                yield from Codegen._walk_nested_ast(child)
        elif isinstance(value, dict):
            for child in value.values():
                yield from Codegen._walk_nested_ast(child)

    def _prepare_concurrent_global_access(self, nodes: List[ASTNode]):
        """Find mutable globals reachable from task functions through calls."""
        self.global_mut_vars = {
            node.name for node in nodes
            if isinstance(node, VarDecl) and node.is_mut
        }
        callables = {}
        method_keys_by_name = {}
        task_roots = []

        for node in nodes:
            if isinstance(node, FunctionDecl):
                key = f"fn:{node.name}"
                callables[key] = node
                if node.is_task:
                    task_roots.append(key)
            elif isinstance(node, TypeDecl):
                for method in node.methods:
                    key = f"method:{node.name}.{method.name}"
                    callables[key] = method
                    method_keys_by_name.setdefault(method.name, set()).add(key)
                for impl in node.impls:
                    for method in impl.methods:
                        key = f"method:{node.name}.{method.name}"
                        callables[key] = method
                        method_keys_by_name.setdefault(method.name, set()).add(key)

        edges = {key: set() for key in callables}
        for key, decl in callables.items():
            for child in self._walk_nested_ast(decl.body):
                if isinstance(child, CallExpr):
                    callee = child.callee
                    if isinstance(callee, Ident):
                        edges[key].add(f"fn:{callee.name}")
                    elif (
                        isinstance(callee, FieldAccess)
                        and isinstance(callee.target, Ident)
                    ):
                        edges[key].add(f"method:{callee.target.name}.{callee.field_name}")
                elif isinstance(child, MethodCallExpr):
                    edges[key].update(method_keys_by_name.get(child.method_name, ()))

        reachable = set()
        pending = list(task_roots)
        while pending:
            key = pending.pop()
            if key in reachable or key not in callables:
                continue
            reachable.add(key)
            pending.extend(edges.get(key, ()))
        self.concurrent_callable_keys = reachable

    def _check_concurrent_global_access(self, expr: ASTNode):
        if (
            self.current_fn_concurrent
            and isinstance(expr, Ident)
            and expr.name in self.global_mut_vars
            and expr.name not in self.current_fn_param_names
            and not self._is_local_var(expr.name)
        ):
            raise KolError(
                f"task-reachable code cannot access mutable global '{expr.name}'",
                expr.location,
                hint="pass state explicitly or use an atomic, mutex, or channel handle",
            )

    @classmethod
    def _arena_expr_uses(cls, node, names: Set[str]) -> bool:
        return any(isinstance(child, Ident) and child.name in names
                   for child in cls._walk_ast_nodes(node))

    @staticmethod
    def _is_mem_call(node, methods: Set[str]) -> bool:
        if isinstance(node, CallExpr):
            return (
                isinstance(node.callee, FieldAccess)
                and isinstance(node.callee.target, Ident)
                and node.callee.target.name == "mem"
                and node.callee.field_name in methods
            )
        if isinstance(node, MethodCallExpr):
            return (
                isinstance(node.object, Ident)
                and node.object.name == "mem"
                and node.method_name in methods
            )
        return False

    @classmethod
    def _arena_expr_has_allocation(cls, node) -> bool:
        return any(cls._is_mem_call(child, {"alloc", "realloc"})
                   for child in cls._walk_ast_nodes(node))

    @classmethod
    def _arena_expr_aliases_region(cls, node, names: Set[str]) -> bool:
        """Recognize direct aliases and simple pointer +/- offset expressions."""
        if isinstance(node, Ident):
            return node.name in names
        if isinstance(node, BinOp) and node.op in ("+", "-"):
            return (
                cls._arena_expr_aliases_region(node.left, names)
                or cls._arena_expr_aliases_region(node.right, names)
            )
        return False

    def _validate_arena_escapes(self, statements: List[ASTNode], outer_names: Set[str]):
        """Conservatively track arena-pointer aliases across control flow.

        This is a source-level escape guard, not a complete pointer-provenance
        proof. It follows direct aliases and pointer +/- integer expressions,
        kills stale taint on safe overwrites, and joins branch/loop states by
        retaining every pointer that may be live on an outgoing path.
        """
        tainted: Set[str] = set()
        safe_mem_calls = {"alloc", "realloc", "free", "set", "copy"}

        def expression_uses_region(expr, state):
            return (
                self._arena_expr_uses(expr, state)
                or self._arena_expr_has_allocation(expr)
            )

        def check_expression(expr, state, statement):
            if not self._arena_expr_uses(expr, state):
                return
            for child in self._walk_ast_nodes(expr):
                if isinstance(child, LambdaExpr) and self._arena_expr_uses(child, state):
                    raise KolError(
                        "closures cannot capture arena-owned pointers beyond their region",
                        getattr(statement, "location", None),
                    )
                if isinstance(child, (CallExpr, MethodCallExpr)):
                    if self._is_mem_call(child, safe_mem_calls):
                        continue
                    raise KolError(
                        "arena-owned pointers cannot be passed to calls that may outlive the arena",
                        getattr(statement, "location", None),
                    )

        def merge_branches(branches, state, include_fallthrough=False):
            initial = set(state)
            branch_states = [visit(branch, set(initial)) for branch in branches]
            if include_fallthrough:
                branch_states.append(initial)
            merged = set().union(*branch_states) if branch_states else initial
            state.clear()
            state.update(merged)

        def visit(block, state):
            for item in block:
                if isinstance(item, VarDecl):
                    value = item.value
                    direct_alloc = self._is_mem_call(value, {"alloc", "realloc"})
                    if self._arena_expr_has_allocation(value) and not direct_alloc:
                        raise KolError(
                            "assign arena allocations directly to a local pointer before using them",
                            item.location,
                        )
                    if direct_alloc or self._arena_expr_aliases_region(value, state):
                        state.add(item.name)
                    elif self._arena_expr_uses(value, state):
                        raise KolError(
                            "arena-owned pointers cannot be stored in aggregates",
                            item.location,
                        )
                    else:
                        # Reinitializing a binding with a non-region value ends
                        # the old pointer lifetime and must clear its taint.
                        state.discard(item.name)

                elif isinstance(item, Assignment):
                    value = item.value
                    direct_alloc = self._is_mem_call(value, {"alloc", "realloc"})
                    aliases_region = self._arena_expr_aliases_region(value, state)
                    uses_region = self._arena_expr_uses(value, state)
                    if self._arena_expr_has_allocation(value) and not direct_alloc:
                        raise KolError(
                            "arena allocation cannot be embedded in another value",
                            item.location,
                        )
                    if isinstance(item.target, Ident):
                        target = item.target.name
                        if direct_alloc or aliases_region:
                            if target in outer_names:
                                raise KolError(
                                    "arena-owned pointers cannot be assigned outside their arena scope",
                                    item.location,
                                )
                            state.add(target)
                        elif uses_region:
                            raise KolError(
                                "arena-owned pointers cannot be stored in aggregates",
                                item.location,
                            )
                        else:
                            state.discard(target)
                    elif direct_alloc or uses_region:
                        raise KolError(
                            "arena-owned pointers cannot be stored in aggregates",
                            item.location,
                        )

                elif isinstance(item, ReturnStmt):
                    if expression_uses_region(item.value, state):
                        raise KolError(
                            "arena-owned pointers cannot be returned from their arena scope",
                            item.location,
                        )

                elif isinstance(item, DeferStmt):
                    if self._arena_expr_uses(item.call, state):
                        if not self._is_mem_call(item.call, {"free", "set", "copy"}):
                            raise KolError(
                                "deferred calls cannot capture arena-owned pointers",
                                item.location,
                            )

                elif isinstance(item, CallExpr):
                    check_expression(item, state, item)

                elif isinstance(item, IfStmt):
                    check_expression(item.condition, state, item)
                    branches = [item.then_branch]
                    for condition, branch in item.elif_branches:
                        check_expression(condition, state, item)
                        branches.append(branch)
                    if item.else_branch is not None:
                        branches.append(item.else_branch)
                    merge_branches(
                        branches, state, include_fallthrough=item.else_branch is None
                    )

                elif isinstance(item, (ForStmt, WhileStmt, LoopStmt)):
                    if isinstance(item, ForStmt):
                        check_expression(item.iterable, state, item)
                    elif isinstance(item, WhileStmt):
                        check_expression(item.condition, state, item)
                    initial = set(state)
                    loop_state = visit(item.body, set(initial))
                    state.update(loop_state)
                    # The loop may execute zero times, so incoming taint is
                    # retained even when the body overwrites a pointer.

                elif isinstance(item, MatchStmt):
                    check_expression(item.expr, state, item)
                    branches = []
                    has_wildcard = False
                    for arm in item.arms:
                        if arm.guard is not None:
                            check_expression(arm.guard, state, item)
                        branches.append([arm.body])
                        if (
                            isinstance(arm.pattern, Ident)
                            and arm.pattern.name == "_"
                            and arm.guard is None
                        ):
                            has_wildcard = True
                    merge_branches(
                        branches, state, include_fallthrough=not has_wildcard
                    )

                elif isinstance(item, SelectStmt):
                    branches = []
                    for arm in item.arms:
                        check_expression(arm.channel, state, item)
                        if arm.value is not None and self._arena_expr_uses(arm.value, state):
                            raise KolError(
                                "arena-owned pointers cannot be sent through channels",
                                arm.location,
                            )
                        branches.append(arm.body)
                    merge_branches(branches, state)

                elif isinstance(item, WhenStmt):
                    check_expression(item.condition, state, item)
                    branches = [item.then_branch]
                    if item.else_branch is not None:
                        branches.append(item.else_branch)
                    merge_branches(
                        branches, state, include_fallthrough=item.else_branch is None
                    )

                elif isinstance(item, MultiAssignStmt):
                    if expression_uses_region(item.value, state):
                        raise KolError(
                            "arena-owned pointers cannot be stored through multi-assignment",
                            item.location,
                        )

                elif isinstance(item, (SystemBlock, RawBlock, TestBlock)):
                    visit(item.body, state)

                elif isinstance(item, ArenaStmt):
                    # A nested region cannot extend the lifetime of its own
                    # allocations into the enclosing region. Analyze its body
                    # for aliases of outer-region pointers, then discard all
                    # taint introduced by nested-region allocations.
                    before_nested = set(state)
                    visit(item.body, state)
                    state.clear()
                    state.update(before_nested)
                    self._validate_arena_escapes(
                        item.body,
                        set(self.var_types) | outer_names | before_nested,
                    )

                else:
                    check_expression(item, state, item)
            return set(state)

        visit(statements, tainted)

    def _gen_statement(self, stmt: ASTNode, current_fn_fallible: bool = False, current_fn_optional: bool = False, opt_ret_kind: str = "int", is_return: bool = False):
        if isinstance(stmt, VarDecl):
            self._gen_var_decl(stmt)
        elif isinstance(stmt, UseStmt):
            pass
        elif isinstance(stmt, Assignment):
            if isinstance(stmt.target, Ident):
                self._check_concurrent_global_access(stmt.target)
                if stmt.target.name in self.current_fn_param_names and stmt.target.name not in self.mutable_vars:
                    self._require_mutable_binding(stmt.target.name, stmt.target.location, "assign to a read-only parameter")
            if isinstance(stmt.target, (FieldAccess, IndexExpr)):
                root_name = self._root_binding_name(stmt.target)
                if root_name and root_name in self.var_types:
                    self._require_mutable_binding(root_name, stmt.target.location, "assign to a field or index")
            if isinstance(stmt.target, Ident) and stmt.op == "=" and isinstance(stmt.value, BinOp) and stmt.value.op == "+":
                if isinstance(stmt.value.left, Ident) and stmt.value.left.name == stmt.target.name and self.var_types.get(stmt.target.name) == "str":
                    # This optimized append path still reads the old target.
                    # Route that read through the moved-from validator before
                    # emitting direct C that uses the target storage.
                    self._gen_expr(stmt.value.left)
                    right_val = self._gen_expr(stmt.value.right)
                    target_safe = self._safe_c_name(stmt.target.name)
                    if self._is_borrowed_expr(stmt.value.right):
                        self._emit(f"kol_str_append(&{target_safe}, {right_val});")
                    else:
                        rhs_tmp = self._temp_var("append_rhs")
                        self._emit(f"KolStr {rhs_tmp} = {right_val};")
                        self._emit(f"kol_str_append(&{target_safe}, {rhs_tmp});")
                        self._emit(f"kol_str_drop({rhs_tmp});")
                    return

            if stmt.op == "=" and isinstance(stmt.target, Ident) and stmt.target.name in self.var_types:
                target_key = self.var_types[stmt.target.name]
                if self._owns_value(target_key):
                    target_c = self._safe_c_name(stmt.target.name)
                    value_c = self._gen_expr(stmt.value)
                    if isinstance(stmt.value, ListExpr) and target_key.startswith("list"):
                        self.list_type_hint = target_key
                        value_c = self._gen_expr(stmt.value)
                        self.list_type_hint = None
                    move_source = self._can_move_from_ident(stmt.value, stmt.target.name, target_key)
                    # A moved binding may be reinitialized, but its old moved
                    # state must remain visible while evaluating the RHS. This
                    # makes "value = value" after a move a compile-time error.
                    self.moved_owned_vars.discard(stmt.target.name)
                    if self._is_borrowed_expr(stmt.value) and not move_source:
                        value_c = self._value_clone_expr(value_c, target_key)
                    tmp = self._temp_var("assign_owned")
                    self._emit(f"{self._ctype_of_key(target_key)} {tmp} = {value_c};")
                    for line in self._drop_owned_value(target_c, target_key):
                        self._emit(line)
                    self._emit(f"{target_c} = {tmp};")
                    if move_source:
                        self._zero_moved_source(stmt.value.name, target_key)
                    return

            if stmt.op == "=" and isinstance(stmt.target, FieldAccess):
                target_key = self._infer_expr_type(stmt.target)
                if self._owns_value(target_key):
                    target_c = self._gen_expr(stmt.target)
                    value_c = self._gen_expr(stmt.value)
                    move_source = self._can_move_from_ident(stmt.value, "", target_key)
                    if self._is_borrowed_expr(stmt.value) and not move_source:
                        value_c = self._value_clone_expr(value_c, target_key)
                    tmp = self._temp_var("assign_field")
                    self._emit(f"{self._ctype_of_key(target_key)} {tmp} = {value_c};")
                    for line in self._drop_owned_value(target_c, target_key):
                        self._emit(line)
                    self._emit(f"{target_c} = {tmp};")
                    if move_source:
                        self._zero_moved_source(stmt.value.name, target_key)
                    return

            if stmt.op == "=" and isinstance(stmt.target, IndexExpr):
                list_key = self._infer_expr_type(stmt.target.target)
                elem_key = list_key[5:] if list_key.startswith("list_") else "int"
                if self._owns_value(elem_key):
                    arr_c = self._gen_expr(stmt.target.target)
                    idx_c = self._gen_expr(stmt.target.index)
                    line_no = stmt.location.line if stmt.location else 0
                    slot = self._temp_var("array_slot")
                    self._emit(f"{self._ctype_of_key(elem_key)} *{slot} = ({self._ctype_of_key(elem_key)}*)kol_array_get(&{arr_c}, (size_t)({idx_c}), \"{self.filename}\", {line_no});")
                    value_c = self._gen_expr(stmt.value)
                    move_source = self._can_move_from_ident(stmt.value, "", elem_key)
                    if self._is_borrowed_expr(stmt.value) and not move_source:
                        value_c = self._value_clone_expr(value_c, elem_key)
                    tmp = self._temp_var("assign_element")
                    self._emit(f"{self._ctype_of_key(elem_key)} {tmp} = {value_c};")
                    for line in self._drop_owned_value(f"*{slot}", elem_key):
                        self._emit(line)
                    self._emit(f"*{slot} = {tmp};")
                    if move_source:
                        self._zero_moved_source(stmt.value.name, elem_key)
                    return

            target = self._gen_expr(stmt.target)
            val = self._gen_expr(stmt.value)
            self._emit(f"{target} {stmt.op} {val};")
        elif isinstance(stmt, DeferStmt):
            if self.defer_stack:
                self.defer_stack[-1].append(stmt)
        elif isinstance(stmt, ArenaStmt):
            self._validate_arena_escapes(stmt.body, set(self.var_types))
            arena_var = self._temp_var(f"arena_{stmt.name}")
            self._emit(f"KolArena {arena_var};")
            self._emit(f"kol_arena_init(&{arena_var}, 4096);")
            saved_var_types = dict(self.var_types)
            defer_start = len(self.defer_stack[-1]) if self.defer_stack else 0
            self.active_arena_vars.append(arena_var)
            self._push_scope()
            for s in stmt.body:
                self._gen_statement(s, current_fn_fallible, current_fn_optional, opt_ret_kind)
            # Arena-local defers run before owned locals and region storage go.
            self._emit_defers(defer_start)
            if self.defer_stack:
                del self.defer_stack[-1][defer_start:]
            self._pop_and_emit_cleanup()
            self.active_arena_vars.pop()
            self._emit(f"kol_arena_free(&{arena_var});")
            self.var_types = saved_var_types
        elif isinstance(stmt, IfStmt):
            cond = self._gen_expr(stmt.condition)
            self.branch_move_entry_stack.append(set(self.moved_owned_vars))
            self._emit(f"if ({cond}) {{")
            self.indent_level += 1
            self._push_scope()
            for s in stmt.then_branch:
                self._gen_statement(s, current_fn_fallible, current_fn_optional, opt_ret_kind)
            self._pop_and_emit_cleanup()
            self.indent_level -= 1

            # Emit each elif inside the previous branch's else block. This
            # keeps any compiler-generated argument temporaries inside the
            # branch where the condition is evaluated.
            for elif_cond, elif_body in stmt.elif_branches:
                self._emit("} else {")
                self.indent_level += 1
                e_cond = self._gen_expr(elif_cond)
                self._emit(f"if ({e_cond}) {{")
                self.indent_level += 1
                self._push_scope()
                for s in elif_body:
                    self._gen_statement(s, current_fn_fallible, current_fn_optional, opt_ret_kind)
                self._pop_and_emit_cleanup()
                self.indent_level -= 1

            if stmt.else_branch is not None:
                self._emit("} else {")
                self.indent_level += 1
                self._push_scope()
                for s in stmt.else_branch:
                    self._gen_statement(s, current_fn_fallible, current_fn_optional, opt_ret_kind)
                self._pop_and_emit_cleanup()
                self.indent_level -= 1

            for i in range(len(stmt.elif_branches) + 1):
                self._emit("}")
                if i < len(stmt.elif_branches):
                    self.indent_level -= 1
            self.branch_move_entry_stack.pop()

        elif isinstance(stmt, MatchStmt):
            val_var = self._temp_var("match")
            target_expr = self._gen_expr(stmt.expr)
            target_type = self._infer_expr_type(stmt.expr)
            self.branch_move_entry_stack.append(set(self.moved_owned_vars))

            if target_type in self.enum_defs:
                enum_decl = self.enum_defs[target_type]
                has_payload = any(v.fields for v in enum_decl.variants)
                if has_payload:
                    self._emit(f"{target_type} {val_var} = {target_expr};")
                    self._emit(f"switch ({val_var}.tag) {{")
                    for arm in stmt.arms:
                        self.indent_level += 1
                        if isinstance(arm.pattern, CallExpr) and isinstance(arm.pattern.callee, Ident):
                            var_name = arm.pattern.callee.name
                            self._emit(f"case {target_type}_{var_name}: {{")
                            self.indent_level += 1
                            self._push_scope()
                            v_decl = next((v for v in enum_decl.variants if v.name == var_name), None)
                            if v_decl and v_decl.fields:
                                for idx_f, arg_expr in enumerate(arm.pattern.args):
                                    if isinstance(arg_expr, Ident):
                                        f_info = v_decl.fields[idx_f]
                                        ft = "int64_t"
                                        if f_info.type_annot:
                                            if f_info.type_annot.name == "float": ft = "double"
                                            elif f_info.type_annot.name == "str": ft = "KolStr"
                                        self.var_types[arg_expr.name] = f_info.type_annot.name if f_info.type_annot else "int"
                                        self._register_scope_binding(arg_expr.name)
                                        safe_bind = self._safe_c_name(arg_expr.name)
                                        self._emit(f"{ft} {safe_bind} = {val_var}.data.{var_name}.{f_info.name};")
                            if is_return:
                                self._gen_statement(
                                    ReturnStmt(value=arm.body, location=arm.body.location),
                                    current_fn_fallible=current_fn_fallible,
                                    current_fn_optional=current_fn_optional,
                                    opt_ret_kind=opt_ret_kind,
                                )
                            else:
                                self._gen_statement(arm.body, current_fn_fallible, current_fn_optional, opt_ret_kind)
                                self._emit("break;")
                            if is_return:
                                self._pop_scope_without_cleanup()
                            else:
                                self._pop_and_emit_cleanup()
                            self.indent_level -= 1
                            self._emit("}")
                        elif isinstance(arm.pattern, Ident) and arm.pattern.name == "_":
                            self._emit("default: {")
                            self.indent_level += 1
                            self._push_scope()
                            if is_return:
                                self._gen_statement(
                                    ReturnStmt(value=arm.body, location=arm.body.location),
                                    current_fn_fallible=current_fn_fallible,
                                    current_fn_optional=current_fn_optional,
                                    opt_ret_kind=opt_ret_kind,
                                )
                            else:
                                self._gen_statement(arm.body, current_fn_fallible, current_fn_optional, opt_ret_kind)
                                self._emit("break;")
                            if is_return:
                                self._pop_scope_without_cleanup()
                            else:
                                self._pop_and_emit_cleanup()
                            self.indent_level -= 1
                            self._emit("}")
                        self.indent_level -= 1
                    has_wildcard = any(
                        isinstance(arm.pattern, Ident) and arm.pattern.name == "_"
                        and arm.guard is None for arm in stmt.arms
                    )
                    if is_return and not has_wildcard:
                        self._emit("default: {")
                        self.indent_level += 1
                        self._emit('kol_rt_panic("non-exhaustive match in return position");')
                        self.indent_level -= 1
                        self._emit("}")
                    self._emit("}")
                    self.branch_move_entry_stack.pop()
                    return

            self._emit(f"int64_t {val_var} = {target_expr};")
            is_first = True
            for arm in stmt.arms:
                if isinstance(arm.pattern, Ident) and arm.pattern.name == "_":
                    self._emit("} else {")
                elif isinstance(arm.pattern, RangeExpr):
                    start = self._gen_expr(arm.pattern.start)
                    end = self._gen_expr(arm.pattern.end)
                    op = "<=" if arm.pattern.inclusive else "<"
                    cond_str = f"({val_var} >= {start} && {val_var} {op} {end})"
                    if is_first:
                        self._emit(f"if ({cond_str}) {{")
                        is_first = False
                    else:
                        self._emit(f"}} else if ({cond_str}) {{")
                else:
                    pat_val = self._gen_expr(arm.pattern)
                    if is_first:
                        self._emit(f"if ({val_var} == {pat_val}) {{")
                        is_first = False
                    else:
                        self._emit(f"}} else if ({val_var} == {pat_val}) {{")
                self.indent_level += 1
                self._push_scope()
                if is_return:
                    self._gen_statement(
                        ReturnStmt(value=arm.body, location=arm.body.location),
                        current_fn_fallible=current_fn_fallible,
                        current_fn_optional=current_fn_optional,
                        opt_ret_kind=opt_ret_kind,
                    )
                    self._pop_scope_without_cleanup()
                else:
                    self._gen_statement(arm.body, current_fn_fallible, current_fn_optional, opt_ret_kind)
                    self._pop_and_emit_cleanup()
                self.indent_level -= 1
            has_wildcard = any(
                isinstance(arm.pattern, Ident) and arm.pattern.name == "_"
                and arm.guard is None for arm in stmt.arms
            )
            if is_return and not has_wildcard:
                if is_first:
                    self._emit("{")
                else:
                    self._emit("} else {")
                self.indent_level += 1
                self._emit('kol_rt_panic("non-exhaustive match in return position");')
                self.indent_level -= 1
                self._emit("}")
            else:
                self._emit("}")
            self.branch_move_entry_stack.pop()

        elif isinstance(stmt, ForStmt):
            if isinstance(stmt.iterable, RangeExpr):
                start = self._gen_expr(stmt.iterable.start)
                end = self._gen_expr(stmt.iterable.end)
                op = "<=" if stmt.iterable.inclusive else "<"
                step = "1"
                if stmt.step:
                    step = self._gen_expr(stmt.step)
                v = stmt.var_name
                v_safe = self._safe_c_name(v)
                self._emit(f"for (int64_t {v_safe} = {start}; {v_safe} {op} {end}; {v_safe} += {step}) {{")
                self.indent_level += 1
                self.loop_scope_depths.append(len(self.scope_stack))
                self.loop_arena_depths.append(len(self.active_arena_vars))
                self._push_scope()
                self.var_types[v] = "int"
                self._register_scope_binding(v)
                for s in stmt.body:
                    self._gen_statement(s, current_fn_fallible, current_fn_optional, opt_ret_kind)
                self._pop_and_emit_cleanup()
                self.loop_scope_depths.pop()
                self.loop_arena_depths.pop()
                self.indent_level -= 1
                self._emit("}")
            elif self._infer_expr_type(stmt.iterable).startswith("channel"):
                self.uses_conc = True
                ch_key = self._infer_expr_type(stmt.iterable)
                elem_key = ch_key[8:] if len(ch_key) > 8 else "int"
                elem_ct = self._ctype_of_key(elem_key)
                ch_v = self._temp_var("forch")
                self._emit(f"KolChannel* {ch_v} = {self._gen_expr(stmt.iterable)};")
                counter = self._temp_var("n")
                self._emit(f"int64_t {counter} = 0;")
                tmp = self._temp_var("item")
                self._emit("for (;;) {")
                self.indent_level += 1
                self._emit(f"{elem_ct} {tmp};")
                self._emit(f"if (!kol_channel_recv({ch_v}, &{tmp})) break;")
                self.loop_scope_depths.append(len(self.scope_stack))
                self.loop_arena_depths.append(len(self.active_arena_vars))
                self._push_scope()
                if stmt.index_var:
                    self.var_types[stmt.index_var] = "int"
                    self._register_scope_binding(stmt.index_var)
                    self._emit(f"int64_t {self._safe_c_name(stmt.index_var)} = {counter};")
                self._emit(f"{counter}++;")
                self.var_types[stmt.var_name] = elem_key
                self._register_scope_binding(stmt.var_name)
                self._emit(f"{elem_ct} {self._safe_c_name(stmt.var_name)} = {tmp};")
                # A channel receive transfers the queued owner to this
                # iteration. Any resource-bearing element must be released when
                # the iteration scope exits (including break/continue paths).
                if self._owns_value(elem_key):
                    self.scope_stack[-1].append((stmt.var_name, elem_key))
                for s_ in stmt.body:
                    self._gen_statement(s_, current_fn_fallible, current_fn_optional, opt_ret_kind)
                self._pop_and_emit_cleanup()
                self.loop_scope_depths.pop()
                self.loop_arena_depths.pop()
                self.indent_level -= 1
                self._emit("}")
            else:
                iterable_key = self._infer_expr_type(stmt.iterable)
                arr_c = self._gen_expr(stmt.iterable)
                iterable_is_owned = (
                    (iterable_key == "list" or iterable_key.startswith("list_"))
                    and not self._is_borrowed_expr(stmt.iterable)
                )
                if iterable_is_owned:
                    self._push_scope()
                    iterable_temp = self._temp_var("for_iterable")
                    self._emit(f"{self._ctype_of_key(iterable_key)} {iterable_temp} = {arr_c};")
                    self.scope_stack[-1].append((iterable_temp, iterable_key))
                    arr_c = iterable_temp

                elem_v = stmt.var_name
                idx_c = self._temp_var("idx")

                # Prefer the inferred type for every expression shape
                # (including method calls such as split()), then refine list
                # literals using their first element when the type is known.
                list_type = iterable_key if iterable_key.startswith("list_") else "list_int"
                if isinstance(stmt.iterable, Ident):
                    list_type = self.var_types.get(stmt.iterable.name, list_type)
                elif isinstance(stmt.iterable, ListExpr) and stmt.iterable.elements:
                    first_t = self._infer_expr_type(stmt.iterable.elements[0])
                    list_type = f"list_{first_t}"

                if list_type == "list_str":
                    elem_c_type = "KolStr"
                    elem_type_key = "str"
                elif list_type == "list_float":
                    elem_c_type = "double"
                    elem_type_key = "float"
                elif list_type == "list_bool":
                    elem_c_type = "bool"
                    elem_type_key = "bool"
                elif list_type == "list_int":
                    elem_c_type = "int64_t"
                    elem_type_key = "int"
                elif list_type.startswith("list_"):
                    elem_type_key = list_type[5:]
                    elem_c_type = self._ctype_of_key(elem_type_key)
                else:
                    elem_c_type = "int64_t"
                    elem_type_key = "int"

                elem_safe = self._safe_c_name(elem_v)

                self._emit(f"for (size_t {idx_c} = 0; {idx_c} < {arr_c}.len; {idx_c}++) {{")
                self.indent_level += 1
                self.loop_scope_depths.append(len(self.scope_stack))
                self.loop_arena_depths.append(len(self.active_arena_vars))
                self._push_scope()
                self.var_types[elem_v] = elem_type_key
                self._register_scope_binding(elem_v)
                if stmt.index_var:
                    self.var_types[stmt.index_var] = "int"
                    self._register_scope_binding(stmt.index_var)
                    idx_safe = self._safe_c_name(stmt.index_var)
                    self._emit(f"int64_t {idx_safe} = (int64_t){idx_c};")

                if self.release_mode:
                    self._emit(f"{elem_c_type} {elem_safe} = (({elem_c_type}* restrict){arr_c}.data)[{idx_c}];")
                else:
                    line_num = stmt.location.line if stmt.location else 0
                    self._emit(f"{elem_c_type} {elem_safe} = *(({elem_c_type}*)kol_array_get(&{arr_c}, {idx_c}, \"{self.filename}\", {line_num}));")
                for s in stmt.body:
                    self._gen_statement(s, current_fn_fallible, current_fn_optional, opt_ret_kind)
                self._pop_and_emit_cleanup()
                self.loop_scope_depths.pop()
                self.loop_arena_depths.pop()
                self.indent_level -= 1
                self._emit("}")
                if iterable_is_owned:
                    self._pop_and_emit_cleanup()

        elif isinstance(stmt, SelectStmt):
            self.branch_move_entry_stack.append(set(self.moved_owned_vars))
            self._gen_select(stmt, current_fn_fallible, current_fn_optional, opt_ret_kind)
            self.branch_move_entry_stack.pop()

        elif isinstance(stmt, WhileStmt):
            # The condition (including any compiler-generated owned-call
            # argument temporaries) must execute once per iteration.
            self._emit("for (;;) {")
            self.indent_level += 1
            self.loop_scope_depths.append(len(self.scope_stack))
            self.loop_arena_depths.append(len(self.active_arena_vars))
            self._push_scope()
            cond = self._gen_expr(stmt.condition)
            self._emit(f"if (!({cond})) {{")
            self.indent_level += 1
            # The condition is evaluated inside the per-iteration scope. Its
            # temporaries must be released on the implicit condition-false exit.
            self._emit_loop_scope_cleanups()
            self._emit("break;")
            self.indent_level -= 1
            self._emit("}")
            for s in stmt.body:
                self._gen_statement(s, current_fn_fallible, current_fn_optional, opt_ret_kind)
            self._pop_and_emit_cleanup()
            self.loop_scope_depths.pop()
            self.loop_arena_depths.pop()
            self.indent_level -= 1
            self._emit("}")

        elif isinstance(stmt, LoopStmt):
            self._emit("while (1) {")
            self.indent_level += 1
            self.loop_scope_depths.append(len(self.scope_stack))
            self.loop_arena_depths.append(len(self.active_arena_vars))
            self._push_scope()
            for s in stmt.body:
                self._gen_statement(s, current_fn_fallible)
            self._pop_and_emit_cleanup()
            self.loop_scope_depths.pop()
            self.loop_arena_depths.pop()
            self.indent_level -= 1
            self._emit("}")

        elif isinstance(stmt, ReturnStmt):
            self._emit_defers()
            if (stmt.value and current_fn_fallible and isinstance(stmt.value, CallExpr)
                    and isinstance(stmt.value.callee, Ident)
                    and stmt.value.callee.name in self.fallible_fns):
                # Forwarding keeps the result envelope intact, but the payload
                # type must still match the enclosing function's contract.
                actual_key = self.func_ret_types.get(stmt.value.callee.name, "any")
                expected_key = self.current_fallible_return_key or "any"
                if actual_key != expected_key:
                    raise KolError(
                        f"cannot forward fallible result of type '{actual_key}' from function returning '{expected_key}'",
                        stmt.location,
                    )
                self.fallible_result_context += 1
                try:
                    fwd = self._gen_expr(stmt.value)
                finally:
                    self.fallible_result_context -= 1
                self._emit_all_active_scope_cleanups()
                self._emit(f"return {fwd};")
            elif stmt.value:
                val = self._gen_expr(stmt.value)
                ret_type_c = "int64_t"
                t_inf = self._infer_expr_type(stmt.value)
                if t_inf == "str": ret_type_c = "KolStr"
                elif t_inf in ("KolOptStr", "KolOptInt", "KolOptFloat"): ret_type_c = self._ctype_of_key(t_inf)
                elif t_inf == "float": ret_type_c = "double"
                elif t_inf == "bool": ret_type_c = "bool"
                elif t_inf.startswith("list") or t_inf == "kol_array_t": ret_type_c = "kol_array_t"
                elif t_inf in ("KolMap_si", "map"): ret_type_c = "KolMap_si"
                elif self._is_handle_key(t_inf) or self._is_weak_key(t_inf): ret_type_c = self._ctype_of_key(t_inf)
                elif t_inf == "ptr": ret_type_c = "void*"
                elif t_inf in self.struct_fields or t_inf in self.enum_defs: ret_type_c = t_inf

                ret_var = stmt.value.name if isinstance(stmt.value, Ident) else None
                if self._is_borrowed_expr(stmt.value):
                    is_local_ret = isinstance(stmt.value, Ident) and self._is_local_var(stmt.value.name)
                    if not is_local_ret and self._owns_value(t_inf):
                        val = self._value_clone_expr(val, t_inf)
                self._emit(f"{ret_type_c} _kol_ret_val = {val};")
                self._emit_all_active_scope_cleanups(skip_var=ret_var)
                if current_fn_fallible:
                    if t_inf.startswith("list"): self._emit("return kol_result_ok_arr(_kol_ret_val);")
                    elif t_inf in ("KolMap_si", "map"): self._emit("return kol_result_ok_map(_kol_ret_val);")
                    elif t_inf == "str": self._emit("return kol_result_ok_str(_kol_ret_val);")
                    elif t_inf == "float": self._emit("return kol_result_ok_float(_kol_ret_val);")
                    elif t_inf == "bool": self._emit("return kol_result_ok_bool(_kol_ret_val);")
                    elif t_inf == "ptr" or self._is_handle_key(t_inf):
                        self._emit("return kol_result_ok_ptr((void*)_kol_ret_val);")
                    elif t_inf in ("int", "any"):
                        self._emit("return kol_result_ok_int(_kol_ret_val);")
                    else:
                        self._emit("return kol_result_ok_box(&_kol_ret_val, sizeof(_kol_ret_val));")
                elif current_fn_optional:
                    expected_optional_key = {
                        "str": "KolOptStr",
                        "float": "KolOptFloat",
                        "int": "KolOptInt",
                    }.get(opt_ret_kind, "KolOptInt")
                    if isinstance(stmt.value, NoneLit):
                        if opt_ret_kind == "str": self._emit("return kol_opt_str_none();")
                        elif opt_ret_kind == "float": self._emit("return kol_opt_float_none();")
                        else: self._emit("return kol_opt_int_none();")
                    elif t_inf == expected_optional_key:
                        # The expression already owns a complete optional wrapper.
                        self._emit("return _kol_ret_val;")
                    else:
                        if opt_ret_kind == "str": self._emit("return kol_opt_str_some(_kol_ret_val);")
                        elif opt_ret_kind == "float": self._emit("return kol_opt_float_some(_kol_ret_val);")
                        else: self._emit("return kol_opt_int_some(_kol_ret_val);")
                else:
                    self._emit("return _kol_ret_val;")
            else:
                self._emit_all_active_scope_cleanups()
                if current_fn_optional:
                    if opt_ret_kind == "str": self._emit("return kol_opt_str_none();")
                    elif opt_ret_kind == "float": self._emit("return kol_opt_float_none();")
                    else: self._emit("return kol_opt_int_none();")
                else:
                    self._emit("return;")

        elif isinstance(stmt, AssertStmt):
            cond_c = self._gen_expr(stmt.condition)
            self._emit(f"if (!({cond_c})) {{")
            self.indent_level += 1
            self._emit('printf("    FAIL: assertion failed\\n");')
            self._emit('_kol_test_failures++;')
            self.indent_level -= 1
            self._emit("}")

        elif isinstance(stmt, BreakStmt):
            self._emit_loop_scope_cleanups()
            self._emit("break;")

        elif isinstance(stmt, ContinueStmt):
            self._emit_loop_scope_cleanups()
            self._emit("continue;")

        elif isinstance(stmt, FailStmt):
            msg = self._gen_expr(stmt.message)
            if self._is_borrowed_expr(stmt.message):
                msg = self._value_clone_expr(msg, "str")
            self._emit_defers()
            self._emit_all_active_scope_cleanups()
            self._emit(f"return kol_result_err({msg});")

        elif isinstance(stmt, FunctionDecl):
            if not stmt.generic_params:
                self._gen_function_decl(stmt)

        elif isinstance(stmt, MultiAssignStmt):
            all_expr = None
            if isinstance(stmt.value, AwaitExpr) and isinstance(stmt.value.task_expr, AllExpr):
                all_expr = stmt.value.task_expr
            elif isinstance(stmt.value, AllExpr):
                all_expr = stmt.value

            if not all_expr:
                raise KolError("multi-variable let requires 'all(...)' on the right-hand side", stmt.location)

            tasks = all_expr.tasks
            if len(stmt.names) != len(tasks):
                raise KolError(f"multi-variable let has {len(stmt.names)} variables but {len(tasks)} tasks in all(...)", stmt.location)

            # Start every task on the pool, then collect the results in order.
            spawned = []
            for task_node in tasks:
                call_node = task_node.task_expr if isinstance(task_node, AwaitExpr) else task_node
                if not isinstance(call_node, CallExpr) or not isinstance(call_node.callee, Ident):
                    raise KolError("all(...) arguments must be task function calls", task_node.location)
                fn_name = call_node.callee.name
                ret_key = self.func_ret_types.get(fn_name, "void")
                spawned.append((self._gen_spawn(SpawnExpr(call=call_node, location=task_node.location)), ret_key))

            for (fut, ret_key), var_name in zip(spawned, stmt.names):
                val = self._emit_future_value(fut, ret_key, True)
                self.var_types[var_name] = ret_key
                safe_var = self._safe_c_name(var_name)
                self._register_scope_binding(var_name)
                if ret_key == "void":
                    self._emit(f"int64_t {safe_var} = 0;")
                else:
                    self._emit(f"{self._ctype_of_key(ret_key)} {safe_var} = {val};")
                    if self.scope_stack:
                        self.scope_stack[-1].append((var_name, ret_key))

        elif isinstance(stmt, ExternDecl):
            pass

        elif isinstance(stmt, WhenStmt):
            branch = self._eval_when_branch(stmt)
            # This compile-time branch can be nested inside a runtime branch.
            # Snapshot the selected body's entry so outer move allowances
            # cannot revive a value moved earlier in the current body.
            self.branch_move_entry_stack.append(set(self.moved_owned_vars))
            for s in branch:
                self._gen_statement(s, current_fn_fallible, current_fn_optional, opt_ret_kind, is_return)
            self.branch_move_entry_stack.pop()

        elif isinstance(stmt, SystemBlock):
            old_sys = self.in_system_block
            self.in_system_block = True
            for s in stmt.body:
                self._gen_statement(s, current_fn_fallible, current_fn_optional, opt_ret_kind, is_return)
            self.in_system_block = old_sys

        else:
            value_key = self._infer_expr_type(stmt)
            expr = self._gen_expr(stmt)
            if expr:
                if self._owns_value(value_key) and not self._is_borrowed_expr(stmt):
                    discarded = self._temp_var("discarded")
                    self._emit(f"{self._ctype_of_key(value_key)} {discarded} = {expr};")
                    for line in self._drop_owned_value(discarded, value_key):
                        self._emit(line)
                else:
                    self._emit(f"{expr};")

    def _gen_var_decl(self, decl: VarDecl, global_scope: bool = False):
        if decl.is_const:
            c_type = "int64_t"
            type_key = "int"
            if decl.type_annot:
                tname = decl.type_annot.name
                type_key = tname
                if tname == "float": c_type = "double"
                elif tname == "str": c_type = "KolStr"
                elif tname == "bool": c_type = "bool"
                elif tname == "int": c_type = "int64_t"
                else: c_type = tname
            elif decl.value:
                if isinstance(decl.value, FloatLit):
                    c_type = "double"
                    type_key = "float"
                elif isinstance(decl.value, IntLit):
                    c_type = "int64_t"
                    type_key = "int"
                elif isinstance(decl.value, (StrLit, StrInterp)):
                    c_type = "KolStr"
                    type_key = "str"
                elif isinstance(decl.value, BoolLit):
                    c_type = "bool"
                    type_key = "bool"
                else:
                    t = self._infer_expr_type(decl.value)
                    type_key = t
                    if t == "float": c_type = "double"
                    elif t == "str": c_type = "KolStr"
                    elif t == "bool": c_type = "bool"
                    else: c_type = "int64_t"

            self.var_types[decl.name] = type_key
            self.mutable_vars.discard(decl.name)
            safe_name = self._safe_c_name(decl.name)
            val_c = self._gen_expr(decl.value) if decl.value else "0"
            if c_type == "KolStr":
                const_line = f"#define {safe_name} ({val_c})"
            else:
                const_line = f"static const {c_type} {safe_name} = {val_c};"
            if const_line not in self.global_consts:
                self.global_consts.append(const_line)
            return

        if decl.value and isinstance(decl.value, LambdaExpr):
            self.lambda_count += 1
            lam_id = self.lambda_count
            ret_type = "int64_t"
            param_type = "int64_t"
            p_name = decl.value.params[0] if decl.value.params else "x"
            p_safe = self._safe_c_name(p_name)
            self.var_types[p_name] = "int"
            body_c = self._gen_expr(decl.value.body)

            lambda_func = f"static {ret_type} _kol_lambda_{lam_id}({param_type} {p_safe}) {{\n    return {body_c};\n}}"
            self.helper_funcs.append(lambda_func)

            safe_name = self._safe_c_name(decl.name)
            typedef_name = f"_kol_fn_t_{lam_id}"
            self.type_decls.append(f"typedef {ret_type} (*{typedef_name})({param_type});")
            self._emit(f"{typedef_name} {safe_name} = _kol_lambda_{lam_id};")
            self.var_types[decl.name] = f"lambda_{lam_id}"
            return

        type_str = "int64_t"
        type_key = "int"

        if decl.type_annot:
            tname = decl.type_annot.name
            type_key = tname
            if decl.type_annot.is_optional:
                type_key = self._tkey(decl.type_annot)
                type_str = self._ctype_of_key(type_key)
            elif tname == "ptr": type_str = "void*"
            elif tname in self.HANDLE_NAMES:
                type_key = self._tkey(decl.type_annot)
                type_str = self._ctype_of_key(type_key)
            elif tname == "int": type_str = "int64_t"
            elif tname == "float": type_str = "double"
            elif tname == "bool": type_str = "bool"
            elif tname == "str": type_str = "KolStr"
            elif tname == "list":
                type_str = "kol_array_t"
                type_key = self._tkey(decl.type_annot)
            elif tname == "map":
                type_key = "KolMap_si"
                type_str = "KolMap_si"
            else: type_str = tname
        elif decl.value:
            t_inf = self._infer_expr_type(decl.value)
            type_key = t_inf
            if t_inf.startswith("list"):
                type_str = "kol_array_t"
            elif t_inf == "str":
                type_str = "KolStr"
            elif t_inf == "float":
                type_str = "double"
            elif t_inf == "bool":
                type_str = "bool"
            elif t_inf == "ptr":
                type_str = "void*"
            elif t_inf in ("KolMap_si", "map"):
                type_str = "KolMap_si"
            elif self._is_handle_key(t_inf) or self._is_weak_key(t_inf):
                type_str = self._ctype_of_key(t_inf)
            elif t_inf not in ("int", "void") and t_inf in self.struct_fields:
                type_str = t_inf          # ← ADD THIS LINE    

            if isinstance(decl.value, StrLit) or isinstance(decl.value, StrInterp):
                type_key = "str"
                type_str = "KolStr"
            elif isinstance(decl.value, FloatLit):
                type_key = "float"
                type_str = "double"
            elif isinstance(decl.value, BoolLit):
                type_key = "bool"
                type_str = "bool"
            elif isinstance(decl.value, IntLit):
                type_key = "int"
                type_str = "int64_t"
            elif isinstance(decl.value, MapExpr):
                type_key = "KolMap_si"
                type_str = "KolMap_si"
            elif isinstance(decl.value, Ident):
                type_key = self.var_types.get(decl.value.name, "int")
                if type_key == "str": type_str = "KolStr"
                elif type_key == "float": type_str = "double"
                elif type_key == "bool": type_str = "bool"
                elif type_key == "ptr": type_str = "void*"
                elif type_key == "int": type_str = "int64_t"
                elif type_key == "list" or type_key.startswith("list"): type_str = "kol_array_t"
                else: type_str = self._ctype_of_key(type_key)
            elif isinstance(decl.value, CallExpr) and isinstance(decl.value.callee, FieldAccess) and isinstance(decl.value.callee.target, Ident):
                outer_n = decl.value.callee.target.name
                inner_n = decl.value.callee.field_name
                mangled = f"{outer_n}_{inner_n}"
                if mangled in self.struct_fields:
                    type_key = mangled
                    type_str = mangled
            elif isinstance(decl.value, CallExpr) and isinstance(decl.value.callee, Ident):
                fn_name = decl.value.callee.name
                if fn_name in self.func_ret_types:
                    type_key = self.func_ret_types[fn_name]
                    if type_key == "str": type_str = "KolStr"
                    elif type_key == "float": type_str = "double"
                    elif type_key == "bool": type_str = "bool"
                    elif type_key == "int": type_str = "int64_t"
                    elif type_key.startswith("list"): type_str = "kol_array_t"
                    elif self._is_weak_key(type_key): type_str = self._ctype_of_key(type_key)
                    else: type_str = type_key
                elif fn_name in self.struct_fields:
                    type_key = fn_name
                    type_str = fn_name
                elif fn_name in self.enum_defs:
                    type_key = fn_name
                    type_str = fn_name
                else:
                    for e_name, e_decl in self.enum_defs.items():
                        if any(v.name == fn_name for v in e_decl.variants):
                            type_key = e_name
                            type_str = e_name
                            break
            elif isinstance(decl.value, AwaitExpr) and isinstance(decl.value.task_expr, CallExpr) and isinstance(decl.value.task_expr.callee, Ident):
                fn_name = decl.value.task_expr.callee.name
                if fn_name in self.func_ret_types:
                    type_key = self.func_ret_types[fn_name]
                    if type_key == "str": type_str = "KolStr"
                    elif type_key == "float": type_str = "double"
                    elif type_key == "bool": type_str = "bool"
                    elif type_key == "int": type_str = "int64_t"
                    elif type_key.startswith("list"): type_str = "kol_array_t"
                    elif self._is_weak_key(type_key): type_str = self._ctype_of_key(type_key)
                    else: type_str = type_key
            elif isinstance(decl.value, ChannelExpr):
                type_str = "KolChannel*"
                type_key = f"channel_{self._tkey(decl.value.elem_type)}"
            elif isinstance(decl.value, ListExpr):
                type_str = "kol_array_t"
                # An explicit annotation is authoritative, especially for empty
                # arrays and nested arrays where inference has no element value.
                if not decl.type_annot:
                    if decl.value.elements:
                        first_t = self._infer_expr_type(decl.value.elements[0])
                        if first_t == "str": type_key = "list_str"
                        elif first_t == "float": type_key = "list_float"
                        elif first_t == "bool": type_key = "list_bool"
                        elif first_t.startswith("list_"): type_key = f"list_{first_t}"
                        elif first_t in ("KolMap_si", "map"): type_key = "list_KolMap_si"
                        elif first_t in self.struct_fields or first_t in self.enum_defs: type_key = f"list_{first_t}"
                        else: type_key = "list_int"
                    else:
                        type_key = "list_int"

        self.var_types[decl.name] = type_key
        if decl.is_mut:
            self.mutable_vars.add(decl.name)
        else:
            self.mutable_vars.discard(decl.name)
        self.moved_owned_vars.discard(decl.name)
        safe_decl_name = self._safe_c_name(decl.name)

        def register_initialized_local():
            if self.scope_stack and not global_scope:
                self.scope_stack[-1].append((decl.name, type_key))
                self._register_scope_binding(decl.name)

        if decl.value:
            if isinstance(decl.value, CallExpr) and isinstance(decl.value.callee, FieldAccess) and isinstance(decl.value.callee.target, Ident) and f"{decl.value.callee.target.name}_{decl.value.callee.field_name}" in self.struct_fields:
                struct_name = f"{decl.value.callee.target.name}_{decl.value.callee.field_name}"
                self._emit(f"{struct_name} {safe_decl_name} = {{0}};")
                register_initialized_local()
                field_keys = dict(self.struct_field_keys.get(struct_name, []))
                assignments = decl.value.named_args if decl.value.named_args else [
                    (self.struct_fields[struct_name][i][0], arg) for i, arg in enumerate(decl.value.args)
                ]
                for arg_name, arg_expr in assignments:
                    field_key = field_keys.get(arg_name, "int")
                    if isinstance(arg_expr, ListExpr) and not arg_expr.elements and field_key.startswith("list_"):
                        self.list_type_hint = field_key
                    val_c = self._gen_expr(arg_expr)
                    self.list_type_hint = None
                    move_source = self._can_move_from_ident(arg_expr, decl.name, field_key)
                    if self._is_borrowed_expr(arg_expr) and self._owns_value(field_key) and not move_source:
                        val_c = self._value_clone_expr(val_c, field_key)
                    self._emit(f"{safe_decl_name}.{arg_name} = {val_c};")
                    if move_source:
                        self._zero_moved_source(arg_expr.name, field_key)
            elif isinstance(decl.value, CallExpr) and isinstance(decl.value.callee, Ident) and decl.value.callee.name in self.struct_fields:
                struct_name = decl.value.callee.name
                self._emit(f"{struct_name} {safe_decl_name} = {{0}};")
                register_initialized_local()
                field_keys = dict(self.struct_field_keys.get(struct_name, []))
                assignments = decl.value.named_args if decl.value.named_args else [
                    (self.struct_fields[struct_name][i][0], arg) for i, arg in enumerate(decl.value.args)
                ]
                for arg_name, arg_expr in assignments:
                    field_key = field_keys.get(arg_name, "int")
                    if isinstance(arg_expr, ListExpr) and not arg_expr.elements and field_key.startswith("list_"):
                        self.list_type_hint = field_key
                    val_c = self._gen_expr(arg_expr)
                    self.list_type_hint = None
                    move_source = self._can_move_from_ident(arg_expr, decl.name, field_key)
                    if self._is_borrowed_expr(arg_expr) and self._owns_value(field_key) and not move_source:
                        val_c = self._value_clone_expr(val_c, field_key)
                    self._emit(f"{safe_decl_name}.{arg_name} = {val_c};")
                    if move_source:
                        self._zero_moved_source(arg_expr.name, field_key)
            else:
                if isinstance(decl.value, ListExpr) and type_key.startswith("list"):
                    self.list_type_hint = type_key
                val_str = self._gen_expr(decl.value)
                self.list_type_hint = None
                move_source = self._can_move_from_ident(decl.value, decl.name, type_key)
                if self._is_borrowed_expr(decl.value) and self._owns_value(type_key) and not move_source:
                    val_str = self._value_clone_expr(val_str, type_key)
                self._emit(f"{type_str} {safe_decl_name} = {val_str};")
                register_initialized_local()
                if move_source:
                    self._zero_moved_source(decl.value.name, type_key)
        elif type_str == "kol_array_t":
            self._emit(f"{type_str} {safe_decl_name} = {{0}};")
            register_initialized_local()
        elif self._owns_value(type_key):
            self._emit(f"{type_str} {safe_decl_name} = {{0}};")
            register_initialized_local()
        else:
            self._emit(f"{type_str} {safe_decl_name};")
            register_initialized_local()

    def _gen_function_decl(self, decl: FunctionDecl):
        is_main = (decl.name == "main")
        ret_type = "int" if is_main else "void"
        is_fallible = False
        is_optional = False
        opt_ret_kind = "int"
        if decl.return_type:
            rt = decl.return_type.name
            if decl.return_type.is_optional and rt == "map":
                raise KolError("optional map returns are not supported; use a fallible map return", decl.return_type.location)
            if decl.return_type.is_fallible:
                ret_type = "KolResult"
                is_fallible = True
            elif decl.return_type.is_optional:
                is_optional = True
                opt_ret_kind = rt
                if rt == "str": ret_type = "KolOptStr"
                elif rt == "float": ret_type = "KolOptFloat"
                else: ret_type = "KolOptInt"
            elif rt in self.HANDLE_NAMES or rt == "map": ret_type = self._ctype_of_key(self._tkey(decl.return_type))
            elif rt == "int": ret_type = "int64_t"
            elif rt == "float": ret_type = "double"
            elif rt == "bool": ret_type = "bool"
            elif rt == "str": ret_type = "KolStr"
            elif rt == "list": ret_type = "kol_array_t"
            else: ret_type = rt

        c_fn_name = "main" if is_main else f"_kol_fn_{decl.name}"
        saved_var_types = dict(self.var_types)
        saved_concurrent = self.current_fn_concurrent
        saved_param_names = self.current_fn_param_names
        self.current_fn_concurrent = f"fn:{decl.name}" in self.concurrent_callable_keys
        self.current_fn_param_names = {p.name for p in decl.params}
        saved_last_uses = self.last_use_expr_ids
        saved_branch_alternatives = self.branch_alternative_expr_ids
        saved_moved_vars = self.moved_owned_vars
        saved_mutable_vars = self.mutable_vars
        self.mutable_vars = set(self.global_mut_vars) | {p.name for p in decl.params if p.is_mut}
        liveness = OwnershipLiveness()
        self.last_use_expr_ids = liveness.analyze(decl.body)
        self.branch_alternative_expr_ids = set(liveness.branch_alternative_uses)
        self.moved_owned_vars = set()
        saved_fn_fallible = self.cur_fn_fallible
        saved_fallible_return_key = self.current_fallible_return_key
        self.cur_fn_fallible = is_fallible
        self.current_fallible_return_key = (
            self._tkey(decl.return_type, allow_fallible=True) if is_fallible else None
        )

        params_code = []
        param_aliases = []
        for p in decl.params:
            pt = "int64_t"
            pk = "int"
            if p.type_annot:
                pn = p.type_annot.name
                pk = pn
                if p.type_annot.is_optional:
                    pk = self._tkey(p.type_annot)
                    pt = self._ctype_of_key(pk)
                elif pn in self.HANDLE_NAMES:
                    pk = self._tkey(p.type_annot)
                    pt = self._ctype_of_key(pk)
                elif pn == "int": pt = "int64_t"
                elif pn == "float": pt = "double"
                elif pn == "bool": pt = "bool"
                elif pn == "str": pt = "KolStr"
                elif pn == "list":
                    pt = "kol_array_t"
                    pk = self._tkey(p.type_annot)
                elif pn == "map":
                    pt = "KolMap_si"
                    pk = "KolMap_si"
                elif pn in self.struct_fields or pn in self.enum_defs: pt = pn
            self.var_types[p.name] = pk
            p_safe = self._safe_c_name(p.name)
            if self._param_pointer(p):
                params_code.append(f"{self._proto_param_ctype(p)} {p_safe}_ref")
                param_aliases.append(p_safe)
            else:
                params_code.append(f"{pt} {p_safe}")

        param_str = ", ".join(params_code) if params_code else "void"
        # The C entry point receives argc/argv even when the KOL main function
        # declares no parameters; std.args exposes a safe KOL-level view.
        if is_main and not decl.params:
            param_str = "int argc, char** argv"

        inline_prefix = "static inline " if (decl.is_pure and not is_main) else ""
        self._emit(f"{inline_prefix}{ret_type} {c_fn_name}({param_str}) {{")
        for alias in param_aliases:
            self._emit(f"#define {alias} (*{alias}_ref)")
        self.indent_level += 1
        self.defer_stack.append([])
        self._push_scope()
        if is_main and not decl.params:
            self._emit("kol_runtime_set_args(argc, argv);")

        body = decl.body
        tail_return_emitted = False
        for idx, stmt in enumerate(body):
            if idx == len(body) - 1 and ret_type != "void" and not is_main and not isinstance(stmt, ReturnStmt):
                if isinstance(stmt, MatchStmt):
                    self._gen_statement(stmt, current_fn_fallible=is_fallible, current_fn_optional=is_optional, opt_ret_kind=opt_ret_kind, is_return=True)
                    tail_return_emitted = True
                    continue
                if not isinstance(stmt, (
                    VarDecl, Assignment, IfStmt, ForStmt, WhileStmt, LoopStmt,
                    ArenaStmt, SystemBlock, RawBlock, TestBlock, DeferStmt,
                )):
                    # Route implicit tail expressions through the same ownership-aware
                    # return lowering as an explicit `return`. This clones borrowed
                    # fields/parameters and drops every other local before returning.
                    self._gen_statement(
                        ReturnStmt(value=stmt, location=stmt.location),
                        current_fn_fallible=is_fallible,
                        current_fn_optional=is_optional,
                        opt_ret_kind=opt_ret_kind,
                    )
                    tail_return_emitted = True
                    continue
            self._gen_statement(stmt, current_fn_fallible=is_fallible, current_fn_optional=is_optional, opt_ret_kind=opt_ret_kind)

        if not (tail_return_emitted or (body and isinstance(body[-1], ReturnStmt))):
            self._emit_defers()
        if tail_return_emitted or (body and isinstance(body[-1], ReturnStmt)):
            # Return lowering already emitted all active-scope cleanup. Pop the
            # compiler scope without generating unreachable drops after return.
            self._pop_scope_without_cleanup()
        else:
            self._pop_and_emit_cleanup()
        if is_main:
            self._emit("return 0;")
        self.defer_stack.pop()
        self.cur_fn_fallible = saved_fn_fallible
        self.current_fallible_return_key = saved_fallible_return_key
        self.last_use_expr_ids = saved_last_uses
        self.branch_alternative_expr_ids = saved_branch_alternatives
        self.moved_owned_vars = saved_moved_vars
        self.mutable_vars = saved_mutable_vars
        self.current_fn_concurrent = saved_concurrent
        self.current_fn_param_names = saved_param_names
        self.var_types = saved_var_types

        self.indent_level -= 1
        self._emit("}")
        for alias in param_aliases:
            self._emit(f"#undef {alias}")
        self._emit("")


    def _gen_method_decl(self, type_name: str, decl: FunctionDecl, impl_interface: Optional[str] = None):
        ret_type = "void"
        if decl.return_type:
            rt = decl.return_type.name
            if decl.return_type.is_optional and rt == "map":
                raise KolError("optional map returns are not supported; use a fallible map return", decl.return_type.location)
            if rt in self.HANDLE_NAMES or rt == "map":
                ret_type = self._ctype_of_key(self._tkey(decl.return_type))
            elif rt == "int": ret_type = "int64_t"
            elif rt == "float": ret_type = "double"
            elif rt == "bool": ret_type = "bool"
            elif rt == "str": ret_type = "KolStr"
            else: ret_type = rt

        if type_name not in self.type_impl_methods:
            self.type_impl_methods[type_name] = {}
        self.type_impl_methods[type_name][decl.name] = decl.return_type.name if decl.return_type else "void"

        c_fn_name = f"_kol_impl_{impl_interface}_{type_name}_{decl.name}" if impl_interface else f"_kol_method_{type_name}_{decl.name}"
        saved_var_types = dict(self.var_types)
        saved_concurrent = self.current_fn_concurrent
        saved_param_names = self.current_fn_param_names
        self.current_fn_concurrent = f"method:{type_name}.{decl.name}" in self.concurrent_callable_keys
        self.current_fn_param_names = {"self"} | {p.name for p in decl.params}
        saved_last_uses = self.last_use_expr_ids
        saved_branch_alternatives = self.branch_alternative_expr_ids
        saved_moved_vars = self.moved_owned_vars
        liveness = OwnershipLiveness()
        self.last_use_expr_ids = liveness.analyze(decl.body)
        self.branch_alternative_expr_ids = set(liveness.branch_alternative_uses)
        self.moved_owned_vars = set()

        params_code = [f"{type_name}* self"]
        self.var_types["self"] = type_name

        for p in decl.params:
            pt = "int64_t"
            pk = "int"
            if p.type_annot:
                pn = p.type_annot.name
                pk = pn
                if p.type_annot.is_optional:
                    pk = self._tkey(p.type_annot)
                    pt = self._ctype_of_key(pk)
                elif pn in self.HANDLE_NAMES:
                    pk = self._tkey(p.type_annot)
                    pt = self._ctype_of_key(pk)
                elif pn == "int": pt = "int64_t"
                elif pn == "float": pt = "double"
                elif pn == "bool": pt = "bool"
                elif pn == "str": pt = "KolStr"
                elif pn == "map": pt = "KolMap_si"; pk = "KolMap_si"
                elif pn == "list": pt = "kol_array_t"; pk = self._tkey(p.type_annot)
                else: pt = pn
            self.var_types[p.name] = pk
            self.var_types[f"_kol_{p.name}"] = pk
            params_code.append(f"{pt} _kol_{p.name}")

        param_str = ", ".join(params_code)

        self._emit(f"{ret_type} {c_fn_name}({param_str}) {{")
        self.indent_level += 1
        self.defer_stack.append([])
        self._push_scope()

        body = decl.body
        tail_return_emitted = False
        for idx, stmt in enumerate(body):
            if idx == len(body) - 1 and ret_type != "void" and not isinstance(stmt, ReturnStmt):
                if isinstance(stmt, MatchStmt):
                    self._gen_statement(stmt, is_return=True)
                    tail_return_emitted = True
                    continue
                if not isinstance(stmt, (
                    VarDecl, Assignment, IfStmt, ForStmt, WhileStmt, LoopStmt,
                    MatchStmt, ArenaStmt, SystemBlock, RawBlock, TestBlock, DeferStmt,
                )):
                    # Keep method tail returns consistent with explicit returns:
                    # transfer local owners, clone borrowed fields/parameters,
                    # and release unrelated locals.
                    self._gen_statement(ReturnStmt(value=stmt, location=stmt.location))
                    tail_return_emitted = True
                    continue
            self._gen_statement(stmt)

        if not (tail_return_emitted or (body and isinstance(body[-1], ReturnStmt))):
            self._emit_defers()
        if tail_return_emitted or (body and isinstance(body[-1], ReturnStmt)):
            self._pop_scope_without_cleanup()
        else:
            self._pop_and_emit_cleanup()
        self.defer_stack.pop()

        self.indent_level -= 1
        self._emit("}")
        self._emit("")
        self.last_use_expr_ids = saved_last_uses
        self.branch_alternative_expr_ids = saved_branch_alternatives
        self.moved_owned_vars = saved_moved_vars
        self.current_fn_concurrent = saved_concurrent
        self.current_fn_param_names = saved_param_names
        self.var_types = saved_var_types

        if impl_interface:
            alias_fn_name = f"_kol_method_{type_name}_{decl.name}"
            call_args = ["self"]
            for p in decl.params:
                p_safe = self._safe_c_name(p.name)
                call_args.append(p_safe)
            ret_prefix = "return " if ret_type != "void" else ""
            self._emit(f"{ret_type} {alias_fn_name}({param_str}) {{")
            self._emit(f"    {ret_prefix}{c_fn_name}({', '.join(call_args)});")
            self._emit("}")
            self._emit("")

    # ------------------------------------------------------------------
    # Tasks, futures, select
    # ------------------------------------------------------------------
    @staticmethod
    def _ownership_suffix(type_key: str) -> str:
        return "".join(ch if ch.isalnum() else "_" for ch in type_key)

    def _add_ownership_proto(self, declaration: str):
        if declaration not in self.ownership_proto_set:
            self.ownership_proto_set.add(declaration)
            self.proto_decls.append(declaration)

    def _owns_value(self, type_key: str, seen: Optional[Set[str]] = None) -> bool:
        # Ownership classification is centralized in the recursive type plan.
        # Keep the cycle-safe fallback for compiler-generated/foreign keys
        # that are not represented in the source AST.
        if self.ownership_planner is not None:
            layout = self.ownership_planner.layout_key(type_key)
            if layout.kind != "opaque":
                return layout.owns_resources
        if type_key in ("str", "KolMap_si", "map") or self._is_handle_key(type_key) or type_key == "list" or type_key.startswith("list_"):
            return True
        seen = set() if seen is None else seen
        if type_key in seen:
            return False
        next_seen = set(seen)
        next_seen.add(type_key)
        if type_key in self.struct_field_keys:
            return any(self._owns_value(field_key, next_seen)
                       for _field_name, field_key in self.struct_field_keys[type_key])
        if type_key in self.enum_field_keys:
            return any(self._owns_value(field_key, next_seen)
                       for variant_fields in self.enum_field_keys[type_key].values()
                       for _field_name, field_key in variant_fields)
        return False

    def _value_clone_expr(self, value_expr: str, type_key: str) -> str:
        if self._is_weak_key(type_key):
            return f"kol_weak_clone({value_expr})"
        if type_key in ("KolMap_si", "map"):
            return f"kol_map_si_clone(&({value_expr}))"
        if type_key == "KolOptStr":
            return f"kol_opt_str_clone({value_expr})"
        if type_key == "str":
            return f"kol_str_clone({value_expr})"
        if self._is_handle_key(type_key):
            c_type = self._ctype_of_key(type_key)
            return f"(({c_type})kol_obj_clone((void*)({value_expr})))"
        if type_key == "list" or type_key.startswith("list_"):
            self._ensure_array_glue(type_key)
            return f"_kol_clone_array_{self._ownership_suffix(type_key)}({value_expr})"
        if type_key in self.struct_field_keys:
            self._ensure_type_glue(type_key)
            if self._owns_value(type_key):
                return f"_kol_clone_{self._ownership_suffix(type_key)}({value_expr})"
        if type_key in self.enum_field_keys:
            self._ensure_type_glue(type_key)
            if self._owns_value(type_key):
                return f"_kol_clone_{self._ownership_suffix(type_key)}({value_expr})"
        return value_expr

    def _drop_owned_value(self, value_expr: str, type_key: str) -> List[str]:
        if self._is_weak_key(type_key):
            return [f"kol_weak_drop_value({value_expr});"]
        if type_key in ("KolMap_si", "map"):
            return [f"kol_map_si_drop(&({value_expr}));"]
        if type_key == "KolOptStr":
            return [f"kol_opt_str_drop(&({value_expr}));"]
        if type_key == "str":
            return [f"kol_str_drop({value_expr});"]
        if self._is_handle_key(type_key):
            return [f"kol_obj_release({value_expr});"]
        if type_key == "list" or type_key.startswith("list_"):
            self._ensure_array_glue(type_key)
            return [f"_kol_drop_array_{self._ownership_suffix(type_key)}(&({value_expr}));"]
        if type_key in self.struct_field_keys and self._owns_value(type_key):
            self._ensure_type_glue(type_key)
            return [f"_kol_drop_{self._ownership_suffix(type_key)}(&({value_expr}));"]
        if type_key in self.enum_field_keys and self._owns_value(type_key):
            self._ensure_type_glue(type_key)
            return [f"_kol_drop_{self._ownership_suffix(type_key)}(&({value_expr}));"]
        return []

    def _ensure_type_glue(self, type_key: str):
        if type_key in self.ownership_type_helpers:
            return
        is_struct = type_key in self.struct_field_keys
        is_enum = type_key in self.enum_field_keys
        if not (is_struct or is_enum) or not self._owns_value(type_key):
            return

        suffix = self._ownership_suffix(type_key)
        clone_name = f"_kol_clone_{suffix}"
        drop_name = f"_kol_drop_{suffix}"
        self.ownership_type_helpers.add(type_key)
        self._add_ownership_proto(f"static {type_key} {clone_name}({type_key} value);")
        self._add_ownership_proto(f"static void {drop_name}({type_key} *value);")

        if is_struct:
            fields = self.struct_field_keys[type_key]
            clone_lines = [f"static {type_key} {clone_name}({type_key} value) {{",
                           f"    {type_key} copy = value;"]
            for field_name, field_key in fields:
                if self._owns_value(field_key):
                    child_expr = self._value_clone_expr(f"value.{field_name}", field_key)
                    clone_lines.append(f"    copy.{field_name} = {child_expr};")
            clone_lines += ["    return copy;", "}"]
            drop_lines = [f"static void {drop_name}({type_key} *value) {{", "    if (!value) return;"]
            for field_name, field_key in reversed(fields):
                for line in self._drop_owned_value(f"value->{field_name}", field_key):
                    drop_lines.append("    " + line)
            drop_lines.append("}")
            self.ownership_helper_funcs.append("\n".join(clone_lines + [""] + drop_lines))
            return

        enum_decl = self.enum_defs[type_key]
        clone_lines = [f"static {type_key} {clone_name}({type_key} value) {{",
                       f"    {type_key} copy = value;", "    switch (value.tag) {"]
        drop_lines = [f"static void {drop_name}({type_key} *value) {{",
                      "    if (!value) return;", "    switch (value->tag) {"]
        for variant in enum_decl.variants:
            fields = self.enum_field_keys[type_key].get(variant.name, [])
            owned = [(n, k) for n, k in fields if self._owns_value(k)]
            if not owned:
                continue
            clone_lines.append(f"    case {type_key}_{variant.name}:")
            for field_name, field_key in owned:
                value = self._value_clone_expr(f"value.data.{variant.name}.{field_name}", field_key)
                clone_lines.append(f"        copy.data.{variant.name}.{field_name} = {value};")
            clone_lines += ["        break;"]
            drop_lines.append(f"    case {type_key}_{variant.name}:")
            for field_name, field_key in reversed(owned):
                for line in self._drop_owned_value(f"value->data.{variant.name}.{field_name}", field_key):
                    drop_lines.append("        " + line)
            drop_lines.append("        break;")
        clone_lines += ["    default: break;", "    }", "    return copy;", "}"]
        drop_lines += ["    default: break;", "    }", "}"]
        self.ownership_helper_funcs.append("\n".join(clone_lines + [""] + drop_lines))

    def _ensure_element_callbacks(self, type_key: str):
        if not self._owns_value(type_key):
            return (None, None)
        suffix = self._ownership_suffix(type_key)
        clone_cb = f"_kol_clone_elem_{suffix}"
        drop_cb = f"_kol_drop_elem_{suffix}"
        if type_key == "str":
            pass
        elif self._is_weak_key(type_key):
            pass
        elif type_key in ("KolMap_si", "map", "KolOptStr"):
            pass
        elif self._is_handle_key(type_key):
            pass
        elif type_key == "list" or type_key.startswith("list_"):
            self._ensure_array_glue(type_key)
        elif type_key in self.struct_field_keys or type_key in self.enum_field_keys:
            self._ensure_type_glue(type_key)
        else:
            return (None, None)

        if type_key in self.ownership_callback_helpers:
            return (clone_cb, drop_cb)
        self.ownership_callback_helpers.add(type_key)
        self._add_ownership_proto(f"static void {clone_cb}(void *dst, const void *src);")
        self._add_ownership_proto(f"static void {drop_cb}(void *value);")
        c_type = self._ctype_of_key(type_key)

        if type_key == "str":
            clone_body = "*(KolStr*)dst = kol_str_clone(*(const KolStr*)src);"
            drop_body = "kol_str_drop(*(KolStr*)value);"
        elif self._is_weak_key(type_key):
            clone_body = "*(KolWeak*)dst = kol_weak_clone(*(const KolWeak*)src);"
            drop_body = "kol_weak_drop_value(*(KolWeak*)value);"
        elif type_key in ("KolMap_si", "map"):
            clone_body = "*(KolMap_si*)dst = kol_map_si_clone((const KolMap_si*)src);"
            drop_body = "kol_map_si_drop((KolMap_si*)value);"
        elif type_key == "KolOptStr":
            clone_body = "*(KolOptStr*)dst = kol_opt_str_clone(*(const KolOptStr*)src);"
            drop_body = "kol_opt_str_drop((KolOptStr*)value);"
        elif self._is_handle_key(type_key):
            clone_body = f"{c_type} item = *({c_type} const*)src; kol_obj_retain(item); *({c_type}*)dst = item;"
            drop_body = f"kol_obj_release(*({c_type}*)value);"
        elif type_key == "list" or type_key.startswith("list_"):
            array_suffix = self._ownership_suffix(type_key)
            clone_body = f"*(kol_array_t*)dst = _kol_clone_array_{array_suffix}(*(const kol_array_t*)src);"
            drop_body = f"_kol_drop_array_{array_suffix}((kol_array_t*)value);"
        else:
            type_suffix = self._ownership_suffix(type_key)
            clone_body = f"*({c_type}*)dst = _kol_clone_{type_suffix}(*(const {c_type}*)src);"
            drop_body = f"_kol_drop_{type_suffix}(({c_type}*)value);"

        self.ownership_helper_funcs.append(
            f"static void {clone_cb}(void *dst, const void *src) {{ {clone_body} }}\n"
            f"static void {drop_cb}(void *value) {{ {drop_body} }}"
        )
        return (clone_cb, drop_cb)

    def _ensure_array_glue(self, type_key: str):
        if type_key in self.ownership_array_helpers:
            return
        if type_key == "list":
            elem_key = "int"
        elif type_key.startswith("list_"):
            elem_key = type_key[5:]
        else:
            return
        self.ownership_array_helpers.add(type_key)
        suffix = self._ownership_suffix(type_key)
        clone_name = f"_kol_clone_array_{suffix}"
        drop_name = f"_kol_drop_array_{suffix}"
        clone_cb, drop_cb = self._ensure_element_callbacks(elem_key)
        self._add_ownership_proto(f"static kol_array_t {clone_name}(kol_array_t value);")
        self._add_ownership_proto(f"static void {drop_name}(kol_array_t *value);")
        c_type = self._ctype_of_key(elem_key)
        clone_fn = clone_cb if clone_cb else "NULL"
        drop_fn = drop_cb if drop_cb else "NULL"
        clone_body = (
            f"static kol_array_t {clone_name}(kol_array_t value) {{\n"
            f"    return kol_array_clone_with(&value, sizeof({c_type}), {clone_fn});\n"
            "}"
        )
        if drop_cb:
            drop_body = (
                f"static void {drop_name}(kol_array_t *value) {{\n"
                f"    kol_array_drop_with(value, {drop_fn});\n"
                "}"
            )
        else:
            drop_body = (
                f"static void {drop_name}(kol_array_t *value) {{\n"
                "    kol_array_free(value);\n"
                "}"
            )
        self.ownership_helper_funcs.append(clone_body + "\n" + drop_body)

    def _acquire_lines(self, ref: str, key: str, borrowed: bool) -> List[str]:
        """Clone borrowed values before transferring them to another owner."""
        if not borrowed:
            return []
        if key in ("str", "KolMap_si", "map", "KolOptStr") or key == "list" or key.startswith("list_") or key in self.struct_field_keys or key in self.enum_field_keys or self._is_weak_key(key):
            return [f"{ref} = {self._value_clone_expr(ref, key)};"]
        if self._is_handle_key(key):
            return [f"kol_obj_retain({ref});"]
        return []

    def _release_lines(self, ref: str, key: str) -> List[str]:
        return self._drop_owned_value(ref, key)

    def _ensure_task_wrapper(self, name: str):
        """Emit the argument struct, run function and result destructor used to spawn `name`."""
        if name in self.task_wrappers:
            return
        self.task_wrappers.add(name)
        decl = self.task_decls[name]
        if decl.generic_params:
            raise KolError(f"generic task function '{name}' cannot be spawned", decl.location)
        if decl.return_type and (decl.return_type.is_fallible or decl.return_type.is_optional):
            raise KolError(f"task '{name}' returns an optional/fallible value; spawn needs a plain return type", decl.location)

        keys = [self._tkey(p.type_annot) if p.type_annot else "int" for p in decl.params]
        fields = [f"    {self._ctype_of_key(k)} a{i};" for i, k in enumerate(keys)] or ["    char _unused;"]
        self.type_decls.append("typedef struct {\n" + "\n".join(fields) + f"\n}} _KolTaskArgs_{name};")

        ret_key = self.func_ret_types.get(name, "void")
        ret_ct = None if ret_key == "void" else self._ctype_of_key(ret_key)
        task_args = []
        task_decl = self.task_decls.get(name)
        for i, key in enumerate(keys):
            value = f"a->a{i}"
            if task_decl and i < len(task_decl.params) and self._param_pointer(task_decl.params[i]):
                value = f"&{value}"
            task_args.append(value)
        call = f"_kol_fn_{name}({', '.join(task_args)})"

        lines = [f"static void _kol_run_{name}(void* raw, void* res) {{",
                 f"    _KolTaskArgs_{name}* a = (_KolTaskArgs_{name}*)raw;",
                 "    (void)res; (void)a;"]
        lines.append(f"    *({ret_ct}*)res = {call};" if ret_ct else f"    {call};")
        for i, k in enumerate(keys):
            lines += ["    " + l for l in self._release_lines(f"a->a{i}", k)]
        lines.append("}")
        self.helper_funcs.append("\n".join(lines))

        if ret_ct:
            rel = self._release_lines(f"(*({ret_ct}*)r)", ret_key)
            if rel:
                self.helper_funcs.append(f"static void _kol_dtor_{name}(void* r) {{\n    " + "\n    ".join(rel) + "\n}")

    def _result_dtor(self, name: str, ret_key: str) -> str:
        if ret_key == "void":
            return "NULL"
        ret_ct = self._ctype_of_key(ret_key)
        return f"_kol_dtor_{name}" if self._release_lines(f"(*({ret_ct}*)r)", ret_key) else "NULL"

    def _gen_spawn(self, expr: "SpawnExpr") -> str:
        call = expr.call
        if (not isinstance(call, CallExpr) or not isinstance(call.callee, Ident)
                or call.callee.name not in self.task_decls or not self.task_decls[call.callee.name].is_task):
            raise KolError("spawn needs a call to a 'task fn', e.g. 'spawn work(5)'", expr.location)
        name = call.callee.name
        decl = self.task_decls[name]
        if call.named_args:
            raise KolError("named arguments are not supported with spawn", expr.location)
        if len(call.args) > len(decl.params):
            raise KolError(f"task '{name}' takes {len(decl.params)} argument(s) but {len(call.args)} were given", expr.location)

        keys = [self._tkey(p.type_annot) if p.type_annot else "int" for p in decl.params]
        ret_key = self.func_ret_types.get(name, "void")
        for param, key in zip(decl.params, keys):
            if not self.ownership_planner.is_sendable_key(key):
                raise KolError(
                    f"task '{name}' parameter '{param.name}' is not sendable; raw pointers and opaque foreign values are local-only",
                    param.location or expr.location,
                )
        if ret_key != "void" and not self.ownership_planner.is_sendable_key(ret_key):
            raise KolError(
                f"task '{name}' return type is not sendable; raw pointers and opaque foreign values cannot cross task boundaries",
                decl.location or expr.location,
            )
        self.uses_conc = True
        self._ensure_task_wrapper(name)
        res_size = "0" if ret_key == "void" else f"sizeof({self._ctype_of_key(ret_key)})"

        # Evaluate the arguments first: they may emit statements of their own.
        arg_vals = []
        for i, p in enumerate(decl.params):
            key = keys[i]
            if i < len(call.args):
                arg_node = call.args[i]
                value = self._gen_expr(arg_node)
                move_source = self._can_move_from_ident(arg_node, f"task_arg_{i}", key)
                arg_vals.append((value, self._is_borrowed_expr(arg_node) and not move_source, arg_node if move_source else None))
            elif p.default_val is not None:
                arg_vals.append((self._gen_expr(p.default_val), False, None))
            else:
                raise KolError(f"task '{name}' is missing argument '{p.name}'", expr.location)

        f = self._temp_var("fut")
        self._emit(f"KolFuture* {f} = kol_future_new(_kol_run_{name}, sizeof(_KolTaskArgs_{name}), {res_size}, {self._result_dtor(name, ret_key)});")
        self._emit(f"_KolTaskArgs_{name}* {f}_a = (_KolTaskArgs_{name}*){f}->args;")
        for i, ((val, borrowed, moved_node), k) in enumerate(zip(arg_vals, keys)):
            self._emit(f"{f}_a->a{i} = {val};")
            for line in self._acquire_lines(f"{f}_a->a{i}", k, borrowed):
                self._emit(line)
            if moved_node is not None:
                self._zero_moved_source(moved_node.name, k)
        self._emit(f"kol_future_submit({f});")
        return f

    def _emit_future_value(self, fut: str, key: str, release: bool) -> str:
        """Wait for a future and return a C expression holding its (independently owned) value."""
        if key == "void":
            self._emit(f"kol_future_wait({fut});")
            if release:
                self._emit(f"kol_obj_release({fut});")
            return "0"
        ct = self._ctype_of_key(key)
        tmp = self._temp_var("aw")
        self._emit(f"{ct} {tmp} = *({ct}*)kol_future_wait({fut});")
        for line in self._acquire_lines(tmp, key, True):
            self._emit(line)
        if release:
            self._emit(f"kol_obj_release({fut});")
        return tmp

    def _gen_await(self, expr: AwaitExpr) -> str:
        t = expr.task_expr
        # `await f(x)`: the caller waits for the result right away, so the call simply
        # runs on the calling thread - no thread, no queue, no overhead.
        if isinstance(t, CallExpr) and isinstance(t.callee, Ident):
            name = t.callee.name
            callee = name if name in self.extern_fns else f"_kol_fn_{name}"
            ret_key = "KolResult" if name in self.fallible_fns else self.func_ret_types.get(name, "void")
            return self._gen_owned_call(
                callee, t.args, ret_key,
                parameter_decls=self.function_param_decls.get(name),
            )
        key = self._infer_expr_type(t)
        if key.startswith("future_"):
            self.uses_conc = True
            fut = self._gen_expr(t)
            return self._emit_future_value(fut, key[len("future_"):], isinstance(t, SpawnExpr))
        return self._gen_expr(t)

    def _gen_builtin_call(self, expr: CallExpr) -> Optional[str]:
        """sleep(ms), now_ms(), cpu_count(), yield_now(), mutex(), atomic(n)"""
        if not isinstance(expr.callee, Ident):
            return None
        name = expr.callee.name
        if (name in self.func_ret_types or name in self.generic_func_defs or name in self.struct_fields
                or name in self.extern_fns or self.var_types.get(name, "").startswith("lambda")):
            return None
        if name == "freeze" or name == "is_frozen":
            if len(expr.args) != 1:
                raise KolError(f"{name}() takes exactly one shared-handle argument", expr.location)
            arg = expr.args[0]
            key = self._infer_expr_type(arg)
            if not self._is_handle_key(key):
                raise KolError(f"{name}() requires a channel, future, mutex, or atomic handle", arg.location)
            value = self._gen_expr(arg)
            helper = "kol_obj_freeze" if name == "freeze" else "kol_obj_is_frozen"
            return f"{helper}((void*)({value}))"
        if name == "weak":
            if len(expr.args) != 1:
                raise KolError("weak() takes exactly one shared-handle argument", expr.location)
            arg = expr.args[0]
            arg_key = self._infer_expr_type(arg)
            if not self._is_handle_key(arg_key):
                raise KolError("weak() requires a channel, future, mutex, or atomic handle", arg.location)
            value = self._gen_expr(arg)
            helper = "kol_obj_weak" if self._is_borrowed_expr(arg) else "kol_obj_weak_from_owned"
            return f"{helper}((void*)({value}))"
        if name == "weak_upgrade":
            if len(expr.args) != 1:
                raise KolError("weak_upgrade() takes exactly one weak handle", expr.location)
            arg = expr.args[0]
            weak_key = self._infer_expr_type(arg)
            if not self._is_weak_key(weak_key) or weak_key == "weak_opaque":
                raise KolError("weak_upgrade() requires a weak(shared-handle) value", arg.location)
            strong_key = weak_key[5:]
            value = self._gen_expr(arg)
            helper = "kol_weak_upgrade" if self._is_borrowed_expr(arg) else "kol_weak_upgrade_take"
            return f"(({self._ctype_of_key(strong_key)}){helper}({value}))"
        if name == "weak_is_alive":
            if len(expr.args) != 1:
                raise KolError("weak_is_alive() takes exactly one weak handle", expr.location)
            arg = expr.args[0]
            weak_key = self._infer_expr_type(arg)
            if not self._is_weak_key(weak_key) or weak_key == "weak_opaque":
                raise KolError("weak_is_alive() requires a weak(shared-handle) value", arg.location)
            value = self._gen_expr(arg)
            helper = "kol_weak_is_alive" if self._is_borrowed_expr(arg) else "kol_weak_is_alive_take"
            return f"{helper}({value})"
        if name == "sleep":
            self.uses_conc = True
            return f"kol_sleep_ms({self._gen_expr(expr.args[0]) if expr.args else '0'})"
        if name == "now_ms":
            self.uses_conc = True
            return "kol_now_ms()"
        if name == "cpu_count":
            self.uses_conc = True
            return "kol_cpu_count()"
        if name == "yield_now":
            self.uses_conc = True
            return "kol_yield()"
        if name == "mutex":
            self.uses_conc = True
            return "kol_mutex_create()"
        if name == "atomic":
            self.uses_conc = True
            return f"kol_atomic_create({self._gen_expr(expr.args[0]) if expr.args else '0'})"
        return None

    def _gen_handle_method(self, expr: MethodCallExpr, obj: str, obj_t: str) -> Optional[str]:
        """Methods of channels, futures, mutexes and atomics. Returns None if obj_t is none of them."""
        m = expr.method_name
        args = expr.args

        def need(n: int):
            if len(args) != n:
                raise KolError(f"{m}() takes {n} argument(s) but {len(args)} were given", expr.location)

        if obj_t.startswith("channel"):
            self.uses_conc = True
            elem_key = obj_t[8:] if len(obj_t) > 8 else "int"
            elem_c = self._ctype_of_key(elem_key)
            if m == "send":
                need(1)
                arg = args[0]
                move_source = self._can_move_from_ident(arg, "", elem_key)
                val_c = self._gen_expr(arg)
                if self._owns_value(elem_key) and self._is_borrowed_expr(arg) and not move_source:
                    val_c = self._value_clone_expr(val_c, elem_key)
                tmp_v = self._temp_var("send")
                self._emit(f"{elem_c} {tmp_v} = {val_c};")
                if move_source:
                    self._zero_moved_source(arg.name, elem_key)
                # Channel send transfers this owned value into the buffer.
                self._emit(f"kol_channel_send({obj}, &{tmp_v});")
                return ""
            if m == "receive":
                need(0)
                tmp_v = self._temp_var("recv")
                self._emit(f"{elem_c} {tmp_v};")
                self._emit(f"kol_channel_recv({obj}, &{tmp_v});")
                return tmp_v
            if m == "close":
                need(0)
                self._emit(f"kol_channel_close({obj});")
                return ""
            if m == "len":
                need(0)
                return f"kol_channel_len({obj})"
            if m == "cap":
                need(0)
                return f"kol_channel_cap({obj})"
            if m == "is_closed":
                need(0)
                return f"kol_channel_is_closed({obj})"
            raise KolError(f"channels have no method '{m}' (send, receive, close, len, cap, is_closed)", expr.location)

        if obj_t == "mutex":
            self.uses_conc = True
            need(0)
            if m == "lock": return f"kol_mutex_lock({obj})"
            if m == "unlock": return f"kol_mutex_unlock({obj})"
            if m == "try_lock": return f"kol_mutex_try_lock({obj})"
            raise KolError(f"mutex has no method '{m}' (lock, unlock, try_lock)", expr.location)

        if obj_t == "atomic":
            self.uses_conc = True
            vals = [self._gen_expr(a) for a in args]
            table = {"load": (0, "kol_atomic_load"), "store": (1, "kol_atomic_store"), "add": (1, "kol_atomic_add"),
                     "sub": (1, "kol_atomic_sub"), "swap": (1, "kol_atomic_swap"), "cas": (2, "kol_atomic_cas")}
            if m not in table:
                raise KolError(f"atomic has no method '{m}' (load, store, add, sub, swap, cas)", expr.location)
            need(table[m][0])
            return f"{table[m][1]}({', '.join([obj] + vals)})"

        if obj_t.startswith("future_"):
            self.uses_conc = True
            if m == "done":
                need(0)
                return f"kol_future_done({obj})"
            raise KolError(f"futures have no method '{m}' (use 'await' to get the value, done() to poll)", expr.location)

        return None

    def _gen_select(self, stmt: "SelectStmt", cf, co, ok):
        self.uses_conc = True
        sid = self._temp_var("sel")
        arms = stmt.arms
        self._emit("{")
        self.indent_level += 1

        comm = []   # (arm index, ctype, elem_key)
        default_idx = timeout_idx = -1
        for idx, arm in enumerate(arms):
            if arm.kind in ("receive", "send"):
                key = self._infer_expr_type(arm.channel)
                if not key.startswith("channel"):
                    raise KolError("select cases must operate on a channel", arm.location)
                elem_key = key[8:] if len(key) > 8 else "int"
                ct = self._ctype_of_key(elem_key)
                self._emit(f"KolChannel* {sid}_ch{idx} = {self._gen_expr(arm.channel)};")
                if arm.kind == "receive":
                    self._emit(f"{ct} {sid}_v{idx};")
                    self._emit(f"int {sid}_ok{idx} = 0;")
                else:
                    arg = arm.value
                    move_source = self._can_move_from_ident(arg, "", elem_key)
                    value = self._gen_expr(arg)
                    if self._owns_value(elem_key) and self._is_borrowed_expr(arg) and not move_source:
                        value = self._value_clone_expr(value, elem_key)
                    self._emit(f"{ct} {sid}_v{idx} = {value};")
                    if move_source:
                        self._zero_moved_source(arg.name, elem_key)
                comm.append((idx, ct, elem_key))
            elif arm.kind == "timeout":
                timeout_idx = idx
                self._emit(f"int64_t {sid}_dl = kol_now_ms() + (int64_t)({self._gen_expr(arm.value)});")
            else:
                default_idx = idx

        self._emit(f"int {sid} = -1;")
        self._emit("kol_select_enter();")
        self._emit("for (;;) {")
        self.indent_level += 1
        self._emit(f"uint64_t {sid}_seen = kol_select_epoch();")
        if comm:
            n = len(comm)
            self._emit(f"uint32_t {sid}_start = kol_select_rand({n});")
            self._emit(f"for (uint32_t {sid}_k = 0; {sid}_k < {n}; {sid}_k++) {{")
            self.indent_level += 1
            self._emit(f"switch (({sid}_start + {sid}_k) % {n}) {{")
            for j, (idx, ct, elem_key) in enumerate(comm):
                if arms[idx].kind == "receive":
                    self._emit(f"case {j}: {{ int {sid}_r = kol_channel_try_recv({sid}_ch{idx}, &{sid}_v{idx}); "
                               f"if ({sid}_r != 0) {{ {sid} = {idx}; {sid}_ok{idx} = ({sid}_r > 0); }} break; }}")
                else:
                    self._emit(f"case {j}: {{ if (kol_channel_try_send({sid}_ch{idx}, &{sid}_v{idx})) {sid} = {idx}; break; }}")
            self._emit("}")
            self._emit(f"if ({sid} >= 0) break;")
            self.indent_level -= 1
            self._emit("}")
            self._emit(f"if ({sid} >= 0) break;")
        if default_idx >= 0:
            self._emit(f"{sid} = {default_idx}; break;")
        elif timeout_idx >= 0:
            self._emit(f"if (!kol_select_wait({sid}_seen, {sid}_dl)) {{ {sid} = {timeout_idx}; break; }}")
        else:
            self._emit(f"kol_select_wait({sid}_seen, -1);")
        self.indent_level -= 1
        self._emit("}")
        self._emit("kol_select_leave();")

        # A value prepared for a send case is owned by the select operation
        # until the selected channel accepts it. On any other selected arm,
        # release the unsent value (including retained handles and aggregates).
        for idx, ct, elem_key in comm:
            if arms[idx].kind == "send" and self._owns_value(elem_key):
                drops = " ".join(self._drop_owned_value(f"{sid}_v{idx}", elem_key))
                if drops:
                    self._emit(f"if ({sid} != {idx}) {{ {drops} }}")

        # Bodies are an if-chain (not a switch) so 'break'/'continue' still reach the enclosing Kol loop.
        for idx, arm in enumerate(arms):
            self._emit(("if" if idx == 0 else "} else if") + f" ({sid} == {idx}) {{")
            self.indent_level += 1
            self._push_scope()
            if arm.kind == "receive" and arm.names:
                ct, elem_key = next((c, k) for i, c, k in comm if i == idx)
                v = arm.names[0]
                self.var_types[v] = elem_key
                self._register_scope_binding(v)
                self._emit(f"{ct} {self._safe_c_name(v)} = {sid}_v{idx};")
                if self._owns_value(elem_key):
                    self.scope_stack[-1].append((v, elem_key))
                if len(arm.names) > 1:
                    self.var_types[arm.names[1]] = "bool"
                    self._register_scope_binding(arm.names[1])
                    self._emit(f"bool {self._safe_c_name(arm.names[1])} = {sid}_ok{idx};")
            elif arm.kind == "receive":
                _ct, elem_key = next((c, k) for i, c, k in comm if i == idx)
                # An unbound receive still transfers an owned value out of the
                # channel; discard it with the same typed drop glue as locals.
                for line in self._drop_owned_value(f"{sid}_v{idx}", elem_key):
                    self._emit(line)
            for s_ in arm.body:
                self._gen_statement(s_, cf, co, ok)
            self._pop_and_emit_cleanup()
            self.indent_level -= 1
        self._emit("}")
        self.indent_level -= 1
        self._emit("}")

    def _gen_owned_call(
        self, callee_name: str, args: List[ASTNode], return_key: str,
        prefix_args: Optional[List[str]] = None,
        parameter_decls: Optional[List[Param]] = None,
    ) -> str:
        """Lower owned temporaries and pass owning values as pointer borrows."""
        arg_values = []
        owned_args = []
        roots = [self._root_binding_name(a) for a in args]
        mut_roots = set()
        for index, arg in enumerate(args):
            param = parameter_decls[index] if parameter_decls and index < len(parameter_decls) else None
            param_key = self._tkey(param.type_annot) if param and param.type_annot else None
            pointer_param = bool(param and self._param_pointer(param))
            if pointer_param and isinstance(arg, ListExpr) and param_key and param_key.startswith("list"):
                self.list_type_hint = param_key
            value = self._gen_expr(arg)
            if pointer_param and isinstance(arg, ListExpr):
                self.list_type_hint = None
            key = self._infer_expr_type(arg)
            if param is not None and param.is_mut:
                root = self._root_binding_name(arg)
                if root is None or not isinstance(arg, (Ident, FieldAccess, IndexExpr)):
                    raise KolError("mut parameter requires an addressable mutable binding", arg.location,
                                  hint="pass a variable, field, or index from a 'mut' binding")
                if root not in self.mutable_vars:
                    self._require_mutable_binding(root, arg.location, "pass to a 'mut' parameter")
                if root in mut_roots or (root in roots and roots.count(root) > 1):
                    raise KolError(f"the same binding '{root}' cannot be passed more than once when one argument is mut", arg.location,
                                  hint="use separate mutable bindings or pass the value only once")
                mut_roots.add(root)
                arg_values.append(f"&({value})")
                continue
            if pointer_param:
                if self._is_borrowed_expr(arg):
                    arg_values.append(f"&({value})")
                else:
                    temp = self._temp_var("borrow_arg")
                    self._emit(f"{self._ctype_of_key(param_key or key)} {temp} = {value};")
                    arg_values.append(f"&{temp}")
                    if self._owns_value(param_key or key):
                        owned_args.append((temp, param_key or key))
                continue
            if self._owns_value(key) and not self._is_borrowed_expr(arg):
                temp = self._temp_var("call_arg")
                self._emit(f"{self._ctype_of_key(key)} {temp} = {value};")
                arg_values.append(temp)
                owned_args.append((temp, key))
            else:
                arg_values.append(value)

        all_values = list(prefix_args or []) + arg_values
        call_expr = f"{callee_name}({', '.join(all_values)})"
        if not owned_args:
            return call_expr

        if return_key == "void":
            self._emit(f"{call_expr};")
            for temp, key in reversed(owned_args):
                for line in self._drop_owned_value(temp, key):
                    self._emit(line)
            return ""

        result_temp = self._temp_var("call_result")
        self._emit(f"{self._ctype_of_key(return_key)} {result_temp} = {call_expr};")
        for temp, key in reversed(owned_args):
            for line in self._drop_owned_value(temp, key):
                self._emit(line)
        return result_temp

    def _finish_owned_receiver(
        self, result_expr: str, receiver_expr: str, receiver_key: str,
        return_key: str, receiver_node: ASTNode,
    ) -> str:
        """Drop a freshly-created receiver after a borrowed method call."""
        if self._is_borrowed_expr(receiver_node) or not self._owns_value(receiver_key):
            return result_expr

        if return_key == "void":
            if result_expr:
                self._emit(f"{result_expr};")
            for line in self._drop_owned_value(receiver_expr, receiver_key):
                self._emit(line)
            return ""

        result_temp = self._temp_var("method_result")
        self._emit(f"{self._ctype_of_key(return_key)} {result_temp} = {result_expr};")
        for line in self._drop_owned_value(receiver_expr, receiver_key):
            self._emit(line)
        return result_temp

    def _gen_expr(self, expr: ASTNode) -> str:
        if isinstance(expr, IntLit):
            return str(expr.value)

        if isinstance(expr, FloatLit):
            return str(expr.value)

        if isinstance(expr, StrLit):
            return f'kol_str_create("{self._c_escape(expr.value)}")'

        if isinstance(expr, BoolLit):
            return "true" if expr.value else "false"

        if isinstance(expr, NoneLit):
            return "0"

        if isinstance(expr, Ident):
            self._check_concurrent_global_access(expr)
            if expr.name in self.var_types:
                type_key = self.var_types[expr.name]
                branch_alternative = (
                    id(expr) in self.branch_alternative_expr_ids
                    and bool(self.branch_move_entry_stack)
                    and expr.name not in self.branch_move_entry_stack[-1]
                )
                if (expr.name in self.moved_owned_vars
                        and self._owns_value(type_key)
                        and not branch_alternative):
                    raise KolError(
                        f"use of moved value '{expr.name}'",
                        expr.location,
                        hint="assign a new value before using this binding again",
                    )
                return self._safe_c_name(expr.name)
            return expr.name

        if isinstance(expr, LambdaExpr):
            self.lambda_count += 1
            lambda_fn_name = f"_kol_lambda_{self.lambda_count}"
            p_name = expr.params[0] if expr.params else "x"
            p_safe = self._safe_c_name(p_name)
            body_c = self._gen_expr(expr.body)
            lambda_code = f"static int64_t {lambda_fn_name}(int64_t {p_safe}) {{\n    return {body_c};\n}}"
            self.helper_funcs.append(lambda_code)
            return lambda_fn_name

        if isinstance(expr, PipeExpr):
            # Lower a pipe through the ordinary call path so argument
            # temporaries, fallible results, and owned return values share the
            # same clone/drop handling as a direct function call.
            if isinstance(expr.right, Ident):
                piped_call = CallExpr(
                    callee=expr.right, args=[expr.left], location=expr.location
                )
                return self._gen_expr(piped_call)
            if isinstance(expr.right, CallExpr) and isinstance(expr.right.callee, Ident):
                piped_call = CallExpr(
                    callee=expr.right.callee,
                    args=[expr.left] + list(expr.right.args),
                    named_args=list(expr.right.named_args),
                    location=expr.location,
                )
                return self._gen_expr(piped_call)
            return "0"

        if isinstance(expr, StrInterp):
            fmt_parts = []
            args = []
            owned_string_temps = []
            for part in expr.parts:
                if isinstance(part, str):
                    fmt_parts.append(self._c_escape(part).replace('%', '%%'))
                    continue

                sub_expr = self._gen_expr(part)
                t = self._infer_expr_type(part)
                if t == "str":
                    # String interpolation borrows the C string only during
                    # kol_str_format. A fresh expression is materialized once,
                    # then its owned KolStr is dropped after formatting.
                    borrowed = self._is_borrowed_expr(part)
                    temp = self._temp_var("interp_str")
                    self._emit(f"KolStr {temp} = {sub_expr};")
                    if not borrowed:
                        owned_string_temps.append(temp)
                    fmt_parts.append("%s")
                    # Pass a pointer into each stable stack copy. The rotating
                    # kol_str_cstr_tmp ring is intentionally not used here:
                    # interpolation can contain more than four string values.
                    args.append(f"kol_str_cstr(&{temp})")
                elif t == "float":
                    fmt_parts.append("%g")
                    args.append(f"({sub_expr})")
                elif t == "bool":
                    fmt_parts.append("%s")
                    args.append(f"(({sub_expr}) ? \"true\" : \"false\")")
                else:
                    fmt_parts.append("%lld")
                    args.append(f"(long long)({sub_expr})")

            fmt_str = "".join(fmt_parts)
            arg_str = ", ".join(args)
            if arg_str:
                result = self._temp_var("interp_result")
                self._emit(f'KolStr {result} = kol_str_format("{fmt_str}", {arg_str});')
                for temp in reversed(owned_string_temps):
                    self._emit(f"kol_str_drop({temp});")
                return result
            return f'kol_str_create("{fmt_str}")'

        if isinstance(expr, BinOp):
            op = expr.op
            if op in ("and", "or"):
                left = self._gen_expr(expr.left)
                result = self._temp_var("short_circuit")
                self._emit(f"bool {result} = !!({left});")
                branch_cond = result if op == "and" else f"!{result}"
                self._emit(f"if ({branch_cond}) {{")
                self.indent_level += 1
                right = self._gen_expr(expr.right)
                self._emit(f"{result} = !!({right});")
                self.indent_level -= 1
                self._emit("}")
                return result
            left = self._gen_expr(expr.left)
            right = self._gen_expr(expr.right)
            l_type = self._infer_expr_type(expr.left)
            r_type = self._infer_expr_type(expr.right)
            is_str_cmp = (l_type == "str" or r_type == "str")
            if l_type == "str" and r_type == "str" and op == "+":
                tmp_l = self._temp_var("str_l")
                tmp_r = self._temp_var("str_r")
                res_v = self._temp_var("str_res")
                self._emit(f"KolStr {tmp_l} = {self._value_clone_expr(left, 'str') if self._is_borrowed_expr(expr.left) else left};")
                self._emit(f"KolStr {tmp_r} = {self._value_clone_expr(right, 'str') if self._is_borrowed_expr(expr.right) else right};")
                self._emit(f"KolStr {res_v} = kol_str_concat({tmp_l}, {tmp_r});")
                self._emit(f"kol_str_drop({tmp_l});")
                self._emit(f"kol_str_drop({tmp_r});")
                return res_v
            if is_str_cmp and op == "==":
                compare_expr = f"kol_str_eq({left}, {right})"
            elif is_str_cmp and op == "!=":
                compare_expr = f"kol_str_neq({left}, {right})"
            elif l_type == "str" and r_type == "str" and op in ("<", ">", "<=", ">="):
                compare_expr = f"(kol_str_cmp({left}, {right}) {op} 0)"
            else:
                compare_op = "%" if op == "mod" else op
                compare_expr = f"({left} {compare_op} {right})"

            # A comparison consumes values but does not become their owner.
            # Some expression lowerings already return an owned C temporary;
            # raw calls/literals must first be materialized so cleanup never
            # evaluates the source expression a second time.
            owned_operands = []
            for side, node, value_expr, value_key in (
                ("left", expr.left, left, l_type),
                ("right", expr.right, right, r_type),
            ):
                if not self._owns_value(value_key) or self._is_borrowed_expr(node):
                    continue
                raw_owned = isinstance(node, (StrLit, StrInterp, PipeExpr, ChannelExpr))
                if isinstance(node, CallExpr):
                    has_owned_args = any(
                        self._owns_value(self._infer_expr_type(arg)) and not self._is_borrowed_expr(arg)
                        for arg in node.args
                    )
                    raw_owned = not has_owned_args
                elif isinstance(node, MethodCallExpr):
                    has_owned_args = any(
                        self._owns_value(self._infer_expr_type(arg)) and not self._is_borrowed_expr(arg)
                        for arg in node.args
                    )
                    owned_receiver = (
                        self._owns_value(self._infer_expr_type(node.object))
                        and not self._is_borrowed_expr(node.object)
                    )
                    raw_owned = not (has_owned_args or owned_receiver)
                elif isinstance(node, AwaitExpr):
                    raw_owned = isinstance(node.task_expr, CallExpr)
                if raw_owned:
                    temp = self._temp_var(f"compare_{side}")
                    self._emit(f"{self._ctype_of_key(value_key)} {temp} = {value_expr};")
                    value_expr = temp
                    if side == "left":
                        left = temp
                    else:
                        right = temp
                owned_operands.append((value_expr, value_key))
            if owned_operands and op in ("==", "!=", "<", ">", "<=", ">="):
                result = self._temp_var("compare")
                self._emit(f"bool {result} = !!({compare_expr});")
                for value_expr, value_key in owned_operands:
                    for line in self._drop_owned_value(value_expr, value_key):
                        self._emit(line)
                return result

            if op == "and": op = "&&"
            elif op == "or": op = "||"
            elif op == "mod": op = "%"
            return compare_expr

        if isinstance(expr, AwaitExpr):
            return self._gen_await(expr)

        if isinstance(expr, SpawnExpr):
            return self._gen_spawn(expr)

        if isinstance(expr, UnaryOp):
            operand = self._gen_expr(expr.operand)
            op = expr.op
            if op == "not": op = "!"
            return f"({op}{operand})"

        if isinstance(expr, TryExpr):
            inner = expr.expr
            if not self.cur_fn_fallible:
                raise KolError("'try' / '?' can only be used inside a function that returns 'T!'", expr.location)
            self.fallible_result_context += 1
            try:
                inner_c = self._gen_expr(inner)
            finally:
                self.fallible_result_context -= 1
            res_var = self._temp_var("try")
            self._emit(f"KolResult {res_var} = {inner_c};")
            self._emit(f"if (!{res_var}.ok) {{")
            self.indent_level += 1
            self._emit_defers()
            self._emit_all_active_scope_cleanups()
            self._emit(f"return {res_var};")
            self.indent_level -= 1
            self._emit("}")
            return self._result_unwrap(res_var, inner)

        if isinstance(expr, OrExpr) and self._is_logical_or(expr):
            # `a or b` on plain booleans is logical OR (short-circuit)
            return f"({self._gen_expr(expr.expr)} || {self._gen_expr(expr.default_val)})"

        if isinstance(expr, OrExpr):
            left_key = self._infer_expr_type(expr.expr)
            ret_t = ""
            if isinstance(expr.expr, CallExpr) and isinstance(expr.expr.callee, Ident):
                ret_t = self.func_ret_types.get(expr.expr.callee.name, "")
            optional_key = left_key if left_key in ("KolOptStr", "KolOptInt", "KolOptFloat") else ret_t
            is_opt = optional_key in ("KolOptStr", "KolOptInt", "KolOptFloat")

            self.fallible_result_context += 1
            try:
                e_str = self._gen_expr(expr.expr)
            finally:
                self.fallible_result_context -= 1
            if is_opt:
                opt_var = self._temp_var("opt")
                opt_c_type = optional_key
                result_key = {
                    "KolOptStr": "str",
                    "KolOptInt": "int",
                    "KolOptFloat": "float",
                }[opt_c_type]
                result_type = self._ctype_of_key(result_key)
                result_value = self._temp_var("or_value")
                left_borrowed = self._is_borrowed_expr(expr.expr)
                self._emit(f"{opt_c_type} {opt_var} = {e_str};")
                self._emit(f"{result_type} {result_value} = {{0}};")
                self._emit(f"if ({opt_var}.has_value) {{")
                self.indent_level += 1
                if opt_c_type == "KolOptStr" and left_borrowed:
                    self._emit(f"{result_value} = kol_str_clone({opt_var}.value);")
                else:
                    self._emit(f"{result_value} = {opt_var}.value;")
                    if opt_c_type == "KolOptStr":
                        # Transfer the contained KolStr out of the temporary
                        # option before dropping the option wrapper.
                        self._emit(f"{opt_var}.has_value = false;")
                        self._emit(f"{opt_var}.value = (KolStr){{0}};")
                self.indent_level -= 1
                self._emit("} else {")
                self.indent_level += 1
                fallback = self._gen_expr(expr.default_val)
                if self._owns_value(result_key) and self._is_borrowed_expr(expr.default_val):
                    fallback = self._value_clone_expr(fallback, result_key)
                self._emit(f"{result_value} = {fallback};")
                self.indent_level -= 1
                self._emit("}")
                if opt_c_type == "KolOptStr" and not left_borrowed:
                    self._emit(f"kol_opt_str_drop(&{opt_var});")
                return result_value

            res_var = self._temp_var("res")
            self._emit(f"KolResult {res_var} = {e_str};")
            result_key = left_key
            if result_key in ("KolOptStr", "KolOptInt", "KolOptFloat"):
                result_key = {
                    "KolOptStr": "str",
                    "KolOptInt": "int",
                    "KolOptFloat": "float",
                }[result_key]
            if not result_key or result_key == "any":
                result_key = self._infer_expr_type(expr.default_val)
            result_type = self._ctype_of_key(result_key)
            result_value = self._temp_var("or_value")
            self._emit(f"{result_type} {result_value} = {{0}};")
            self._emit(f"if ({res_var}.ok) {{")
            self.indent_level += 1
            self._emit(f"{result_value} = {self._result_unwrap(res_var, expr.expr)};")
            self.indent_level -= 1
            self._emit("} else {")
            self.indent_level += 1
            # The fallback consumes the error result. Drop its owned message
            # before evaluating the fallback expression.
            self._emit(f"kol_result_drop_error(&{res_var});")
            fallback = self._gen_expr(expr.default_val)
            if self._owns_value(result_key) and self._is_borrowed_expr(expr.default_val):
                fallback = self._value_clone_expr(fallback, result_key)
            self._emit(f"{result_value} = {fallback};")
            self.indent_level -= 1
            self._emit("}")
            return result_value

        if isinstance(expr, FieldAccess):
            if isinstance(expr.target, Ident):
                t_name = expr.target.name
                if t_name in self.enum_defs:
                    return f"{t_name}_{expr.field_name}"
                elif t_name in self.type_constants and expr.field_name in self.type_constants[t_name]:
                    return f"_kol_{t_name}_{expr.field_name}"
                elif t_name in self.struct_fields:
                    if t_name in self.type_constants and expr.field_name in self.type_constants[t_name]:
                        return f"_kol_{t_name}_{expr.field_name}"
                elif t_name == "self":
                    return f"(self->{expr.field_name})"
            target = self._gen_expr(expr.target)
            return f"({target}.{expr.field_name})"

        if isinstance(expr, IndexExpr):
            target = self._gen_expr(expr.target)
            idx = self._gen_expr(expr.index)
            target_t = self._infer_expr_type(expr.target)
            if target_t == "KolMap_si":
                # Map keys are borrowed for lookup. Materialize fresh keys and
                # ephemeral map receivers so both can be released after the
                # integer result has been read.
                map_expr = target
                owned_map = self._owns_value(target_t) and not self._is_borrowed_expr(expr.target)
                if owned_map:
                    map_tmp = self._temp_var("map_receiver")
                    self._emit(f"KolMap_si {map_tmp} = {target};")
                    map_expr = map_tmp
                key_expr = idx
                owned_key = self._owns_value(self._infer_expr_type(expr.index)) and not self._is_borrowed_expr(expr.index)
                if owned_key:
                    key_tmp = self._temp_var("map_key")
                    self._emit(f"KolStr {key_tmp} = {idx};")
                    key_expr = key_tmp
                value_tmp = self._temp_var("map_value")
                self._emit(f"int64_t {value_tmp} = kol_map_si_get(&{map_expr}, {key_expr});")
                if owned_key:
                    self._emit(f"kol_str_drop({key_tmp});")
                if owned_map:
                    self._emit(f"kol_map_si_drop(&{map_tmp});")
                return value_tmp
            elem_c_t = "int64_t"
            if target_t == "list_str": elem_c_t = "KolStr"
            elif target_t == "list_float": elem_c_t = "double"
            elif target_t == "list_bool": elem_c_t = "bool"
            elif target_t.startswith("list_"): elem_c_t = self._ctype_of_key(target_t[5:])
            if self.release_mode:
                return f"((({elem_c_t}* restrict){target}.data)[{idx}])"
            return f"(*(({elem_c_t}*)kol_array_get(&{target}, {idx}, \"{self.filename}\", {expr.location.line if expr.location else 0})))"

        if isinstance(expr, ListExpr):
            arr_var = self._temp_var("arr")
            hint = self.list_type_hint
            self.list_type_hint = None
            elem_type_key = "int"
            if not expr.elements and hint and hint.startswith("list_"):
                elem_type_key = hint[5:]
            elif expr.elements:
                elem_type_key = self._infer_expr_type(expr.elements[0])

            elem_type_c = self._ctype_of_key(elem_type_key)
            elem_size = f"sizeof({elem_type_c})"
            self._emit(f"kol_array_t {arr_var} = kol_array_create({elem_size}, {len(expr.elements)});")
            for elem in expr.elements:
                if elem_type_key.startswith("list_"):
                    self.list_type_hint = elem_type_key
                elem_c = self._gen_expr(elem)
                self.list_type_hint = None
                tmp_elem = self._temp_var("elem")
                move_source = self._can_move_from_ident(elem, arr_var, elem_type_key)
                if self._is_borrowed_expr(elem) and self._owns_value(elem_type_key) and not move_source:
                    elem_c = self._value_clone_expr(elem_c, elem_type_key)
                self._emit(f"{elem_type_c} {tmp_elem} = {elem_c};")
                self._emit(f"kol_array_push(&{arr_var}, &{tmp_elem});")
                if move_source:
                    self._zero_moved_source(elem.name, elem_type_key)
            return arr_var

        if isinstance(expr, MapExpr):
            map_var = self._temp_var("map")
            self._emit(f"KolMap_si {map_var} = kol_map_si_create({len(expr.entries)});")
            for entry in expr.entries:
                key_type = self._infer_expr_type(entry.key)
                value_type = self._infer_expr_type(entry.value)
                if key_type != "str" or value_type != "int":
                    raise KolError(
                        "map literals currently require string keys and integer values",
                        entry.location or expr.location,
                    )
                k_c = self._gen_expr(entry.key)
                if self._is_borrowed_expr(entry.key):
                    k_c = self._value_clone_expr(k_c, "str")
                v_c = self._gen_expr(entry.value)
                # kol_map_si_set takes ownership of the key, and drops a
                # duplicate incoming key when it replaces an existing value.
                self._emit(f"kol_map_si_set(&{map_var}, {k_c}, {v_c});")
            return map_var

        if isinstance(expr, CallExpr):
            if (isinstance(expr.callee, Ident)
                    and expr.callee.name in self.fallible_fns
                    and self.fallible_result_context == 0):
                raise KolError(
                    "fallible call '" + expr.callee.name + "(...)' must be consumed with 'or' or '?'",
                    expr.location,
                    hint="use a fallback with 'or' or propagate with 'return call(...)' / 'call(...) ?'",
                )
            if isinstance(expr.callee, Ident) and expr.callee.name == "print":
                if expr.args:
                    arg = expr.args[0]
                    arg_c = self._gen_expr(arg)
                    t = self._infer_expr_type(arg)
                    if t == "str":
                        if self._is_borrowed_expr(arg):
                            return f"kol_print_str({arg_c})"
                        tmp_str = self._temp_var("print_str")
                        self._emit(f"KolStr {tmp_str} = {arg_c};")
                        self._emit(f"kol_print_str({tmp_str});")
                        self._emit(f"kol_str_drop({tmp_str});")
                        return ""
                    elif t == "float":
                        return f"kol_print_float({arg_c})"
                    elif t == "bool":
                        return f"kol_print_bool({arg_c})"
                    return f"kol_print_int({arg_c})"
                return 'printf("\\n")'

            builtin = self._gen_builtin_call(expr)
            if builtin is not None:
                return builtin

            if isinstance(expr.callee, FieldAccess) and isinstance(expr.callee.target, Ident) and expr.callee.target.name == "mem":
                m_name = expr.callee.field_name
                arg_strs = [self._gen_expr(a) for a in expr.args]
                args_joined = ", ".join(arg_strs)
                if m_name == "alloc": return f"kol_mem_alloc({args_joined})"
                elif m_name == "free": return f"kol_mem_free({args_joined})"
                elif m_name == "set": return f"kol_mem_set({args_joined})"
                elif m_name == "realloc": return f"kol_mem_realloc({args_joined})"
                elif m_name == "copy": return f"kol_mem_copy({args_joined})"

            if isinstance(expr.callee, FieldAccess) and isinstance(expr.callee.target, Ident):
                outer_n = expr.callee.target.name
                inner_n = expr.callee.field_name
                mangled = f"{outer_n}_{inner_n}"
                if mangled in self.struct_fields:
                    init_var = self._temp_var(f"struct_{mangled}")
                    self._emit(f"{mangled} {init_var} = {{0}};")
                    field_keys = dict(self.struct_field_keys.get(mangled, []))
                    assignments = expr.named_args if expr.named_args else [
                        (self.struct_fields[mangled][i][0], arg) for i, arg in enumerate(expr.args)
                    ]
                    for arg_name, arg_expr in assignments:
                        field_key = field_keys.get(arg_name, "int")
                        if isinstance(arg_expr, ListExpr) and not arg_expr.elements and field_key.startswith("list_"):
                            self.list_type_hint = field_key
                        val_c = self._gen_expr(arg_expr)
                        self.list_type_hint = None
                        move_source = self._can_move_from_ident(arg_expr, init_var, field_key)
                        if self._is_borrowed_expr(arg_expr) and self._owns_value(field_key) and not move_source:
                            val_c = self._value_clone_expr(val_c, field_key)
                        self._emit(f"{init_var}.{arg_name} = {val_c};")
                        if move_source:
                            self._zero_moved_source(arg_expr.name, field_key)
                    return init_var

            if isinstance(expr.callee, Ident):
                fn_name = expr.callee.name
                v_type = self.var_types.get(fn_name, "")
                if v_type.startswith("lambda"):
                    safe_name = self._safe_c_name(fn_name)
                    arg_strs = [self._gen_expr(a) for a in expr.args]
                    return f"{safe_name}({', '.join(arg_strs)})"

                # Generic monomorphization call instantiation
                if fn_name in self.generic_func_defs:
                    g_decl = self.generic_func_defs[fn_name]
                    arg0 = expr.args[0] if expr.args else IntLit(0)
                    arg_t = self._infer_expr_type(arg0)
                    c_type = "int64_t"
                    suffix = "int"
                    if arg_t == "float":
                        c_type = "double"
                        suffix = "float"

                    inst_key = (fn_name, suffix)
                    inst_fn_name = f"_kol_fn_{fn_name}_{suffix}"
                    if inst_key not in self.generic_instances:
                        self.generic_instances.add(inst_key)
                        p_code = []
                        for p in g_decl.params:
                            p_code.append(f"{c_type} {p.name}")
                        p_str = ", ".join(p_code)
                        mono_code = f"{c_type} {inst_fn_name}({p_str}) {{\n"
                        for s in g_decl.body:
                            if isinstance(s, ReturnStmt) and s.value:
                                mono_code += f"    return ({self._gen_expr(s.value)});\n"
                            elif isinstance(s, IfStmt):
                                cond_c = self._gen_expr(s.condition)
                                then_v = self._gen_expr(s.then_branch[0].value) if isinstance(s.then_branch[0], ReturnStmt) else "0"
                                mono_code += f"    if ({cond_c}) return {then_v};\n"
                        mono_code += "}\n"
                        self.helper_funcs.append(mono_code)

                    arg_strs = [self._gen_expr(a) for a in expr.args]
                    return f"{inst_fn_name}({', '.join(arg_strs)})"

                if fn_name in self.struct_fields:
                    init_var = self._temp_var(f"struct_{fn_name}")
                    self._emit(f"{fn_name} {init_var} = {{0}};")
                    field_keys = dict(self.struct_field_keys.get(fn_name, []))
                    assignments = expr.named_args if expr.named_args else [
                        (self.struct_fields[fn_name][i][0], arg) for i, arg in enumerate(expr.args)
                    ]
                    for arg_name, arg_expr in assignments:
                        val_c = self._gen_expr(arg_expr)
                        field_key = field_keys.get(arg_name, "int")
                        if self._is_borrowed_expr(arg_expr) and self._owns_value(field_key):
                            val_c = self._value_clone_expr(val_c, field_key)
                        self._emit(f"{init_var}.{arg_name} = {val_c};")
                    return init_var

                # Tagged union enum constructor
                for enum_name, enum_decl in self.enum_defs.items():
                    for v in enum_decl.variants:
                        if v.name == fn_name:
                            init_var = self._temp_var(f"enum_{fn_name}")
                            self._emit(f"{enum_name} {init_var} = {{0}};")
                            self._emit(f"{init_var}.tag = {enum_name}_{fn_name};")
                            field_keys = dict(self.enum_field_keys.get(enum_name, {}).get(fn_name, []))
                            assignments = expr.named_args if expr.named_args else [
                                (v.fields[i].name, arg) for i, arg in enumerate(expr.args)
                            ]
                            for arg_name, arg_expr in assignments:
                                field_key = field_keys.get(arg_name, "int")
                                if isinstance(arg_expr, ListExpr) and not arg_expr.elements and field_key.startswith("list_"):
                                    self.list_type_hint = field_key
                                val_c = self._gen_expr(arg_expr)
                                self.list_type_hint = None
                                if self._is_borrowed_expr(arg_expr) and self._owns_value(field_key):
                                    val_c = self._value_clone_expr(val_c, field_key)
                                self._emit(f"{init_var}.data.{fn_name}.{arg_name} = {val_c};")
                            return init_var

                if fn_name in self.extern_fns:
                    callee_name = fn_name
                else:
                    callee_name = f"_kol_fn_{fn_name}"

            else:
                callee_name = self._gen_expr(expr.callee)

            if (isinstance(expr.callee, Ident)
                    and fn_name in self.func_ret_types):
                # Fallible calls return the KolResult envelope at the C level;
                # OrExpr/TryExpr performs the language-level unwrap afterwards.
                call_return_key = "KolResult" if fn_name in self.fallible_fns else self.func_ret_types[fn_name]
                return self._gen_owned_call(callee_name, expr.args, call_return_key, parameter_decls=self.function_param_decls.get(fn_name))

            arg_strs = [self._gen_expr(a) for a in expr.args]
            return f"{callee_name}({', '.join(arg_strs)})"

        if isinstance(expr, ChannelExpr):
            key = self._tkey(expr.elem_type)
            if not self.ownership_planner.is_sendable_key(key):
                raise KolError(
                    "channel element type is not sendable; raw pointers and opaque foreign values are local-only",
                    expr.location,
                )
            self.uses_conc = True
            ct = self._ctype_of_key(key)
            if expr.capacity is None:
                cap = "1"
            else:
                if isinstance(expr.capacity, IntLit) and expr.capacity.value < 1:
                    raise KolError("channel capacity must be at least 1", expr.location)
                cap = self._gen_expr(expr.capacity)
            _clone_cb, drop_cb = self._ensure_element_callbacks(key)
            drop_fn = drop_cb if drop_cb else "NULL"
            return f"kol_channel_create_with_drop(sizeof({ct}), {cap}, KOL_ELEM_PLAIN, {drop_fn})"

        if isinstance(expr, MethodCallExpr):
            if expr.method_name in {"push", "pop", "reverse", "sort"}:
                root_name = self._root_binding_name(expr.object)
                if root_name and root_name in self.var_types:
                    self._require_mutable_binding(root_name, expr.location, "call mutating method '" + expr.method_name + "()'")
            if self.in_system_block and isinstance(expr.object, Ident) and expr.object.name == "mem":
                m_name = expr.method_name
                arg_strs = [self._gen_expr(a) for a in expr.args]
                args_joined = ", ".join(arg_strs)
                if m_name == "alloc": return f"kol_mem_alloc({args_joined})"
                elif m_name == "free": return f"kol_mem_free({args_joined})"
                elif m_name == "set": return f"kol_mem_set({args_joined})"
                elif m_name == "realloc": return f"kol_mem_realloc({args_joined})"
                elif m_name == "copy": return f"kol_mem_copy({args_joined})"

            obj_t = self._infer_expr_type(expr.object)

            if obj_t == "str":
                m = expr.method_name
                string_methods = {
                    "upper": ("kol_str_upper", "str"),
                    "lower": ("kol_str_lower", "str"),
                    "trim": ("kol_str_trim", "str"),
                    "len": ("kol_str_len", "int"),
                    "contains": ("kol_str_contains", "bool"),
                    "starts_with": ("kol_str_starts_with", "bool"),
                    "ends_with": ("kol_str_ends_with", "bool"),
                    "replace": ("kol_str_replace", "str"),
                    "repeat": ("kol_str_repeat", "str"),
                    "slice": ("kol_str_slice", "str"),
                    "split": ("kol_str_split", "list_str"),
                    "index_of": ("kol_str_find", "int"),
                    "last_index_of": ("kol_str_rfind", "int"),
                }
                method_info = string_methods.get(m)
                if method_info:
                    c_name, return_key = method_info
                    call_args = [expr.object] + list(expr.args)
                    if m == "index_of":
                        call_args.append(IntLit(value=0, location=expr.location))
                    return self._gen_owned_call(c_name, call_args, return_key)

            obj = self._gen_expr(expr.object)
            receiver_is_owned = not self._is_borrowed_expr(expr.object) and self._owns_value(obj_t)
            if receiver_is_owned:
                receiver_temp = self._temp_var("method_receiver")
                self._emit(f"{self._ctype_of_key(obj_t)} {receiver_temp} = {obj};")
                obj = receiver_temp

            handled = self._gen_handle_method(expr, obj, obj_t)
            if handled is not None:
                return self._finish_owned_receiver(
                    handled, obj, obj_t, self._infer_expr_type(expr), expr.object
                )

            if obj_t.startswith("list") or obj_t == "kol_array_t":
                m = expr.method_name
                if m == "len":
                    result = f"((int64_t){obj}.len)"
                    return self._finish_owned_receiver(result, obj, obj_t, "int", expr.object)
                elif m == "reverse":
                    result = f"kol_array_reverse(&{obj})"
                    return self._finish_owned_receiver(result, obj, obj_t, "void", expr.object)
                elif m == "pop":
                    elem_key = obj_t[5:] if obj_t.startswith("list_") else "int"
                    pop_calls = {
                        "str": "kol_array_pop_str",
                        "float": "kol_array_pop_float",
                        "bool": "kol_array_pop_bool",
                        "int": "kol_array_pop_int",
                    }
                    if elem_key in pop_calls:
                        result = f"{pop_calls[elem_key]}(&{obj})"
                        return self._finish_owned_receiver(result, obj, obj_t, elem_key, expr.object)
                    elem_c = self._ctype_of_key(elem_key)
                    popped = self._temp_var("popped")
                    self._emit(f"{elem_c} {popped} = {{0}};")
                    self._emit(f"kol_array_pop_value(&{obj}, &{popped});")
                    return self._finish_owned_receiver(popped, obj, obj_t, elem_key, expr.object)
                elif m == "contains":
                    if obj_t == "list_str":
                        result = self._gen_owned_call(
                            "kol_array_contains_str", expr.args, "bool",
                            prefix_args=[f"&{obj}"],
                        )
                    else:
                        value_c = self._gen_expr(expr.args[0])
                        result = f"kol_array_contains_int(&{obj}, {value_c})"
                    return self._finish_owned_receiver(result, obj, obj_t, "bool", expr.object)
                elif m == "push":
                    tmp_v = self._temp_var("push_elem")
                    elem_key = obj_t[5:] if obj_t.startswith("list_") else "int"
                    elem_t = self._ctype_of_key(elem_key)
                    value_c = self._gen_expr(expr.args[0])
                    move_source = self._can_move_from_ident(expr.args[0], obj, elem_key)
                    if self._is_borrowed_expr(expr.args[0]) and self._owns_value(elem_key) and not move_source:
                        value_c = self._value_clone_expr(value_c, elem_key)
                    self._emit(f"{elem_t} {tmp_v} = {value_c};")
                    result = f"kol_array_push(&{obj}, &{tmp_v})"
                    if move_source:
                        self._emit(f"{result};")
                        self._zero_moved_source(expr.args[0].name, elem_key)
                        return self._finish_owned_receiver("", obj, obj_t, "void", expr.object)
                    return self._finish_owned_receiver(result, obj, obj_t, "void", expr.object)

            if obj_t in self.struct_fields or (obj_t in self.type_impl_methods and expr.method_name in self.type_impl_methods[obj_t]):
                obj_ptr = obj if (isinstance(expr.object, Ident) and expr.object.name == "self") else f"&{obj}"
                return_key = self.type_impl_methods.get(obj_t, {}).get(expr.method_name, "void")
                result = self._gen_owned_call(
                    f"_kol_method_{obj_t}_{expr.method_name}", expr.args, return_key,
                    prefix_args=[obj_ptr],
                )
                return self._finish_owned_receiver(result, obj, obj_t, return_key, expr.object)

            obj_ptr = obj if (isinstance(expr.object, Ident) and expr.object.name == "self") else f"&{obj}"
            result = self._gen_owned_call(
                f"_kol_method_{expr.method_name}", expr.args, "void",
                prefix_args=[obj_ptr],
            )
            return self._finish_owned_receiver(result, obj, obj_t, "void", expr.object)

        return "0"

    @staticmethod
    def _c_escape(text: str) -> str:
        """Escape text for use inside a C string literal."""
        out = []
        for ch in text:
            if ch == '\\': out.append('\\\\')
            elif ch == '"': out.append('\\"')
            elif ch == '\n': out.append('\\n')
            elif ch == '\r': out.append('\\r')
            elif ch == '\t': out.append('\\t')
            elif ch == '?': out.append('\\?')      # avoid trigraphs
            elif ord(ch) < 32 or ord(ch) == 127: out.append('\\%03o' % ord(ch))
            else: out.append(ch)
        return ''.join(out)

    BORROWED_EXPRS = (Ident, IndexExpr, FieldAccess)

    def _is_borrowed(self, expr) -> bool:
        """True when `expr` names storage that something else still owns."""
        return isinstance(expr, self.BORROWED_EXPRS)

    def _is_local_var(self, name: str) -> bool:
        return any(n == name for scope in self.scope_stack for (n, _t) in scope)

    def _array_clone_expr(self, arr_c: str, type_key: str) -> str:
        return self._value_clone_expr(arr_c, type_key)

    def _array_free_stmt(self, name_c: str, type_key: str) -> str:
        return " ".join(self._release_lines(name_c, type_key))

    def _result_unwrap(self, res_var: str, call_expr) -> str:
        """Extract a successful result, transferring its payload to a local owner."""
        t = self._infer_expr_type(call_expr)
        if t.startswith("list"): return f"kol_result_take_arr({res_var})"
        if t in ("KolMap_si", "map"): return f"kol_result_take_map({res_var})"
        if t == "float": return f"{res_var}.val_float"
        if t == "str": return f"{res_var}.val_str"
        if t == "bool": return f"{res_var}.val_bool"
        if t == "int" or t == "any": return f"{res_var}.val_int"
        if t == "ptr": return f"{res_var}.val_ptr"
        if self._is_handle_key(t):
            return f"({self._ctype_of_key(t)}){res_var}.val_ptr"

        # Structs, enums, weak handles and opaque foreign values travel in a
        # typed byte box so their C representation is never coerced to int64.
        c_type = self._ctype_of_key(t)
        temp = self._temp_var("result_value")
        self._emit(f"{c_type} {temp};")
        self._emit(f"kol_result_take_box({res_var}, &{temp}, sizeof({temp}));")
        return temp

    def _is_logical_or(self, expr) -> bool:
        """`x or y` is a logical OR when x is a plain bool value.  It stays the
        optional/fallible default operator when x is a call that can fail or be
        none (or anything that is not a bool)."""
        left = expr.expr
        if isinstance(left, CallExpr) and isinstance(left.callee, Ident):
            fn = left.callee.name
            if fn in self.fallible_fns:
                return False
            ret = self.func_ret_types.get(fn, "")
            if ret.startswith("KolOpt") or ret.endswith("?"):
                return False
        return self._infer_expr_type(left) == "bool"

    def _infer_expr_type(self, expr: ASTNode) -> str:
        if isinstance(expr, ListExpr):
            if not expr.elements:
                return "list_int"
            first_t = self._infer_expr_type(expr.elements[0])
            if first_t == "str": return "list_str"
            if first_t == "float": return "list_float"
            if first_t == "bool": return "list_bool"
            if first_t.startswith("list_"): return f"list_{first_t}"
            if first_t in ("KolMap_si", "map"): return "list_KolMap_si"
            if first_t in self.struct_fields or first_t in self.enum_defs: return f"list_{first_t}"
            return "list_int"
        if isinstance(expr, IndexExpr):
            target_t = self._infer_expr_type(expr.target)
            if target_t == "list_str": return "str"
            elif target_t == "list_float": return "float"
            elif target_t == "list_bool": return "bool"
            elif target_t.startswith("list_"): return target_t[5:]
            return "int"
        if isinstance(expr, PipeExpr):
            right = expr.right
            fn_name = (
                right.name if isinstance(right, Ident)
                else right.callee.name if isinstance(right, CallExpr) and isinstance(right.callee, Ident)
                else None
            )
            if fn_name in self.func_ret_types:
                result_key = self.func_ret_types[fn_name]
                return {
                    "KolOptStr": "str",
                    "KolOptInt": "int",
                    "KolOptFloat": "float",
                }.get(result_key, result_key)
            if fn_name in self.generic_func_defs:
                return self._infer_expr_type(expr.left)
            return "any"
        if isinstance(expr, ChannelExpr):
            return f"channel_{self._tkey(expr.elem_type)}"
        if isinstance(expr, SpawnExpr):
            c = expr.call
            rk = self.func_ret_types.get(c.callee.name, "void") if isinstance(c, CallExpr) and isinstance(c.callee, Ident) else "void"
            return f"future_{rk}"
        if isinstance(expr, AwaitExpr):
            k = self._infer_expr_type(expr.task_expr)
            if k.startswith("future_"):
                return k[len("future_"):]
            return k
        if isinstance(expr, StrLit) or isinstance(expr, StrInterp):
            return "str"
        if isinstance(expr, FloatLit):
            return "float"
        if isinstance(expr, BoolLit):
            return "bool"
        if isinstance(expr, IntLit):
            return "int"
        if isinstance(expr, BinOp):
            if expr.op in ("==", "!=", "<", ">", "<=", ">=", "and", "or"):
                return "bool"
            if expr.op in ("+", "-", "*", "/", "mod"):
                lt = self._infer_expr_type(expr.left)
                rt = self._infer_expr_type(expr.right)
                if lt == "str" or rt == "str":
                    return "str"
                if lt == "float" or rt == "float":
                    return "float"
                return "int"
        if isinstance(expr, UnaryOp):
            if expr.op == "not":
                return "bool"
            return self._infer_expr_type(expr.operand)
        if isinstance(expr, FieldAccess):
            if isinstance(expr.target, Ident):
                st_name = expr.target.name
                if st_name in self.type_constants and expr.field_name in self.type_constants[st_name]:
                    ct = self.type_constants[st_name][expr.field_name]
                    if ct == "double": return "float"
                    elif ct == "KolStr": return "str"
                    elif ct == "bool": return "bool"
                    elif ct == "int64_t": return "int"
                    return ct
            target_type = self._infer_expr_type(expr.target)
            if target_type in self.struct_field_keys:
                for field_name, field_key in self.struct_field_keys[target_type]:
                    if field_name == expr.field_name:
                        return field_key
        if isinstance(expr, Ident):
            return self.var_types.get(expr.name, "int")
        if isinstance(expr, CallExpr):
            if isinstance(expr.callee, FieldAccess) and isinstance(expr.callee.target, Ident) and expr.callee.target.name == "mem":
                if expr.callee.field_name in ("alloc", "realloc"): return "ptr"
                return "void"
            if isinstance(expr.callee, Ident):
                fn_name = expr.callee.name
                if fn_name == "weak" and expr.args:
                    inner_key = self._infer_expr_type(expr.args[0])
                    if self._is_handle_key(inner_key):
                        return f"weak_{inner_key}"
                    return "weak_opaque"
                if fn_name == "weak_upgrade" and expr.args:
                    weak_key = self._infer_expr_type(expr.args[0])
                    return weak_key[5:] if self._is_weak_key(weak_key) else "ptr"
                if fn_name == "weak_is_alive" or fn_name in ("freeze", "is_frozen"): return "bool"
                if (fn_name not in self.func_ret_types and fn_name not in self.generic_func_defs
                        and fn_name not in self.struct_fields and fn_name not in self.extern_fns):
                    if fn_name == "mutex": return "mutex"
                    if fn_name == "atomic": return "atomic"
                    if fn_name in ("cpu_count", "now_ms"): return "int"
                    if fn_name in ("sleep", "yield_now"): return "void"
                if fn_name in self.func_ret_types:
                    rt = self.func_ret_types[fn_name]
                    if rt == "KolOptStr": return "str"
                    elif rt == "KolOptInt": return "int"
                    elif rt == "KolOptFloat": return "float"
                    return rt
                if fn_name in self.generic_func_defs:
                    if expr.args:
                        return self._infer_expr_type(expr.args[0])
                if fn_name in self.struct_fields:
                    return fn_name
                if fn_name in self.enum_defs:
                    return fn_name
            elif isinstance(expr.callee, FieldAccess) and isinstance(expr.callee.target, Ident):
                mangled = f"{expr.callee.target.name}_{expr.callee.field_name}"
                if mangled in self.struct_fields or mangled in self.enum_defs:
                    return mangled
        if isinstance(expr, MapExpr):
            return "KolMap_si"
        if isinstance(expr, TryExpr):
            return self._infer_expr_type(expr.expr)
        if isinstance(expr, OrExpr):
            inner = expr.expr
            if isinstance(inner, CallExpr) and isinstance(inner.callee, Ident) and inner.callee.name in self.func_ret_types:
                return self._infer_expr_type(inner)
            return self._infer_expr_type(expr.default_val)
        if isinstance(expr, MethodCallExpr):
            if self.in_system_block and isinstance(expr.object, Ident) and expr.object.name == "mem":
                if expr.method_name in ("alloc", "realloc"): return "ptr"
                return "void"
            obj_t = self._infer_expr_type(expr.object)
            if obj_t in self.type_impl_methods and expr.method_name in self.type_impl_methods[obj_t]:
                return self.type_impl_methods[obj_t][expr.method_name]
            if obj_t == "str":
                str_method_types = {
                    "upper": "str", "lower": "str", "trim": "str",
                    "len": "int", "contains": "bool",
                    "starts_with": "bool", "ends_with": "bool",
                    "replace": "str", "repeat": "str", "slice": "str", "split": "list_str",
                }
                if expr.method_name in str_method_types:
                    return str_method_types[expr.method_name]
            if obj_t.startswith("channel"):
                m = expr.method_name
                if m == "receive":
                    elem_key = obj_t[8:] if len(obj_t) > 8 else "int"
                    return elem_key
                if m in ("len", "cap"): return "int"
                if m == "is_closed": return "bool"
                return "void"
            if obj_t == "mutex":
                return "bool" if expr.method_name == "try_lock" else "void"
            if obj_t == "atomic":
                m = expr.method_name
                if m == "cas": return "bool"
                if m == "store": return "void"
                return "int"
            if obj_t.startswith("future_"):
                return "bool" if expr.method_name == "done" else "void"
            if obj_t.startswith("list") or obj_t == "kol_array_t":
                list_method_types = {
                    "len": "int", "pop": "int", "contains": "bool",
                    "push": "void", "reverse": "void"
                }
                if expr.method_name == "pop" and obj_t.startswith("list_"):
                    return obj_t[5:]
                if expr.method_name in list_method_types:
                    return list_method_types[expr.method_name]
            if expr.method_name in ["upper", "lower", "trim", "greet"]:
                return "str"
        return "int"


### Step 1c CI checkpoint — borrowed parameter ABI

- Run [46845557805](https://github.com/zs-3/kollang/actions/runs/46845557805) at `a7f393a220f60a39583f667af02a369dcee16e9b`: ownership/codegen tests passed (120); main suite passed (99/99); std suite passed (24/24); strict sanitizer sweep passed (ASan 125 clean, 3 script N/A; TSan 9 clean). The run was interrupted only in the unrelated concurrency benchmark stage when the next focused regression commit was prepared; all required correctness gates completed successfully.
- The main suite's earlier failure in `tests/concurrency.kol` was fixed by routing synchronous `await task_fn(...)` calls through pointer-aware argument lowering.
- Next CI adds the two readonly mutation compile-error fixtures and two caller-reallocation runtime fixtures to the sanitizer scan.


## Step 1 complete — mutable borrow and UAF regression gate

- Main suite **99/99**, std suite **24/24**, ownership tests **120/120**, benchmark workflow successful at commit `a7f393a220f60a39583f667af02a369dcee16e9b`.
- Focused sanitizer run [46846365044](https://github.com/zs-3/kollang/actions/runs/46846365044), commit `1238f0b5f5d817fc4fdc09867fe197767197b981`: **ASan 127 clean, 2 expected compile errors, 3 scripts N/A; TSan 9 clean**. Both `dangle.kol` and `dangle2.kol` are compile-time rejected; mut list and str-list reallocation fixtures execute clean under ASan.
- The memory UAF repro is closed for readonly parameters (compile rejection) and explicit mut parameters (caller descriptor passed by pointer). Caller must be mutable; duplicate aliases are rejected. The generated ABI uses const-pointer borrows for owning readonly values.

## Step 2 — flow-sensitive ownership and copy diagnostics

- Added codegen copy-site capture and `kol check --copies` / `--strict-copies` reporting at source locations. Strict mode rejects implicit clone sites; scalar/trivial copies remain allowed.
- Added regression coverage for strict-copy reporting, scalar copies, deferred reads, and closure captures. Existing liveness tests already cover branch joins, loops, match arms, and shadowed binders.
- CI gate pending for this step.


## Step 2 validation — flow-sensitive copy diagnostics

- Commit `2127b627aec28360fc872435678ebe0874987907` completed CI run [46847465180](https://github.com/zs-3/kollang/actions/runs/46847465180): main suite **99/99**, std suite **24/24**, ownership/liveness tests passed, strict ASan/TSan passed, benchmark jobs passed.
- `kol check --copies` reports compiler-emitted implicit clone sites with file/line/column; `--strict-copies` rejects them. Scalar/trivial copies remain allowed.
- Liveness tests cover branch joins, loops, match arms, defer reads, and closure captures.

## Step 3 — same-scope shadowing

- Added targeted lowering for `let s = s + "x"`: evaluate against the old binding, store in a distinct C owner, drop the old local, and restore C-name mapping at scope exit.
- Added a generated-C regression. CI pending.


## Step 3 validation — same-scope shadowing

- CI run [46848445771](https://github.com/zs-3/kollang/actions/runs/46848445771), commit `1fe89df3f3a482507148cb04bb192970a50d6126`: main suite **99/99**, std suite **24/24**, ownership/liveness tests passed, ASan/TSan passed, benchmark workflow passed.
- The generated-C test verifies the new owner has a distinct C name and both old and new string owners receive exactly one drop. Adding a runtime output test now.

## Step 4 — test runner integration

- Pending: discover all `tests/test_ownership*.py` plus `tests/test_runtime_ownership.py` from `tests/run_tests.py`, and make the ownership tests importable when invoked directly.


## Step 3 final validation and Step 4 — test runner

- Commit `090d3b0858e5898ac47ca67f84c2195bbf122a7c` CI run [46849064460](https://github.com/zs-3/kollang/actions/runs/46849064460) passed: main suite **100/100** (includes same-scope shadow runtime test), std suite **24/24**, ownership/liveness tests, strict sanitizer and benchmark jobs.
- Sanitizer summary for this run: **ASan 128 clean, 2 expected compile errors, 3 script N/A; TSan 9 clean**.
- Step 4 changes: `tests/run_tests.py` now includes all `tests/test_ownership*.py` and `tests/test_runtime_ownership.py`; ownership test modules add repository root to `sys.path` so they can be invoked directly.
- CI pending for the runner integration.


## Step 5 — controlled ARC vs ownership-model benchmark

- Benchmark harness: `benchmarks/memory_list_loop.py`; identical test programs and release build commands run in a detached worktree of `mem-phase0` and current `main`. One warm-up plus seven timed runs; reports median/min/max, all samples, correctness output, and generated C function ABI.
- Final CI run [46851950056](https://github.com/zs-3/kollang/actions/runs/46851950056), commit `6b4c6d50a0dd0bbc8bab7b831ef5bff546639669`, passed both compiler/benchmark and strict sanitizer jobs.
- 200k readonly list parameter calls: ARC **0.680421 ms**, main **0.673980 ms**, delta **-0.006441 ms**, main/ARC **0.991x**.
- 50k list clone/push/drop calls: ARC **2.573119 ms**, main **2.525630 ms**, delta **-0.047489 ms**, main/ARC **0.982x**.
- C ABI measured: ARC passes `kol_array_t xs` by value; ownership-model main passes `const kol_array_t * xs`. This avoids a shallow descriptor copy for readonly list parameters while preserving read-only access. No performance penalty appeared in these matched tests; both main cases were slightly faster within normal timing variance.
- The reported historical **4.2 ms → 6.1 ms** loop slowdown was **not reproduced**. The old source/build/run conditions were not present in the repository, so a definitive root cause cannot be assigned from evidence. The matched tests indicate list parameter passing itself is not the cause on this CI runner; benchmark workload/build settings or a different code path remain possible. Do not claim the old delta is explained until its exact reproducer is benchmarked.
- No allocator, arena, slab, single-allocation-string, or static-literal optimization was added: the measurements do not show a gain that warrants changing allocation strategy.

### Step 4 validation — ownership test runner

- Workflow [46850891333](https://github.com/zs-3/kollang/actions/runs/46850891333), commit `96efb094f2f58c2e9c3ca06dc92b5a0e03c0bccd`: main suite and ownership tests passed, std suite passed, ASan/TSan passed, benchmark job passed. Runner integration is green.

### Step 5 initial measured comparison (CI, 7 samples after warm-up)

- ARC baseline `mem-phase0` commit `484a989186ec2744fd63a0f1a2f01cf962184e59`; main commit `96efb094f2f58c2e9c3ca06dc92b5a0e03c0bccd`.
- Read-only list parameter, 200k calls: ARC **0.752 ms** median, main **0.663 ms**, main/ARC **0.882x** (about 12% faster).
- List clone/push/drop, 15k calls: ARC **1.268 ms**, main **1.260 ms**, main/ARC **0.994x** (effectively equal; no slowdown reproduced).
- Generated C changes from by-value `kol_array_t xs` to `const kol_array_t *xs`. These measured workloads show no 4.2→6.1 ms regression. Increasing clone/push to 50k calls to match the reported ~4 ms scale for a further controlled measurement; no allocator optimization is justified by these results.


### Ownership test discovery audit — 2026-12-04

- Audited the test module after the green CI checkpoint and found four mutable/readonly parameter ABI regression methods accidentally indented beneath the module's `if __name__ == "__main__"` block, after `unittest.main()`. They were therefore not members of the unittest class and were not collected by CI.
- Moved those four methods back into `OwnershipCodegenTests` before the module entry point. This makes caller-pointer lowering, const-pointer readonly borrows, immutable caller rejection, and duplicate mutable-argument alias rejection real collected tests.
- This is a test-coverage correction, not a compiler behavior change. The full CI gate must be rerun and pass before treating these four guarantees as validated.


### Collected parameter ABI tests — follow-up

- Once the previously misplaced tests were collected, CI ran **129 ownership tests** and exposed two brittle string assertions: generated C declarations contain a legal space between the pointer star and parameter identifier.
- Updated both ABI assertions to match C whitespace rather than one formatting choice. The generated signatures themselves already use mutable pointer and readonly const-pointer forms; no compiler implementation change was needed.
- The first corrected-test run failed only in these two assertions. A fresh full CI run is required for the corrected commit.
