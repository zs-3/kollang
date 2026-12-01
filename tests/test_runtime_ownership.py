#!/usr/bin/env python3
"""Executable tests for Kol's signed shared-object and weak-reference runtime."""
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNTIME = os.path.join(ROOT, "runtime")

C_SOURCE = r"""
#define KOL_USE_CONCURRENCY 1
#include <assert.h>
#include <pthread.h>
#include <stdint.h>
#include <stdlib.h>
#include "kol_runtime.h"

typedef struct TestObject {
    KolObj obj;
    int marker;
} TestObject;

static int destroyed = 0;
static int channel_drop_calls = 0;

static void destroy_test_object(KolObj *base) {
    TestObject *object = (TestObject *)base;
    object->marker = 0;
    __atomic_add_fetch(&destroyed, 1, __ATOMIC_RELAXED);
    /* The runtime owns the allocation until all weak handles are gone. */
}

static TestObject *new_test_object(void) {
    TestObject *object = (TestObject *)calloc(1, sizeof(TestObject));
    assert(object != NULL);
    object->marker = 42;
    kol_obj_init(&object->obj, 1, destroy_test_object);
    return object;
}

static void drop_test_object_pointer(void *value) {
    TestObject *object = *(TestObject **)value;
    __atomic_add_fetch(&channel_drop_calls, 1, __ATOMIC_RELAXED);
    kol_obj_release(object);
}

typedef struct FutureArgs {
    TestObject *value;
} FutureArgs;

static int future_task_finished = 0;
static int future_result_dropped = 0;

static void run_owned_future(void *raw, void *result) {
    FutureArgs *args = (FutureArgs *)raw;
    TestObject *produced = new_test_object();
    *(TestObject **)result = produced;
    kol_obj_release(args->value); /* task wrapper releases its moved argument */
    args->value = NULL;
    __atomic_store_n(&future_task_finished, 1, __ATOMIC_RELEASE);
}

static void drop_owned_future_result(void *result) {
    TestObject *value = *(TestObject **)result;
    kol_obj_release(value);
    __atomic_add_fetch(&future_result_dropped, 1, __ATOMIC_RELEASE);
}

typedef struct WorkerArgs {
    TestObject *strong_owner;
    KolWeak weak_owner;
} WorkerArgs;

static void *exercise_retain_and_upgrade(void *raw) {
    WorkerArgs *args = (WorkerArgs *)raw;
    for (int i = 0; i < 20000; ++i) {
        kol_obj_retain(args->strong_owner);
        kol_obj_release(args->strong_owner);

        void *promoted = kol_weak_upgrade(args->weak_owner);
        assert(promoted == args->strong_owner);
        kol_obj_release(promoted);
    }
    kol_weak_drop(&args->weak_owner);
    return NULL;
}

typedef struct WeakRaceArgs {
    KolWeak weak_owner;
} WeakRaceArgs;

static int weak_race_ready = 0;
static int weak_race_start = 0;
static int weak_race_successes = 0;

static void *race_final_release_with_upgrade(void *raw) {
    WeakRaceArgs *args = (WeakRaceArgs *)raw;
    __atomic_add_fetch(&weak_race_ready, 1, __ATOMIC_RELEASE);
    while (!__atomic_load_n(&weak_race_start, __ATOMIC_ACQUIRE)) sched_yield();

    for (;;) {
        void *promoted = kol_weak_upgrade(args->weak_owner);
        if (!promoted) break;
        __atomic_add_fetch(&weak_race_successes, 1, __ATOMIC_RELAXED);
        kol_obj_release(promoted);
    }
    kol_weak_drop(&args->weak_owner);
    return NULL;
}

int main(void) {
    /* Arena allocations are thread-local, nested and region-reclaimed. */
    kol_mt = 0;

    /* Result constructors initialize inactive owned storage. Fallback
       consumption releases the error message exactly once. */
    KolResult ok_result = kol_result_ok_int(7);
    assert(ok_result.ok);
    assert(!ok_result.err_msg.is_heap);
    typedef struct BoxedText {
        KolStr text;
        int marker;
    } BoxedText;
    BoxedText boxed_source = {
        kol_str_create("a long string inside a generic fallible result"), 42
    };
    KolResult boxed_result = kol_result_ok_box(&boxed_source, sizeof(boxed_source));
    BoxedText boxed_value = {0};
    kol_result_take_box(boxed_result, &boxed_value, sizeof(boxed_value));
    assert(boxed_value.marker == 42);
    assert(strcmp(kol_str_cstr(&boxed_value.text),
                  "a long string inside a generic fallible result") == 0);
    kol_str_drop(boxed_value.text);

    KolResult error_result = kol_result_err(
        kol_str_create("a long result error owned by the result wrapper")
    );
    assert(!error_result.ok);
    assert(error_result.err_msg.is_heap);
    kol_result_drop_error(&error_result);
    assert(!error_result.err_msg.is_heap);

    /* String-key maps own incoming keys, deep-clone their keys, and
       release every key/node/bucket on drop. Duplicate insertion consumes
       and drops the incoming duplicate key. */
    KolMap_si owned_map = kol_map_si_create(4);
    kol_map_si_set(&owned_map,
        kol_str_create("a long map key with heap storage"), 7);
    kol_map_si_set(&owned_map,
        kol_str_create("a long map key with heap storage"), 9);
    KolMap_si copied_map = kol_map_si_clone(&owned_map);
    KolMap_si result_map = kol_map_si_create(2);
    kol_map_si_set(&result_map, kol_str_create("owned map result key"), 42);
    KolResult boxed_map_result = kol_result_ok_map(result_map);
    assert(boxed_map_result.ok && boxed_map_result.val_ptr != NULL);
    KolMap_si taken_result_map = kol_result_take_map(boxed_map_result);
    KolStr result_lookup = kol_str_create("owned map result key");
    assert(kol_map_si_get(&taken_result_map, result_lookup) == 42);
    kol_str_drop(result_lookup);
    kol_map_si_drop(&taken_result_map);
    KolStr map_lookup = kol_str_create("a long map key with heap storage");
    assert(kol_map_si_get(&owned_map, map_lookup) == 9);
    assert(kol_map_si_get(&copied_map, map_lookup) == 9);
    kol_str_drop(map_lookup);
    kol_map_si_drop(&owned_map);
    map_lookup = kol_str_create("a long map key with heap storage");
    assert(kol_map_si_get(&copied_map, map_lookup) == 9);
    kol_str_drop(map_lookup);
    kol_map_si_drop(&copied_map);
    kol_map_si_drop(&copied_map); /* zero-state drop is safe */

    KolArena outer_arena;
    kol_arena_init(&outer_arena, 64);
    void *outer_mem = kol_mem_alloc(24);
    assert(kol_arena_contains(&outer_arena, outer_mem));
    assert(((uintptr_t)outer_mem % _Alignof(max_align_t)) == 0);
    void *zero_size_mem = kol_mem_alloc(0);
    assert(zero_size_mem != NULL);
    assert(((uintptr_t)zero_size_mem % _Alignof(max_align_t)) == 0);
    KolArena inner_arena;
    kol_arena_init(&inner_arena, 64);
    void *inner_mem = kol_mem_alloc(24);
    assert(kol_arena_contains(&inner_arena, inner_mem));
    kol_mem_free(inner_mem); /* region memory is not individually freed */
    kol_arena_free(&inner_arena);
    assert(kol_current_arena == &outer_arena);
    kol_mem_free(outer_mem);
    kol_arena_free(&outer_arena);
    assert(kol_current_arena == NULL);
    void *heap_mem = kol_mem_alloc(24);
    assert(heap_mem != NULL);
    kol_mem_free(heap_mem);

    /* Exercise the owner-thread non-atomic fast path first. */
    TestObject *local = new_test_object();
    KolWeak local_weak = kol_obj_weak(local);
    kol_obj_release(local);
    assert(__atomic_load_n(&destroyed, __ATOMIC_RELAXED) == 1);
    assert(kol_weak_upgrade(local_weak) == NULL);
    kol_weak_drop(&local_weak);
    assert(local_weak.ptr == NULL);

    /* The threaded path must coordinate retain, weak-upgrade and final drop. */
    kol_mt = 1;
    TestObject *shared = new_test_object();
    KolWeak shared_weak = kol_obj_weak(shared);
    enum { THREADS = 6 };
    pthread_t threads[THREADS];
    WorkerArgs args[THREADS];
    for (int i = 0; i < THREADS; ++i) {
        args[i].strong_owner = shared;
        args[i].weak_owner = kol_weak_clone(shared_weak);
        assert(pthread_create(&threads[i], NULL, exercise_retain_and_upgrade, &args[i]) == 0);
    }
    for (int i = 0; i < THREADS; ++i) assert(pthread_join(threads[i], NULL) == 0);
    assert(shared->obj.refs == 1);
    kol_obj_release(shared);
    assert(__atomic_load_n(&destroyed, __ATOMIC_RELAXED) == 2);
    assert(kol_weak_upgrade(shared_weak) == NULL);
    kol_weak_drop(&shared_weak);
    assert(shared_weak.ptr == NULL);

    /* Race the final strong release against repeated weak upgrades. Each worker
       owns a weak handle, so the control block remains valid after destruction. */
    TestObject *racing = new_test_object();
    KolWeak race_root = kol_obj_weak(racing);
    WeakRaceArgs weak_args[THREADS];
    for (int i = 0; i < THREADS; ++i) {
        weak_args[i].weak_owner = kol_weak_clone(race_root);
        assert(pthread_create(&threads[i], NULL, race_final_release_with_upgrade, &weak_args[i]) == 0);
    }
    while (__atomic_load_n(&weak_race_ready, __ATOMIC_ACQUIRE) != THREADS) sched_yield();
    __atomic_store_n(&weak_race_start, 1, __ATOMIC_RELEASE);
    while (__atomic_load_n(&weak_race_successes, __ATOMIC_RELAXED) < 1000) sched_yield();
    kol_obj_release(racing);
    for (int i = 0; i < THREADS; ++i) assert(pthread_join(threads[i], NULL) == 0);
    assert(__atomic_load_n(&destroyed, __ATOMIC_RELAXED) == 3);
    assert(kol_weak_upgrade(race_root) == NULL);
    kol_weak_drop(&race_root);

    /* A frozen object is intentionally immortal and its count never changes. */
    TestObject *frozen = new_test_object();
    KolWeak frozen_weak = kol_obj_weak(frozen);
    assert(kol_obj_freeze(frozen));
    assert(kol_obj_is_frozen(frozen));
    assert(frozen->obj.refs < 0);
    assert(kol_frozen_objects == &frozen->obj);
    kol_obj_retain(frozen);
    kol_obj_release(frozen);
    assert(frozen->obj.refs == -1);
    assert(kol_weak_upgrade(frozen_weak) == frozen);
    kol_weak_drop(&frozen_weak);
    /* The process registry intentionally roots frozen objects for life. */

    /* Typed channel buffers drop queued owning handles, but receive transfers
       the buffered owner to the receiver without an extra retain/release. */
    KolChannel *queued_channel = kol_channel_create_with_drop(
        sizeof(TestObject *), 1, KOL_ELEM_PLAIN, drop_test_object_pointer
    );
    TestObject *queued = new_test_object();
    assert(queued_channel->obj.refs == 1);
    assert(queued_channel->elem_drop == drop_test_object_pointer);
    kol_channel_send(queued_channel, &queued);
    assert(queued_channel->len == 1);
    queued = NULL; /* ownership moved into the channel */
    kol_obj_release(queued_channel);
    if (__atomic_load_n(&channel_drop_calls, __ATOMIC_RELAXED) != 1 ||
        __atomic_load_n(&destroyed, __ATOMIC_RELAXED) != 4) {
        fprintf(stderr, "channel cleanup diagnostic: drops=%d destroyed=%d\\n",
                channel_drop_calls, destroyed);
    }
    assert(__atomic_load_n(&channel_drop_calls, __ATOMIC_RELAXED) == 1);
    assert(__atomic_load_n(&destroyed, __ATOMIC_RELAXED) == 4);

    KolChannel *received_channel = kol_channel_create_with_drop(
        sizeof(TestObject *), 1, KOL_ELEM_PLAIN, drop_test_object_pointer
    );
    TestObject *sent = new_test_object();
    kol_channel_send(received_channel, &sent);
    sent = NULL;
    TestObject *received = NULL;
    assert(kol_channel_recv(received_channel, &received) == 1);
    kol_obj_release(received_channel); /* queue is empty: receiver owns value */
    assert(__atomic_load_n(&destroyed, __ATOMIC_RELAXED) == 4);
    kol_obj_release(received);
    assert(__atomic_load_n(&destroyed, __ATOMIC_RELAXED) == 5);

    assert(__atomic_load_n(&destroyed, __ATOMIC_RELAXED) == 5);

    /* Dropping the caller's future handle must not cancel queued work: the run
       queue owns the second strong reference, and the result destructor runs
       once after completion even though the result is never awaited. */
    TestObject *future_arg = new_test_object();
    KolFuture *unawaited = kol_future_new(
        run_owned_future, sizeof(FutureArgs), sizeof(TestObject *),
        drop_owned_future_result
    );
    ((FutureArgs *)unawaited->args)->value = future_arg;
    kol_future_submit(unawaited);
    kol_obj_release(unawaited);
    for (int i = 0; i < 10000000 &&
         !__atomic_load_n(&future_result_dropped, __ATOMIC_ACQUIRE); ++i)
        sched_yield();
    assert(__atomic_load_n(&future_task_finished, __ATOMIC_ACQUIRE) == 1);
    assert(__atomic_load_n(&future_result_dropped, __ATOMIC_ACQUIRE) == 1);
    assert(__atomic_load_n(&destroyed, __ATOMIC_RELAXED) == 7);

    return 0;
}
"""


