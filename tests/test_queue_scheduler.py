from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import frame_api
from frame_queue import FrameQueueStore, validate_schedule_input
import scheduler


class FrameApiScheduleTests(unittest.TestCase):
    def test_wake_payload_avoids_firmware_conflicts_and_validates_spec(self):
        self.assertEqual(
            frame_api.build_wake_schedule_payload(enabled=False, mode='fixed', times=['08:00']),
            {'enabled': False},
        )
        fixed = frame_api.build_wake_schedule_payload(
            enabled=True, mode='fixed', times=['08:00'], interval_minutes=360, weekdays=['mon', 'fri']
        )
        self.assertEqual(fixed, {'enabled': True, 'times': ['08:00'], 'weekdays': ['mon', 'fri']})
        self.assertNotIn('interval_minutes', fixed)

        interval = frame_api.build_wake_schedule_payload(
            enabled=True, mode='interval', times=['08:00'], interval_minutes=180, weekdays=['sat', 'sun']
        )
        self.assertEqual(interval, {'enabled': True, 'interval_minutes': 180, 'weekdays': ['sat', 'sun']})
        self.assertNotIn('times', interval)

        with self.assertRaises(ValueError):
            frame_api.build_wake_schedule_payload(enabled=True, mode='interval', interval_minutes=100)
        with self.assertRaises(ValueError):
            frame_api.build_wake_schedule_payload(
                enabled=True, mode='fixed', times=['08:00', '10:00', '12:00', '14:00', '16:00']
            )


class FrameQueueStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.src_bin = self.root / 'src.bin'
        self.src_png = self.root / 'src.png'
        self.src_bin.write_bytes(b'\x11' * 32)
        self.src_png.write_bytes(b'\x89PNG\r\n\x1a\n')

    def test_add_front_reorder_keep_once_and_persistence(self):
        store = FrameQueueStore(self.root / 'queue')
        store.load_all(['f1'])

        a, pos_a, _ = store.add_item('f1', self.src_bin, self.src_png, name='a.jpg', screen='133', orientation='portrait', keep=True)
        b, pos_b, _ = store.add_item('f1', self.src_bin, self.src_png, name='b.jpg', screen='133', orientation='portrait', keep=True)
        c, pos_c, _ = store.add_item('f1', self.src_bin, self.src_png, name='news.png', screen='133', orientation='portrait', keep=False, front=True)
        self.assertEqual((pos_a, pos_b, pos_c), (1, 2, 1))
        self.assertEqual([it['id'] for it in store.get_frame('f1')['items']], [c['id'], a['id'], b['id']])

        # Sending Once item removes it and its files.
        store.advance_after_send('f1', c['id'])
        self.assertFalse((self.root / 'queue' / 'f1' / f'{c["id"]}.bin').exists())
        self.assertEqual([it['id'] for it in store.get_frame('f1')['items']], [a['id'], b['id']])

        # Sending Keep item rotates it to the back.
        store.advance_after_send('f1', a['id'])
        self.assertEqual([it['id'] for it in store.get_frame('f1')['items']], [b['id'], a['id']])

        # Reorder and toggle keep.
        store.move_item('f1', a['id'], 'up')
        self.assertEqual([it['id'] for it in store.get_frame('f1')['items']], [a['id'], b['id']])
        store.toggle_keep('f1', a['id'], keep=False)
        self.assertFalse(store.get_frame('f1')['items'][0]['keep'])

        # Reload verifies persistence & missing-.bin self-healing.
        (self.root / 'queue' / 'f1' / f'{b["id"]}.bin').unlink()
        reloaded = FrameQueueStore(self.root / 'queue')
        reloaded.load_all(['f1'])
        self.assertEqual([it['id'] for it in reloaded.get_frame('f1')['items']], [a['id']])

    def test_clean_schedule_migrates_legacy_five_times_and_invalid_interval(self):
        frame_dir = self.root / 'queue' / 'f1'
        frame_dir.mkdir(parents=True)
        (frame_dir / 'queue.json').write_text(
            '{"version":1,"items":[],"schedule":{"enabled":true,"mode":"fixed",'
            '"times":["07:00","10:00","14:00","18:00","22:00"],'
            '"weekdays":["mon","fri"],"interval_minutes":100}}'
        )
        store = FrameQueueStore(self.root / 'queue')
        store.load_all(['f1'])
        sched = store.get_schedule('f1')
        self.assertTrue(sched['enabled'])
        self.assertEqual(sched['times'], ['07:00', '10:00', '14:00', '18:00'])
        self.assertEqual(sched['weekdays'], ['mon', 'fri'])
        self.assertEqual(sched['interval_minutes'], 1440)

    def test_orphan_prune_and_dst_drift_on_startup(self):
        store = FrameQueueStore(self.root / 'queue')
        store.load_all(['f1', 'f2'])
        store.add_item('f1', self.src_bin, self.src_png, name='a.jpg', screen='133', orientation='portrait')
        store.add_item('f2', self.src_bin, self.src_png, name='b.jpg', screen='133', orientation='portrait')
        store.update_schedule('f1', {
            'enabled': True,
            'mode': 'fixed',
            'synced_at': '2026-03-20T08:00:00Z',
            'server_offset_minutes': 60,
            'pending_sync': False,
        })

        reloaded = FrameQueueStore(self.root / 'queue')
        reloaded.load_all(['f1'])
        self.assertFalse((self.root / 'queue' / 'f2').exists())
        reloaded.mark_dst_drift_if_needed(120)
        self.assertTrue(reloaded.get_schedule('f1')['pending_sync'])


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = FrameQueueStore(self.root / 'queue')
        self.store.load_all(['living'])
        self.frame = {'id': 'living', 'name': 'Living room', 'host': 'frame.local', 'screen': '315', 'orientation': 'landscape'}

    def test_timezone_translation_and_midnight_wrap(self):
        # Paris (+60) 08:00 -> EST (-300) 02:00 same day
        times, days = scheduler.translate_fixed_schedule(['08:00'], ['mon', 'wed'], 60, -300)
        self.assertEqual(times, ['02:00'])
        self.assertEqual(days, ['mon', 'wed'])

        # Paris (+60) 02:00 Monday -> EST (-300) 20:00 Sunday
        times, days = scheduler.translate_fixed_schedule(['02:00'], ['mon'], 60, -300)
        self.assertEqual(times, ['20:00'])
        self.assertEqual(days, ['sun'])

    def test_parse_offsets_and_next_wakes(self):
        now_utc = datetime(2026, 12, 19, 17, 14, 40, tzinfo=timezone.utc)
        self.assertEqual(scheduler.parse_frame_offset_from_info('2026-12-19T12:14:40', now_utc=now_utc), -300)

        wakes, offset = scheduler.parse_next_wakes(['2026-12-20T08:00:00-05:00', '2026-12-21T08:00:00-05:00'])
        self.assertEqual(offset, -300)
        self.assertEqual(wakes, ['2026-12-20T13:00:00Z', '2026-12-21T13:00:00Z'])

    def test_extrapolate_next_wake_when_cached_wakes_expired(self):
        sched = self.store.update_schedule('living', {
            'enabled': True,
            'mode': 'interval',
            'interval_minutes': 360,
            'weekdays': list(frame_api.VALID_WEEKDAYS),
            'synced_at': '2026-11-01T00:00:00Z',
            'frame_offset_minutes': -300,
            'next_wakes': ['2026-11-02T05:00:00Z'],  # stale
        })
        now_utc = datetime(2026, 12, 19, 17, 15, 0, tzinfo=timezone.utc)  # 12:15 EST
        next_wake = scheduler.extrapolate_next_wake_utc(sched, now_utc=now_utc)
        # Next 6h slot after 12:15 EST is 18:00 EST = 23:00 UTC
        self.assertEqual(next_wake, datetime(2026, 12, 19, 23, 0, 0, tzinfo=timezone.utc))

    def test_sync_awake_asleep_and_old_firmware(self):
        self.store.update_schedule('living', validate_schedule_input({
            'enabled': True, 'mode': 'fixed', 'times': ['08:00'], 'weekdays': list(frame_api.VALID_WEEKDAYS),
        }))

        # 1. Asleep on initial setup -> pending_sync=True + clear Tap to wake message.
        with patch('scheduler.read_info', return_value=None):
            res = scheduler.sync_frame_schedule(self.frame, self.store)
        self.assertFalse(res['ok'])
        self.assertEqual(res['reason'], 'asleep')
        self.assertTrue(res['schedule']['pending_sync'])
        self.assertIn('Sync now', res['message'])

        # 2. Old firmware returning HTTP 404 -> flagged as firmware_too_old with version from /api/info.
        with patch('scheduler.read_info', return_value={'battery': {'percent': 80, 'charging': False}, 'firmware_version': '0.2.28', 'local_time': '2026-12-19T12:00:00'}), \
             patch('scheduler.set_wake_schedule', side_effect=frame_api.FrameAPIError('HTTP 404', status=404)):
            res = scheduler.sync_frame_schedule(self.frame, self.store)
        self.assertFalse(res['ok'])
        self.assertEqual(res['reason'], 'firmware_too_old')
        self.assertIn('0.2.28', res['message'])
        self.assertEqual(res['schedule']['sync_error'], 'firmware_too_old')

        # 3. Awake on 0.2.31 -> translates 08:00 CET (+60) to 02:00 EST (-300) and stores UTC next_wakes.
        recorded = []
        with patch('scheduler.server_utc_offset_minutes', return_value=60), \
             patch('scheduler.read_info', return_value={'battery': {'percent': 71, 'charging': False}, 'firmware_version': '0.2.31', 'local_time': '2026-12-19T12:00:00'}), \
             patch('scheduler.parse_frame_offset_from_info', return_value=-300), \
             patch('scheduler.set_wake_schedule', return_value={'enabled': True, 'max_idle': 120, 'next_wakes': ['2026-12-20T02:00:00-05:00']}) as post_sched:
            res = scheduler.sync_frame_schedule(
                self.frame, self.store, on_battery=lambda fid, b: recorded.append((fid, b)) or {'battery': b}
            )
        self.assertTrue(res['ok'])
        self.assertEqual(post_sched.call_args.kwargs['times'], ['02:00'])
        self.assertEqual(res['schedule']['next_wakes'], ['2026-12-20T07:00:00Z'])
        self.assertEqual(res['schedule']['frame_offset_minutes'], -300)
        self.assertFalse(res['schedule']['pending_sync'])
        self.assertEqual(recorded, [('living', {'percent': 71, 'charging': False})])

    def test_validate_multiple_times_sorted_and_capped_at_four(self):
        v = validate_schedule_input({
            'enabled': True,
            'mode': 'fixed',
            'times': ['21:00', '08:00', '14:30', '08:00'],
            'weekdays': ['mon', 'fri'],
            'interval_minutes': 180,
        })
        self.assertEqual(v['times'], ['08:00', '14:30', '21:00'])
        self.assertEqual(v['interval_minutes'], 180)
        with self.assertRaises(ValueError):
            validate_schedule_input({
                'enabled': True,
                'mode': 'fixed',
                'times': ['08:00', '10:00', '12:00', '14:00', '16:00'],
                'weekdays': ['mon'],
            })
        with self.assertRaises(ValueError):
            validate_schedule_input({
                'enabled': True,
                'mode': 'interval',
                'interval_minutes': 100,
                'weekdays': ['mon'],
            })

    def test_scheduler_retries_transient_upload_failure_and_sleeps_on_success(self):
        item_bin = self.root / 'src.bin'
        item_png = self.root / 'src.png'
        item_bin.write_bytes(b'\x00' * 10)
        item_png.write_bytes(b'PNG')
        self.store.add_item('living', item_bin, item_png, name='a.png', screen='315', orientation='landscape', keep=False)
        self.store.update_schedule('living', {'enabled': True, 'mode': 'fixed', 'times': ['08:00']})
        sched = scheduler.WakeScheduler(lambda: [self.frame], self.store)
        wake_dt = datetime.now(timezone.utc)
        attempts = []

        def fake_upload(host, bin_path, screen=None):
            attempts.append(len(attempts) + 1)
            if len(attempts) == 1:
                raise OSError('frame busy')
            return 200, '{"status":"rendering"}'

        with patch.object(scheduler, 'UPLOAD_RETRY_SECONDS', 0.01), \
             patch('scheduler.read_info', return_value={'battery': {'percent': 80, 'charging': False}, 'firmware_version': '0.2.31', 'local_time': '2026-12-19T12:00:00'}), \
             patch('scheduler.upload_bin', side_effect=fake_upload), \
             patch('scheduler.read_wake_schedule', return_value={'next_wakes': ['2026-12-20T08:00:00+01:00'], 'max_idle': 120}), \
             patch('scheduler.sleep_frame', return_value=True) as mock_sleep:
            sched._execute_window(self.frame, wake_dt, 120, False)

        self.assertEqual(attempts, [1, 2])
        self.assertEqual(self.store.get_frame('living')['items'], [])
        self.assertIsNone(self.store.get_schedule('living')['last_delivery_error'])
        mock_sleep.assert_called_once_with(self.frame['host'])

    def test_scheduler_records_delivery_error_and_stops_on_503_sleeping(self):
        item_bin = self.root / 'src.bin'
        item_png = self.root / 'src.png'
        item_bin.write_bytes(b'\x00' * 10)
        item_png.write_bytes(b'PNG')
        self.store.add_item('living', item_bin, item_png, name='b.png', screen='315', orientation='landscape', keep=True)
        self.store.update_schedule('living', {'enabled': True, 'mode': 'fixed', 'times': ['08:00']})
        sched = scheduler.WakeScheduler(lambda: [self.frame], self.store)
        wake_dt = datetime.now(timezone.utc)
        attempts = []

        def sleeping_upload(host, bin_path, screen=None):
            attempts.append(1)
            return 503, '{"error":"sleeping"}'

        with patch.object(scheduler, 'UPLOAD_RETRY_SECONDS', 0.01), \
             patch('scheduler.read_info', return_value={'battery': {'percent': 80, 'charging': False}, 'firmware_version': '0.2.31', 'local_time': '2026-12-19T12:00:00'}), \
             patch('scheduler.upload_bin', side_effect=sleeping_upload), \
             patch('scheduler.read_wake_schedule', return_value={'next_wakes': ['2026-12-20T08:00:00+01:00'], 'max_idle': 120}), \
             patch('scheduler.sleep_frame') as mock_sleep:
            sched._execute_window(self.frame, wake_dt, 120, False)

        self.assertEqual(attempts, [1])
        err = self.store.get_schedule('living')['last_delivery_error']
        self.assertIsNotNone(err)
        self.assertEqual(err['item_name'], 'b.png')
        self.assertIn('sleeping', err['message'])
        mock_sleep.assert_not_called()

    def test_sync_retries_once_when_frame_clock_not_yet_synced(self):
        self.store.update_schedule('living', {'enabled': True, 'mode': 'fixed', 'times': ['08:00']})
        infos = [
            {'battery': {'percent': 70, 'charging': False}, 'firmware_version': '0.2.31', 'local_time': '1970-01-01T00:00:05', 'time_synced': False},
            {'battery': {'percent': 70, 'charging': False}, 'firmware_version': '0.2.31', 'local_time': '2026-12-19T12:00:00', 'time_synced': True},
        ]
        with patch.object(scheduler, 'TIME_SYNC_RETRY_SECONDS', 0), \
             patch('scheduler.server_utc_offset_minutes', return_value=60), \
             patch('scheduler.read_info', side_effect=infos), \
             patch('scheduler.parse_frame_offset_from_info', return_value=-300), \
             patch('scheduler.set_wake_schedule', return_value={'enabled': True, 'time_valid': True, 'max_idle': 120, 'next_wakes': ['2026-12-20T02:00:00-05:00']}) as post_sched:
            res = scheduler.sync_frame_schedule(self.frame, self.store)
        self.assertTrue(res['ok'])
        self.assertEqual(post_sched.call_args.kwargs['times'], ['02:00'])
        self.assertFalse(res['schedule']['pending_sync'])
        self.assertEqual(res['schedule']['next_wakes'], ['2026-12-20T07:00:00Z'])

    def test_sync_keeps_pending_when_clock_stays_unsynced_but_allows_disable(self):
        self.store.update_schedule('living', {'enabled': True, 'mode': 'fixed', 'times': ['08:00']})
        unsynced = {'battery': {'percent': 70, 'charging': False}, 'firmware_version': '0.2.31', 'local_time': '1970-01-01T00:00:05', 'time_synced': False}
        with patch.object(scheduler, 'TIME_SYNC_RETRY_SECONDS', 0), \
             patch('scheduler.read_info', return_value=unsynced), \
             patch('scheduler.set_wake_schedule') as post_sched:
            res = scheduler.sync_frame_schedule(self.frame, self.store)
        self.assertFalse(res['ok'])
        self.assertEqual(res['reason'], 'clock_unsynced')
        self.assertTrue(res['schedule']['pending_sync'])
        post_sched.assert_not_called()

        # Disabling should still succeed immediately even if time_synced is False.
        self.store.update_schedule('living', {'enabled': False})
        with patch.object(scheduler, 'TIME_SYNC_RETRY_SECONDS', 0), \
             patch('scheduler.read_info', return_value=unsynced), \
             patch('scheduler.set_wake_schedule', return_value={'enabled': False, 'next_wakes': []}) as post_sched:
            res = scheduler.sync_frame_schedule(self.frame, self.store)
        self.assertTrue(res['ok'])
        self.assertFalse(res['schedule']['pending_sync'])
        post_sched.assert_called_once()


if __name__ == '__main__':
    unittest.main()
