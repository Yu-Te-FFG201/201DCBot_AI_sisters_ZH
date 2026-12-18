"""Synthetic PCM tests for wake capture; no Discord, network or ASR."""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace as NS
import unittest

from bot.services.wake_capture import PCM_BYTES_PER_SECOND, WakeCapture


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.now = 10.0
        self.capture = WakeCapture(clock=lambda: self.now)
        self.capture.enable(1, 2)
        self.user = NS(id=3, bot=False)
        self.other = NS(id=4, bot=False)
        self.voice = (1000).to_bytes(2, 'little', signed=True)*1920
        self.other_voice = (2000).to_bytes(2, 'little', signed=True)*1920
        self.silence = bytes(3840)

    def feed(self, *, user=None, pcm=None, count=1, voiced=None):
        for _ in range(count):
            self.capture.feed(1, 2, user or self.user, self.voice if pcm is None else pcm,
                              now=self.now, voiced=voiced)
            self.now += .02

    def event(self, **kwargs):
        return dict(id='wake-event', guild_id=1, channel_id=2, user_id=3,
                    target='i401', phrase='嘿四零一', audio_received_monotonic=self.now) | kwargs

    def begin(self):
        event = self.event()
        self.assertTrue(self.capture.begin(event, now=self.now))
        return event

    def finish(self):
        self.now += 4.1
        results = self.capture.tick(now=self.now)
        self.assertEqual(len(results), 1)
        return results[0]

    def test_only_waking_speaker_pcm_is_captured(self):
        self.feed(count=5)
        self.feed(user=self.other, pcm=self.other_voice, count=5)
        self.begin()
        self.feed(user=self.other, pcm=self.other_voice, count=6)
        self.feed(count=7)
        result = self.finish()
        self.assertEqual(result.user_id, 3)
        self.assertEqual(result.pcm.replace(self.voice, b'').strip(b'\0'), b'')
        self.assertNotIn(self.other_voice, result.pcm)
        self.assertTrue(result.followup_voice)
        self.assertEqual(result.reason, 'silence')
        self.assertTrue(self.capture.is_current(result))

    def test_preroll_is_bounded_and_keeps_immediate_followup(self):
        self.feed(count=200)
        self.begin()
        self.feed(count=10)
        result = self.finish()
        # At most two seconds of raw pre-roll plus the immediately following question.
        self.assertGreaterEqual(result.received_audio_seconds, 2.15)
        self.assertLessEqual(result.received_audio_seconds, 2.21)
        self.assertLessEqual(len(result.pcm), self.capture.capture_limit)

    def test_initial_window_allows_speaking_after_the_hit_cue(self):
        self.feed(count=5)
        self.begin()
        self.now += 1.8
        self.assertEqual(self.capture.tick(now=self.now), [])
        self.feed(count=30)
        self.now += 1.1
        self.assertEqual(self.capture.tick(now=self.now), [])
        self.now += .7
        result = self.capture.tick(now=self.now)[0]
        self.assertTrue(result.followup_voice)
        self.assertEqual(result.reason, 'silence')
        # Preserve the suppressed silence between wake and delayed question.
        self.assertIn(bytes(10000), result.pcm)

    def test_late_kws_emission_keeps_question_already_in_preroll(self):
        # A short wake+question can finish before the decoder emits its wake.
        # There may be no later packets, but the whole short utterance must be
        # offered to Whisper rather than discarded as "no question".
        self.feed(count=20)
        self.feed(pcm=self.other_voice, count=30)
        self.begin()
        result = self.finish()
        self.assertIn(self.other_voice, result.pcm)
        self.assertFalse(result.followup_voice)
        self.assertEqual(result.reason, 'no_followup')
        self.assertTrue(result.pcm)

    def test_no_followup_finishes_at_wait_timeout_without_other_speaker_extending_it(self):
        self.feed(count=5)
        self.begin()
        self.now += 3.8
        self.feed(user=self.other, count=3)
        self.assertEqual(self.capture.tick(now=self.now), [])
        self.now += .3
        result = self.capture.tick(now=self.now)[0]
        self.assertEqual(result.reason, 'no_followup')
        self.assertFalse(result.followup_voice)
        self.assertTrue(result.pcm)

    def test_maximum_duration_finishes_even_with_continuous_speech(self):
        self.feed(count=10)
        self.begin()
        for _ in range(1001):
            self.feed()
        results = self.capture.tick(now=self.now)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].reason, 'max_duration')
        self.assertLessEqual(len(results[0].pcm), self.capture.capture_limit)

    def test_late_sentence_is_not_attached_when_tick_was_delayed(self):
        self.feed(count=3)
        self.begin()
        self.now += 6
        self.capture.feed(1, 2, self.user, self.other_voice, now=self.now)
        result = self.capture.tick(now=self.now)[0]
        self.assertNotIn(self.other_voice, result.pcm)
        self.assertEqual(result.reason, 'no_followup')

    def test_bot_unknown_disabled_and_invalid_pcm_are_ignored(self):
        for user in (None, NS(id=7, bot=True), NS(bot=False), NS(id=True, bot=False)):
            self.assertFalse(self.capture.feed(1, 2, user, self.voice, now=self.now))
        self.assertFalse(self.capture.feed(1, 9, self.user, self.voice, now=self.now))
        for pcm in (b'x', b'', bytes(19204), 'not-bytes'):
            self.assertFalse(self.capture.feed(1, 2, self.user, pcm, now=self.now))
        self.assertEqual(self.capture.snapshot()['ring_users'], 0)

    def test_invalid_unprefixed_mismatched_target_or_stale_wakes_are_rejected(self):
        self.feed()
        for changes in ({'target': 'other', 'phrase': '嘿四零一'}, {'phrase': '四零一'},
                        {'target': 'u2501', 'phrase': '嘿四零一'},
                        {'target': 'u2501', 'phrase': '二五零一'},
                        {'phrase': 'OK二五零一'}, {'user_id': '3'},
                        {'audio_received_monotonic': self.now-3.1},
                        {'audio_received_monotonic': self.now+1}):
            event = self.event()
            event.update(changes)
            with self.subTest(changes=changes):
                self.assertFalse(self.capture.begin(event, now=self.now))
        self.assertEqual(self.capture.snapshot()['active_captures'], 0)

    def test_each_known_prefixed_role_is_preserved_in_result_and_metadata(self):
        for target, phrase in (('i401', '嘿四零一'), ('i401', 'OK四零一'),
                              ('u2501', '嘿二五零一'), ('u2501', 'OK二五零一')):
            with self.subTest(target=target, phrase=phrase):
                self.feed()
                event = self.event(target=target, phrase=phrase)
                self.assertTrue(self.capture.begin(event, now=self.now))
                # A queued event dict cannot change the selected role later.
                event['target'] = 'u2501' if target == 'i401' else 'i401'
                result = self.finish()
                self.assertEqual(result.target, target)
                self.assertEqual(result.phrase, phrase)
                self.assertEqual(result.metadata()['target'], target)

    def test_second_role_cannot_take_over_the_same_speakers_active_capture(self):
        self.feed()
        self.begin()
        self.now += .5
        self.assertFalse(self.capture.begin(
            self.event(target='u2501', phrase='OK二五零一'), now=self.now))
        result = self.finish()
        self.assertEqual(result.target, 'i401')
        self.assertEqual(result.phrase, '嘿四零一')
        self.assertEqual(self.capture.snapshot()['counters']['busy_speaker'], 1)

    def test_two_speakers_with_different_roles_keep_audio_and_recipients_separate(self):
        self.feed(count=3)
        self.feed(user=self.other, pcm=self.other_voice, count=3)
        self.assertTrue(self.capture.begin(self.event(), now=self.now))
        self.assertTrue(self.capture.begin(self.event(
            id='sister-event', user_id=4, target='u2501', phrase='嘿二五零一'), now=self.now))
        self.feed(count=4)
        self.feed(user=self.other, pcm=self.other_voice, count=4)
        self.now += 4.1
        results = {result.user_id: result for result in self.capture.tick(now=self.now)}
        self.assertEqual(results[3].target, 'i401')
        self.assertEqual(results[4].target, 'u2501')
        self.assertNotIn(self.other_voice, results[3].pcm)
        self.assertNotIn(self.voice, results[4].pcm)

    def test_capture_requires_that_speakers_preroll(self):
        self.feed(user=self.other)
        self.assertFalse(self.capture.begin(self.event(), now=self.now))
        self.assertEqual(self.capture.snapshot()['counters']['missing_preroll'], 1)

    def test_active_and_ready_captures_share_the_same_admission_bound(self):
        capture = WakeCapture(max_captures=1, clock=lambda: self.now)
        capture.enable(1, 2)
        capture.feed(1, 2, self.user, self.voice, now=self.now)
        capture.feed(1, 2, self.other, self.other_voice, now=self.now)
        self.assertTrue(capture.begin(self.event(), now=self.now))
        other = self.event()
        other['user_id'] = 4
        self.assertFalse(capture.begin(other, now=self.now))
        self.now += 5
        # Completion in feed stays bounded until tick drains it.
        capture.feed(1, 2, self.user, self.voice, now=self.now)
        capture.feed(1, 2, self.other, self.other_voice, now=self.now)
        self.assertFalse(capture.begin(other, now=self.now))
        self.assertEqual(capture.snapshot()['ready_clips'], 1)
        self.assertEqual(len(capture.tick(now=self.now)), 1)
        other['audio_received_monotonic'] = self.now
        self.assertTrue(capture.begin(other, now=self.now))

    def test_duplicate_wake_does_not_reset_or_extend_capture(self):
        self.feed()
        self.begin()
        self.now += .5
        self.assertFalse(self.capture.begin(self.event(), now=self.now))
        self.assertEqual(self.capture.snapshot()['counters']['busy_speaker'], 1)
        self.finish()

    def test_rings_are_bounded_by_people_bytes_and_idle_time(self):
        capture = WakeCapture(max_users=3, clock=lambda: self.now)
        capture.enable(1, 2)
        for user_id in range(10):
            capture.feed(1, 2, NS(id=user_id, bot=False), self.voice, now=self.now)
        self.assertEqual(capture.snapshot()['ring_users'], 3)
        for _ in range(250):
            capture.feed(1, 2, NS(id=9, bot=False), self.voice, now=self.now)
            self.now += .02
        self.assertLessEqual(capture.snapshot()['ring_bytes'], capture.ring_limit)
        self.now += 3
        capture.tick(now=self.now)
        self.assertEqual(capture.snapshot()['ring_bytes'], 0)

    def test_disable_drops_active_and_ready_and_invalidates_already_returned_result(self):
        self.feed()
        self.begin()
        result = self.finish()
        self.capture.disable(1, 2)
        self.assertFalse(self.capture.is_current(result))
        self.assertEqual(self.capture.snapshot()['ring_bytes'], 0)
        self.capture.enable(1, 2)
        self.assertFalse(self.capture.is_current(result))
        self.feed()
        self.begin()
        self.capture.disable(1, 2)
        self.now += 30
        self.assertEqual(self.capture.tick(now=self.now), [])

    def test_remove_user_drops_preroll_and_invalidates_results_without_affecting_others(self):
        self.feed()
        self.begin()
        result = self.finish()
        self.feed(user=self.other)
        self.capture.remove_user(1, 2, 3)
        self.assertFalse(self.capture.is_current(result))
        self.assertEqual(self.capture.snapshot()['ring_users'], 1)
        self.assertFalse(self.capture.begin(self.event(), now=self.now))

    def test_reset_and_close_invalidate_completed_work_and_prevent_revival(self):
        self.feed()
        self.begin()
        result = self.finish()
        self.capture.reset_channel(1, 2)
        self.assertFalse(self.capture.is_current(result))
        self.feed()
        self.begin()
        self.capture.close()
        self.assertFalse(self.capture.is_current(result))
        self.assertEqual(self.capture.tick(now=self.now), [])
        self.assertFalse(self.capture.feed(1, 2, self.user, self.voice, now=self.now))
        with self.assertRaises(RuntimeError):
            self.capture.enable(1, 2)

    def test_metadata_excludes_audio_and_voiced_override_controls_endpoint(self):
        self.feed(voiced=False)
        self.begin()
        self.feed(count=10, voiced=False)
        result = self.finish()
        self.assertNotIn('pcm', result.metadata())
        self.assertNotIn('pcm', repr(result))
        self.assertEqual(result.metadata()['audio_seconds'], len(result.pcm)/PCM_BYTES_PER_SECOND)
        self.assertFalse(result.followup_voice)
        self.assertFalse(self.capture.is_current(replace(result, token=(-1, -1))))

    def test_receive_time_cannot_go_backwards_or_be_nonfinite(self):
        self.feed()
        self.assertFalse(self.capture.feed(1, 2, self.user, self.voice, now=self.now-1))
        self.assertFalse(self.capture.feed(1, 2, self.user, self.voice, now=float('nan')))
        self.assertEqual(self.capture.snapshot()['counters']['out_of_order_packets'], 1)


if __name__ == '__main__':
    unittest.main()
