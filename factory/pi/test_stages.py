#!/usr/bin/env python3
"""Shape tests of the Stages mixin (S.Stages) in stages.py: the early stages (gpu, pickup, research, implement,
local-verify) as methods st_gpu, st_pickup, st_research, st_implement, st_local_verify plus the private helpers
_gpu_intake_check, _gpu_wip_check, _gpu_free_check and the research_prompt, and the dispatcher shape: STAGES a
dict whose early-stage values map to those handler names, TERMINAL_STAGES == ('done', 'blocked', 'dry-run-done'),
UnknownStage an Exception subclass, and stage_handler(d, stage) resolving to the bound Driver method (raising
UnknownStage naming the stage for an unknown one). No network, no Pi.
Run: python3 -m unittest factory/pi/test_stages.py"""
import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import item_loop as L
import stages as S

EARLY_STAGES = {"gpu": "st_gpu", "pickup": "st_pickup", "research": "st_research", "implement": "st_implement",
                "local-verify": "st_local_verify"}

class StagesMixinShape(unittest.TestCase):   # the Stages mixin carries the early stage methods and their private helpers
    def test_stages_is_a_class_with_the_early_stage_methods(self):
        self.assertTrue(hasattr(S, "Stages"))
        for name in ("st_gpu", "st_pickup", "st_research", "st_implement", "st_local_verify"):
            self.assertTrue(callable(getattr(S.Stages, name)), name)

    def test_stages_has_the_private_helpers_and_research_prompt(self):
        for name in ("_gpu_intake_check", "_gpu_wip_check", "_gpu_free_check", "research_prompt"):
            self.assertTrue(callable(getattr(S.Stages, name)), name)

class DispatcherShape(unittest.TestCase):   # STAGES / TERMINAL_STAGES / UnknownStage / stage_handler live in stages.py
    def test_stages_is_a_dict_whose_early_stages_map_to_the_handler_names(self):
        self.assertIsInstance(S.STAGES, dict)
        for stage, handler in EARLY_STAGES.items():
            self.assertEqual(S.STAGES[stage], handler)

    def test_terminal_stages(self):
        self.assertEqual(S.TERMINAL_STAGES, ("done", "blocked", "dry-run-done"))

    def test_unknown_stage_is_an_exception_subclass(self):
        self.assertTrue(issubclass(S.UnknownStage, Exception))

    def test_stage_handler_resolves_to_the_bound_driver_method(self):
        d = object.__new__(L.Driver)   # no construction; stage_handler only needs an instance to bind on
        for stage in EARLY_STAGES:
            # bound methods compare equal when wrapping the same underlying function and instance
            self.assertEqual(S.stage_handler(d, stage), getattr(d, EARLY_STAGES[stage]))

    def test_stage_handler_raises_unknown_stage_naming_the_stage(self):
        d = object.__new__(L.Driver)
        with self.assertRaises(S.UnknownStage) as ctx:
            S.stage_handler(d, "no-such-stage")
        self.assertIn("no-such-stage", str(ctx.exception))

    def test_item_loop_reexports_the_dispatcher(self):   # item_loop.py re-exports so L.* imports keep working
        self.assertIs(L.STAGES, S.STAGES)
        self.assertIs(L.TERMINAL_STAGES, S.TERMINAL_STAGES)
        self.assertIs(L.UnknownStage, S.UnknownStage)
        self.assertIs(L.stage_handler, S.stage_handler)
