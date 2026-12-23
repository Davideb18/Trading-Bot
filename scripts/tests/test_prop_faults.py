"""P0.4 fault, cancellation and worker isolation tests; no exchange/network access."""

import json
import logging
import socket
import sys
import tempfile
import threading
import time
import unittest
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

from freqtrade.fault_recovery import cancel_fault_entries
from freqtrade.order_journal import JournalBlocked, OrderJournal
from freqtrade.order_recovery import pending_recovery
from freqtrade.prop_controls import control_status, read_control, request_control, sync_prop_controls
from freqtrade.prop_profile import profile_from_config
from prop_http import DeadlineClient
from prop_risk_guard import RiskGuard, finite_number, market_crash, reconciled_state
import test_order_recovery as recovery_support
from test_order_recovery import Trade, Order, load_methods, snapshot, RPCException
from test_prop_profile import configured_account, baseline


class FaultTests(unittest.TestCase):
    def setUp(self):
        self.recovery = recovery_support.RecoveryTests()
        self.recovery.setUp()
        self.addCleanup(self.recovery.doCleanups)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = datetime.now(UTC)
        self.config = configured_account()
        self.config["user_data_dir"] = self.tmp.name
        self.profile = profile_from_config(self.config)
        self.path = Path(self.tmp.name) / "risk_manager_prop_state.json"
        self.install()
        self.api = Mock()
        self.api.get_prop_profile.return_value = self.profile
        self.api.get_equity.return_value = 5000
        self.api.get_open_trades.return_value = []
        self.api.stop_buying.return_value = True
        self.api.force_exit.return_value = True
        self.api.get_prop_control.return_value = dict(verified=True, flat=True, pending_entries=False, ack=None)
        self.guard = RiskGuard(self.api, self.path, profile=self.profile)
        self.identity = {k: self.profile[k] for k in ("account_id", "challenge_id", "phase_id", "profile_id")}
        self.journal = OrderJournal(Path(self.tmp.name) / "order_journal", self.identity)
        self.addCleanup(lambda: self.journal.close())
        from snapshot_fixtures import timed_snapshot
        self.empty = timed_snapshot(dict(complete=True, open_orders=[], orders={}, fills={}, positions=[]))
        self.journal.reconcile(self.empty, {}, {})
        self.bot = self.recovery.bot
        self.bot.config, self.bot.order_journal = self.config, self.journal
        self.bot.has_unresolved_orders.__func__.__globals__["sync_prop_controls"] = sync_prop_controls
        self.proxy = patch.object(Trade, "get_trades_proxy", lambda: list(Trade.rows.values()), create=True)
        self.proxy.start()
        self.addCleanup(self.proxy.stop)

    def install(self, **updates):
        state = reconciled_state(self.profile, baseline(self.profile, now=self.now), self.now, halted=False)
        state.update(data_fault=False, wake_up_lock=False, data_valid=True)
        state.update(updates)
        self.path.write_text(json.dumps(state))

    def fault(self):
        self.install(data_fault=True, fault_revision=1)
        self.assertTrue(sync_prop_controls(self.bot))

    def snap(self, o, status="open", filled=0):
        return {**snapshot(o, status, filled), "reduceOnly": False}

    def test_equity_unavailable_and_return_does_not_clear_fault(self):
        self.api.get_equity.return_value = None
        self.guard._check_drawdown(self.now)
        self.api.get_equity.return_value = 5000
        self.guard._check_drawdown(self.now)
        self.assertTrue(self.guard.state["data_fault"])
        self.assertTrue(self.guard.state["data_valid"])
        self.api.start_trading.assert_not_called()
        restored = RiskGuard(self.api, self.path, profile=self.profile)
        self.assertTrue(restored.state["data_fault"])

    def test_core_stale_heartbeat_latches_across_restart(self):
        self.install(last_updated=(self.now - timedelta(seconds=16)).isoformat())
        self.assertTrue(sync_prop_controls(self.bot))
        self.install()
        self.journal.close()
        self.journal = OrderJournal(Path(self.tmp.name) / "order_journal", self.identity)
        self.bot.order_journal = self.journal
        self.assertTrue(sync_prop_controls(self.bot))
        self.assertTrue(read_control(self.journal)["data_fault"])

    def test_worker_fault_survives_before_supervisor_file_write(self):
        original = self.path.read_text()
        self.guard.request_data_fault("Worker disconnected")
        self.assertEqual(self.path.read_text(), original)
        self.journal.close()
        self.journal = OrderJournal(Path(self.tmp.name) / "order_journal", self.identity)
        self.bot.order_journal = self.journal
        self.assertTrue(sync_prop_controls(self.bot))
        self.assertEqual(self.journal.db.execute("SELECT acknowledged FROM fault_events").fetchone()[0], 0)

    def test_fault_during_equity_request_cannot_be_overwritten(self):
        def interrupted():
            self.guard.request_data_fault("Concurrent macro fault")
            return 5000
        self.api.get_equity.side_effect = interrupted
        self.guard._check_drawdown(self.now)
        self.assertTrue(self.guard.state["data_fault"])
        self.assertFalse(self.guard.state["data_valid"])

    def test_authenticated_ack_requires_both_supervisor_and_core(self):
        self.api.get_prop_control.side_effect = lambda: control_status(self.bot, Trade, Order)
        self.api.get_equity.return_value = None
        self.guard._check_drawdown(self.now)
        sync_prop_controls(self.bot)
        self.api.get_equity.return_value = 5000
        self.guard._check_drawdown(self.now)
        result = request_control(self.bot, Trade, Order, "acknowledge", "Operator verified account")
        self.assertTrue(sync_prop_controls(self.bot))
        self.guard._check_drawdown(self.now)
        self.assertFalse(self.guard.state["data_fault"])
        self.assertEqual(self.guard.state["acknowledged_control"], result["ack"]["id"])
        control_status(self.bot, Trade, Order)
        self.assertFalse(sync_prop_controls(self.bot))
        self.api.start_trading.assert_not_called()
        self.assertGreater(self.journal.db.execute("SELECT count(*) FROM control_audit").fetchone()[0], 0)

    def test_new_fault_invalidates_pending_ack(self):
        self.api.get_prop_control.side_effect = lambda: control_status(self.bot, Trade, Order)
        self.fault()
        request_control(self.bot, Trade, Order, "acknowledge", "Reviewed")
        self.guard.request_data_fault("New connection loss")
        self.guard.request_data_fault("New connection loss after review")
        self.guard._check_drawdown(self.now)
        self.assertTrue(self.guard.state["data_fault"])
        self.assertIsNone(read_control(self.journal)["ack"])

    def test_ack_does_not_clear_before_fresh_core_reverification(self):
        self.api.get_prop_control.side_effect = lambda: control_status(self.bot, Trade, Order)
        self.guard.request_data_fault("Fault")
        self.guard._check_drawdown(self.now)
        request_control(self.bot, Trade, Order, "acknowledge", "Reviewed")
        self.guard._check_drawdown(self.now)
        self.assertFalse(self.guard.state["data_fault"])
        self.journal.ready = False  # A new unresolved operation invalidates the proof.
        control_status(self.bot, Trade, Order)
        self.assertTrue(read_control(self.journal)["data_fault"])
        self.journal.reconcile(self.empty, {}, {})
        control_status(self.bot, Trade, Order)
        self.assertFalse(read_control(self.journal)["data_fault"])

    def test_expired_ack_cannot_unlock(self):
        self.fault()
        request_control(self.bot, Trade, Order, "acknowledge", "Reviewed")
        state = read_control(self.journal)
        state["ack"]["created_ms"] -= 61000
        with self.journal.db:
            self.journal.db.execute("UPDATE control SET value=?", (json.dumps(state),))
        self.install(acknowledged_control=state["ack"]["id"])
        control_status(self.bot, Trade, Order)
        self.assertTrue(read_control(self.journal)["data_fault"])

    def test_ack_refused_with_unresolved_reconciliation_or_risk_halt(self):
        self.fault()
        self.journal.ready = False
        with self.assertRaises(JournalBlocked):
            request_control(self.bot, Trade, Order, "acknowledge", "Reviewed")
        self.journal.reconcile(self.empty, {}, {})
        self.install(nuclear_triggered=True)
        with self.assertRaises(JournalBlocked):
            request_control(self.bot, Trade, Order, "acknowledge", "Reviewed")
        self.assertTrue(read_control(self.journal)["risk_halt"])

    def test_start_cannot_bypass_persistent_fault_even_if_already_running(self):
        from freqtrade.enums import State
        Rpc = load_methods("freqtrade/rpc/rpc.py", "RPC", {"_rpc_start"},
                           dict(State=State, RPCException=RPCException))
        rpc = Rpc()
        rpc._freqtrade = self.bot
        self.bot.state = State.RUNNING
        self.fault()
        with self.assertRaises(RPCException):
            rpc._rpc_start()

    def test_manual_lock_survives_macro_recovery(self):
        request_control(self.bot, Trade, Order, "lock", "Maintenance")
        self.api.get_prop_control.side_effect = lambda: control_status(self.bot, Trade, Order)
        self.guard.request_macro_pause(True)
        self.guard._check_drawdown(self.now)
        self.guard.request_macro_pause(False)
        self.guard._check_drawdown(self.now)
        self.api.start_trading.assert_not_called()
        self.assertTrue(read_control(self.journal)["manual_lock"])

    def test_macro_only_pause_can_resume(self):
        self.api.get_prop_control.side_effect = lambda: control_status(self.bot, Trade, Order)
        self.guard.request_macro_pause(True)
        self.guard._check_drawdown(self.now)
        self.assertTrue(read_control(self.journal)["macro_paused"])
        self.guard.request_macro_pause(False)
        self.guard._check_drawdown(self.now)
        self.api.start_trading.assert_called_once()

    def test_macro_cannot_resume_risk_halt_and_local_flat_is_insufficient(self):
        self.guard.request_macro_pause(True)
        self.guard._check_drawdown(self.now)
        self.api.get_prop_control.return_value = dict(verified=True, flat=False, pending_entries=False)
        self.guard.trigger_nuclear_option("Drawdown")
        self.guard.request_macro_pause(False)
        self.guard._check_drawdown(self.now)
        self.assertFalse(self.guard.state["liquidation_confirmed"])
        self.api.start_trading.assert_not_called()

    def test_limit_entry_cancelled_with_terminal_lookup(self):
        self.fault()
        trade, o = self.recovery.trade_order(base=0)
        self.bot.exchange.fetch_order.side_effect = [self.snap(o), self.snap(o, "canceled")]
        cancel_fault_entries(self.bot, Trade)
        self.bot.exchange.cancel_order.assert_called_once_with(o.order_id, trade.pair)
        self.assertEqual(self.journal.db.execute("SELECT state FROM cancellations").fetchone()[0], "confirmed")
        # Terminal cancellation alone does not establish account-wide absence of exposure.
        self.assertIn(trade.id, Trade.rows)
        self.bot.exchange.fetch_journal_snapshot.return_value = self.empty
        self.bot.manage_open_orders()
        self.assertNotIn(trade.id, Trade.rows)
        self.assertTrue(sync_prop_controls(self.bot))

    def test_fill_during_cancel_is_accounted(self):
        self.fault()
        trade, o = self.recovery.trade_order()
        self.bot.exchange.fetch_order.side_effect = [self.snap(o), self.snap(o, "canceled", 1)]
        cancel_fault_entries(self.bot, Trade)
        self.assertEqual(trade.amount, 11)
        self.assertEqual(o.filled, 1)
        self.assertEqual(pending_recovery(trade), [])

    def test_full_fill_during_cancel_is_accounted(self):
        self.fault()
        trade, o = self.recovery.trade_order()
        self.bot.exchange.fetch_order.side_effect = [self.snap(o), self.snap(o, "closed", 2)]
        cancel_fault_entries(self.bot, Trade)
        self.assertEqual(trade.amount, 12)

    def test_cancel_timeout_can_be_confirmed_only_by_terminal_read(self):
        from freqtrade.exceptions import ExchangeError
        self.fault()
        trade, o = self.recovery.trade_order()
        self.bot.exchange.cancel_order.side_effect = ExchangeError("Response lost")
        self.bot.exchange.fetch_order.side_effect = [self.snap(o), self.snap(o, "canceled")]
        cancel_fault_entries(self.bot, Trade)
        self.assertEqual(pending_recovery(trade), [])
        self.assertFalse(o.ft_is_open)

    def test_cancel_timeout_and_inconclusive_read_remain_persistent(self):
        from freqtrade.exceptions import ExchangeError
        self.fault()
        trade, o = self.recovery.trade_order()
        self.bot.exchange.cancel_order.side_effect = ExchangeError("timeout")
        self.bot.exchange.fetch_order.side_effect = [self.snap(o), {}]
        cancel_fault_entries(self.bot, Trade)
        self.assertIn(o.order_id, pending_recovery(trade))
        self.assertTrue(o.ft_is_open)
        self.journal.close()
        self.journal = OrderJournal(Path(self.tmp.name) / "order_journal", self.identity)
        self.assertEqual(self.journal.db.execute("SELECT state FROM cancellations").fetchone()[0], "uncertain")
        self.bot.exchange.create_order.assert_not_called()

    def test_open_after_cancel_is_not_success(self):
        self.fault()
        trade, o = self.recovery.trade_order()
        self.bot.exchange.fetch_order.return_value = self.snap(o)
        cancel_fault_entries(self.bot, Trade)
        self.assertIn(o.order_id, pending_recovery(trade))
        self.assertEqual(self.journal.db.execute("SELECT state FROM cancellations").fetchone()[0], "uncertain")

    def test_reduce_only_order_is_not_cancelled(self):
        self.fault()
        trade, o = self.recovery.trade_order(side="sell")
        cancel_fault_entries(self.bot, Trade)
        self.bot.exchange.cancel_order.assert_not_called()
        self.assertTrue(o.ft_is_open)

    def test_unverifiable_reduce_only_flag_is_not_cancelled(self):
        self.fault()
        trade, o = self.recovery.trade_order()
        self.bot.exchange.fetch_order.return_value = {**self.snap(o), "reduceOnly": True}
        cancel_fault_entries(self.bot, Trade)
        self.bot.exchange.cancel_order.assert_not_called()
        self.assertIn(o.order_id, pending_recovery(trade))

    def test_existing_position_can_exit_under_entry_fault(self):
        from freqtrade.journal_execution import journal_create_order
        self.fault()
        trade = Trade()
        self.bot.exchange.fetch_journal_snapshot.return_value = {**self.empty,
            "positions": [dict(symbol=trade.pair, side="long", amount=trade.amount)]}
        self.bot.exchange.create_order.side_effect = lambda **kw: dict(id="exit", clientOrderId=kw["client_order_id"])
        result = journal_create_order(self.bot, trade, Trade, pair=trade.pair, side="sell", amount=10,
            rate=100, leverage=1, ordertype="market", reduceOnly=True, initial_order=False)
        self.assertEqual(result["id"], "exit")
        self.assertTrue(read_control(self.journal)["data_fault"])

    def test_cancellation_and_journal_reconcile_without_duplicate_submission(self):
        from snapshot_fixtures import timed_snapshot
        self.fault()
        trade, o = self.recovery.trade_order(base=0)
        request = dict(pair=trade.pair, side="buy", amount=2, rate=100, leverage=1,
                       ordertype="limit", reduceOnly=False, initial_order=True)
        cid = self.journal.prepare(request, trade.id)
        opened = {**self.snap(o), "clientOrderId": cid}
        canceled = {**self.snap(o, "canceled"), "clientOrderId": cid}
        self.journal.dispatch(cid, Mock(return_value=opened))
        self.bot.exchange.fetch_order.side_effect = [opened, canceled]
        cancel_fault_entries(self.bot, Trade)
        evidence = timed_snapshot({**self.empty, "orders": {cid: canceled}, "fills": {cid: 0}})
        self.assertEqual(self.journal.reconcile(evidence, {}, {}), [])
        self.assertEqual(self.journal.intents(), [])
        self.bot.exchange.create_order.assert_not_called()
        self.assertTrue(sync_prop_controls(self.bot))

    def test_no_risk_state_lock_held_during_http_or_disk(self):
        def equity():
            self.assertFalse(self.guard._state_lock._is_owned())
            return 5000
        self.api.get_equity.side_effect = equity
        import os
        fsync = os.fsync
        def check_disk(fd):
            self.assertFalse(self.guard._state_lock._is_owned())
            return fsync(fd)
        with patch("prop_risk_guard.os.fsync", side_effect=check_disk):
            self.guard._check_drawdown(self.now)

    def test_simultaneous_pause_resume_and_fault_preserves_fault(self):
        barrier = threading.Barrier(3)
        def request(paused):
            barrier.wait()
            self.guard.request_macro_pause(paused)
        threads = [threading.Thread(target=request, args=(p,)) for p in (True, False)]
        for thread in threads:
            thread.start()
        barrier.wait()
        self.guard.request_data_fault("Connection interrupted")
        for thread in threads:
            thread.join(1)
        self.guard._check_drawdown(self.now)
        self.assertTrue(self.guard.state["data_fault"])
        self.api.start_trading.assert_not_called()

    def test_blocked_macro_worker_does_not_block_equity(self):
        self._blocked_worker("_macro_loop")

    def test_blocked_accounting_worker_does_not_block_equity(self):
        self._blocked_worker("_hyrotrader_rules_loop")

    def _blocked_worker(self, method):
        Worker = load_methods("scripts/llm_risk_manager_prop.py", "RiskManager", {method},
            dict(logger=logging.getLogger(__name__), market_crash=market_crash, finite_number=finite_number,
                 datetime=datetime, timezone=timezone))
        entered, release = threading.Event(), threading.Event()
        def slow():
            entered.set()
            release.wait(2)
            self.guard._shutdown.set()
            return {} if method == "_macro_loop" else []
        self.guard.macro_monitor = SimpleNamespace(get_metrics=slow)
        self.guard.rules_api = SimpleNamespace(get_open_trades=slow, get_trades=lambda **kwargs: [])
        thread = threading.Thread(target=lambda: getattr(Worker, method)(self.guard))
        thread.start()
        try:
            self.assertTrue(entered.wait(1))
            started = time.monotonic()
            self.guard._check_drawdown(self.now)
            self.assertLess(time.monotonic() - started, 1)
            self.api.get_equity.assert_called_once()
        finally:
            release.set()
            thread.join(3)
        self.assertFalse(thread.is_alive())

    def test_control_status_nonblocking_during_slow_snapshot_and_dispatch(self):
        from freqtrade.journal_execution import reconcile_journal
        from snapshot_fixtures import timed_snapshot

        snap_entered = threading.Event()
        snap_release = threading.Event()
        active_snapshots = {"count": 0, "max": 0}
        snap_lock = threading.Lock()
        errors = []

        def slow_snapshot(intents):
            with snap_lock:
                active_snapshots["count"] += 1
                active_snapshots["max"] = max(active_snapshots["max"], active_snapshots["count"])
            snap_entered.set()
            self.assertTrue(snap_release.wait(timeout=3.0))
            with snap_lock:
                active_snapshots["count"] -= 1
            return timed_snapshot(dict(complete=True, open_orders=[], orders={}, fills={}, positions=[]))

        self.bot.exchange.fetch_journal_snapshot = Mock(side_effect=slow_snapshot)
        trade_model = SimpleNamespace(get_trades_proxy=lambda: [], commit=lambda: None)

        def run_reconcile():
            try:
                reconcile_journal(self.bot, trade_model)
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        t1 = threading.Thread(target=run_reconcile)
        t1.start()
        self.assertTrue(snap_entered.wait(timeout=2.0))

        # A second concurrent reconcile must queue behind exec_mutex, while control_status returns fast.
        t2 = threading.Thread(target=run_reconcile)
        t2.start()

        start = time.monotonic()
        status = control_status(self.bot, Trade, Order)
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 0.2)
        self.assertTrue(status["verified"])
        self.assertFalse(status["reconciliation_required"])

        snap_release.set()
        t1.join(timeout=3.0)
        t2.join(timeout=3.0)
        self.assertFalse(errors)
        self.assertEqual(active_snapshots["max"], 1)
        self.assertTrue(control_status(self.bot, Trade, Order)["verified"])

        # Starting unverified must stay unverified while snapshot is in flight.
        self.journal.ready = False
        snap_entered.clear()
        snap_release.clear()
        t1b = threading.Thread(target=run_reconcile)
        t1b.start()
        self.assertTrue(snap_entered.wait(timeout=2.0))
        self.assertFalse(control_status(self.bot, Trade, Order)["verified"])
        snap_release.set()
        t1b.join(timeout=3.0)
        self.assertFalse(errors)
        self.assertTrue(control_status(self.bot, Trade, Order)["verified"])

        # Same non-blocking behavior when OrderJournal.dispatch awaits exchange create_order I/O.
        req = dict(pair="BTC/USDT:USDT", side="buy", ordertype="limit", amount=0.01,
                   rate=50000.0, leverage=1.0, reduceOnly=False)
        cid = self.journal.prepare(req, None)
        disp_entered = threading.Event()
        disp_release = threading.Event()

        def slow_create_order(**kwargs):
            disp_entered.set()
            self.assertTrue(disp_release.wait(timeout=3.0))
            return {"id": "ex-nonblock-1", "clientOrderId": kwargs["client_order_id"]}

        def run_dispatch():
            try:
                self.journal.dispatch(cid, slow_create_order)
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        t3 = threading.Thread(target=run_dispatch)
        t3.start()
        self.assertTrue(disp_entered.wait(timeout=2.0))

        start = time.monotonic()
        status2 = control_status(self.bot, Trade, Order)
        elapsed2 = time.monotonic() - start
        self.assertLess(elapsed2, 0.2)
        self.assertFalse(status2["verified"])

        disp_release.set()
        t3.join(timeout=3.0)
        self.assertFalse(errors)

    def test_risk_manager_uses_separate_http_clients_for_guard_and_rules_threads(self):
        import llm_risk_manager_prop as lrmp
        from prop_independent import IndependentRiskAPI

        cfg_path = Path(self.tmp.name) / "config_prop_nfix8.json"
        cfg_path.write_text(json.dumps({**self.config, "exchange": {"name": "bybit", "key": "k" * 16, "secret": "s" * 24}}))
        state_path = Path(self.tmp.name) / "risk_manager_prop_state.json"

        direct_mock = Mock()
        direct_mock.operation_budget.side_effect = lambda sec=4.0: __import__("contextlib").nullcontext()
        emergency_mock = Mock()

        with patch.object(lrmp, "PROFILE_CONFIG", cfg_path), \
             patch.object(lrmp, "STATE_FILE", state_path), \
             patch.object(lrmp, "configure_logging", return_value=True), \
             patch.object(lrmp, "independent_supervisor", side_effect=lambda p, sf, ctrl: (IndependentRiskAPI(direct_mock, ctrl), emergency_mock)), \
             patch("freqtrade.prop_security.supervisor_config", side_effect=lambda c: c), \
             patch("freqtrade.prop_security.validate_deployment", return_value=self.profile), \
             patch("llm_risk_manager_prop.signal.signal"):
            rm = lrmp.RiskManager()
        self.addCleanup(rm.api_client.control.session.close)
        self.addCleanup(rm.rules_api.session.close)

        self.assertIsNot(rm.api_client.control, rm.rules_api)

        resp_ok = HttpTests.response([])
        rm.api_client.control.access_token = "tok1"
        rm.api_client.control.session = Mock(headers={}, request=Mock(return_value=resp_ok))
        rm.rules_api.access_token = "tok2"
        rm.rules_api.session = Mock(headers={}, request=Mock(return_value=resp_ok))

        # Using rules_api in a worker thread while RiskGuard runs operation_budget on main thread must not collide.
        thread_errors = []

        def worker():
            try:
                self.assertEqual(rm.rules_api.get_open_trades(), [])
            except BaseException as exc:  # pragma: no cover - surfaced below
                thread_errors.append(exc)

        t = threading.Thread(target=worker)
        t.start()
        t.join(timeout=2.0)
        self.assertFalse(thread_errors)

        with rm.api_client.operation_budget(4.0):
            self.assertEqual(rm.api_client.control.get("/prop/control"), [])

    def test_llm_advisory_sentinel_disabled_by_default(self):
        import llm_risk_manager_prop as lrmp
        from prop_independent import IndependentRiskAPI

        cfg_path = Path(self.tmp.name) / "config_prop_nfix8.json"
        cfg_path.write_text(json.dumps({**self.config, "exchange": {"name": "bybit", "key": "k" * 16, "secret": "s" * 24}}))
        state_path = Path(self.tmp.name) / "risk_manager_prop_state.json"

        direct_mock = Mock()
        direct_mock.operation_budget.side_effect = lambda sec=4.0: __import__("contextlib").nullcontext()
        emergency_mock = Mock()
        started_threads: list[str] = []

        class _FakeThread:
            def __init__(self, *, target=None, daemon=None, name=None):
                self._name = name

            def start(self):
                started_threads.append(self._name)

        with patch.object(lrmp, "PROFILE_CONFIG", cfg_path), \
             patch.object(lrmp, "STATE_FILE", state_path), \
             patch.object(lrmp, "configure_logging", return_value=True), \
             patch.object(lrmp, "independent_supervisor", side_effect=lambda p, sf, ctrl: (IndependentRiskAPI(direct_mock, ctrl), emergency_mock)), \
             patch.object(lrmp, "SentimentAnalyzer") as sentiment_cls, \
             patch("freqtrade.prop_security.supervisor_config", side_effect=lambda c: c), \
             patch("freqtrade.prop_security.validate_deployment", return_value=self.profile), \
             patch("llm_risk_manager_prop.signal.signal"):
            rm = lrmp.RiskManager()
        self.addCleanup(rm.api_client.control.session.close)
        self.addCleanup(rm.rules_api.session.close)

        self.assertFalse(rm.llm_sentinel_enabled)
        self.assertIsNone(rm.sentiment)
        sentiment_cls.assert_not_called()

        with patch("llm_risk_manager_prop.threading.Thread", _FakeThread), \
             patch("prop_risk_guard.RiskGuard.run", return_value=None):
            rm.run()

        self.assertIn("Macro-Guard", started_threads)
        self.assertIn("HyroTrader-Rules", started_threads)
        self.assertNotIn("LLM-Advisory", started_threads)

    def test_macro_guard_mode_off_and_wide_parity(self):
        import llm_risk_manager_prop as lrmp
        from prop_independent import IndependentRiskAPI

        cfg_path = Path(self.tmp.name) / "config_prop_nfix8.json"
        cfg_path.write_text(
            json.dumps({**self.config, "exchange": {"name": "bybit", "key": "k" * 16, "secret": "s" * 24}})
        )
        state_path = Path(self.tmp.name) / "risk_manager_prop_state.json"
        direct_mock = Mock()
        direct_mock.operation_budget.side_effect = lambda sec=4.0: __import__("contextlib").nullcontext()
        emergency_mock = Mock()
        started_threads: list[str] = []

        class _FakeThread:
            def __init__(self, *, target=None, daemon=None, name=None):
                self._name = name

            def start(self):
                started_threads.append(self._name)

        with patch.object(lrmp, "PROFILE_CONFIG", cfg_path), \
             patch.object(lrmp, "STATE_FILE", state_path), \
             patch.object(lrmp, "MACRO_GUARD_MODE", "off"), \
             patch.object(lrmp, "configure_logging", return_value=True), \
             patch.object(lrmp, "independent_supervisor", side_effect=lambda p, sf, ctrl: (IndependentRiskAPI(direct_mock, ctrl), emergency_mock)), \
             patch("freqtrade.prop_security.supervisor_config", side_effect=lambda c: c), \
             patch("freqtrade.prop_security.validate_deployment", return_value=self.profile), \
             patch("llm_risk_manager_prop.signal.signal"):
            rm_off = lrmp.RiskManager()
        self.addCleanup(rm_off.api_client.control.session.close)
        self.addCleanup(rm_off.rules_api.session.close)
        self.assertEqual(rm_off.macro_guard_mode, "off")
        self.assertIsNone(rm_off.macro_monitor)

        with patch("llm_risk_manager_prop.threading.Thread", _FakeThread), \
             patch("prop_risk_guard.RiskGuard.run", return_value=None):
            rm_off.run()
        self.assertNotIn("Macro-Guard", started_threads)
        self.assertIn("HyroTrader-Rules", started_threads)

        # Wide mode (-5% 1h / -10% 24h): -4.2% 1h does NOT pause, -5.2% 1h DOES pause
        rm_wide = lrmp.RiskManager.__new__(lrmp.RiskManager)
        rm_wide.macro_guard_mode = "wide"
        rm_wide._shutdown = SimpleNamespace(is_set=Mock(side_effect=[False, False, True]), wait=Mock())
        rm_wide.request_macro_pause = Mock()
        rm_wide.macro_monitor = SimpleNamespace(
            get_metrics=Mock(
                side_effect=[
                    {"btc_1h_pct": -4.2, "btc_24h_pct": -8.5},  # standard would trigger, wide does NOT
                    {"btc_1h_pct": -5.2, "btc_24h_pct": -8.5},  # wide triggers
                ]
            )
        )
        rm_wide._macro_loop()
        self.assertEqual([c.args[0] for c in rm_wide.request_macro_pause.call_args_list], [True])

        # Invalid mode fails closed
        with patch.object(lrmp, "PROFILE_CONFIG", cfg_path), \
             patch.object(lrmp, "STATE_FILE", state_path), \
             patch.object(lrmp, "MACRO_GUARD_MODE", "invalid_mode"), \
             patch.object(lrmp, "configure_logging", return_value=True), \
             patch.object(lrmp, "independent_supervisor", side_effect=lambda p, sf, ctrl: (IndependentRiskAPI(direct_mock, ctrl), emergency_mock)), \
             patch("freqtrade.prop_security.supervisor_config", side_effect=lambda c: c), \
             patch("freqtrade.prop_security.validate_deployment", return_value=self.profile), \
             patch("llm_risk_manager_prop.signal.signal"):
            with self.assertRaises(ValueError):
                lrmp.RiskManager()

    def test_duplicate_unacknowledged_fault_events_deduplicated_except_during_pending_ack(self):
        from freqtrade.prop_controls import publish_fault_event
        for _ in range(4):
            self.assertTrue(publish_fault_event(self.tmp.name, self.profile, "Daily floor unverifiable; same"))
        self.assertEqual(
            self.journal.db.execute("SELECT count(*) FROM fault_events WHERE acknowledged=0").fetchone()[0], 1
        )
        for _ in range(3):
            sync_prop_controls(self.bot)
        before_ack_audits = self.journal.db.execute("SELECT count(*) FROM control_audit").fetchone()[0]

        self.guard._check_drawdown(self.now)
        self.api.get_prop_control.side_effect = lambda: control_status(self.bot, Trade, Order)
        request_control(self.bot, Trade, Order, "acknowledge", "Verified account")
        # Same reason occurring during an active ack MUST insert a new event to invalidate ack.
        self.assertTrue(publish_fault_event(self.tmp.name, self.profile, "Daily floor unverifiable; same"))
        self.assertEqual(
            self.journal.db.execute("SELECT count(*) FROM fault_events WHERE acknowledged=0").fetchone()[0], 2
        )
        self.assertEqual(before_ack_audits, 1)

    def test_concurrent_publish_fault_event_deduplicates_atomically(self):
        from concurrent.futures import ThreadPoolExecutor
        import threading
        from freqtrade.prop_controls import publish_fault_event

        for trial in range(5):
            reason = f"same_fault_{trial}"
            barrier = threading.Barrier(16)

            def _worker(_r=reason, _b=barrier):
                _b.wait()
                return publish_fault_event(self.tmp.name, self.profile, _r)

            with ThreadPoolExecutor(max_workers=16) as pool:
                results = list(pool.map(lambda _: _worker(), range(16)))
            self.assertEqual(results, [True] * 16)
            count = self.journal.db.execute(
                "SELECT COUNT(*) FROM fault_events WHERE acknowledged=0 AND reason=?",
                (reason,),
            ).fetchone()[0]
            self.assertEqual(count, 1)

        # During a pending ack covering the existing event, 16 concurrent callers insert exactly 1 new event.
        ack_reason = "same_fault_0"
        self.guard._check_drawdown(self.now)
        self.api.get_prop_control.side_effect = lambda: control_status(self.bot, Trade, Order)
        request_control(self.bot, Trade, Order, "acknowledge", "Verified account")
        barrier = threading.Barrier(16)

        def _ack_worker():
            barrier.wait()
            return publish_fault_event(self.tmp.name, self.profile, ack_reason)

        with ThreadPoolExecutor(max_workers=16) as pool:
            ack_results = list(pool.map(lambda _: _ack_worker(), range(16)))
        self.assertEqual(ack_results, [True] * 16)
        ack_count = self.journal.db.execute(
            "SELECT COUNT(*) FROM fault_events WHERE acknowledged=0 AND reason=?",
            (ack_reason,),
        ).fetchone()[0]
        self.assertEqual(ack_count, 2)

    def test_sustained_outage_reason_is_stable_across_cycles(self):
        self.guard.transient_grace_cycles = 1
        self.guard.max_transient_outage_cycles = 1
        self.guard._pause_on_fault = Mock()
        self.guard._pause_on_transient("Risk operation deadline exceeded", now=self.now, allow_startup_grace=False)
        self.guard._pause_on_transient("Risk operation deadline exceeded", now=self.now, allow_startup_grace=False)
        self.guard._pause_on_transient("Risk operation deadline exceeded", now=self.now, allow_startup_grace=False)
        reasons = [c.args[0] for c in self.guard._pause_on_fault.call_args_list]
        self.assertEqual(reasons, ["Sustained API outage: Risk operation deadline exceeded"] * 2)