class SharedObjectRuntimeTests(unittest.TestCase):
    def test_signed_counts_weak_upgrade_and_freeze(self):
        compiler = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
        if not compiler:
            self.skipTest("no C compiler available")
        with tempfile.TemporaryDirectory() as temp:
            source = os.path.join(temp, "weak_runtime_test.c")
            binary = os.path.join(temp, "weak_runtime_test")
            with open(source, "w", encoding="utf-8") as handle:
                handle.write(C_SOURCE)
            built = subprocess.run(
                [compiler, "-std=gnu11", "-O1", "-g", "-pthread",
                 "-fsanitize=address,undefined", "-fno-omit-frame-pointer",
                 "-I", RUNTIME, source, "-o", binary],
                capture_output=True, text=True,
            )
            self.assertEqual(built.returncode, 0, built.stderr)
            env = os.environ.copy()
            env["ASAN_OPTIONS"] = "detect_leaks=1:halt_on_error=1"
            env["UBSAN_OPTIONS"] = "halt_on_error=1:print_stacktrace=1"
            result = subprocess.run([binary], capture_output=True, text=True, timeout=30, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)


    def test_threaded_ownership_runtime_under_tsan(self):
        compiler = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
        if not compiler:
            self.skipTest("no C compiler available")
        with tempfile.TemporaryDirectory() as temp:
            source = os.path.join(temp, "weak_runtime_tsan.c")
            binary = os.path.join(temp, "weak_runtime_tsan")
            with open(source, "w", encoding="utf-8") as handle:
                handle.write(C_SOURCE)
            built = subprocess.run(
                [compiler, "-std=gnu11", "-O1", "-g", "-pthread",
                 "-fsanitize=thread", "-fno-omit-frame-pointer",
                 "-I", RUNTIME, source, "-o", binary],
                capture_output=True, text=True,
            )
            self.assertEqual(built.returncode, 0, built.stderr)
            env = os.environ.copy()
            env["TSAN_OPTIONS"] = "halt_on_error=1:exitcode=87"
            result = subprocess.run(
                [binary], capture_output=True, text=True, timeout=45, env=env
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("ThreadSanitizer: data race", result.stderr)


if __name__ == "__main__":
    unittest.main()
