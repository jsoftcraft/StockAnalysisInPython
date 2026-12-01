import unittest
from contextlib import redirect_stdout
from datetime import datetime, time, timedelta, timezone
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from BollingerBand_MFI10_Trader import (
    BrokerPosition, PositionState, Quote, Trader, peak_time_sell_signal,
    prepare_intraday_peak_times, main,
)


class PeakSellTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 9, 10, 0, 5)
        self.previous = (self.now - timedelta(seconds=2), 10400)
        self.quote = Quote(price=10300, ask=10310, bid=10290)
        self.state = PositionState(quantity=10, average_price=10000, peak_price=10400)

    def test_requires_window_decline_recent_quote_and_positive_estimated_net_profit(self):
        self.assertTrue(peak_time_sell_signal(
            self.now, self.previous, self.quote, self.state, time(10, 0)
        ))
        for now, previous, quote, state, peak in (
            (self.now, self.previous, self.quote, self.state, None),
            (self.now, None, self.quote, self.state, time(10)),
            (self.now, self.previous, Quote(10400, 10410, 10390), self.state, time(10)),
            (self.now, self.previous, Quote(10300, 10310, 10050), self.state, time(10)),
            (self.now, self.previous, Quote(10300, 10310, 10290, False), self.state, time(10)),
            (self.now, self.previous, self.quote, PositionState(), time(10)),
            (self.now, (self.now - timedelta(seconds=31), 10400), self.quote, self.state, time(10)),
            (self.now, (self.now, 10400), self.quote, self.state, time(10)),
            (self.now, (self.now - timedelta(days=1), 10400), self.quote, self.state, time(10)),
            (self.now, self.previous, self.quote, self.state, time(10, 30)),
        ):
            with self.subTest(now=now, previous=previous, peak=peak):
                self.assertFalse(peak_time_sell_signal(now, previous, quote, state, peak))

    def test_peak_time_through_after_market_boundaries(self):
        for now, peak, expected in (
            (datetime(2026, 11, 9, 9, 59, 59), time(10), False),
            (datetime(2026, 11, 9, 10, 0), time(10), True),
            (datetime(2026, 11, 9, 10, 29, 59), time(10), True),
            (datetime(2026, 11, 9, 10, 30), time(10), True),
            (datetime(2026, 11, 9, 14, 29, 59), time(15), False),
            (datetime(2026, 11, 9, 14, 30), time(15), False),
            (datetime(2026, 11, 9, 14, 59, 59), time(15), False),
            (datetime(2026, 11, 9, 15, 0), time(15), True),
            (datetime(2026, 11, 9, 15, 0, 59), time(15), True),
            (datetime(2026, 11, 9, 15, 1), time(15), True),
            (datetime(2026, 11, 9, 14, 29, 59), time(14, 30), False),
            (datetime(2026, 11, 9, 14, 30), time(14, 30), True),
            (datetime(2026, 11, 9, 15, 0), time(14, 30), True),
            (datetime(2026, 11, 9, 15, 30), time(10), False),
            (datetime(2026, 11, 9, 15, 40), time(10), False),
            (datetime(2026, 11, 9, 16, 0), time(10), True),
            (datetime(2026, 11, 9, 19, 59, 59), time(10), True),
            (datetime(2026, 11, 9, 20, 0), time(10), False),
        ):
            with self.subTest(now=now, peak=peak):
                self.assertEqual(peak_time_sell_signal(
                    now, (now - timedelta(seconds=2), 10400),
                    self.quote, self.state, peak
                ), expected)

    def test_cycle_calls_existing_sell_and_does_not_change_daytrading(self):
        stock = SimpleNamespace(code='005930', company='Stock', selected=True, ma20=9500, mfi10=45)
        creon = Mock()
        creon.get_quotes.return_value = {stock.code: self.quote}
        creon.get_positions.return_value = {stock.code: BrokerPosition(10, 10000)}
        trader = Trader(None, creon, [stock], live=True, states={stock.code: self.state},
                        peak_times={stock.code: time(10)})
        trader.previous_quotes[stock.code] = self.previous
        with patch('BollingerBand_MFI10_Trader.datetime') as clock, patch(
            'BollingerBand_MFI10_Trader.trading_session', return_value='REGULAR'
        ), patch('BollingerBand_MFI10_Trader.save_position_state'), patch.object(
            trader, '_sell'
        ) as sell, redirect_stdout(StringIO()):
            clock.now.return_value = self.now
            clock.combine.side_effect = datetime.combine
            trader.run_cycle()
        self.assertEqual(sell.call_args.args[-1], 'peak_time_profit')

    def test_after_market_profit_signal_sends_ioc_sell(self):
        stock = SimpleNamespace(code='005930', company='Stock', selected=True, ma20=9500, mfi10=45)
        now = datetime(2026, 11, 9, 18, 0)
        creon = Mock()
        creon.is_after_market_eligible.return_value = True
        creon.get_quotes.return_value = {stock.code: self.quote}
        creon.get_positions.return_value = {stock.code: BrokerPosition(10, 10000)}
        trader = Trader(None, creon, [stock], live=True, states={stock.code: self.state},
                        peak_times={stock.code: time(10)}, allow_entries=False)
        trader.previous_quotes[stock.code] = (now - timedelta(seconds=2), 10400)
        with patch('BollingerBand_MFI10_Trader.datetime', wraps=datetime) as clock, patch(
            'BollingerBand_MFI10_Trader.save_position_state'
        ), patch.object(
            trader, '_wait_for_fill', return_value=(BrokerPosition(), 10)
        ), redirect_stdout(StringIO()):
            clock.now.return_value = now
            trader.run_cycle()
        creon.get_quotes.assert_called_once_with([stock], session='AFTER_MARKET')
        creon.send_ioc_best_order.assert_called_once_with('sell', stock.code, 10, 10290)

    def test_after_market_requires_eligible_stock_and_profitable_live_bid(self):
        stock = SimpleNamespace(code='005930', company='Stock', selected=True, ma20=9500, mfi10=45)
        now = datetime(2026, 11, 9, 18)
        for eligible, quote, previous in (
            (False, self.quote, (now - timedelta(seconds=2), 10400)),
            (True, Quote(10300, 10310, 10000), (now - timedelta(seconds=2), 10400)),
            (True, Quote(10300, 10310, 10290, False), (now - timedelta(seconds=2), 10400)),
            (True, self.quote, (now - timedelta(seconds=31), 10400)),
            (True, self.quote, (now - timedelta(seconds=2), 10300)),
        ):
            with self.subTest(eligible=eligible, quote=quote, previous=previous):
                state = PositionState(quantity=10, average_price=10000, peak_price=10400)
                creon = Mock()
                creon.is_after_market_eligible.return_value = eligible
                creon.get_quotes.return_value = {stock.code: quote}
                creon.get_positions.return_value = {stock.code: BrokerPosition(10, 10000)}
                trader = Trader(None, creon, [stock], live=True, states={stock.code: state},
                                peak_times={stock.code: time(10)}, allow_entries=False)
                trader.previous_quotes[stock.code] = previous
                with patch('BollingerBand_MFI10_Trader.datetime', wraps=datetime) as clock, patch(
                    'BollingerBand_MFI10_Trader.save_position_state'
                ), patch.object(trader, '_sell') as sell, redirect_stdout(StringIO()):
                    clock.now.return_value = now
                    trader.run_cycle()
                sell.assert_not_called()

    def test_pending_signal_does_not_sell_after_window_or_when_unprofitable(self):
        stock = SimpleNamespace(code='005930', company='Stock', selected=True, ma20=9500, mfi10=45)
        creon = Mock()
        creon.get_quotes.return_value = {stock.code: Quote(10000, 10010, 9990)}
        creon.get_positions.return_value = {stock.code: BrokerPosition(10, 10000)}
        self.state.exit_reason = 'peak_time_profit'
        trader = Trader(None, creon, [stock], live=True, states={stock.code: self.state},
                        peak_times={stock.code: time(10)})
        trader.previous_quotes[stock.code] = self.previous
        with patch('BollingerBand_MFI10_Trader.datetime') as clock, patch(
            'BollingerBand_MFI10_Trader.trading_session', return_value='REGULAR'
        ), patch('BollingerBand_MFI10_Trader.save_position_state'), patch.object(
            trader, '_sell'
        ) as sell, patch.object(trader, '_buy'), redirect_stdout(StringIO()):
            clock.now.return_value = self.now
            clock.combine.side_effect = datetime.combine
            trader.run_cycle()
        sell.assert_not_called()
        self.assertEqual(self.state.exit_reason, '')

    def test_quote_failure_clears_previous_sample(self):
        stock = SimpleNamespace(code='005930', company='Stock', selected=True, ma20=9500, mfi10=45)
        creon = Mock()
        creon.get_quotes.side_effect = RuntimeError('quote unavailable')
        trader = Trader(None, creon, [stock], live=False, peak_times={stock.code: time(10)})
        trader.previous_quotes[stock.code] = self.previous
        with patch(
            'BollingerBand_MFI10_Trader.trading_session', return_value='REGULAR'
        ), redirect_stdout(StringIO()):
            trader.run_cycle()
        self.assertEqual(trader.previous_quotes, {})

    def test_daytrading_position_does_not_use_mfi_peak_rule(self):
        stock = SimpleNamespace(code='005930', company='Stock', selected=True, ma20=9500, mfi10=45)
        creon = Mock()
        creon.get_quotes.return_value = {stock.code: self.quote}
        creon.get_positions.return_value = {stock.code: BrokerPosition(10, 10000)}
        self.state.owner = 'daytrading'
        trader = Trader(
            None, creon, [stock], live=True, states={stock.code: self.state},
            daytrading_order_quantities={stock.code: 10}, peak_times={stock.code: time(10)},
        )
        trader.previous_quotes[stock.code] = self.previous
        with patch('BollingerBand_MFI10_Trader.datetime') as clock, patch(
            'BollingerBand_MFI10_Trader.trading_session', return_value='REGULAR'
        ), patch('BollingerBand_MFI10_Trader.save_position_state'), patch.object(
            trader, '_sell'
        ) as sell, redirect_stdout(StringIO()):
            clock.now.return_value = self.now
            trader.run_cycle()
        sell.assert_not_called()

    def test_legacy_stop_does_not_override_peak_time_profit(self):
        stock = SimpleNamespace(code='005930', company='Stock', selected=True, ma20=9500, mfi10=45)
        creon = Mock()
        creon.get_quotes.return_value = {stock.code: self.quote}
        creon.get_positions.return_value = {stock.code: BrokerPosition(10, 10000)}
        self.state.stop_triggered = True
        trader = Trader(None, creon, [stock], live=True, states={stock.code: self.state},
                        peak_times={stock.code: time(10)})
        trader.previous_quotes[stock.code] = self.previous
        with patch('BollingerBand_MFI10_Trader.datetime') as clock, patch(
            'BollingerBand_MFI10_Trader.trading_session', return_value='REGULAR'
        ), patch('BollingerBand_MFI10_Trader.save_position_state'), patch.object(
            trader, '_sell'
        ) as sell, redirect_stdout(StringIO()):
            clock.now.return_value = self.now
            clock.combine.side_effect = datetime.combine
            trader.run_cycle()
        self.assertEqual(sell.call_args.args[-1], 'peak_time_profit')
        self.assertFalse(self.state.stop_triggered)

    def test_unavailable_price_in_one_cycle_cannot_be_used_as_previous_sample(self):
        stock = SimpleNamespace(code='005930', company='Stock', selected=True, ma20=9500, mfi10=45)
        creon = Mock()
        creon.get_quotes.return_value = {}
        trader = Trader(None, creon, [stock], live=False, states={stock.code: self.state},
                        peak_times={stock.code: time(10)})
        trader.previous_quotes[stock.code] = self.previous
        with patch(
            'BollingerBand_MFI10_Trader.trading_session', return_value='REGULAR'
        ), redirect_stdout(StringIO()):
            trader.run_cycle()
        self.assertNotIn(stock.code, trader.previous_quotes)