class HttpTests(unittest.TestCase):
    def setUp(self):
        network = patch.object(socket.socket, "connect", side_effect=AssertionError("Network forbidden"))
        network.start()
        self.addCleanup(network.stop)
        self.client = DeadlineClient("http://offline", "user", "password")
        self.client.access_token = "test-token"
        self.client.session = Mock(headers={})
        self.clock = [100.0]
        monotonic = patch("prop_http.time.monotonic", side_effect=lambda: self.clock[0])
        monotonic.start()
        self.addCleanup(monotonic.stop)
        sleep = patch("prop_http.time.sleep", side_effect=lambda delay: self.clock.__setitem__(0, self.clock[0] + delay))
        sleep.start()
        self.addCleanup(sleep.stop)

    @staticmethod
    def response(payload, status=200):
        response = Mock(status_code=status)
        response.iter_content.return_value = [json.dumps(payload).encode()]
        class Response:
            def __enter__(self): return response
            def __exit__(self, *args): return False
        return Response()

    def test_explicit_timeouts_and_independent_sessions(self):
        other = DeadlineClient("http://offline", "user", "password")
        self.addCleanup(other.session.close)
        self.assertIsNot(self.client.session, other.session)
        self.client.session.request.return_value = self.response({"ok": True})
        self.assertEqual(self.client.get("/balance"), {"ok": True})
        timeout = self.client.session.request.call_args.kwargs["timeout"]
        self.assertEqual(timeout.total, 4.0)
        self.assertEqual(timeout.connect_timeout, 1.0)
        self.assertEqual(timeout.read_timeout, 1.5)

    def test_late_response_discarded_and_budget_not_extended(self):
        def slow(*args, **kwargs):
            self.clock[0] += 5
            return self.response({"ok": True})
        self.client.session.request.side_effect = slow
        with self.client.operation_budget(4):
            self.assertIsNone(self.client.get("/balance"))
            self.assertIsNone(self.client.post("/start"))
        self.assertEqual(self.client.session.request.call_count, 1)

    def test_slow_refresh_cannot_extend_budget_or_send_command(self):
        self.client.token_expiry = datetime.now(timezone.utc) - timedelta(seconds=1)
        def slow(*args, **kwargs):
            self.clock[0] += 5
            return self.response({"access_token": "late"})
        self.client.session.request.side_effect = slow
        self.assertIsNone(self.client.post("/start"))
        self.assertEqual(self.client.session.request.call_count, 1)
        self.assertTrue(self.client.session.request.call_args.args[1].endswith("/token/refresh"))

    def test_failed_refresh_and_login_do_not_send_command(self):
        self.client.token_expiry = datetime.now(timezone.utc) - timedelta(seconds=1)
        self.client.session.request.side_effect = OSError("offline")
        self.assertIsNone(self.client.post("/start"))
        urls = [c.args[1] for c in self.client.session.request.call_args_list]
        self.assertFalse(any(u.endswith("/start") for u in urls))

    def test_read_retry_backoff_is_inside_budget(self):
        self.client.session.request.side_effect = OSError("offline")
        self.assertIsNone(self.client.get("/balance"))
        self.assertEqual(self.client.session.request.call_count, 3)
        self.assertAlmostEqual(self.clock[0], 100.3)

    def test_ambiguous_commands_are_not_retried(self):
        self.client.session.request.side_effect = OSError("lost reply")
        self.assertFalse(self.client.execute_critical_command("EXIT", "POST", "/forceexit"))
        self.client.session.request.assert_called_once()

    def test_sessions_reject_cross_worker_sharing(self):
        with self.client.operation_budget():
            pass
        errors = []
        def other():
            try:
                self.client.get("/balance")
            except RuntimeError as exc:
                errors.append(exc)
        thread = threading.Thread(target=other)
        thread.start()
        thread.join(1)
        self.assertEqual(len(errors), 1)
        self.client.session.request.assert_not_called()

    def test_stale_equity_rejected_by_actual_client_method(self):
        Client = load_methods("scripts/llm_risk_manager_prop.py", "FreqtradeAPIClient", {"get_equity"},
                              dict(finite_number=finite_number, time=time))
        client = Client()
        client.get_balance = Mock(return_value={"account_equity": {
            "value": 5000, "timestamp": time.time() * 1000 - 16000,
            "currency": "USDT", "source": "bybit_wallet_coin_equity"}})
        self.assertIsNone(client.get_equity())

    def test_get_trades_pagination_and_rules_loop_no_forceentry(self):
        Client = load_methods("scripts/llm_risk_manager_prop.py", "FreqtradeAPIClient", {"get_trades"}, {})
        client = Client()
        client.get = Mock(side_effect=[
            {"trades": [{"trade_id": 1}, {"trade_id": 2}], "total_trades": 3},
            {"trades": [{"trade_id": 3}], "total_trades": 3},
        ])
        self.assertEqual(client.get_trades(limit=2), [{"trade_id": 1}, {"trade_id": 2}, {"trade_id": 3}])
        self.assertEqual(client.get.call_args_list[0].args[0], "/trades?limit=2")
        self.assertEqual(client.get.call_args_list[1].args[0], "/trades?limit=2&offset=2")

        Worker = load_methods("scripts/llm_risk_manager_prop.py", "RiskManager", {"_hyrotrader_rules_loop"},
            dict(logger=logging.getLogger(__name__), datetime=datetime, timezone=timezone))
        old_close = int((datetime.now(timezone.utc) - timedelta(days=25)).timestamp() * 1000)
        post_mock = Mock()
        mgr = SimpleNamespace(
            _shutdown=SimpleNamespace(is_set=Mock(side_effect=[False, True]), wait=Mock()),
            rules_api=SimpleNamespace(
                get_open_trades=lambda: [],
                get_trades=lambda **kw: [{"close_timestamp": old_close, "profit_abs": 10.0, "cost": 300.0, "profit_ratio": 0.03}],
                post=post_mock,
            ),
            nuclear_triggered=False,
            initial_balance=5000,
            profile={"profit_target_percent": 0.1, "daily_profit_cap_percent": 0.4, "min_trading_days": 5},
            request_data_fault=Mock(),
        )
        Worker._hyrotrader_rules_loop(mgr)
        post_mock.assert_not_called()
        mgr.request_data_fault.assert_not_called()

        mgr.inactivity_keepalive_enabled = True
        mgr._shutdown.is_set.side_effect = [False, True]
        Worker._hyrotrader_rules_loop(mgr)
        post_mock.assert_not_called()

        # Even a legacy enabled flag and healthy state cannot authorize artificial activity.
        post_mock.return_value = {"trade_id": 99}
        force_exit_mock = Mock(return_value=True)
        mgr.rules_api.force_exit = force_exit_mock
        mgr.state = {"data_valid": True, "data_fault": False, "wake_up_lock": False}
        mgr._shutdown.is_set.side_effect = [False, True]
        Worker._hyrotrader_rules_loop(mgr)
        post_mock.assert_not_called()
        force_exit_mock.assert_not_called()

    def test_transient_outage_auto_recovers_within_36m_and_notifies_telegram(self):
        import llm_risk_manager_prop as lrmp

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "config_prop_nfix8.json"
            state_path = root / "risk_manager_prop_state.json"
            base_cfg = configured_account()
            base_cfg["user_data_dir"] = str(root)
            cfg_path.write_text(json.dumps(base_cfg))
            profile = profile_from_config(base_cfg)
            now = datetime.now(timezone.utc)
            b = baseline(profile, now=now)
            (root / "risk_manager_prop_baseline.json").write_text(json.dumps(b))

            direct_mock = Mock()
            emergency_mock = Mock()
            with patch.object(lrmp, "PROFILE_CONFIG", cfg_path), \
                 patch.object(lrmp, "STATE_FILE", state_path), \
                 patch.object(lrmp, "MACRO_GUARD_MODE", "off"), \
                 patch.object(lrmp, "LLM_SENTINEL_ENABLED", False), \
                 patch.object(lrmp, "configure_logging", return_value=True), \
                 patch.object(lrmp, "independent_supervisor", side_effect=lambda p, sf, ctrl: (direct_mock, emergency_mock)), \
                 patch("freqtrade.prop_security.supervisor_config", side_effect=lambda c: c), \
                 patch("freqtrade.prop_security.validate_deployment", return_value=profile), \
                 patch("llm_risk_manager_prop.signal.signal"):
                rm = lrmp.RiskManager()
            self.assertEqual(rm.max_transient_outage_cycles, 360)

            api = Mock()
            api.get_prop_profile.return_value = profile
            api.get_prop_control.return_value = {"verified": True, "flat": True, "pending_entries": False, "ack": None}
            api.start_trading.return_value = True
            api.get_equity.return_value = None  # Simulate Bybit Demo retCode 10016 outage

            state_path.write_text(json.dumps(reconciled_state(profile, b, now, halted=False)))
            guard = RiskGuard(
                api, state_path, profile=profile, emergency=Mock(),
                autonomous_rollover=True, transient_grace_cycles=3, max_transient_outage_cycles=360,
            )
            self.assertIsNone(guard.state_error)
            # 150 cycles (~15 min outage): entries paused, NO sticky data_fault
            for _ in range(150):
                guard._check_drawdown(now)
            self.assertTrue(guard.state["transient_paused"])
            self.assertFalse(guard.state["data_fault"])
            self.assertTrue(guard.state["wake_up_lock"])
            api.report_fault.assert_not_called()

            # Telegram rules loop emits throttled transient warning (not data_fault) and then recovery alert
            alerts = []
            now_ms = int(now.timestamp() * 1000)
            recent_trade = {
                "open_timestamp": now_ms,
                "close_timestamp": now_ms,
                "profit_abs": 5.0,
                "cost": 300.0,
                "profit_ratio": 0.015,
            }
            mgr = SimpleNamespace(
                _shutdown=SimpleNamespace(is_set=Mock(side_effect=[False, False, True]), wait=Mock()),
                rules_api=SimpleNamespace(get_open_trades=lambda: [], get_trades=lambda limit=500: [recent_trade]),
                nuclear_triggered=False,
                initial_balance=5000.0,
                profile=profile,
                state={
                    "transient_paused": True,
                    "data_fault": False,
                    "nuclear_triggered": False,
                    "data_valid": True,
                    "wake_up_lock": True,
                    "last_equity": 5000.0,
                },
                _transient_failures=150,
                _notify_telegram=lambda k, m, **kw: alerts.append(k),
                request_rules_pause=Mock(),
            )
            def _flip_state(_secs):
                mgr.state.update(transient_paused=False, data_valid=True, wake_up_lock=False)
                mgr._transient_failures = 0
            mgr._shutdown.wait.side_effect = _flip_state
            lrmp.RiskManager._hyrotrader_rules_loop(mgr)
            self.assertEqual(alerts, ["transient_outage_warn", "transient_outage_recovered"])

            # Recovery: 3 consecutive verified healthy cycles auto-clear transient_paused and call start_trading
            api.get_equity.return_value = 5000.0
            guard._check_drawdown(now)
            guard._check_drawdown(now)
            self.assertTrue(guard.state["transient_paused"])
            guard._check_drawdown(now)
            self.assertFalse(guard.state["transient_paused"])
            self.assertFalse(guard.state["data_fault"])
            self.assertFalse(guard.state["wake_up_lock"])
            api.start_trading.assert_called_once()

            # Prolonged outage beyond 360 cycles (~30-36 min) MUST still escalate to sticky data_fault
            api.get_equity.return_value = None
            for _ in range(361):
                guard._check_drawdown(now)
            self.assertTrue(guard.state["data_fault"])
            api.report_fault.assert_called()

            # Hard faults MUST bypass transient grace and lock data_fault on cycle 1
            from freqtrade.supervisor_bybit import AccountMismatch, UnverifiedAccount

            mismatch_state = root / "state_mismatch.json"
            mismatch_state.write_text(json.dumps(reconciled_state(profile, b, now, halted=False)))
            mismatch_api = Mock()
            mismatch_api.get_prop_profile.side_effect = AccountMismatch("UID mismatch")
            mismatch_guard = RiskGuard(
                mismatch_api, mismatch_state, profile=profile, emergency=Mock(),
                autonomous_rollover=True, transient_grace_cycles=3, max_transient_outage_cycles=360,
            )
            mismatch_guard._check_drawdown(now)
            self.assertTrue(mismatch_guard.state["data_fault"])
            mismatch_api.report_fault.assert_called_once()

            flow_state = root / "state_flow.json"
            flow_state.write_text(json.dumps(reconciled_state(profile, b, now, halted=False)))
            flow_api = Mock()
            flow_api.get_prop_profile.return_value = profile
            flow_api.get_equity.return_value = 5000.0
            flow_api.reconcile_midnight_baseline.side_effect = UnverifiedAccount(
                "External or unverified capital flow detected: TRANSFER_OUT"
            )
            flow_guard = RiskGuard(
                flow_api, flow_state, profile=profile, emergency=Mock(),
                autonomous_rollover=True, transient_grace_cycles=3, max_transient_outage_cycles=360,
            )
            flow_guard._check_drawdown(now + timedelta(days=1))
            self.assertTrue(flow_guard.state["data_fault"])
            flow_api.report_fault.assert_called_once()

    def test_rpc_delete_and_cancel_open_order_blocked_under_prop_profile(self):
        from freqtrade.enums import State
        trade = SimpleNamespace(id=1, is_open=True, open_orders=[], pair="BTC/USDT:USDT")
        FakeTrade = SimpleNamespace(
            id=1,
            get_trades=lambda trade_filter=None: SimpleNamespace(first=lambda: trade),
        )
        Rpc = load_methods(
            "freqtrade/rpc/rpc.py",
            "RPC",
            {"_rpc_delete", "_rpc_cancel_open_order"},
            dict(
                State=State,
                RPCException=RPCException,
                Trade=FakeTrade,
                logger=logging.getLogger(__name__),
                pending_recovery=lambda t: [],
                custom_data_rpc_wrapper=lambda fn: fn,
            ),
        )
        rpc = Rpc()
        bot = SimpleNamespace(
            state=State.RUNNING,
            _exit_lock=threading.Lock(),
            config={"prop_guard_enabled": True},
            order_journal=None,
            handle_cancel_order=Mock(),
        )
        rpc._freqtrade = bot
        with self.assertRaisesRegex(RPCException, "disabled under prop trading profile"):
            rpc._rpc_cancel_open_order(1)
        bot.handle_cancel_order.assert_not_called()

        with self.assertRaisesRegex(RPCException, "Cannot delete active or unsettled trade"):
            rpc._rpc_delete(trade.id)


if __name__ == "__main__":
    unittest.main()
