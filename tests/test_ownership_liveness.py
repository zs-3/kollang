import unittest
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from compiler.ast_nodes import (
    Ident, VarDecl, Assignment, ReturnStmt, IfStmt, WhileStmt, BinOp,
    IntLit, StrLit, CallExpr, TypeAnnotation, MatchStmt, MatchArm, ListExpr, ForStmt,
    DeferStmt, LambdaExpr, SelectStmt, SelectArm,
)
from compiler.ownership_liveness import OwnershipLiveness


class OwnershipLivenessTests(unittest.TestCase):
    def test_final_read_is_marked(self):
        first = Ident(name="value")
        result = OwnershipLiveness().analyze([
            VarDecl(name="copy", value=first),
            ReturnStmt(value=Ident(name="copy")),
        ])
        self.assertIn(id(first), result)

    def test_read_is_not_last_when_used_later(self):
        first = Ident(name="value")
        later = Ident(name="value")
        result = OwnershipLiveness().analyze([
            VarDecl(name="copy", value=first),
            CallExpr(callee=Ident(name="consume"), args=[later]),
        ])
        self.assertNotIn(id(first), result)
        self.assertIn(id(later), result)

    def test_branch_join_keeps_value_live_if_any_path_uses_it(self):
        candidate = Ident(name="value")
        branch_read = Ident(name="value")
        result = OwnershipLiveness().analyze([
            VarDecl(name="copy", value=candidate),
            IfStmt(
                condition=Ident(name="condition"),
                then_branch=[ReturnStmt(value=branch_read)],
                else_branch=[],
            ),
            ReturnStmt(value=Ident(name="value")),
        ])
        self.assertNotIn(id(candidate), result)
        # This branch cannot move a value still needed on the fall-through path.
        # ReturnStmt has its own ownership-transfer cleanup lowering.
        self.assertNotIn(id(branch_read), result)

    def test_conditional_move_requires_consumption_on_every_path(self):
        branch_read = Ident(name="value")
        result = OwnershipLiveness().analyze([
            IfStmt(
                condition=Ident(name="condition"),
                then_branch=[VarDecl(name="branch_copy", value=branch_read)],
                else_branch=[],
            ),
        ])
        self.assertNotIn(id(branch_read), result)

    def test_both_branches_can_each_have_a_final_read(self):
        then_read = Ident(name="value")
        else_read = Ident(name="value")
        result = OwnershipLiveness().analyze([
            IfStmt(
                condition=Ident(name="condition"),
                then_branch=[ReturnStmt(value=then_read)],
                else_branch=[ReturnStmt(value=else_read)],
            ),
        ])
        self.assertIn(id(then_read), result)
        self.assertIn(id(else_read), result)

    def test_match_arm_single_node_bodies_support_branch_complete_moves(self):
        first = Ident(name="value")
        second = Ident(name="value")
        result = OwnershipLiveness().analyze([
            MatchStmt(
                expr=Ident(name="tag"),
                arms=[
                    MatchArm(pattern=IntLit(value=0), body=ReturnStmt(value=first)),
                    MatchArm(pattern=Ident(name="_"), body=ReturnStmt(value=second)),
                ],
            ),
        ])
        self.assertIn(id(first), result)
        self.assertIn(id(second), result)

    def test_non_exhaustive_match_preserves_values_on_fallthrough(self):
        read = Ident(name="value")
        result = OwnershipLiveness().analyze([
            MatchStmt(
                expr=Ident(name="tag"),
                arms=[MatchArm(pattern=IntLit(value=0), body=ReturnStmt(value=read))],
            ),
            ReturnStmt(value=Ident(name="value")),
        ])
        self.assertNotIn(id(read), result)

    def test_loop_reads_are_not_marked_as_move_candidates(self):
        read = Ident(name="value")
        result = OwnershipLiveness().analyze([
            WhileStmt(
                condition=BinOp(left=Ident(name="i"), op="<", right=IntLit(value=2)),
                body=[CallExpr(callee=Ident(name="use"), args=[read])],
            ),
            ReturnStmt(value=Ident(name="value")),
        ])
        self.assertNotIn(id(read), result)

    def test_overwrite_kills_previous_value(self):
        read = Ident(name="value")
        result = OwnershipLiveness().analyze([
            Assignment(target=Ident(name="value"), op="=", value=StrLit(value="replaced")),
            ReturnStmt(value=read),
        ])
        self.assertIn(id(read), result)


    def test_branch_alternatives_are_marked_separately_from_sequential_last_use(self):
        then_read = Ident(name="value")
        else_read = Ident(name="value")
        analysis = OwnershipLiveness()
        result = analysis.analyze([
            IfStmt(
                condition=Ident(name="condition"),
                then_branch=[ReturnStmt(value=then_read)],
                else_branch=[ReturnStmt(value=else_read)],
            ),
        ])
        self.assertIn(id(then_read), result)
        self.assertIn(id(else_read), result)
        self.assertEqual(
            analysis.branch_alternative_uses,
            {id(then_read), id(else_read)},
        )

    def test_conditional_only_read_is_not_a_branch_alternative(self):
        branch_read = Ident(name="value")
        analysis = OwnershipLiveness()
        result = analysis.analyze([
            IfStmt(
                condition=Ident(name="condition"),
                then_branch=[ReturnStmt(value=branch_read)],
                else_branch=[],
            ),
            ReturnStmt(value=Ident(name="value")),
        ])
        self.assertNotIn(id(branch_read), result)
        self.assertNotIn(id(branch_read), analysis.branch_alternative_uses)


    def test_branch_local_shadowing_does_not_kill_outer_owner(self):
        outer_move = Ident(name="value")
        then_read = Ident(name="value")
        else_read = Ident(name="value")
        outer_after = Ident(name="value")
        result = OwnershipLiveness().analyze([
            VarDecl(name="value", value=StrLit(value="outer owner")),
            VarDecl(name="moved", value=outer_move),
            IfStmt(
                condition=Ident(name="condition"),
                then_branch=[
                    VarDecl(name="value", value=StrLit(value="then shadow")),
                    CallExpr(callee=Ident(name="use"), args=[then_read]),
                ],
                else_branch=[
                    VarDecl(name="value", value=StrLit(value="else shadow")),
                    CallExpr(callee=Ident(name="use"), args=[else_read]),
                ],
            ),
            CallExpr(callee=Ident(name="use"), args=[outer_after]),
        ])
        self.assertNotIn(id(outer_move), result)
        self.assertNotIn(id(then_read), result)
        self.assertNotIn(id(else_read), result)
        self.assertIn(id(outer_after), result)


    def test_branch_local_shadow_and_outer_read_are_not_joined_as_one_move(self):
        local_read = Ident(name="value")
        outer_read = Ident(name="value")
        analysis = OwnershipLiveness()
        result = analysis.analyze([
            VarDecl(name="value", value=StrLit(value="outer owner")),
            IfStmt(
                condition=Ident(name="condition"),
                then_branch=[
                    VarDecl(name="value", value=StrLit(value="arm-local owner")),
                    VarDecl(name="copy", value=local_read),
                ],
                else_branch=[
                    CallExpr(callee=Ident(name="use"), args=[outer_read]),
                ],
            ),
        ])
        self.assertNotIn(id(local_read), result)
        self.assertNotIn(id(outer_read), result)
        self.assertNotIn(id(local_read), analysis.branch_alternative_uses)
        self.assertNotIn(id(outer_read), analysis.branch_alternative_uses)

    def test_match_payload_binding_is_distinct_from_outer_identifier(self):
        payload_read = Ident(name="body")
        outer_read = Ident(name="body")
        analysis = OwnershipLiveness()
        result = analysis.analyze([
            VarDecl(name="body", value=StrLit(value="outer string")),
            MatchStmt(
                expr=Ident(name="message"),
                arms=[
                    MatchArm(
                        pattern=CallExpr(callee=Ident(name="Text"), args=[Ident(name="body")]),
                        body=CallExpr(callee=Ident(name="use"), args=[payload_read]),
                    ),
                    MatchArm(
                        pattern=Ident(name="_"),
                        body=CallExpr(callee=Ident(name="use"), args=[outer_read]),
                    ),
                ],
            ),
        ])
        self.assertNotIn(id(payload_read), result)
        self.assertNotIn(id(outer_read), result)
        self.assertNotIn(id(payload_read), analysis.branch_alternative_uses)
        self.assertNotIn(id(outer_read), analysis.branch_alternative_uses)


    def test_for_binder_same_as_iterable_preserves_outer_collection_owner(self):
        iterable_read = Ident(name="items")
        iteration_read = Ident(name="items")
        result = OwnershipLiveness().analyze([
            VarDecl(name="items", value=ListExpr(elements=[IntLit(value=1), IntLit(value=2)])),
            VarDecl(name="saved", value=iterable_read),
            ForStmt(
                var_name="items",
                iterable=Ident(name="items"),
                body=[CallExpr(callee=Ident(name="use"), args=[iteration_read])],
            ),
        ])
        self.assertNotIn(id(iterable_read), result)
        self.assertNotIn(id(iteration_read), result)



    def test_defer_read_is_not_misclassified_as_an_earlier_move(self):
        deferred = Ident(name="owned")
        later = Ident(name="owned")
        result = OwnershipLiveness().analyze([
            DeferStmt(call=CallExpr(callee=Ident(name="consume"), args=[deferred])),
            CallExpr(callee=Ident(name="inspect"), args=[later]),
        ])
        self.assertNotIn(id(deferred), result)
        self.assertIn(id(later), result)

    def test_closure_capture_keeps_outer_binding_live_until_after_closure(self):
        captured = Ident(name="owned")
        later = Ident(name="owned")
        closure = LambdaExpr(params=[], body=CallExpr(callee=Ident(name="consume"), args=[captured]))
        result = OwnershipLiveness().analyze([
            VarDecl(name="closure", value=closure),
            ReturnStmt(value=later),
        ])
        self.assertNotIn(id(captured), result)
        self.assertIn(id(later), result)

    def test_loop_liveness_converges_beyond_eight_iterations(self):
        analysis = OwnershipLiveness()
        calls = []

        def add_one_live_name(body, live_out, in_loop):
            calls.append(set(live_out))
            result = set(live_out)
            if len(result) < 12:
                result.add(f"loop_value_{len(result)}")
            return result

        # Model a nested control-flow transfer that reveals one additional
        # live name per fixed-point round. The result must not depend on a
        # hard-coded iteration limit.
        analysis._block = add_one_live_name
        result = analysis._stmt(
            WhileStmt(condition=IntLit(value=1), body=[]),
            set(),
            in_loop=False,
        )
        self.assertEqual(len(result), 12)
        self.assertGreater(len(calls), 8)


    def test_select_arms_can_each_consume_the_final_owner(self):
        first = Ident(name="owned")
        second = Ident(name="owned")
        analysis = OwnershipLiveness()
        result = analysis.analyze([
            SelectStmt(arms=[
                SelectArm(kind="receive", channel=Ident(name="left"), body=[
                    ReturnStmt(value=first),
                ]),
                SelectArm(kind="receive", channel=Ident(name="right"), body=[
                    ReturnStmt(value=second),
                ]),
            ]),
        ])
        self.assertIn(id(first), result)
        self.assertIn(id(second), result)
        self.assertEqual(
            analysis.branch_alternative_uses,
            {id(first), id(second)},
        )

    def test_select_arm_without_consumption_prevents_branch_move(self):
        consuming_read = Ident(name="owned")
        later_read = Ident(name="owned")
        analysis = OwnershipLiveness()
        result = analysis.analyze([
            SelectStmt(arms=[
                SelectArm(kind="receive", channel=Ident(name="left"), body=[
                    ReturnStmt(value=consuming_read),
                ]),
                SelectArm(kind="default", body=[]),
            ]),
            ReturnStmt(value=later_read),
        ])
        self.assertNotIn(id(consuming_read), result)
        self.assertNotIn(id(consuming_read), analysis.branch_alternative_uses)
        self.assertIn(id(later_read), result)

    def test_select_receive_binder_does_not_shadow_outer_owner_in_other_arm(self):
        local_read = Ident(name="owned")
        outer_read = Ident(name="owned")
        analysis = OwnershipLiveness()
        result = analysis.analyze([
            SelectStmt(arms=[
                SelectArm(kind="receive", channel=Ident(name="left"),
                          names=["owned"], body=[
                    CallExpr(callee=Ident(name="use"), args=[local_read]),
                ]),
                SelectArm(kind="default", body=[
                    CallExpr(callee=Ident(name="use"), args=[outer_read]),
                ]),
            ]),
        ])
        self.assertNotIn(id(local_read), result)
        self.assertNotIn(id(outer_read), result)
        self.assertNotIn(id(local_read), analysis.branch_alternative_uses)
        self.assertNotIn(id(outer_read), analysis.branch_alternative_uses)


if __name__ == "__main__":
    unittest.main()
