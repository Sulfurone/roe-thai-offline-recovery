import struct
import unittest

from offline_environment import (EnvironmentSchedule, MatchWeather, NATIVE_WEATHER_IDS,
                                 WeatherDelivery, WeatherSchedule, environment_weather,
                                 synchronize_lobby_clock)


class EnvironmentScheduleTests(unittest.TestCase):
    def test_lobby_clock_uses_verified_tail_and_preserves_fixture(self):
        prefix = struct.pack('>III', 0, 1, 1) + b'opaque character record'
        for tail in (10, 18):
            source = prefix + bytes(tail)
            stamped = synchronize_lobby_clock(source, tail, 1700000000)
            self.assertEqual(stamped, prefix + struct.pack('>I', 1700000000) + bytes(tail - 4))
            self.assertEqual(source, prefix + bytes(tail))
        for body, tail in ((b'', 18), (prefix + bytes(18), 14),
                           (prefix + bytes(17) + b'X', 18),
                           (struct.pack('>III', 0, 1, 9) + bytes(10), 10)):
            with self.assertRaises(ValueError):
                synchronize_lobby_clock(body, tail, 1700000000)

    def test_arms_only_on_valid_current_map_position(self):
        schedule=EnvironmentSchedule(12,delay=1)
        self.assertFalse(schedule.observe(0x0dcd,bytes(16),now=10))
        self.assertFalse(schedule.observe(0x002a,bytes(15),now=10))
        invalid=struct.pack('>I3i',1,2_000_000,0,0)
        self.assertFalse(schedule.observe(0x002a,invalid,now=10))
        valid=struct.pack('>I3i',1,100,200,300)
        self.assertTrue(schedule.observe(0x002a,valid,now=10))
        self.assertEqual(schedule.armed_at,11)
        self.assertEqual(schedule.position_reports,1)

    def test_delivers_clock_once_after_delay(self):
        schedule=EnvironmentSchedule(12,delay=1.5)
        body=struct.pack('>I3i',1,100,200,300)
        schedule.observe(0x002a,body,now=20)
        self.assertIsNone(schedule.take(now=21.49,timestamp=1000))
        message,payload=schedule.take(now=21.5,timestamp=1000)
        self.assertEqual(message,0x4816)
        self.assertEqual(payload,struct.pack('>II',12,1000))
        self.assertIsNone(schedule.take(now=30,timestamp=1001))

    def test_rejects_unsafe_delay(self):
        for delay in (-.1,30.1):
            with self.assertRaises(ValueError):
                EnvironmentSchedule(12,delay)

    def test_weather_dto_matches_native_callback_fields(self):
        self.assertEqual(environment_weather(2,30),
                         (0x4817,struct.pack('>4I',0,2,30,0)))
        self.assertEqual(NATIVE_WEATHER_IDS,
                         frozenset((*range(1,23),24,25)))
        for weather_id in (0,23,26,2.0,True):
            with self.assertRaises(ValueError):
                environment_weather(weather_id,30)
        for transition in (-1,601,30.0,True):
            with self.assertRaises(ValueError):
                environment_weather(2,transition)

    def test_weather_waits_for_player_and_is_sent_once(self):
        schedule=WeatherSchedule(12,transition_seconds=15,delay=2)
        body=struct.pack('>I3i',1,100,200,300)
        self.assertTrue(schedule.observe(0x002a,body,now=20))
        self.assertIsNone(schedule.take(now=21.99))
        self.assertEqual(schedule.take(now=22),
                         (0x4817,struct.pack('>4I',0,12,15,0)))
        self.assertIsNone(schedule.take(now=30))

    def test_rain_to_cloudy_delivers_a_dry_preset_before_the_requested_blend(self):
        delivery = WeatherDelivery()
        rain = environment_weather(4, 30)
        cloudy = environment_weather(9, 30)
        self.assertEqual(delivery.request(rain, 10), rain)
        self.assertEqual(delivery.request(cloudy, 45), environment_weather(7, 1))
        self.assertIsNone(delivery.take(46))
        self.assertEqual(delivery.take(46.25), cloudy)
        self.assertIsNone(delivery.take(47))
        haze = environment_weather(11, 15)
        self.assertEqual(delivery.request(haze, 80), haze)

    def test_latest_weather_request_replaces_or_cancels_pending_weather(self):
        delivery = WeatherDelivery()
        storm = environment_weather(5, 15)
        cloudy = environment_weather(9, 0)
        haze = environment_weather(11, 15)
        self.assertEqual(delivery.request(storm, 10), storm)
        self.assertEqual(delivery.request(cloudy, 30), environment_weather(7, 1))
        self.assertIsNone(delivery.request(haze, 30.5))
        self.assertEqual(delivery.take(31.25), haze)

        self.assertEqual(delivery.request(storm, 60), storm)
        self.assertEqual(delivery.request(cloudy, 80), environment_weather(7, 1))
        self.assertEqual(delivery.request(storm, 80.5), storm)
        self.assertIsNone(delivery.take(82))

    def test_match_weather_starts_after_landing_and_defers_after_manual_change(self):
        weather=MatchWeather(13,2)
        self.assertIsNone(weather.tick(1000,None))
        self.assertIsNone(weather.tick(100,100))
        due=weather.next_change
        self.assertGreaterEqual(due,180)
        self.assertLessEqual(due,230)
        self.assertIsNone(weather.tick(due-.1,100))
        message,body=weather.tick(due,100)
        _,preset,transition,_=struct.unpack('>4I',body)
        self.assertEqual((message,transition),(0x4817,30))
        self.assertNotEqual(preset,2)
        weather.manual(due+1,3,15)
        self.assertGreaterEqual(weather.next_change,due+166)
        self.assertIsNone(weather.tick(weather.next_change-.1,100))


if __name__=='__main__':
    unittest.main()
