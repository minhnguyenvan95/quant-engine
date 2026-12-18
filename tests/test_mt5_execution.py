from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from quant_engine.mt5_adapter import MT5Profile, MT5Reader
from quant_engine.mt5_execution import MAGIC, send_market_order


class MT5ExecutionTests(unittest.TestCase):
    def setUp(self):
        now = datetime.now(timezone.utc)
        self.api = Mock(ORDER_TYPE_BUY=0, ORDER_TYPE_SELL=1, POSITION_TYPE_BUY=0, POSITION_TYPE_SELL=1,
                        ORDER_FILLING_FOK=0, ORDER_FILLING_IOC=1, TRADE_ACTION_DEAL=1,
                        TRADE_RETCODE_DONE=10009, TRADE_RETCODE_DONE_PARTIAL=10010)
        self.api.account_info.return_value = SimpleNamespace(
            login=10, server="Broker", currency="USD", margin_mode=2, trade_mode=2,
            trade_allowed=True, trade_expert=True, balance=1000, equity=1000,
        )
        self.api.terminal_info.return_value = SimpleNamespace(
            connected=True, path=r"C:\MT5", data_path=r"C:\Data", trade_allowed=True, tradeapi_disabled=False,
        )
        self.api.symbol_info.return_value = SimpleNamespace(
            volume_min=.01, volume_max=10, volume_step=.01, trade_exemode=2, filling_mode=1,
        )
        self.api.symbol_info_tick.return_value = SimpleNamespace(time=int(now.timestamp()), bid=20000, ask=20001)
        self.api.order_check.return_value = SimpleNamespace(retcode=0)
        self.api.order_send.return_value = SimpleNamespace(retcode=10009, order=11, deal=12, volume=.01, price=20001)
        self.reader = MT5Reader(MT5Profile(r"C:\MT5\terminal64.exe", 10, "Broker", r"C:\Data", "USD", "hedging"), self.api)
        self.intent = {"id": "a" * 32, "action": "buy", "symbol": "US100.cash", "volume": "0.01", "balance": 1000,
                       "equity_floor": 955, "risk_expires_at": (now + timedelta(seconds=15)).isoformat()}

    def test_buy_sends_checked_market_request_and_returns_broker_tickets(self):
        outcome = send_market_order(self.reader, self.intent)
        self.assertEqual((outcome["status"], outcome["deal"]), ("DONE", "12"))
        request = self.api.order_send.call_args.args[0]
        self.api.order_check.assert_called_once_with(request)
        self.assertEqual(request["type"], self.api.ORDER_TYPE_BUY)
        self.assertEqual(request["volume"], .01)
        self.assertNotIn("price", request)

    def test_close_uses_opposite_side_and_exact_position_ticket(self):
        self.api.positions_get.return_value = (SimpleNamespace(ticket=23, symbol="US100.cash", volume=.01, type=0),)
        outcome = send_market_order(self.reader, {**self.intent, "action": "close", "ticket": "23"})
        self.assertEqual(outcome["status"], "DONE")
        self.assertEqual(self.api.order_send.call_args.args[0]["position"], 23)
        self.assertEqual(self.api.order_send.call_args.args[0]["type"], self.api.ORDER_TYPE_SELL)

    def test_worker_rejects_invalid_volume_and_disabled_algo_trading(self):
        self.assertEqual(send_market_order(self.reader, {**self.intent, "volume": "0.015"})["status"], "REJECTED")
        self.api.terminal_info.return_value.tradeapi_disabled = True
        self.assertEqual(send_market_order(self.reader, self.intent)["status"], "REJECTED")
        self.api.order_send.assert_not_called()

    def test_protective_close_rechecks_ownership_after_order_check(self):
        position = SimpleNamespace(ticket=23, identifier=15, symbol="US100.cash", volume=.01, type=0, magic=MAGIC)
        changed = SimpleNamespace(**{**vars(position), "identifier": 17})
        self.api.positions_get.side_effect = ((position,), (changed,))
        outcome = send_market_order(self.reader, {
            **self.intent, "action": "close", "ticket": "23", "position_id": "15",
            "protect_until": self.intent["risk_expires_at"],
        })
        self.assertEqual(outcome["status"], "REJECTED")
        self.api.order_check.assert_called_once()
        self.api.order_send.assert_not_called()

    def test_protective_cancel_sends_only_for_the_expected_pending_order(self):
        self.api.TRADE_ACTION_REMOVE = 8
        self.api.orders_get.return_value = (SimpleNamespace(ticket=69, symbol="US100.cash", magic=MAGIC),)
        outcome = send_market_order(self.reader, {
            **self.intent, "action": "cancel", "ticket": "69", "volume": "0",
            "protect_until": self.intent["risk_expires_at"],
        })
        self.assertEqual(outcome["status"], "DONE")
        self.api.order_send.assert_called_once_with({
            "action": 8, "order": 69, "symbol": "US100.cash", "magic": MAGIC,
        })

    def test_automated_open_requires_verified_projected_equity_above_the_floor(self):
        self.api.positions_get.return_value = ()
        self.api.orders_get.return_value = ()
        self.api.order_check.return_value.equity = 950
        intent = {**self.intent, "execution_until": self.intent["risk_expires_at"], "expected_positions": []}
        self.assertEqual(send_market_order(self.reader, intent)["status"], "REJECTED")
        self.api.order_send.assert_not_called()
        self.api.order_check.return_value.equity = 980
        self.assertEqual(send_market_order(self.reader, intent)["status"], "DONE")
        self.api.order_send.assert_called_once()

    def test_automated_open_stops_when_mt5_exposure_changes_after_evaluation(self):
        self.api.positions_get.return_value = (SimpleNamespace(identifier=27, type=0, volume=0.01, magic=0),)
        self.api.orders_get.return_value = ()
        self.api.order_check.return_value.equity = 980
        intent = {**self.intent, "execution_until": self.intent["risk_expires_at"], "expected_positions": []}
        self.assertEqual(send_market_order(self.reader, intent)["status"], "REJECTED")
        self.api.order_send.assert_not_called()
