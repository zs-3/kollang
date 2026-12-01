"""Recursive ownership metadata for Kol's C code generator.

This module is intentionally a pure lowering pass: it does not emit C or
change runtime behavior. It describes the clone/drop operations a type needs,
so codegen can consume one consistent plan rather than hard-code shallow
special cases at each assignment, return, and cleanup site.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Dict, Iterable, Optional, Tuple

from compiler.ast_nodes import EnumDecl, StructField, TypeAnnotation, TypeDecl


@dataclass(frozen=True)
class OwnershipField:
    name: str
    layout: "OwnershipLayout"


@dataclass(frozen=True)
class OwnershipLayout:
    """Ownership shape for one Kol type.

    kind is one of: trivial, string, shared_handle, list, struct, enum,
    optional, fallible, or opaque. Recursive edges are represented as a
    named reference (kind='struct'/'enum', recursive=True) rather than
    expanding forever.
    """

    type_name: str
    kind: str
    c_type: str
    clone_op: str
    drop_op: str
    owns_resources: bool = False
    element: Optional["OwnershipLayout"] = None
    fields: Tuple[OwnershipField, ...] = ()
    recursive: bool = False


_TRIVIAL = {
    "int": "int64_t",
    "float": "double",
    "bool": "bool",
    "ptr": "void*",
    "void": "void",
}
_SHARED = {
    "channel": "KolChannel*",
    "future": "KolFuture*",
    "mutex": "KolMutex*",
    "atomic": "KolAtomic*",
}


class OwnershipPlanner:
    """Build deterministic recursive clone/drop plans from parsed type ASTs."""

    def __init__(
        self,
        type_decls: Iterable[TypeDecl] = (),
        enum_decls: Iterable[EnumDecl] = (),
    ):
        self.types: Dict[str, TypeDecl] = {}
        self.enums: Dict[str, EnumDecl] = {decl.name: decl for decl in enum_decls}
        for decl in type_decls:
            self.types[decl.name] = decl
            if decl.c_name:
                self.types[decl.c_name] = decl

    def layout_key(self, type_key: str, stack: Tuple[str, ...] = ()) -> OwnershipLayout:
        """Resolve the normalized codegen key (e.g. list_str or future_int)."""
        if type_key == "list":
            return self.layout_name("list", stack)
        if type_key.startswith("list_"):
            child = self.layout_key(type_key[5:], stack)
            return OwnershipLayout(
                type_name=f"[{child.type_name}]", kind="list", c_type="kol_array_t",
                clone_op="recursive_array_clone", drop_op="recursive_array_drop",
                owns_resources=True, element=child,
            )
        if type_key.startswith("channel_"):
            return OwnershipLayout(type_key, "shared_handle", "KolChannel*", "kol_obj_retain", "kol_obj_release", True)
        if type_key.startswith("future_"):
            return OwnershipLayout(type_key, "shared_handle", "KolFuture*", "kol_obj_retain", "kol_obj_release", True)
        if type_key.startswith("weak_"):
            child = self.layout_key(type_key[5:], stack)
            if child.kind != "shared_handle":
                return OwnershipLayout(type_key, "opaque", "KolWeak", "unsupported_clone", "unsupported_drop", False)
            return OwnershipLayout(
                type_name=f"weak({child.type_name})", kind="weak_handle", c_type="KolWeak",
                clone_op="kol_weak_clone", drop_op="kol_weak_drop_value",
                owns_resources=True, element=child,
            )
        return self.layout_name(type_key, stack)

    def layout(self, annotation: Optional[TypeAnnotation], stack: Tuple[str, ...] = ()) -> OwnershipLayout:
        if annotation is None:
            return self.layout_name("int", stack)

        name = annotation.name
        if annotation.is_optional:
            inner = self.layout_name(name, stack, annotation.generic_args)
            return OwnershipLayout(
                type_name=f"{name}?", kind="optional", c_type=self._optional_ctype(inner),
                clone_op="clone_optional", drop_op="drop_optional",
                owns_resources=inner.owns_resources, element=inner,
            )
        if annotation.is_fallible:
            inner = self.layout_name(name, stack, annotation.generic_args)
            return OwnershipLayout(
                type_name=f"{name}!", kind="fallible", c_type="KolResult",
                clone_op="clone_result", drop_op="drop_result",
                owns_resources=inner.owns_resources, element=inner,
            )
        return self.layout_name(name, stack, annotation.generic_args)

    def layout_name(
        self,
        name: str,
        stack: Tuple[str, ...] = (),
        generic_args: Iterable[TypeAnnotation] = (),
    ) -> OwnershipLayout:
        if name in _TRIVIAL:
            return OwnershipLayout(name, "trivial", _TRIVIAL[name], "copy", "noop")
        if name == "str":
            return OwnershipLayout(name, "string", "KolStr", "kol_str_clone", "kol_str_drop", True)
        if name in ("map", "KolMap_si"):
            return OwnershipLayout(
                "map", "map", "KolMap_si",
                "kol_map_si_clone", "kol_map_si_drop", True,
            )
        if name == "KolOptStr":
            return OwnershipLayout(
                name, "optional", "KolOptStr",
                "kol_opt_str_clone", "kol_opt_str_drop", True,
            )
        if name in ("KolOptInt", "KolOptFloat"):
            c_type = "KolOptInt" if name == "KolOptInt" else "KolOptFloat"
            return OwnershipLayout(name, "trivial", c_type, "copy", "noop")
        if name in _SHARED:
            c_type = _SHARED[name]
            return OwnershipLayout(name, "shared_handle", c_type, "kol_obj_retain", "kol_obj_release", True)
        if name == "weak":
            args = tuple(generic_args)
            child = self.layout(args[0], stack) if args else self.layout_name("any", stack)
            if child.kind != "shared_handle":
                return OwnershipLayout(
                    type_name=f"weak({child.type_name})", kind="opaque", c_type="KolWeak",
                    clone_op="unsupported_clone", drop_op="unsupported_drop", owns_resources=False,
                    element=child,
                )
            return OwnershipLayout(
                type_name=f"weak({child.type_name})", kind="weak_handle", c_type="KolWeak",
                clone_op="kol_weak_clone", drop_op="kol_weak_drop_value",
                owns_resources=True, element=child,
            )
        if name == "list":
            args = tuple(generic_args)
            child = self.layout(args[0], stack) if args else self.layout_name("any", stack)
            return OwnershipLayout(
                type_name=f"[{child.type_name}]", kind="list", c_type="kol_array_t",
                clone_op="recursive_array_clone", drop_op="recursive_array_drop",
                owns_resources=True, element=child,
            )
        if name in self.types:
            if name in stack:
                return OwnershipLayout(name, "struct", name, f"clone_{name}", f"drop_{name}", True, recursive=True)
            decl = self.types[name]
            next_stack = stack + (name,)
            fields = tuple(
                OwnershipField(field.name, self.layout(field.type_annot, next_stack))
                for field in decl.fields
            )
            owns = any(field.layout.owns_resources for field in fields)
            return OwnershipLayout(
                name, "struct", decl.c_name or name, f"clone_{decl.c_name or name}",
                f"drop_{decl.c_name or name}", owns, fields=fields,
            )
        if name in self.enums:
            if name in stack:
                return OwnershipLayout(name, "enum", name, f"clone_{name}", f"drop_{name}", True, recursive=True)
            decl = self.enums[name]
            next_stack = stack + (name,)
            variants = tuple(
                OwnershipField(
                    variant.name,
                    OwnershipLayout(
                        type_name=f"{name}.{variant.name}", kind="variant", c_type=name,
                        clone_op=f"clone_{name}_{variant.name}",
                        drop_op=f"drop_{name}_{variant.name}",
                        owns_resources=any(self.layout(f.type_annot, next_stack).owns_resources for f in variant.fields),
                        fields=tuple(OwnershipField(f.name, self.layout(f.type_annot, next_stack)) for f in variant.fields),
                    ),
                )
                for variant in decl.variants
            )
            return OwnershipLayout(name, "enum", name, f"clone_{name}", f"drop_{name}",
                                  any(v.layout.owns_resources for v in variants), fields=variants)
        return OwnershipLayout(name, "opaque", name, "unsupported_clone", "unsupported_drop", False)

    def is_sendable_key(self, type_key: str, stack: Tuple[str, ...] = ()) -> bool:
        """Return whether a value can safely cross a task/channel boundary.

        Raw pointers and opaque foreign values are local-only: copying their
        bits does not transfer or share the pointed-to lifetime. Shared runtime
        handles and weak handles have synchronized headers; value-owned
        aggregates are transferable only when every nested field is.
        """
        if type_key in ("int", "float", "bool", "str", "void", "map", "KolMap_si", "KolOptStr", "KolOptInt", "KolOptFloat"):
            return True
        if type_key in ("ptr", "any"):
            return False
        if type_key in ("mutex", "atomic"):
            return True
        if type_key.startswith(("channel_", "future_", "weak_")):
            inner = type_key.split("_", 1)[1]
            return self.is_sendable_key(inner, stack)
        if type_key.startswith("list_"):
            return self.is_sendable_key(type_key[5:], stack)
        if type_key in stack:
            return True
        if type_key in self.types:
            decl = self.types[type_key]
            return all(
                self.is_sendable_key(self._annotation_key(field.type_annot), stack + (type_key,))
                for field in decl.fields
            )
        if type_key in self.enums:
            enum = self.enums[type_key]
            return all(
                self.is_sendable_key(self._annotation_key(field.type_annot), stack + (type_key,))
                for variant in enum.variants
                for field in variant.fields
            )
        # Unknown/foreign layouts need explicit ownership hooks before they
        # can be moved between execution contexts.
        return False

    def concurrency_tier(self, type_key: str) -> ConcurrencyTier:
        """Classify the legal boundary model for a type."""
        if not self.is_sendable_key(type_key):
            return ConcurrencyTier.LOCAL
        if type_key.startswith(("channel_", "future_", "weak_")) or type_key in ("mutex", "atomic"):
            return ConcurrencyTier.SHARED
        return ConcurrencyTier.MOVED

    @staticmethod
    def _annotation_key(annotation: Optional[TypeAnnotation]) -> str:
        if annotation is None:
            return "int"
        if annotation.is_fallible:
            return f"result_{OwnershipPlanner._annotation_key(TypeAnnotation(name=annotation.name, generic_args=annotation.generic_args))}"
        if annotation.is_optional:
            return {"str": "KolOptStr", "int": "KolOptInt", "float": "KolOptFloat"}.get(
                annotation.name, f"optional_{annotation.name}"
            )
        if annotation.name == "list":
            inner = OwnershipPlanner._annotation_key(annotation.generic_args[0]) if annotation.generic_args else "int"
            return f"list_{inner}"
        if annotation.name == "map":
            return "KolMap_si"
        if annotation.name in ("channel", "future", "weak"):
            inner = OwnershipPlanner._annotation_key(annotation.generic_args[0]) if annotation.generic_args else "int"
            return f"{annotation.name}_{inner}"
        return annotation.name

    @staticmethod
    def _optional_ctype(inner: OwnershipLayout) -> str:
        if inner.type_name == "str":
            return "KolOptStr"
        if inner.type_name == "float":
            return "KolOptFloat"
        return "KolOptInt"


class ConcurrencyTier(str, Enum):
    """How a value may cross a task/thread boundary."""

    LOCAL = "local"
    MOVED = "moved"
    SHARED = "shared"


class OwnershipMode(str, Enum):
    """Compile-time ownership state carried by a lowered value atom."""

    TRIVIAL = "trivial"
    OWNED = "owned"
    BORROWED = "borrowed"
    SHARED = "shared"


class StoreAction(str, Enum):
    COPY = "copy"
    CLONE = "clone"
    MOVE = "move"
    TRANSFER = "transfer"


@dataclass(frozen=True)
class OwnershipAtom:
    type_key: str
    mode: OwnershipMode
    source_name: Optional[str] = None
    last_use: bool = False


def choose_store_action(
    *,
    owns_resources: bool,
    borrowed: bool,
    local_owner: bool,
    last_use: bool,
) -> StoreAction:
    """Resolve a destination store at compile time.

    A borrowed value is cloned before it becomes a new owner. A fresh owned
    expression transfers directly. An owned local is moved only at its proven
    final read; otherwise it is cloned so the source remains valid.
    """
    if not owns_resources:
        return StoreAction.COPY
    if local_owner and last_use:
        return StoreAction.MOVE
    if borrowed:
        return StoreAction.CLONE
    return StoreAction.TRANSFER
