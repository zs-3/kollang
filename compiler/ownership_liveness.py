"""Conservative backwards liveness for compile-time ownership decisions.

The analysis is intentionally independent of C code generation. It identifies
local identifier reads that are the final reachable read in a function/block.
Codegen may use these facts to transfer an owned value instead of cloning it.
Control-flow joins are conservative: a value remains live if any successor
needs it. Reads inside loops are not marked as movable last uses because the
same source expression can execute repeatedly.
"""
from __future__ import annotations

from dataclasses import fields, is_dataclass
from typing import Iterable, List, Optional, Set

from compiler.ast_nodes import (
    ASTNode, Ident, VarDecl, Assignment, ReturnStmt, IfStmt, ForStmt,
    WhileStmt, LoopStmt, BreakStmt, ContinueStmt, MatchStmt, SelectStmt, CallExpr,
    MultiAssignStmt, DeferStmt, ArenaStmt, TestBlock, WhenStmt,
    FunctionDecl, TypeDecl, EnumDecl, LambdaExpr,
)


class OwnershipLiveness:
    def __init__(self):
        self.last_uses: Set[int] = set()
        # Final reads that are mutually exclusive alternatives at a control-
        # flow join. Codegen may encounter an earlier sibling's move while it
        # emits a later sibling, but must not use this allowance after the join.
        self.branch_alternative_uses: Set[int] = set()

    def analyze(self, body: Iterable[ASTNode], initially_live: Iterable[str] = ()) -> Set[int]:
        """Return ids of Ident AST nodes whose read is their final use."""
        self.last_uses.clear()
        self.branch_alternative_uses.clear()
        self._block(list(body), set(initially_live), in_loop=False)
        return set(self.last_uses)

    @staticmethod
    def _expr_children(node: ASTNode) -> List[ASTNode]:
        result: List[ASTNode] = []
        if not is_dataclass(node):
            return result
        for field in fields(node):
            if field.name == "location":
                continue
            value = getattr(node, field.name)
            if isinstance(value, ASTNode):
                result.append(value)
            elif isinstance(value, (list, tuple)):
                for item in value:
                    if isinstance(item, ASTNode):
                        result.append(item)
                    elif isinstance(item, tuple):
                        result.extend(part for part in item if isinstance(part, ASTNode))
        return result

    def _expr(self, node: ASTNode | None, live: Set[str], in_loop: bool) -> Set[str]:
        if node is None:
            return live
        if isinstance(node, Ident):
            if not in_loop and node.name not in live:
                self.last_uses.add(id(node))
            live.add(node.name)
            return live
        children = self._expr_children(node)
        for child in reversed(children):
            live = self._expr(child, live, in_loop)
        return live

    @classmethod
    def _ident_names(cls, node: ASTNode) -> dict[int, str]:
        names = {}
        if isinstance(node, Ident):
            names[id(node)] = node.name
        for child in cls._expr_children(node):
            names.update(cls._ident_names(child))
        return names

    @classmethod
    def _pattern_binding_names(cls, pattern: ASTNode) -> Set[str]:
        names: Set[str] = set()
        if isinstance(pattern, Ident):
            if pattern.name != "_":
                names.add(pattern.name)
        elif isinstance(pattern, CallExpr):
            # The callee is the enum variant, not a binding; its payload
            # identifiers are the names introduced by this match arm.
            for argument in pattern.args:
                if isinstance(argument, Ident) and argument.name != "_":
                    names.add(argument.name)
                else:
                    names.update(cls._pattern_binding_names(argument))
        return names

    @classmethod
    def _declared_names(cls, nodes: Iterable[ASTNode]) -> Set[str]:
        """Collect bindings introduced inside a branch, excluding nested callables.

        A declaration in a child scope must not kill an outer binding with the
        same spelling in backwards liveness. We conservatively include bindings
        from nested control-flow arms, loop variables, patterns and destructuring.
        """
        declared: Set[str] = set()

        def pattern_names(node):
            if isinstance(node, Ident):
                if node.name != "_":
                    declared.add(node.name)
                return
            for child in cls._expr_children(node):
                pattern_names(child)

        def visit(node):
            if not isinstance(node, ASTNode):
                return
            if isinstance(node, VarDecl):
                declared.add(node.name)
                return
            if isinstance(node, MultiAssignStmt):
                declared.update(node.names)
                visit(node.value)
                return
            if isinstance(node, ForStmt):
                declared.add(node.var_name)
                if node.index_var:
                    declared.add(node.index_var)
            if isinstance(node, MatchStmt):
                for arm in node.arms:
                    pattern_names(arm.pattern)
            if isinstance(node, SelectStmt):
                for arm in node.arms:
                    declared.update(arm.names)
            # The body of a function or closure has a separate activation and
            # cannot shadow names in the enclosing statement block.
            if isinstance(node, (FunctionDecl, TypeDecl, EnumDecl, LambdaExpr)):
                return
            for child in cls._expr_children(node):
                visit(child)

        for node in nodes:
            visit(node)
        return declared

    def _analyze_branches(
        self,
        branches: List[List[ASTNode]],
        live: Set[str],
        in_loop: bool,
        branch_bindings: Optional[List[Set[str]]] = None,
    ):
        """Analyze branch moves without conflating same-named local bindings."""
        branch_live = set()
        branch_last_ids = []
        branch_last_names = []
        alternatives_before = set(self.branch_alternative_uses)
        normalized = [
            list(branch) if isinstance(branch, (list, tuple)) else [branch]
            for branch in branches
        ]
        declared_by_branch = []
        for index, branch in enumerate(normalized):
            names = self._declared_names(branch)
            if branch_bindings is not None and index < len(branch_bindings):
                names.update(branch_bindings[index])
            declared_by_branch.append(names)
        # If any arm introduces a same-spelled binding, a read with that name
        # in another arm may refer to a different owner. Do not use those reads
        # as branch-join evidence for moving an outer owner. This is deliberately
        # conservative; arm-local values still receive ordinary scope cleanup.
        ambiguous_names = set().union(*declared_by_branch) if declared_by_branch else set()

        for branch in normalized:
            before = set(self.last_uses)
            branch_result = self._block(branch, live, in_loop)
            branch_live |= branch_result | (live & ambiguous_names)
            added = self.last_uses - before
            names = self._ident_names_for_ids(branch, added)
            disallowed = {
                node_id for node_id, name in names.items()
                if name in ambiguous_names
            }
            if disallowed:
                self.last_uses.difference_update(disallowed)
            accepted_ids = added - disallowed
            branch_last_ids.append(accepted_ids)
            branch_last_names.append({
                node_id: name for node_id, name in names.items()
                if node_id in accepted_ids
            })

        if not branch_last_names:
            return branch_live
        guaranteed_names = set.intersection(*(set(names.values()) for names in branch_last_names))
        all_branch_ids = set().union(*branch_last_ids)
        self.last_uses.difference_update(all_branch_ids)
        # Nested branch alternatives are provisional until every path through
        # this enclosing branch group has been considered.
        nested_alternatives = self.branch_alternative_uses - alternatives_before
        self.branch_alternative_uses.difference_update(nested_alternatives)
        for branch, ids, names in zip(normalized, branch_last_ids, branch_last_names):
            if set(names.values()) & guaranteed_names:
                name_map = self._ident_names_for_ids(branch, ids)
                accepted = {
                    node_id for node_id in ids
                    if name_map.get(node_id) in guaranteed_names
                }
                self.last_uses.update(accepted)
                self.branch_alternative_uses.update(accepted)
        return branch_live

    @classmethod
    def _ident_names_for_ids(cls, nodes: Iterable[ASTNode], wanted: Set[int]) -> dict[int, str]:
        result = {}
        for node in nodes:
            result.update({k: v for k, v in cls._ident_names(node).items() if k in wanted})
        return result

    def _block(self, statements: List[ASTNode], live_out: Set[str], in_loop: bool) -> Set[str]:
        live = set(live_out)
        for stmt in reversed(statements):
            live = self._stmt(stmt, live, in_loop)
        return live

    def _stmt(self, stmt: ASTNode, live_out: Set[str], in_loop: bool) -> Set[str]:
        live = set(live_out)
        if isinstance(stmt, VarDecl):
            live.discard(stmt.name)
            return self._expr(stmt.value, live, in_loop)

        if isinstance(stmt, Assignment):
            if isinstance(stmt.target, Ident) and stmt.op == "=":
                live.discard(stmt.target.name)
                live = self._expr(stmt.value, live, in_loop)
                return live
            live = self._expr(stmt.value, live, in_loop)
            return self._expr(stmt.target, live, in_loop)

        if isinstance(stmt, ReturnStmt):
            # A return terminates this path; all expression reads are last on
            # this path. Other paths are handled by their own branch analysis.
            return self._expr(stmt.value, set(), in_loop)

        if isinstance(stmt, IfStmt):
            branches = [stmt.then_branch]
            branches.extend(body for _condition, body in stmt.elif_branches)
            if stmt.else_branch is not None:
                branches.append(stmt.else_branch)
            else:
                branches.append([])
            live = self._analyze_branches(branches, live, in_loop)
            for condition, _body in reversed(stmt.elif_branches):
                live = self._expr(condition, live, in_loop)
            return self._expr(stmt.condition, live, in_loop)

        if isinstance(stmt, (WhileStmt, LoopStmt, ForStmt)):
            body = stmt.body
            # Conservative loop fixed point: values used after the loop or in
            # its condition/iterable remain live across every iteration.
            loop_live = set(live)
            loop_binders: Set[str] = set()
            preserved_binders: Set[str] = set()
            body_seed = set(loop_live)
            if isinstance(stmt, WhileStmt):
                loop_live |= self._expr(stmt.condition, set(), True)
                body_seed = set(loop_live)
            elif isinstance(stmt, ForStmt):
                iterable_live = self._expr(stmt.iterable, set(), True)
                if stmt.step is not None:
                    iterable_live |= self._expr(stmt.step, set(), True)
                loop_binders.add(stmt.var_name)
                if stmt.index_var:
                    loop_binders.add(stmt.index_var)
                # The iterable is evaluated in the outer scope. If its name
                # equals the loop binder, retain that outer binding even though
                # reads inside the body refer to the iteration-local binding.
                preserved_binders = (set(live) | iterable_live) & loop_binders
                loop_live = (set(live) | iterable_live)
                body_seed = loop_live - loop_binders
            # This is a finite monotone data-flow problem: each iteration
            # can only add names to the live set. Iterate to the actual fixed
            # point instead of relying on an arbitrary nesting/iteration cap.
            while True:
                next_live = self._block(body, body_seed, in_loop=True)
                next_live.difference_update(loop_binders)
                next_live |= body_seed | preserved_binders
                if next_live == loop_live:
                    break
                loop_live = next_live
                body_seed = loop_live - loop_binders
            if isinstance(stmt, WhileStmt):
                return self._expr(stmt.condition, loop_live, True)
            if isinstance(stmt, ForStmt):
                return self._expr(stmt.iterable, loop_live, True)
            return loop_live

        if isinstance(stmt, MatchStmt):
            branches = [arm.body for arm in stmt.arms]
            branch_bindings = [self._pattern_binding_names(arm.pattern) for arm in stmt.arms]
            has_unguarded_wildcard = any(
                isinstance(arm.pattern, Ident) and arm.pattern.name == "_" and arm.guard is None
                for arm in stmt.arms
            )
            # Integer/range and guarded matches may fall through without an
            # arm. Model that path explicitly so a read in just the listed
            # arms can never cause a destructive move.
            if not has_unguarded_wildcard:
                branches.append([])
            branch_live = self._analyze_branches(
                branches, live, in_loop, branch_bindings=branch_bindings
            )
            for arm in reversed(stmt.arms):
                branch_live = self._expr(arm.guard, branch_live, in_loop)
            return self._expr(stmt.expr, branch_live, in_loop)

        if isinstance(stmt, SelectStmt):
            branches = [arm.body for arm in stmt.arms]
            branch_bindings = [set(arm.names) for arm in stmt.arms]
            branch_live = self._analyze_branches(
                branches, live, in_loop, branch_bindings=branch_bindings
            )
            for arm in reversed(stmt.arms):
                branch_live = self._expr(arm.value, branch_live, in_loop)
                branch_live = self._expr(arm.channel, branch_live, in_loop)
            return branch_live

        if isinstance(stmt, MultiAssignStmt):
            live.difference_update(stmt.names)
            return self._expr(stmt.value, live, in_loop)

        if isinstance(stmt, (DeferStmt, ArenaStmt, TestBlock, WhenStmt)):
            if isinstance(stmt, DeferStmt):
                return self._expr(stmt.call, live, in_loop)
            if isinstance(stmt, (ArenaStmt, TestBlock)):
                return self._block(stmt.body, live, in_loop)
            branches = [stmt.then_branch]
            if stmt.else_branch is not None:
                branches.append(stmt.else_branch)
            else:
                branches.append([])
            branch_live = self._analyze_branches(branches, live, in_loop)
            return self._expr(stmt.condition, branch_live, in_loop)

        if isinstance(stmt, (BreakStmt, ContinueStmt)):
            return live

        return self._expr(stmt, live, in_loop)
