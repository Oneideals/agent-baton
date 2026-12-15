"""Caller-bound first/later stage placement and registration regressions."""
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
import baton_fleet as bf


class StagePlacementTests(unittest.TestCase):
    def setUp(self):
        spaces = mock.patch.object(bf, '_query_herdr_spaces', return_value=[])
        spaces.start()
        self.addCleanup(spaces.stop)
        status = mock.patch.object(bf, '_query_herdr_status', return_value={})
        status.start()
        self.addCleanup(status.stop)

    def test_worker_grid_never_includes_a_coordinator_cell(self):
        for count in range(1, 13):
            with self.subTest(count=count):
                plan = bf._herdr_split_plan(bf._herdr_stage_tree(count), 200, 60)
                self.assertEqual({s.cell for s in plan}, set(range(1, count)))
                for step in plan:
                    self.assertLess(step.anchor, step.cell)
                    self.assertIn(step.place, ('right', 'down'))
        plan = bf._herdr_split_plan(bf._herdr_stage_tree(4), 200, 60)
        self.assertEqual([s[:3] for s in plan], [(1, 0, 'right'), (2, 0, 'down'), (3, 1, 'down')])

    def test_shared_tab_preplans_three_full_height_columns(self):
        plan = bf._herdr_split_plan(bf._herdr_layout_tree(3), 210, 54)
        self.assertEqual([s[:3] for s in plan], [(1, 0, 'right'), (2, 1, 'right')])
        self.assertAlmostEqual(plan[0].fraction * plan[0].extent, 84)
        self.assertAlmostEqual(plan[1].fraction * plan[1].extent, 63)
        self.assertAlmostEqual(plan[1].extent, 126)

    @staticmethod
    def caller_context():
        return {'active': True, 'herdr_bin': 'app', 'space_id': 's',
                'prev_tab': 'foreign', 'caller_tab': 'main', 'caller_pane': 'caller-pane',
                'caller_terminal': 'caller', 'placed': [], 'stage_name': 'phase'}

    def test_first_batch_splits_caller_not_focused_tab_and_keeps_main_name(self):
        backend = bf.HcBackend()
        context = self.caller_context()
        with mock.patch.object(backend, '_herdr_do', return_value=(True, {'ok': True})) as ui, \
             mock.patch.object(backend, '_wait_stage_terminal', return_value=('main', 'worker-pane', 's')), \
             mock.patch.object(backend, '_wait_stage_focus', return_value=True), \
             mock.patch.object(bf, '_herdr_stage_lock'):
            self.assertEqual(backend.arrange_ui(context, [{'terminal': 'worker'}], 'a1'), 1)
        self.assertTrue(context['stage_in_main_tab'])
        self.assertEqual(ui.call_args_list[0].args[1:], ('pane.focus', {'pane': 'caller-pane'}))
        self.assertEqual(ui.call_args_list[1].args[1:], ('terminal.keep', {'terminal': 'worker', 'place': 'right'}))
        self.assertEqual(ui.call_count, 2)  # Never rename the user's main tab.

    def test_main_alone_again_after_all_first_batch_panes_are_closed(self):
        backend = bf.HcBackend()
        main_alone = [{'id': 's', 'tabs': [{'id': 'main', 'terminals': [
            {'terminal': 'caller', 'pane': 'caller-pane'}]}]}]
        for run in ('a2', 'a3'):
            context = self.caller_context()  # Each dispatch has its own context.
            with mock.patch.object(bf, '_query_herdr_spaces', return_value=main_alone), \
                 mock.patch.object(backend, '_herdr_do', return_value=(True, {'ok': True})) as ui, \
                 mock.patch.object(backend, '_wait_stage_terminal', return_value=('main', 'worker-pane', 's')), \
                 mock.patch.object(backend, '_wait_stage_focus', return_value=True), \
                 mock.patch.object(bf, '_herdr_stage_lock'):
                self.assertEqual(backend.arrange_ui(context, [{'terminal': 'worker'}], run), 1)
            self.assertTrue(context['stage_in_main_tab'], run)
            self.assertEqual(ui.call_args_list[1].args[1:], ('terminal.keep', {'terminal': 'worker', 'place': 'right'}))
            self.assertEqual(ui.call_count, 2, run)  # Still never renames the main tab.

    def test_any_remaining_main_pane_opens_a_new_stage_even_if_its_cli_exited(self):
        backend = bf.HcBackend()
        for status in ({'state': 'live'}, {'state': 'exited'}):
            with self.subTest(status=status):
                context = self.caller_context()
                spaces = [{'id': 's', 'tabs': [{'id': 'main', 'terminals': [
                    {'terminal': 'caller', 'pane': 'caller-pane'}, {'terminal': 'old', 'pane': 'old-pane'}]}]}]
                with mock.patch.object(bf, '_query_herdr_spaces', return_value=spaces), \
                     mock.patch.object(backend, '_hc_json', return_value=status), \
                     mock.patch.object(backend, '_herdr_do', return_value=(True, {'ok': True})) as ui, \
                     mock.patch.object(backend, '_wait_stage_terminal', return_value=('new', 'worker-pane', 's')), \
                     mock.patch.object(backend, '_wait_stage_focus', return_value=True), \
                     mock.patch.object(bf, '_herdr_stage_lock'):
                    self.assertEqual(backend.arrange_ui(context, [{'terminal': 'worker'}], 'a2'), 1)
                self.assertFalse(context['stage_in_main_tab'])
                self.assertNotIn('place', ui.call_args_list[1].args[2])

    def test_pane_moved_out_of_main_tab_frees_it_for_the_next_batch(self):
        backend = bf.HcBackend()
        context = self.caller_context()
        spaces = [{'id': 's', 'tabs': [
            {'id': 'main', 'terminals': [{'terminal': 'caller', 'pane': 'caller-pane'}]},
            {'id': 'elsewhere', 'terminals': [{'terminal': 'old', 'pane': 'old-pane'}]}]}]
        with mock.patch.object(bf, '_query_herdr_spaces', return_value=spaces), \
             mock.patch.object(backend, '_herdr_do', return_value=(True, {'ok': True})) as ui, \
             mock.patch.object(backend, '_wait_stage_terminal', return_value=('main', 'worker-pane', 's')), \
             mock.patch.object(backend, '_wait_stage_focus', return_value=True), \
             mock.patch.object(bf, '_herdr_stage_lock'):
            self.assertEqual(backend.arrange_ui(context, [{'terminal': 'worker'}], 'a2'), 1)
        self.assertTrue(context['stage_in_main_tab'])
        self.assertEqual(ui.call_args_list[1].args[2], {'terminal': 'worker', 'place': 'right'})

    def test_first_batch_wrong_tab_cannot_be_accepted_as_a_new_stage(self):
        backend = bf.HcBackend()
        context = self.caller_context()
        with mock.patch.object(backend, '_herdr_do', return_value=(True, {'ok': True})) as ui, \
             mock.patch.object(backend, '_wait_stage_terminal', return_value=('foreign', 'worker-pane', 's')), \
             mock.patch.object(backend, '_wait_stage_focus', return_value=True), \
             mock.patch.object(bf, '_herdr_stage_lock'):
            with self.assertRaisesRegex(RuntimeError, "caller's tab"):
                backend.arrange_ui(context, [{'terminal': 'worker'}], 'a1')
        self.assertEqual(ui.call_count, 2)

    def test_only_explicit_missing_registration_can_retry(self):
        backend = bf.HcBackend()
        with mock.patch.object(backend, '_herdr_do', side_effect=[
            (False, {'error': 'no running terminal "t_new"'}), (True, {'ok': True})
        ]) as call, mock.patch.object(bf.time, 'sleep'):
            self.assertEqual(backend._keep_stage_terminal('app', {'terminal': 't_new'}), (True, {'ok': True}))
            self.assertEqual(call.call_count, 2)

    def test_unknown_ack_is_never_automatically_retried(self):
        backend = bf.HcBackend()
        with mock.patch.object(backend, '_herdr_do', return_value=(False, {'error': 'lost connection'})) as call:
            backend._keep_stage_terminal('app', {'terminal': 't_new'})
            self.assertEqual(call.call_count, 1)

    def test_registration_wait_is_bounded(self):
        backend = bf.HcBackend()
        with mock.patch.object(backend, '_herdr_do', return_value=(False, {'error': 'no running terminal "t_new"'})) as call, mock.patch.object(bf.time, 'sleep'):
            self.assertFalse(backend._keep_stage_terminal('app', {'terminal': 't_new'})[0])
            self.assertEqual(call.call_count, 8)

    def test_lost_ack_but_observed_tab_is_not_resubmitted(self):
        backend = bf.HcBackend()
        context = {'active': True, 'herdr_bin': 'app', 'space_id': 's', 'prev_tab': 'main', 'placed': [], 'stage_name': 'phase'}
        with mock.patch.object(backend, '_herdr_do', side_effect=[(False, {'error': 'lost connection'}), (True, {'ok': True})]) as call, \
             mock.patch.object(backend, '_wait_stage_terminal', return_value=('new', 'pane', 's')), \
             mock.patch.object(bf, '_herdr_stage_lock'):
            self.assertEqual(backend.arrange_ui(context, [{'terminal': 'worker'}], 'a1'), 1)
            self.assertEqual(call.call_args_list[0].args, ('app', 'terminal.keep', {'terminal': 'worker'}))
            self.assertEqual(context['actual_tab_id'], 'new')
            self.assertEqual(call.call_count, 2)

    def test_wrong_tab_is_rejected_without_splitting_existing_panes(self):
        backend = bf.HcBackend()
        context = {'active': True, 'herdr_bin': 'app', 'space_id': 's', 'prev_tab': 'main', 'placed': []}
        with mock.patch.object(backend, '_herdr_do', return_value=(True, {'ok': True})) as call, \
             mock.patch.object(backend, '_wait_stage_terminal', return_value=('main', 'pane', 's')), \
             mock.patch.object(bf, '_herdr_stage_lock'):
            with self.assertRaisesRegex(RuntimeError, 'new tab'):
                backend.arrange_ui(context, [{'terminal': 'worker'}], 'a1')
            self.assertEqual(call.call_count, 1)

    def test_unsettled_focus_cannot_split_a_foreign_tab(self):
        backend = bf.HcBackend()
        context = {'active': True, 'herdr_bin': 'app', 'space_id': 's', 'prev_tab': 'main', 'placed': []}
        with mock.patch.object(backend, '_herdr_do', return_value=(True, {'ok': True})) as call, \
             mock.patch.object(backend, '_wait_stage_terminal', return_value=('new', 'pane', 's')), \
             mock.patch.object(backend, '_wait_stage_focus', return_value=False), \
             mock.patch.object(bf, '_herdr_stage_lock'):
            with self.assertRaisesRegex(RuntimeError, 'focus did not settle'):
                backend.arrange_ui(context, [{'terminal': 'first'}, {'terminal': 'second'}], 'a1')
            keeps = [c for c in call.call_args_list if c.args[1] == 'terminal.keep']
            self.assertEqual(len(keeps), 1)
            self.assertNotIn('place', keeps[0].args[2])
