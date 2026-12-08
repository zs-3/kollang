import unittest
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from compiler.ast_nodes import (
    EnumDecl, EnumVariant, StructField, TypeAnnotation, TypeDecl, ArenaStmt,
    SystemBlock, Ident, MultiAssignStmt, LambdaExpr, WhenStmt, ReturnStmt,
    BoolLit, CallExpr,
)
from compiler.ownership import OwnershipPlanner, OwnershipMode, StoreAction, OwnershipAtom, ConcurrencyTier, choose_store_action
from compiler.lexer import Lexer
from compiler.parser import Parser
from compiler.codegen import Codegen
from compiler.errors import KolError


def ann(name, *args):
    return TypeAnnotation(name=name, generic_args=list(args))


class OwnershipPlannerTests(unittest.TestCase):
    def test_compile_time_store_action_matrix(self):
        self.assertEqual(choose_store_action(owns_resources=False, borrowed=True, local_owner=True, last_use=True), StoreAction.COPY)
        self.assertEqual(choose_store_action(owns_resources=True, borrowed=True, local_owner=True, last_use=False), StoreAction.CLONE)
        self.assertEqual(choose_store_action(owns_resources=True, borrowed=True, local_owner=True, last_use=True), StoreAction.MOVE)
        self.assertEqual(choose_store_action(owns_resources=True, borrowed=False, local_owner=False, last_use=False), StoreAction.TRANSFER)

    def test_owned_and_borrowed_atom_states_are_explicit(self):
        owned = OwnershipAtom(type_key="str", mode=OwnershipMode.OWNED, source_name=None)
        borrowed = OwnershipAtom(type_key="str", mode=OwnershipMode.BORROWED, source_name="name", last_use=True)
        self.assertEqual(owned.mode, OwnershipMode.OWNED)
        self.assertEqual(borrowed.mode, OwnershipMode.BORROWED)
        self.assertTrue(borrowed.last_use)

    def test_scalar_types_are_trivial(self):
        planner = OwnershipPlanner()
        for name, c_type in (("int", "int64_t"), ("float", "double"), ("bool", "bool"), ("ptr", "void*")):
            with self.subTest(name=name):
                shape = planner.layout(ann(name))
                self.assertEqual(shape.kind, "trivial")
                self.assertEqual(shape.c_type, c_type)
                self.assertFalse(shape.owns_resources)

    def test_string_uses_retain_and_release(self):
        shape = OwnershipPlanner().layout(ann("str"))
        self.assertEqual((shape.clone_op, shape.drop_op), ("kol_str_clone", "kol_str_drop"))
        self.assertTrue(shape.owns_resources)

    def test_handles_are_shared_not_deep_cloned(self):
        shape = OwnershipPlanner().layout(ann("future", ann("str")))
        self.assertEqual(shape.kind, "shared_handle")
        self.assertEqual(shape.clone_op, "kol_obj_retain")
        self.assertEqual(shape.drop_op, "kol_obj_release")

    def test_normalized_list_and_shared_handle_keys(self):
        planner = OwnershipPlanner()
        nested = planner.layout_key("list_list_str")
        self.assertEqual(nested.kind, "list")
        self.assertEqual(nested.element.kind, "list")
        self.assertEqual(nested.element.element.kind, "string")
        shared = planner.layout_key("future_str")
        self.assertEqual(shared.kind, "shared_handle")
        self.assertEqual(shared.c_type, "KolFuture*")

    def test_list_recursively_describes_owned_element(self):
        shape = OwnershipPlanner().layout(ann("list", ann("str")))
        self.assertEqual(shape.kind, "list")
        self.assertEqual(shape.element.kind, "string")
        self.assertTrue(shape.owns_resources)

    def test_struct_fields_produce_recursive_plan(self):
        decl = TypeDecl(name="Record", fields=[
            StructField(name="id", type_annot=ann("int")),
            StructField(name="label", type_annot=ann("str")),
            StructField(name="items", type_annot=ann("list", ann("str"))),
        ])
        shape = OwnershipPlanner([decl]).layout(ann("Record"))
        self.assertEqual(shape.kind, "struct")
        self.assertEqual([f.name for f in shape.fields], ["id", "label", "items"])
        self.assertEqual([f.layout.kind for f in shape.fields], ["trivial", "string", "list"])
        self.assertTrue(shape.owns_resources)

    def test_recursive_struct_through_list_uses_reference_edge(self):
        node = TypeDecl(name="Node", fields=[
            StructField(name="name", type_annot=ann("str")),
            StructField(name="children", type_annot=ann("list", ann("Node"))),
        ])
        shape = OwnershipPlanner([node]).layout(ann("Node"))
        child = shape.fields[1].layout.element
        self.assertEqual(child.kind, "struct")
        self.assertTrue(child.recursive)
        self.assertEqual(child.type_name, "Node")

    def test_enum_variant_payloads_are_described(self):
        enum = EnumDecl(name="Message", variants=[
            EnumVariant(name="Empty"),
            EnumVariant(name="Text", fields=[StructField(name="body", type_annot=ann("str"))]),
        ])
        shape = OwnershipPlanner(enum_decls=[enum]).layout(ann("Message"))
        self.assertEqual(shape.kind, "enum")
        self.assertEqual([v.name for v in shape.fields], ["Empty", "Text"])
        text_variant = shape.fields[1].layout
        self.assertEqual(text_variant.fields[0].layout.kind, "string")
        self.assertTrue(shape.owns_resources)

    def test_sendability_rejects_raw_and_nested_pointer_layouts(self):
        pointer_record = TypeDecl(name="PointerRecord", fields=[
            StructField(name="address", type_annot=ann("ptr")),
        ])
        enum = EnumDecl(name="PointerMessage", variants=[
            EnumVariant(name="Empty"),
            EnumVariant(name="Pointer", fields=[StructField(name="address", type_annot=ann("ptr"))]),
        ])
        planner = OwnershipPlanner([pointer_record], [enum])
        self.assertFalse(planner.is_sendable_key("ptr"))
        self.assertFalse(planner.is_sendable_key("list_ptr"))
        self.assertFalse(planner.is_sendable_key("PointerRecord"))
        self.assertFalse(planner.is_sendable_key("PointerMessage"))
        self.assertFalse(planner.is_sendable_key("channel_ptr"))
        self.assertFalse(planner.is_sendable_key("future_ptr"))

    def test_sendability_allows_recursive_owned_values_and_shared_handles(self):
        record = TypeDecl(name="SafeRecord", fields=[
            StructField(name="label", type_annot=ann("str")),
            StructField(name="items", type_annot=ann("list", ann("int"))),
            StructField(name="queue", type_annot=ann("channel", ann("str"))),
        ])
        planner = OwnershipPlanner([record])
        self.assertTrue(planner.is_sendable_key("str"))
        self.assertTrue(planner.is_sendable_key("list_str"))
        self.assertTrue(planner.is_sendable_key("SafeRecord"))
        self.assertTrue(planner.is_sendable_key("channel_str"))
        self.assertEqual(planner.concurrency_tier("ptr"), ConcurrencyTier.LOCAL)
        self.assertEqual(planner.concurrency_tier("SafeRecord"), ConcurrencyTier.MOVED)
        self.assertEqual(planner.concurrency_tier("channel_str"), ConcurrencyTier.SHARED)


    def test_optional_string_field_uses_owned_layout(self):
        holder = TypeDecl(name="OptionalHolder", fields=[
            StructField(name="value", type_annot=TypeAnnotation(name="str", is_optional=True))
        ])
        shape = OwnershipPlanner([holder]).layout(ann("OptionalHolder"))
        self.assertTrue(shape.owns_resources)
        self.assertEqual(shape.fields[0].layout.kind, "optional")
        self.assertEqual(shape.fields[0].layout.c_type, "KolOptStr")

    def test_unknown_types_are_explicitly_opaque(self):
        shape = OwnershipPlanner().layout(ann("ForeignThing"))
        self.assertEqual(shape.kind, "opaque")
        self.assertEqual(shape.clone_op, "unsupported_clone")

    def test_optional_and_fallible_preserve_inner_ownership(self):
        planner = OwnershipPlanner()
        optional = TypeAnnotation(name="str", is_optional=True)
        fallible = TypeAnnotation(name="list", is_fallible=True, generic_args=[ann("str")])
        self.assertEqual(planner.layout(optional).kind, "optional")
        self.assertTrue(planner.layout(optional).owns_resources)
        self.assertEqual(planner.layout(fallible).kind, "fallible")
        self.assertTrue(planner.layout(fallible).owns_resources)

    def test_weak_handle_has_independent_owned_weak_lifetime(self):
        shape = OwnershipPlanner().layout(ann("weak", ann("channel", ann("int"))))
        self.assertEqual(shape.kind, "weak_handle")
        self.assertEqual(shape.c_type, "KolWeak")
        self.assertEqual(shape.clone_op, "kol_weak_clone")
        self.assertEqual(shape.drop_op, "kol_weak_drop_value")
        self.assertTrue(shape.owns_resources)


    def test_map_layout_is_owned_and_sendable(self):
        shape = OwnershipPlanner().layout(ann("map"))
        self.assertEqual(shape.kind, "map")
        self.assertEqual(shape.c_type, "KolMap_si")
        self.assertEqual(shape.clone_op, "kol_map_si_clone")
        self.assertEqual(shape.drop_op, "kol_map_si_drop")
        self.assertTrue(shape.owns_resources)
        self.assertTrue(OwnershipPlanner().is_sendable_key("KolMap_si"))
        self.assertEqual(OwnershipPlanner().concurrency_tier("KolMap_si"), ConcurrencyTier.MOVED)

    def test_weak_type_rejects_non_shared_payload(self):
        shape = OwnershipPlanner().layout(ann("weak", ann("str")))
        self.assertEqual(shape.kind, "opaque")
        self.assertFalse(shape.owns_resources)