class PeakPreparationTests(unittest.TestCase):
    def test_partial_history_is_used_and_empty_or_failed_stock_isolated(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        peak = SimpleNamespace(
            peak_time=time(10), valid_day_count=3, available_day_count=3,
            last_valid_date=datetime(2026, 10, 8).date(),
            last_data_date=datetime(2026, 10, 8).date(),
            incomplete_reasons=('stored_history_short: 3/20', 'stale_history'),
        )
        empty = SimpleNamespace(
            peak_time=None, valid_day_count=0, available_day_count=0,
            last_valid_date=None, last_data_date=None,
            incomplete_reasons=('no_comparable_days',),
        )
        output = StringIO()
        with patch(
            'BollingerBand_MFI10_Trader.datetime', wraps=datetime
        ) as clock, patch(
            'BollingerBand_MFI10_Trader.connect_database', return_value=conn
        ), patch(
            'BollingerBand_MFI10_Trader.DatabaseMinuteSource'
        ), patch(
            'BollingerBand_MFI10_Trader.analyze_peak_time',
            side_effect=(peak, empty, ValueError('bad data')),
        ) as analyze, redirect_stdout(output):
            clock.now.return_value = datetime(
                2026, 11, 9, 8, 50, tzinfo=timezone(timedelta(hours=9))
            )
            result = prepare_intraday_peak_times(
                {'000001', '000002', '000003'}, datetime(2026, 11, 9, 9)
            )
        self.assertEqual(result, {'000001': time(10), '000002': time(11)})
        cursor.execute.assert_called_once_with('START TRANSACTION READ ONLY')
        conn.close.assert_called_once()
        self.assertEqual(analyze.call_count, 3)
        self.assertIn('유효 3/20일', output.getvalue())
        self.assertIn('stale_history', output.getvalue())
        self.assertIn('bad data', output.getvalue())
        self.assertIn('[분봉 기본시간] 000002', output.getvalue())
        self.assertIn('기본값 11:00 적용', output.getvalue())
        self.assertNotIn('000003', result)

    def test_default_time_still_requires_profitable_declining_quote(self):
        state = PositionState(quantity=10, average_price=10000, peak_price=10400)
        now = datetime(2026, 11, 9, 11, 0, 5)
        quote = Quote(price=10300, ask=10310, bid=10290)
        self.assertTrue(peak_time_sell_signal(
            now, (now - timedelta(seconds=2), 10400), quote, state, time(11)
        ))
        self.assertFalse(peak_time_sell_signal(
            now, (now - timedelta(seconds=2), 10300), quote, state, time(11)
        ))
        self.assertFalse(peak_time_sell_signal(
            now, (now - timedelta(seconds=2), 10400),
            Quote(price=10300, ask=10310, bid=10000), state, time(11)
        ))

    def test_preopen_preparation_precedes_wait_and_trader_receives_results(self):
        now = datetime(2026, 11, 9, 8, 50)
        stock = SimpleNamespace(code='005930', company='Stock', selected=True)
        args = SimpleNamespace(live=True, monitor_only=False, daytrading_monitor_only=False,
                               once=True, interval=2)
        connection, creon, trader = Mock(), Mock(), Mock()
        creon.account = 'mock'
        creon.get_positions.return_value = {}
        order = []
        prepare = Mock(side_effect=lambda *args: order.append('prepare') or {'005930': time(10)})
        trader_class = Mock(return_value=trader)
        with patch('BollingerBand_MFI10_Trader.datetime', wraps=datetime) as clock, patch.multiple(
            'BollingerBand_MFI10_Trader',
            connect_database=Mock(return_value=connection),
            load_kospi_candidates=Mock(return_value=[stock]),
            ensure_position_state_table=Mock(),
            CreonClient=Mock(return_value=creon),
            acquire_trader_lock=Mock(return_value='lock'),
            release_trader_lock=Mock(),
            load_position_state_codes=Mock(return_value={'036460'}),
            load_daytrading_order_codes=Mock(return_value={}),
            load_position_states=Mock(return_value={}),
            filter_candidates_by_owner=Mock(return_value=[stock]),
            print_candidate_summary=Mock(),
            DailyPriceSynchronizer=Mock(),
            prepare_intraday_peak_times=prepare,
            wait_until_market_open=Mock(side_effect=lambda: order.append('wait')),
            is_market_open=Mock(side_effect=[False, True]),
            Trader=trader_class,
        ), redirect_stdout(StringIO()):
            clock.now.return_value = now
            main(args)
        self.assertEqual(order, ['prepare', 'wait'])
        self.assertEqual(prepare.call_args.args[0], {'005930', '036460'})
        self.assertEqual(trader_class.call_args.kwargs['peak_times'], {'005930': time(10)})
        trader.run_cycle.assert_called_once()


if __name__ == '__main__':
    unittest.main()