class OwnershipCodegenTests(unittest.TestCase):
    def compile_source(self, source):
        ast = Parser(Lexer("ownership_test.kol", source).tokenize(), "ownership_test.kol").parse()
        return Codegen("ownership_test.kol").generate(ast)

    def test_struct_clone_drop_and_owned_list_callbacks_are_emitted(self):
        code = self.compile_source("""type P
    name: str
end

fn main()
    let p = P(name: "a heap string longer than fourteen")
    let q = p
    mut values: [P] = []
    values.push(q)
    print(values.len())
end
""")
        self.assertIn("static P _kol_clone_P(P value);", code)
        self.assertIn("static void _kol_drop_P(P *value);", code)
        self.assertIn("static kol_array_t _kol_clone_array_list_P(kol_array_t value);", code)
        self.assertIn("static void _kol_drop_array_list_P(kol_array_t *value);", code)
        self.assertIn("kol_str_clone(value.name)", code)
        self.assertIn("kol_str_drop(value->name)", code)
        self.assertIn("_kol_clone_elem_P", code)
        self.assertIn("_kol_drop_elem_P", code)

    def test_struct_list_field_generates_recursive_field_drop(self):
        code = self.compile_source("""type Bag
    values: [int]
end

fn main()
    let bag = Bag(values: [1, 2, 3])
    print(bag.values.len())
end
""")
        self.assertIn("static Bag _kol_clone_Bag(Bag value);", code)
        self.assertIn("static void _kol_drop_Bag(Bag *value);", code)
        self.assertIn("_kol_drop_array_list_int", code)
        self.assertIn("kol_array_free(value)", code)

    def test_string_owned_value_codegen_contains_no_string_arc(self):
        code = self.compile_source("""fn main()
    let first = "a heap string longer than fourteen"
    let second = first
    print(second)
end
""")
        self.assertIn("_kol_second = _kol_first;", code)
        self.assertIn("_kol_first = (KolStr){0};", code)
        self.assertIn("kol_str_drop(_kol_second)", code)
        self.assertNotIn("kol_str_clone(_kol_first)", code)
        self.assertNotIn("kol_arc_", code)

    def test_script_entrypoint_drops_top_level_owned_values(self):
        code = self.compile_source("""let name = "a top-level heap string"
let values = [name]
print(values.len())
""")
        # The final read transfers the string into the list; the moved-from
        # local is zeroed and does not receive a second drop.
        self.assertIn("_kol_name = (KolStr){0};", code)
        self.assertNotIn("kol_str_drop(_kol_name)", code)
        self.assertIn("_kol_drop_array_list_str(&(_kol_values))", code)
        self.assertLess(code.index("_kol_drop_array_list_str(&(_kol_values))"), code.rindex("return 0;"))

    def test_enum_payload_clone_and_drop_glue_is_emitted(self):
        code = self.compile_source("""enum Message
    Empty
    Text(body: str)
end

fn main()
    let message = Text(body: "an enum payload string")
    let copied = message
    print(1)
end
""")
        self.assertIn("static Message _kol_clone_Message(Message value);", code)
        self.assertIn("static void _kol_drop_Message(Message *value);", code)
        self.assertIn("case Message_Text:", code)
        self.assertIn("kol_str_clone(value.data.Text.body)", code)
        self.assertIn("kol_str_drop(value->data.Text.body)", code)

    def test_recursive_struct_list_glue_uses_forward_prototypes(self):
        code = self.compile_source("""type Node
    name: str
    children: [Node]
end

fn main()
    let root = Node(name: "root", children: [])
    let copy = root
    print(copy.children.len())
end
""")
        self.assertIn("static Node _kol_clone_Node(Node value);", code)
        self.assertIn("static void _kol_drop_Node(Node *value);", code)
        self.assertIn("static void _kol_clone_elem_Node(void *dst, const void *src);", code)
        self.assertIn("static void _kol_drop_elem_Node(void *value);", code)
        self.assertIn("_kol_clone_array_list_Node", code)
        self.assertIn("_kol_drop_array_list_Node", code)

    def test_fresh_string_arguments_are_dropped_after_call_and_elif_stays_nested(self):
        code = self.compile_source("""fn has_text(value: str) -> bool
    return value.len() > 0
end

fn main()
    if has_text("first branch has a fresh long string")
        print("yes")
    elif has_text("second branch has a fresh long string")
        print("no")
    else
        print("empty")
    end
end
""")
        self.assertGreaterEqual(code.count("kol_str_drop(_kol_borrow_arg_"), 2)
        self.assertIn("if (_kol_call_result_", code)
        self.assertIn("} else {\n        KolStr _kol_borrow_arg_", code)



    def test_owned_struct_pop_uses_transfer_helper(self):
        code = self.compile_source("""type Record
    label: str
end

fn main()
    mut records: [Record] = [Record(label: "first"), Record(label: "second")]
    let popped = records.pop()
    print(popped.label)
end
""")
        self.assertIn("kol_array_pop_value(&", code)
        self.assertIn("Record _kol_popped_", code)
        self.assertIn("_kol_drop_array_list_Record", code)



    def test_fresh_string_method_receiver_and_arguments_are_dropped(self):
        code = self.compile_source("""fn main()
    let normalized = "a fresh long method receiver".upper()
    let replaced = normalized.replace("FRESH", "owned temporary argument")
    print(replaced)
end
""")
        self.assertGreaterEqual(code.count("kol_str_drop(_kol_call_arg_"), 3)
        self.assertIn("kol_str_upper(_kol_call_arg_", code)
        self.assertIn("kol_str_replace(_kol_normalized, _kol_call_arg_", code)


    def test_while_short_circuit_call_prelude_is_inside_loop(self):
        code = self.compile_source("""fn predicate(value: str) -> bool
    return value.len() > 0
end

fn main()
    mut i = 0
    while i < 2 and predicate("loop condition argument is owned")
        i = i + 1
    end
    print(i)
end
""")
        loop_start = code.index("for (;;)")
        cond_cleanup = code.index("kol_str_drop(_kol_borrow_arg_", loop_start)
        cond_test = code.index("if (!(_kol_short_circuit_", loop_start)
        self.assertLess(loop_start, cond_cleanup)
        self.assertLess(cond_cleanup, cond_test)

    def test_fresh_list_receiver_is_dropped_after_len(self):
        code = self.compile_source("""fn main()
    let count = ["a long owned string inside a temporary list"].len()
    print(count)
end
""")
        self.assertIn("int64_t _kol_method_result_", code)
        self.assertIn("_kol_drop_array_list_str(&(_kol_method_receiver_", code)

    def test_fresh_struct_receiver_is_dropped_after_user_method(self):
        code = self.compile_source("""type Box
    value: str
    fn read() -> str
        return self.value
    end
end

fn main()
    let value = Box(value: "owned method receiver string").read()
    print(value)
end
""")
        self.assertIn("_kol_method_Box_read", code)
        self.assertIn("kol_str_clone((self->value))", code)
        self.assertIn("_kol_drop_Box(&(_kol_method_receiver_", code)


    def test_extern_calls_drop_fresh_owned_arguments(self):
        code = self.compile_source("""extern fn kol_quote(value: str) -> str from "kol_runtime"

fn main()
    let quoted = kol_quote("a fresh long extern argument")
    print(quoted)
end
""")
        self.assertIn("kol_quote(_kol_call_arg_", code)
        self.assertIn("kol_str_drop(_kol_call_arg_", code)


    def test_function_return_list_receiver_is_materialized_before_drop(self):
        code = self.compile_source("""fn make_values() -> [float]
    return [1.0, 2.0, 3.0]
end

fn main()
    let count = make_values().len()
    print(count)
end
""")
        self.assertIn("kol_array_t _kol_method_receiver_", code)
        self.assertIn("_kol_fn_make_values()", code)
        self.assertIn("_kol_drop_array_list_float(&(_kol_method_receiver_", code)

    def test_fallible_calls_drop_fresh_owned_arguments(self):
        code = self.compile_source("""fn parse_integer(value: str) -> int!
    return str_to_int(value)
end

fn main()
    let parsed = parse_integer("123") or 0
    print(parsed)
end
""")
        self.assertIn("KolResult _kol_call_result_", code)
        self.assertIn("_kol_fn_parse_integer(&_kol_borrow_arg_", code)
        self.assertIn("kol_str_drop(_kol_borrow_arg_", code)


    def test_discarded_owned_expression_result_is_dropped(self):
        code = self.compile_source("""fn make_text() -> str
    return "unused owned result longer than fourteen"
end

fn main()
    make_text()
    print("done")
end
""")
        self.assertIn("KolStr _kol_discarded_", code)
        self.assertIn("kol_str_drop(_kol_discarded_", code)


    def test_fresh_list_iterable_is_dropped_after_for_loop(self):
        code = self.compile_source("""fn main()
    for part in "alpha,beta,gamma".split(",")
        print(part)
    end
end
""")
        self.assertIn("kol_array_t _kol_for_iterable_", code)
        self.assertIn("_kol_drop_array_list_str(&(_kol_for_iterable_", code)

    def test_last_local_read_moves_owned_string_without_clone(self):
        code = self.compile_source("""fn main()
    let first = "owned heap string for transfer"
    let second = first
    print(second)
end
""")
        self.assertIn("_kol_second = _kol_first;", code)
        self.assertIn("_kol_first = (KolStr){0};", code)
        self.assertNotIn("kol_str_clone(_kol_first)", code)
        # The moved-from local must not be dropped at scope exit.
        self.assertNotIn("kol_str_drop(_kol_first)", code)

    def test_branch_only_final_use_keeps_outer_cleanup(self):
        code = self.compile_source("""fn main()
    let first = "must survive untouched else path"
    if true
        let branch_copy = first
        print(branch_copy)
    end
end
""")
        self.assertIn("kol_str_clone(_kol_first)", code)
        self.assertNotIn("_kol_first = (KolStr){0};", code)
        self.assertIn("kol_str_drop(_kol_first)", code)

    def test_branch_join_prevents_early_move(self):
        code = self.compile_source("""fn main()
    let first = "value needed after branch"
    if true
        let branch_copy = first
        print(branch_copy)
    end
    print(first)
end
""")
        self.assertIn("kol_str_clone(_kol_first)", code)
        self.assertNotIn("_kol_first = (KolStr){0};", code)

    def test_last_local_read_moves_on_assignment(self):
        code = self.compile_source("""fn main()
    mut first = "value moved to assignment target"
    mut second = "old destination value"
    second = first
    print(second)
end
""")
        self.assertIn("_kol_second = _kol_assign_owned_", code)
        self.assertIn("_kol_first = (KolStr){0};", code)
        self.assertNotIn("kol_str_clone(_kol_first)", code)


    def test_last_use_moves_string_into_struct_field(self):
        code = self.compile_source("""type Person
    name: str
end

fn main()
    let name = "name moved into aggregate ownership"
    let person = Person(name: name)
    print(person.name)
end
""")
        self.assertIn("_kol_person.name = _kol_name;", code)
        self.assertIn("_kol_name = (KolStr){0};", code)
        self.assertNotIn("kol_str_clone(_kol_name)", code)

    def test_last_use_moves_string_into_list_literal(self):
        code = self.compile_source("""fn main()
    let value = "string transferred to list element"
    let values: [str] = [value]
    print(values.len())
end
""")
        self.assertIn("_kol_elem_", code)
        self.assertIn("_kol_value = (KolStr){0};", code)
        self.assertNotIn("kol_str_clone(_kol_value)", code)

    def test_last_use_moves_string_into_list_push(self):
        code = self.compile_source("""fn main()
    mut values: [str] = []
    let value = "string transferred by push"
    values.push(value)
    print(values.len())
end
""")
        self.assertIn("kol_array_push(&_kol_values, &_kol_push_elem_", code)
        self.assertIn("_kol_value = (KolStr){0};", code)
        self.assertNotIn("kol_str_clone(_kol_value)", code)

    def test_last_use_moves_string_into_struct_field_assignment(self):
        code = self.compile_source("""type Person
    name: str
end

fn main()
    mut person = Person(name: "old value")
    let name = "replacement transferred into field"
    person.name = name
    print(person.name)
end
""")
        self.assertIn("(_kol_person.name) = _kol_assign_field_", code)
        self.assertIn("_kol_name = (KolStr){0};", code)
        self.assertNotIn("kol_str_clone(_kol_name)", code)


    def test_last_use_transfers_owned_argument_to_spawned_task(self):
        code = self.compile_source("""task fn echo(value: str) -> str
    return value
end

fn main()
    let payload = "owned payload sent across task boundary"
    let future = spawn echo(payload)
    print(await future)
end
""")
        self.assertIn("_KolTaskArgs_echo", code)
        self.assertIn("_kol_payload = (KolStr){0};", code)
        self.assertNotIn("kol_str_clone(_kol_payload)", code)


    def test_spawn_clones_owned_argument_when_local_is_still_live(self):
        code = self.compile_source("""task fn inspect(value: str)
    print(value)
end

fn main()
    let payload = "retained local task argument"
    let future = spawn inspect(payload)
    print(payload)
    await future
end
""")
        self.assertIn("_KolTaskArgs_inspect", code)
        self.assertIn("kol_str_clone(_kol_fut_1_a->a0)", code)
        self.assertNotIn("_kol_payload = (KolStr){0};", code)

    def test_task_result_has_future_destructor_and_await_clones_result(self):
        code = self.compile_source("""task fn echo(value: str) -> str
    return value
end

fn main()
    let future = spawn echo("future owns the first result")
    let first = await future
    let second = await future
    print(first)
    print(second)
end
""")
        self.assertIn("_kol_dtor_echo", code)
        self.assertIn("kol_str_drop((*(KolStr*)r));", code)
        self.assertIn("kol_str_clone(", code)
        self.assertGreaterEqual(code.count("kol_future_wait("), 2)

    def test_implicit_return_clones_borrowed_parameter_and_drops_locals(self):
        code = self.compile_source("""fn duplicate(value: str) -> str
    let scratch = "temporary local must be dropped"
    value
end

fn main()
    let result = duplicate("borrowed input")
    print(result)
end
""")
        self.assertIn("_kol_ret_val = kol_str_clone(_kol_value);", code)
        self.assertLess(code.index("kol_str_drop(_kol_scratch)"), code.index("return _kol_ret_val;"))

    def test_implicit_return_transfers_local_and_drops_other_locals(self):
        code = self.compile_source("""fn make_text() -> str
    let scratch = "unrelated local allocation"
    let result = "returned local allocation"
    result
end

fn main()
    print(make_text())
end
""")
        self.assertIn("KolStr _kol_ret_val = _kol_result;", code)
        self.assertLess(code.index("kol_str_drop(_kol_scratch)"), code.index("return _kol_ret_val;"))
        self.assertNotIn("kol_str_drop(_kol_result)", code)

    def test_weak_handles_clone_drop_and_upgrade_with_typed_ownership(self):
        code = self.compile_source("""fn make_weak() -> weak(channel(int))
    let owner = channel(int)
    let weak_owner = weak(owner)
    weak_owner
end

fn main()
    let owner = channel(int)
    let weak_owner = weak(owner)
    let upgraded = weak_upgrade(weak_owner)
    print(weak_is_alive(weak_owner))
    print(upgraded != none)
    let expired = make_weak()
    print(weak_is_alive(expired))
    print(weak_upgrade(expired) == none)
end
""")
        self.assertIn("KolWeak _kol_weak_owner = kol_obj_weak((void*)(_kol_owner));", code)
        self.assertIn("KolChannel* _kol_upgraded = ((KolChannel*)kol_weak_upgrade(_kol_weak_owner));", code)
        self.assertIn("kol_weak_drop_value(_kol_weak_owner);", code)
        self.assertIn("KolWeak _kol_ret_val = _kol_weak_owner;", code)
        self.assertIn("KolWeak _kol_expired = _kol_fn_make_weak();", code)

    def test_channel_uses_typed_drop_callback_and_clones_borrowed_handles(self):
        code = self.compile_source("""fn main()
    let owner = channel(int)
    let queue = channel(channel(int))
    queue.send(owner)
    print(owner.len())
    let received = queue.receive()
    print(received.len())
end
""")
        self.assertIn("kol_channel_create_with_drop(sizeof(KolChannel*), 1, KOL_ELEM_PLAIN, _kol_drop_elem_channel_int)", code)
        self.assertIn("kol_obj_clone((void*)(_kol_owner))", code)
        self.assertIn("kol_obj_release(*(KolChannel**)value)", code)
        self.assertNotIn("_kol_owner = NULL;", code)

    def test_channel_iteration_drops_transferred_resource_elements(self):
        code = self.compile_source("""fn main()
    let queue = channel(channel(int))
    for child in queue
        print(child.len())
    end
end
""")
        self.assertIn("KolChannel* _kol_child = _kol_item_", code)
        self.assertIn("kol_obj_release(_kol_child);", code)

    def test_channel_rejects_raw_pointer_elements(self):
        with self.assertRaises(KolError):
            self.compile_source("""fn main()
    let pointers = channel(ptr)
end
""")

    def test_spawn_rejects_raw_pointer_parameters(self):
        with self.assertRaises(KolError):
            self.compile_source("""task fn inspect(address: ptr)
    print("local pointer")
end

fn main()
    let job = spawn inspect(0)
    await job
end
""")

    def test_spawn_rejects_aggregates_with_raw_pointer_fields(self):
        with self.assertRaises(KolError):
            self.compile_source("""type PointerBox
    address: ptr
end

task fn inspect(box: PointerBox)
    print("local-only aggregate")
end

fn main()
    let box = PointerBox(address: 0)
    let job = spawn inspect(box)
    await job
end
""")

    def test_channel_send_moves_last_use_of_owned_handle(self):
        code = self.compile_source("""fn main()
    let owner = channel(int)
    let queue = channel(channel(int))
    queue.send(owner)
end
""")
        self.assertIn("_kol_owner = NULL;", code)
        self.assertIn("kol_channel_create_with_drop(sizeof(KolChannel*), 1, KOL_ELEM_PLAIN, _kol_drop_elem_channel_int)", code)

    def test_weak_handles_clone_and_drop_in_structs_and_lists(self):
        code = self.compile_source("""type Observer
    target: weak(channel(int))
end

fn main()
    let owner = channel(int)
    let observer_ref = weak(owner)
    let observer = Observer(target: observer_ref)
    mut observers: [weak(channel(int))] = []
    observers.push(observer_ref)
    print(weak_is_alive(observer.target))
    print(weak_is_alive(observers[0]))
end
""")
        self.assertIn("kol_weak_clone(value.target)", code)
        self.assertIn("kol_weak_drop_value(value->target)", code)
        self.assertIn("_kol_clone_elem_weak_channel_int", code)
        self.assertIn("_kol_drop_elem_weak_channel_int", code)
        self.assertIn("kol_weak_drop_value(*(KolWeak*)value)", code)

    def test_tail_match_without_wildcard_panics_on_unmatched_value(self):
        code = self.compile_source("""fn choose(value: int) -> int
    match value
        1 -> 10
    end
end

fn main()
    print(choose(1))
end
""")
        self.assertIn('kol_rt_panic("non-exhaustive match in return position");', code)
        self.assertIn("} else {", code)

    def test_tail_match_with_wildcard_is_exhaustive(self):
        code = self.compile_source("""fn choose(value: int) -> int
    match value
        1 -> 10
        _ -> 20
    end
end

fn main()
    print(choose(1))
end
""")
        self.assertNotIn("non-exhaustive match in return position", code)

    def test_arena_alloc_routes_through_region_and_cleans_scope(self):
        code = self.compile_source("""fn main()
    arena scratch
        system
            let buffer = mem.alloc(32)
            mem.set(buffer, 0, 32)
            mem.free(buffer)
        end
    end arena scratch
end
""")
        self.assertIn("kol_arena_init(&_kol_arena_scratch", code)
        self.assertIn("kol_mem_alloc(32)", code)
        self.assertIn("kol_mem_free(_kol_buffer)", code)
        self.assertIn("kol_arena_free(&_kol_arena_scratch_1)", code)

    def test_break_frees_arenas_created_inside_loop(self):
        code = self.compile_source("""fn main()
    while true
        arena loop_region
            system
                let buffer = mem.alloc(16)
            end
            break
        end arena loop_region
    end
end
""")
        free_at = code.index("kol_arena_free(&_kol_arena_loop_region")
        break_at = code.index("break;", free_at)
        self.assertLess(free_at, break_at)

    def test_continue_frees_arenas_created_inside_loop(self):
        code = self.compile_source("""fn main()
    while true
        arena loop_region
            system
                let buffer = mem.alloc(16)
            end
            continue
        end arena loop_region
    end
end
""")
        free_at = code.index("kol_arena_free(&_kol_arena_loop_region")
        continue_at = code.index("continue;", free_at)
        self.assertLess(free_at, continue_at)

    def test_arena_escape_validator_recognizes_parsed_memory_calls(self):
        source = """fn main()
    arena scratch
        system
            let buffer = mem.alloc(32)
        end
    end arena scratch
end
"""
        ast = Parser(Lexer("ownership_test.kol", source).tokenize(), "ownership_test.kol").parse()
        arena = ast.declarations[0].body[0]
        self.assertIsInstance(arena, ArenaStmt)
        self.assertIsInstance(arena.body[0], SystemBlock)
        memory_call = arena.body[0].body[0].value
        self.assertTrue(Codegen._is_mem_call(memory_call, {"alloc"}))
        self.assertTrue(Codegen._arena_expr_has_allocation(memory_call))

    def test_arena_validator_rejects_direct_return_escape(self):
        source = """fn leak() -> ptr
    arena scratch
        system
            let buffer = mem.alloc(32)
        end
        return buffer
    end arena scratch
end

fn main()
    let ignored = leak()
end
"""
        ast = Parser(Lexer("ownership_test.kol", source).tokenize(), "ownership_test.kol").parse()
        leak_fn = ast.declarations[0]
        arena = leak_fn.body[0]
        codegen = Codegen("ownership_test.kol")
        with self.assertRaises(KolError):
            codegen._validate_arena_escapes(arena.body, set())

    def test_arena_rejects_returned_pointer(self):
        with self.assertRaises(KolError):
            self.compile_source("""fn leak() -> ptr
    arena scratch
        system
            let buffer = mem.alloc(32)
        end
        return buffer
    end arena scratch
end

fn main()
    let ignored = leak()
end
""")

    def test_arena_rejects_assignment_to_outer_pointer(self):
        with self.assertRaises(KolError):
            self.compile_source("""fn main()
    mut escaped: ptr = 0
    arena scratch
        system
            let buffer = mem.alloc(32)
        end
        escaped = buffer
    end arena scratch
end
""")

    def test_freeze_builtins_accept_shared_handles_and_emit_runtime_calls(self):
        code = self.compile_source("""fn main()
    let owner = channel(int)
    let weak_owner = weak(owner)
    print(freeze(owner))
    print(is_frozen(owner))
    print(weak_is_alive(weak_owner))
end
""")
        self.assertIn("kol_obj_freeze((void*)(_kol_owner))", code)
        self.assertIn("kol_obj_is_frozen((void*)(_kol_owner))", code)
        self.assertIn("kol_weak_is_alive(_kol_weak_owner)", code)

    def test_freeze_rejects_non_shared_values(self):
        with self.assertRaises(KolError):
            self.compile_source("""fn main()
    let text = "ordinary value"
    freeze(text)
end
""")

    def test_method_implicit_return_clones_borrowed_field(self):
        code = self.compile_source("""type Box
    value: str
    fn read() -> str
        let scratch = "method local allocation"
        self.value
    end
end

fn main()
    let box = Box(value: "borrowed field")
    print(box.read())
end
""")
        self.assertIn("kol_str_clone((self->value))", code)
        self.assertIn("kol_str_drop(_kol_scratch)", code)



    def test_fallible_or_drops_error_and_evaluates_fallback_only_on_error(self):
        code = self.compile_source("""fn parse_label(value: str) -> str!
    if value.len() == 0
        fail "a long owned parse error that must be released"
    end
    return value
end

fn main()
    let fallback = parse_label("") or "a long fallback string"
    let success = parse_label("a long successful result") or "unused fallback"
    assert_true(fallback == "a long fallback string", "fallback value")
    assert_true(success == "a long successful result", "success value")
end
""")
        self.assertIn("kol_result_drop_error(&_kol_res_", code)
        self.assertIn("if (_kol_res_", code)
        self.assertIn("_kol_or_value_", code)

    def test_comparison_releases_fresh_string_call_results_once(self):
        code = self.compile_source("""fn make_label() -> str
    return "a long string returned only for comparison"
end

fn main()
    assert_true(make_label() == "a long string returned only for comparison", "owned comparison")
end
""")
        self.assertIn("KolStr _kol_compare_left_", code)
        self.assertIn("KolStr _kol_compare_right_", code)
        self.assertIn("kol_str_drop(_kol_compare_left_", code)
        self.assertIn("kol_str_drop(_kol_compare_right_", code)
        self.assertNotIn("kol_str_drop(_kol_fn_make_label()", code)




    def test_owned_string_interpolation_materializes_and_drops_each_value(self):
        code = self.compile_source("""fn make_label() -> str
    return "a long generated interpolation string"
end

fn main()
    let text = "first {make_label()} second {make_label().upper()}"
    print(text)
end
""")
        self.assertIn("KolStr _kol_interp_str_", code)
        self.assertIn("kol_str_cstr(&_kol_interp_str_", code)
        self.assertGreaterEqual(code.count("kol_str_drop(_kol_interp_str_"), 2)
        self.assertIn("KolStr _kol_interp_result_", code)




    def test_pipe_calls_use_the_same_owned_argument_cleanup_as_direct_calls(self):
        code = self.compile_source("""fn wrap_label(value: str) -> str
    return "[" + value + "]"
end

fn main()
    let first = "a long string passed through a pipe"
    let result = first |> wrap_label
    let result2 = "another long piped string" |> wrap_label
    print(result)
    print(result2)
end
""")
        self.assertIn("_kol_fn_wrap_label(&(_kol_first))", code)
        self.assertIn("_kol_borrow_arg_", code)
        self.assertIn("kol_str_drop(_kol_borrow_arg_", code)
        self.assertIn("kol_str_drop(_kol_result2)", code)




    def test_deferred_call_drops_owned_discarded_result(self):
        code = self.compile_source("""fn make_deferred_text() -> str
    return "a long owned value from a deferred call"
end

fn main()
    defer make_deferred_text()
    print("scope cleanup")
end
""")
        self.assertIn("KolStr _kol_defer_result_", code)
        self.assertIn("kol_str_drop(_kol_defer_result_", code)




    def test_map_literals_clone_borrowed_keys_and_drop_owned_maps(self):
        code = self.compile_source("""fn make_map(source: map) -> map
    let copied = source
    return copied
end

fn main()
    let key = "a long borrowed map key"
    let values = {key: 7, "a long duplicate map key": 8, "a long duplicate map key": 9}
    let copied = values
    print(values["a long borrowed map key"])
    let returned = make_map(copied)
    print(returned["a long duplicate map key"])
    let maps: [map] = [returned]
    let nested = maps[0]
    print(nested["a long borrowed map key"])
end
""")
        self.assertIn("kol_str_clone(_kol_key)", code)
        self.assertIn("kol_map_si_clone(&(_kol_values))", code)
        self.assertIn("kol_map_si_drop(&(_kol_values))", code)
        self.assertIn("_kol_clone_elem_KolMap_si", code)
        self.assertIn("_kol_drop_elem_KolMap_si", code)
        self.assertIn("KolMap_si _kol_nested", code)
        self.assertIn("kol_str_drop(_kol_map_key_", code)




    def test_fallible_map_result_transfers_payload_and_drops_errors_on_or(self):
        code = self.compile_source("""fn maybe_map(value: int) -> map!
    if value < 0
        fail "a long owned map creation error"
    end
    return {"created": 42}
end

fn main()
    let good = maybe_map(1) or {"fallback": 0}
    let bad = maybe_map(-1) or {"fallback": 7}
    print(good["created"])
    print(bad["fallback"])
end
""")
        self.assertIn("kol_result_ok_map(_kol_ret_val)", code)
        self.assertIn("kol_result_take_map(_kol_res_", code)
        self.assertIn("kol_result_drop_error(&_kol_res_", code)
        self.assertIn("KolMap_si _kol_good", code)
        self.assertIn("KolMap_si _kol_bad", code)




    def test_optional_string_payload_clones_borrowed_values_and_drops_owned_wrappers(self):
        code = self.compile_source("""fn maybe_label(found: bool) -> str?
    if found
        return "a long optional string payload"
    end
    return none
end

fn main()
    let present = maybe_label(true)
    let extracted = present or "a long borrowed fallback"
    let fallback = maybe_label(false) or "a long direct fallback"
    print(extracted)
    print(fallback)
end
""")
        self.assertIn("kol_str_clone(_kol_opt_1.value)", code)
        self.assertIn("kol_opt_str_drop(&(_kol_present))", code)
        self.assertIn("kol_opt_str_drop(&_kol_opt_", code)
        self.assertIn("KolStr _kol_extracted", code)
        self.assertIn("KolStr _kol_fallback", code)




    def test_optional_string_fields_parameters_and_returns_use_clone_drop_glue(self):
        code = self.compile_source("""type OptionalHolder
    value: str?
end

fn echo_optional(value: str?) -> str?
    return value
end

fn maybe_label(found: bool) -> str?
    if found
        return "a long string stored in an optional field"
    end
    return none
end

fn main()
    let original: str? = maybe_label(true)
    let holder = OptionalHolder(value: original)
    let copied = holder
    let returned = echo_optional(copied.value)
    let output = returned or "a long optional fallback"
    print(output)
end
""")
        self.assertIn("KolOptStr value;", code)
        self.assertIn("kol_opt_str_clone(value.value)", code)
        self.assertIn("kol_opt_str_drop(&(value->value))", code)
        self.assertIn("const KolOptStr * _kol_value_ref", code)
        self.assertIn("kol_opt_str_clone(_kol_value)", code)




    def test_fallible_struct_results_preserve_typed_owned_payloads(self):
        code = self.compile_source("""type Person
    name: str
end

fn make_person(fail_now: bool) -> Person!
    if fail_now
        fail "a long person construction error"
    end
    return Person(name: "a long person name transferred through KolResult")
end

fn main()
    let person = make_person(false) or Person(name: "fallback person")
    print(person.name)
end
""")
        self.assertIn("kol_result_ok_box(&_kol_ret_val, sizeof(_kol_ret_val))", code)
        self.assertIn("kol_result_take_box(_kol_res_", code)
        self.assertIn("Person _kol_or_value_", code)
        self.assertIn("_kol_drop_Person", code)
        self.assertIn("kol_result_drop_error(&_kol_res_", code)




    def test_fallible_calls_cannot_be_silently_ignored(self):
        with self.assertRaisesRegex(KolError, "must be consumed with"):
            self.compile_source("""fn maybe_value() -> int!
    return 7
end

fn main()
    let ignored = maybe_value()
end
""")

    def test_task_functions_reject_unhandled_fallible_return_contracts(self):
        with self.assertRaisesRegex(KolError, "task functions cannot return fallible"):
            self.compile_source("""task fn maybe_value() -> str!
    return "a long task result"
end

fn main()
    let job = spawn maybe_value()
    await job
end
""")




    def test_moved_from_owned_local_read_is_a_compile_time_error(self):
        codegen = Codegen("ownership_test.kol")
        codegen.var_types["value"] = "str"
        codegen.moved_owned_vars.add("value")
        last_read = Ident(name="value")
        codegen.last_use_expr_ids.add(id(last_read))
        with self.assertRaisesRegex(KolError, "use of moved value 'value'"):
            codegen._gen_expr(last_read)

    def test_branch_alternative_last_use_is_allowed_after_other_branch_move(self):
        codegen = Codegen("ownership_test.kol")
        codegen.var_types["value"] = "str"
        codegen.moved_owned_vars.add("value")
        branch_read = Ident(name="value")
        codegen.last_use_expr_ids.add(id(branch_read))
        codegen.branch_alternative_expr_ids.add(id(branch_read))
        codegen.branch_move_entry_stack.append(set())
        self.assertEqual(codegen._gen_expr(branch_read), "_kol_value")




    def test_fallible_result_forwarding_preserves_payload_type_contract(self):
        code = self.compile_source("""fn make_text() -> str!
    return "a long forwarded string result"
end

fn forward_text() -> str!
    return make_text()
end

fn main()
    let text = forward_text() or "fallback"
    print(text)
end
""")
        self.assertIn("return _kol_fn_make_text();", code)
        self.assertIn("kol_result_ok_str(_kol_ret_val)", code)

    def test_fallible_result_forwarding_rejects_mismatched_payload_type(self):
        with self.assertRaisesRegex(KolError, "cannot forward fallible result of type 'str'"):
            self.compile_source("""fn make_text() -> str!
    return "a long forwarded string result"
end

fn wrong_type() -> int!
    return make_text()
end

fn main()
    let ignored = wrong_type() or 0
end
""")



    def test_self_assignment_clones_before_releasing_aliased_destination(self):
        code = self.compile_source("""fn main()
    mut value = "first owned heap value"
    let moved = value
    value = value
    print(moved)
    print(value)
end
""")
        self.assertIn("kol_str_clone(_kol_value)", code)
        self.assertLess(code.index("kol_str_clone(_kol_value)"), code.index("kol_str_drop(_kol_value)"))

    def test_assignment_can_reinitialize_moved_from_destination(self):
        code = self.compile_source("""fn main()
    mut value = "first owned heap value"
    let moved = value
    value = "replacement owned heap value"
    print(moved)
    print(value)
end
""")
        self.assertIn("_kol_value = kol_str_create", code)
        self.assertIn("kol_str_drop(_kol_value)", code)


    def test_arena_taint_from_conditional_allocation_reaches_following_code(self):
        with self.assertRaisesRegex(KolError, "arena-owned pointers cannot be passed to calls"):
            self.compile_source("""fn main()
    arena scratch
        system
            mut buffer: ptr = 0
        end
        if true
            system
                buffer = mem.alloc(32)
            end
        end
        system
            print(buffer)
        end
    end arena scratch
end
""")

    def test_arena_taint_is_cleared_after_safe_reinitialization(self):
        code = self.compile_source("""fn main()
    arena scratch
        system
            mut buffer: ptr = mem.alloc(32)
            buffer = 0
            print(buffer)
        end
    end arena scratch
end
""")
        self.assertIn("kol_arena_init", code)
        self.assertIn("kol_arena_free", code)

    def test_arena_pointer_arithmetic_preserves_region_provenance(self):
        with self.assertRaisesRegex(KolError, "cannot be returned from their arena scope"):
            self.compile_source("""fn leak() -> ptr
    arena scratch
        system
            let buffer = mem.alloc(32)
            let shifted = buffer + 8
        end
        return shifted
    end arena scratch
end

fn main()
    let ignored = leak()
end
""")

    def test_arena_branch_overwrites_clear_taint_only_when_all_paths_do(self):
        code = self.compile_source("""fn main()
    arena scratch
        system
            mut buffer: ptr = mem.alloc(32)
        end
        if true
            system
                buffer = 0
            end
        else
            system
                buffer = 0
            end
        end
        system
            print(buffer)
        end
    end arena scratch
end
""")
        self.assertIn("kol_arena_free", code)

    def test_arena_loop_may_introduce_pointer_taint(self):
        with self.assertRaisesRegex(KolError, "arena-owned pointers cannot be passed to calls"):
            self.compile_source("""fn main()
    arena scratch
        system
            mut buffer: ptr = 0
        end
        while true
            system
                buffer = mem.alloc(32)
                break
            end
        end
        system
            print(buffer)
        end
    end arena scratch
end
""")



    def test_liveness_clones_when_a_later_read_keeps_source_live(self):
        code = self.compile_source("""fn main()
    let value = "original owned value"
    let moved = value
    print(value)
    print(moved)
end
""")
        self.assertIn("kol_str_clone(_kol_value)", code)
        self.assertNotIn("_kol_value = (KolStr){0};", code)

    def test_mutually_exclusive_branch_final_reads_can_both_move(self):
        code = self.compile_source("""fn main()
    let value = "owned value consumed by exactly one branch"
    if true
        let first = value
        print(first)
    else
        let second = value
        print(second)
    end
end
""")
        self.assertEqual(code.count("_kol_value = (KolStr){0};"), 2)
        self.assertNotIn("kol_str_clone(_kol_value)", code)


    def test_string_append_keeps_source_owned_when_another_binding_uses_it(self):
        code = self.compile_source("""fn main()
    mut value = "original owned string"
    let moved = value
    value = value + " appended suffix"
    print(moved)
    print(value)
end
""")
        self.assertIn("kol_str_clone(_kol_value)", code)
        self.assertIn("kol_str_append(&_kol_value", code)
        self.assertNotIn("_kol_value = (KolStr){0};", code)


    def test_future_branch_reads_prevent_an_earlier_move(self):
        code = self.compile_source("""fn main()
    let value = "original owned value"
    let moved = value
    if true
        print(value)
    else
        print(value)
    end
    print(moved)
end
""")
        self.assertIn("kol_str_clone(_kol_value)", code)
        self.assertNotIn("_kol_value = (KolStr){0};", code)


    def test_task_cannot_read_or_write_mutable_global(self):
        with self.assertRaisesRegex(KolError, "task-reachable code cannot access mutable global 'shared_count'"):
            self.compile_source("""mut shared_count = 0

task fn increment()
    shared_count = shared_count + 1
end

fn main()
    let job = spawn increment()
    await job
end
""")

    def test_task_cannot_reach_mutable_global_through_helper_function(self):
        with self.assertRaisesRegex(KolError, "task-reachable code cannot access mutable global 'shared_count'"):
            self.compile_source("""mut shared_count = 0

fn increment_global()
    shared_count = shared_count + 1
end

task fn worker()
    increment_global()
end

fn main()
    let job = spawn worker()
    await job
end
""")

    def test_task_may_use_immutable_global_and_explicit_atomic_handle(self):
        code = self.compile_source("""let label = "shared immutable configuration"
let counter = atomic(0)

task fn increment()
    counter.add(1)
    print(label)
end

fn main()
    let job = spawn increment()
    await job
    print(counter.load())
end
""")
        self.assertIn("kol_atomic_add", code)
        self.assertIn("_kol_label", code)

    def test_task_parameter_can_shadow_mutable_global_name(self):
        code = self.compile_source("""mut counter = 99

task fn echo(counter: int) -> int
    return counter
end

fn main()
    let job = spawn echo(7)
    print(await job)
end
""")
        self.assertIn("_kol_fn_echo", code)



    def test_branch_alternative_does_not_allow_a_binding_moved_before_group_entry(self):
        codegen = Codegen("ownership_test.kol")
        codegen.var_types["value"] = "str"
        codegen.moved_owned_vars.add("value")
        branch_read = Ident(name="value")
        codegen.last_use_expr_ids.add(id(branch_read))
        codegen.branch_alternative_expr_ids.add(id(branch_read))
        codegen.branch_move_entry_stack.append({"value"})
        with self.assertRaisesRegex(KolError, "use of moved value 'value'"):
            codegen._gen_expr(branch_read)


    def test_arena_rejects_pointer_return_from_when_branch(self):
        source = """fn main()
    arena scratch
        system
            let buffer = mem.alloc(32)
        end
        when RELEASE
            return buffer
        else
            print("no escape")
        end
    end arena scratch
end
"""
        ast = Parser(Lexer("ownership_test.kol", source).tokenize(), "ownership_test.kol").parse()
        arena = ast.declarations[0].body[0]
        with self.assertRaisesRegex(KolError, "arena-owned pointers cannot be returned"):
            Codegen("ownership_test.kol")._validate_arena_escapes(arena.body, set())

    def test_arena_rejects_pointer_alias_via_multi_assignment(self):
        source = """fn main()
    arena scratch
        system
            let buffer = mem.alloc(32)
        end
    end arena scratch
end
"""
        ast = Parser(Lexer("ownership_test.kol", source).tokenize(), "ownership_test.kol").parse()
        arena = ast.declarations[0].body[0]
        arena.body.append(MultiAssignStmt(names=["alias"], value=Ident(name="buffer")))
        with self.assertRaisesRegex(KolError, "multi-assignment"):
            Codegen("ownership_test.kol")._validate_arena_escapes(arena.body, set())

    def test_arena_rejects_closure_capture_of_region_pointer(self):
        source = """fn main()
    arena scratch
        system
            let buffer = mem.alloc(32)
        end
    end arena scratch
end
"""
        ast = Parser(Lexer("ownership_test.kol", source).tokenize(), "ownership_test.kol").parse()
        arena = ast.declarations[0].body[0]
        arena.body.append(LambdaExpr(params=["unused"], body=Ident(name="buffer")))
        with self.assertRaisesRegex(KolError, "closures cannot capture arena-owned pointers"):
            Codegen("ownership_test.kol")._validate_arena_escapes(arena.body, set())


    def test_task_cannot_reach_mutable_global_through_method_call(self):
        with self.assertRaisesRegex(KolError, "task-reachable code cannot access mutable global 'shared_count'"):
            self.compile_source("""mut shared_count = 0

type Counter
    fn increment()
        shared_count = shared_count + 1
    end
end

let counter = Counter()

task fn worker()
    counter.increment()
end

fn main()
    let job = spawn worker()
    await job
end
""")

    def test_task_rejects_mutable_global_through_struct_field_read(self):
        with self.assertRaisesRegex(KolError, "task-reachable code cannot access mutable global 'shared_state'"):
            self.compile_source("""type State
    count: int
end

mut shared_state = State(count: 0)

task fn worker()
    print(shared_state.count)
end

fn main()
    let job = spawn worker()
    await job
end
""")

    def test_task_rejects_mutable_global_through_index_read(self):
        with self.assertRaisesRegex(KolError, "task-reachable code cannot access mutable global 'shared_values'"):
            self.compile_source("""mut shared_values: [int] = [1, 2, 3]

task fn worker()
    print(shared_values[0])
end

fn main()
    let job = spawn worker()
    await job
end
""")


    def test_when_branch_cannot_reuse_outer_branch_move_allowance(self):
        codegen = Codegen("ownership_test.kol")
        codegen.var_types["value"] = "str"
        codegen.moved_owned_vars.add("value")
        read = Ident(name="value")
        codegen.last_use_expr_ids.add(id(read))
        codegen.branch_alternative_expr_ids.add(id(read))
        # Simulate an enclosing runtime branch that began before value moved.
        codegen.branch_move_entry_stack.append(set())
        statement = WhenStmt(
            condition=BoolLit(value=True),
            then_branch=[CallExpr(callee=Ident(name="print"), args=[read])],
            else_branch=[],
        )
        with self.assertRaisesRegex(KolError, "use of moved value 'value'"):
            codegen._gen_statement(statement)


    def test_owned_outer_string_is_not_moved_before_shadowing_branches(self):
        code = self.compile_source("""fn main()
    let value = "outer owner remains live after branch"
    let moved = value
    if true
        let value = "then branch local shadow"
        print(value)
    else
        let value = "else branch local shadow"
        print(value)
    end
    print(value)
    print(moved)
end
""")
        self.assertNotIn("_kol_value = (KolStr){0};", code)
        self.assertIn("kol_str_clone(_kol_value)", code)
        self.assertIn("kol_str_drop(_kol_value)", code)


    def test_branch_shadowing_restores_outer_type_and_ownership(self):
        code = self.compile_source("""fn main()
    let value = "outer string ownership must survive shadowing"
    let moved = value
    if true
        let value: int = 42
        print(value)
    else
        let value: int = 99
        print(value)
    end
    print(value)
    print(moved)
end
""")
        self.assertIn("kol_str_clone(_kol_value)", code)
        self.assertNotIn("_kol_value = (KolStr){0};", code)
        self.assertIn("kol_print_str(_kol_value)", code)


    def test_branch_shadow_moves_do_not_suppress_outer_owner_cleanup(self):
        code = self.compile_source("""fn main()
    let value = "outer heap string must still be dropped"
    if true
        let value = "then branch local heap string"
        let consumed = value
        print(consumed)
    else
        let value = "else branch local heap string"
        let consumed = value
        print(consumed)
    end
    print("finished")
end
""")
        self.assertGreaterEqual(code.count("kol_str_drop(_kol_value);"), 3)
        self.assertNotIn("_kol_value = (KolStr){0};", code)


    def test_enum_match_payload_binding_restores_shadowed_outer_type(self):
        code = self.compile_source("""enum Payload
    Value(body: int)
end

fn main()
    let body = "outer string must remain visible"
    let message = Value(body: 37)
    match message
        Value(body) -> print(body)
        _ -> print(0)
    end
    print(body)
end
""")
        self.assertIn("kol_print_int(_kol_body)", code)
        self.assertIn("kol_print_str(_kol_body)", code)


    def test_loop_binding_can_shadow_a_moved_outer_local(self):
        code = self.compile_source("""fn main()
    let value = "outer string moved before loop"
    let saved = value
    for value in [1, 2]
        print(value)
    end
    print(saved)
end
""")
        self.assertIn("_kol_value = (KolStr){0};", code)
        self.assertIn("kol_print_int(_kol_value)", code)
        self.assertIn("kol_str_drop(_kol_saved)", code)



    def test_liveness_clones_source_when_read_occurs_after_store(self):
        code = self.compile_source("""fn main()
    let value = "source remains live for a later read"
    let saved = value
    print(value)
    print(saved)
end
""")
        self.assertIn("kol_str_clone(_kol_value)", code)
        self.assertNotIn("_kol_value = (KolStr){0};", code)

    def test_self_assignment_reads_and_preserves_the_existing_owner(self):
        code = self.compile_source("""fn main()
    mut value = "self assignment must preserve the owner"
    value = value
    print(value)
end
""")
        self.assertIn("kol_str_clone(_kol_value)", code)
        self.assertIn("kol_str_drop(_kol_value)", code)
        self.assertNotIn("_kol_value = (KolStr){0};", code)

    def test_moved_read_in_one_conditional_arm_does_not_poison_other_arm(self):
        code = self.compile_source("""fn main()
    let value = "one owner consumed in either mutually exclusive path"
    if true
        let left = value
        print(left)
    else
        let right = value
        print(right)
    end
end
""")
        self.assertEqual(code.count("_kol_value = (KolStr){0};"), 2)
        self.assertNotIn("kol_str_clone(_kol_value)", code)

    def test_mut_parameter_modifier_is_preserved_in_ast(self):
        source = """fn grow(mut xs: [int])
end

fn inspect(xs: [int])
end
"""
        ast = Parser(Lexer("ownership_test.kol", source).tokenize(), "ownership_test.kol").parse()
        grow, inspect = ast.statements
        self.assertTrue(grow.params[0].is_mut)
        self.assertFalse(inspect.params[0].is_mut)
        self.assertEqual(grow.params[0].name, "xs")

    def test_collection_mutation_requires_mut_binding(self):
        with self.assertRaisesRegex(KolError, "cannot call mutating method 'push\(\)' through immutable binding 'values'") as caught:
            self.compile_source("""fn main()
    let values: [int] = [1]
    values.push(2)
end
""")
        self.assertIn("declare 'values' with 'mut'", caught.exception.hint)

    def test_mut_local_collection_can_be_mutated(self):
        code = self.compile_source("""fn main()
    mut values: [int] = [1]
    values.push(2)
end
""")
        self.assertIn("kol_array_push(&_kol_values", code)

    def test_readonly_collection_parameter_cannot_be_mutated(self):
        with self.assertRaisesRegex(KolError, "immutable binding 'values'"):
            self.compile_source("""fn grow(values: [int])
    values.push(2)
end
fn main()
    mut values: [int] = [1]
    grow(values)
end
""")

    def test_field_and_index_assignment_require_mut_binding(self):
        with self.assertRaisesRegex(KolError, "assign to a field or index through immutable binding 'values'"):
            self.compile_source("""fn main()
    let values: [int] = [1]
    values[0] = 3
end
""")

    def test_check_copies_reports_source_and_strict_mode_rejects(self):
        source = """fn main()
    let original: str = "a long owned source string"
    let copied = original
    print(original)
    print(copied)
end
"""
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "copy_report.kol")
            with open(path, "w", encoding="utf-8") as f:
                f.write(source)
            cli = os.path.join(os.path.dirname(os.path.dirname(__file__)), "kol.py")
            report = subprocess.run(
                [sys.executable, cli, "check", "--copies", path],
                cwd=os.path.dirname(os.path.dirname(__file__)),
                capture_output=True, text=True,
            )
            self.assertEqual(report.returncode, 0, report.stdout + report.stderr)
            self.assertRegex(report.stdout, r"copy_report\.kol:\d+:\d+: implicit clone of 'str'")
            strict = subprocess.run(
                [sys.executable, cli, "check", "--strict-copies", path],
                cwd=os.path.dirname(os.path.dirname(__file__)),
                capture_output=True, text=True,
            )
            self.assertEqual(strict.returncode, 1)
            self.assertIn("--strict-copies rejected", strict.stdout)

    def test_scalar_copy_is_not_reported_as_implicit_clone(self):
        source = """fn main()
    let first = 7
    let second = first
    print(first)
    print(second)
end
"""
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "scalar_copy.kol")
            with open(path, "w", encoding="utf-8") as f:
                f.write(source)
            cli = os.path.join(os.path.dirname(os.path.dirname(__file__)), "kol.py")
            result = subprocess.run(
                [sys.executable, cli, "check", "--strict-copies", path],
                cwd=os.path.dirname(os.path.dirname(__file__)),
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_same_scope_string_shadow_uses_distinct_c_owner_and_drops_old(self):
        code = self.compile_source("""fn main()
    let s: str = "old"
    let s = s + "x"
    print(s)
end
""")
        self.assertIn("KolStr _kol_shadow_str_", code)
        self.assertIn("kol_str_drop(_kol_s);", code)
        self.assertIn("kol_str_drop(_kol_shadow_str_", code)

    def test_all_mutating_collection_methods_require_mut_binding(self):
        # Keep the checker table in sync with the mutating method lowering:
        # each operation must be rejected before codegen can mutate an
        # immutable descriptor, regardless of whether it returns a value.
        operations = ("push(2)", "pop()", "reverse()", "sort()")
        for operation in operations:
            with self.subTest(operation=operation):
                with self.assertRaisesRegex(
                    KolError,
                    "cannot call mutating method .* through immutable binding 'values'",
                ) as caught:
                    self.compile_source(f"""fn main()
    let values: [int] = [1, 2]
    values.{operation}
end
""")
                self.assertIn("declare 'values' with 'mut'", caught.exception.hint)

    def test_all_mutating_collection_methods_accept_mut_binding(self):
        operations = ("push(2)", "pop()", "reverse()", "sort()")
        for operation in operations:
            with self.subTest(operation=operation):
                code = self.compile_source(f"""fn main()
    mut values: [int] = [1, 2]
    values.{operation}
end
""")
                self.assertIn("_kol_values", code)


    def test_mut_parameter_uses_caller_pointer(self):
        code = self.compile_source("""fn grow(mut xs: [int])
    xs.push(2)
end
fn main()
    mut values: [int] = [1]
    grow(values)
end
""")
        self.assertRegex(code, r"kol_array_t\s*\*\s*_kol_xs_ref")
        self.assertIn("#define _kol_xs (*_kol_xs_ref)", code)
        self.assertIn("_kol_fn_grow(&(_kol_values))", code)

    def test_readonly_owned_parameter_is_const_pointer_borrow(self):
        code = self.compile_source("""fn inspect(xs: [str]) -> int
    return xs.len()
end
fn main()
    mut values: [str] = ["a long owned string value"]
    print(inspect(values))
end
""")
        self.assertRegex(code, r"const kol_array_t\s*\*\s*_kol_xs_ref")
        self.assertIn("_kol_fn_inspect(&(_kol_values))", code)

    def test_mut_parameter_requires_mut_caller_binding(self):
        with self.assertRaisesRegex(KolError, "immutable binding 'values'"):
            self.compile_source("""fn grow(mut xs: [int])
    xs.push(2)
end
fn main()
    let values: [int] = [1]
    grow(values)
end
""")

    def test_duplicate_mut_argument_alias_is_rejected(self):
        with self.assertRaisesRegex(KolError, "cannot be passed more than once"):
            self.compile_source("""fn update(mut first: [int], second: [int])
    first.push(2)
end
fn main()
    mut values: [int] = [1]
    update(values, values)
end
""")


    def test_struct_field_assignment_requires_mut_binding(self):
        with self.assertRaisesRegex(
            KolError,
            "assign to a field or index through immutable binding 'record'",
        ) as caught:
            self.compile_source("""type Record
    label: str
end
fn main()
    let record = Record(label: "original owned label")
    record.label = "replacement owned label"
end
""")
        self.assertIn("declare 'record' with 'mut'", caught.exception.hint)

    def test_mut_struct_field_assignment_releases_previous_owned_field(self):
        code = self.compile_source("""type Record
    label: str
end
fn main()
    mut record = Record(label: "original owned label")
    record.label = "replacement owned label"
    print(record.label)
end
""")
        self.assertIn("kol_str_drop", code)
        self.assertIn("replacement owned label", code)

    def test_mut_list_index_assignment_accepts_owned_element_replacement(self):
        code = self.compile_source("""fn main()
    mut values: [str] = ["original owned element"]
    values[0] = "replacement owned element"
    print(values[0])
end
""")
        self.assertIn("kol_array_get", code)
        self.assertIn("replacement owned element", code)


if __name__ == "__main__":
    unittest.main()
