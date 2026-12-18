"""Wake transcription uses a local fake HTTP server, never real ASR or Discord."""
from __future__ import annotations

import asyncio
import io
import json
import unittest
import wave

from aiohttp import web
from aiohttp.test_utils import TestServer

from bot.services.wake_transcription import (
    PCM_BYTES_PER_SECOND, WakeTranscriptionBusy, WakeTranscriptionCancelled,
    WakeTranscriptionClient, WakeTranscriptionError, pcm_wav, strip_wake_prefix,
)


class PrefixTests(unittest.TestCase):
    def test_only_the_leading_known_wake_is_removed_and_digits_have_a_boundary(self):
        cases = [
            ('嘿四零一，幫我測試', '嘿四零一', '幫我測試'),
            ('嘿，401，幫我測試', '嘿四零一', '幫我測試'),
            ('OK 401, test this', 'OK四零一', 'test this'),
            ('ＯＫ　４０１，測試', 'OK四零一', '測試'),
            ('okay I-401: hello', 'OK四零一', 'hello'),
            ('嘿四〇一。', '嘿四零一', ''),
            ('我說嘿401，這句不能刪', '嘿四零一', '我說嘿401，這句不能刪'),
            ('嘿4010，不能當401', '嘿四零一', '嘿4010，不能當401'),
            ('嘿2501，不能換角色', '嘿四零一', '嘿2501，不能換角色'),
            ('OK 401，前綴不同', '嘿四零一', 'OK 401，前綴不同'),
            ('401，沒有前綴', None, '401，沒有前綴'),
        ]
        for text, phrase, result in cases:
            with self.subTest(text=text):
                self.assertEqual(strip_wake_prefix(text, phrase), result)

    def test_wav_is_complete_stereo_pcm_and_invalid_lengths_are_rejected(self):
        pcm = b'\x00\x10' * 1920
        with wave.open(io.BytesIO(pcm_wav(pcm)), 'rb') as audio:
            self.assertEqual((audio.getnchannels(), audio.getsampwidth(), audio.getframerate()), (2, 2, 48000))
            self.assertEqual(audio.readframes(audio.getnframes()), pcm)
        for pcm in (b'', b'x', 'not PCM', bytes(30*PCM_BYTES_PER_SECOND+4)):
            with self.subTest(kind=type(pcm)), self.assertRaises(ValueError):
                pcm_wav(pcm)

    def test_2501_cleanup_requires_its_selected_complete_prefix_and_preserves_remainder(self):
        cases = [
            ('嘿二五零一，幫我測試', '嘿二五零一', '幫我測試'),
            ('hey U-2501: hello', '嘿二五零一', 'hello'),
            ('嘿，二五〇一。', '嘿二五零一', ''),
            ('OK 2501, test this', 'OK二五零一', 'test this'),
            ('ＯＫ　Ｕ－２５０１，測試', 'OK二五零一', '測試'),
            ('okay 二五○一：你好！', 'OK二五零一', '你好！'),
            ('ＯＫ　２５０１：＂全形標點和文字＂', 'OK二五零一', '＂全形標點和文字＂'),
            ('我說嘿2501，這句不能刪', '嘿二五零一', '我說嘿2501，這句不能刪'),
            ('嘿25010，不能當2501', '嘿二五零一', '嘿25010，不能當2501'),
            ('2501，沒有前綴', '嘿二五零一', '2501，沒有前綴'),
            ('二五零一，沒有前綴', 'OK二五零一', '二五零一，沒有前綴'),
            ('嘿401，不能換角色', '嘿二五零一', '嘿401，不能換角色'),
            ('OK I-401，不能換角色', 'OK二五零一', 'OK I-401，不能換角色'),
            ('嘿I-2501，錯誤角色字母', '嘿二五零一', '嘿I-2501，錯誤角色字母'),
            ('OK 2501，前綴不同', '嘿二五零一', 'OK 2501，前綴不同'),
            ('嘿2501，前綴不同', 'OK二五零一', '嘿2501，前綴不同'),
            ('嘿2501，未指定角色仍維持401預設', None, '嘿2501，未指定角色仍維持401預設'),
            ('嘿2501，不接受未知喚醒詞', '嘿其他人', '嘿2501，不接受未知喚醒詞'),
        ]
        for text, phrase, expected in cases:
            with self.subTest(text=text, phrase=phrase):
                self.assertEqual(strip_wake_prefix(text, phrase), expected)


class ClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.statuses = []
        self.response = {'text': '嘿四零一，今天幫我測試', 'language': 'zh',
                         'model': 'synthetic-whisper', 'processing_seconds': .1}
        self.health = {'ready': True, 'busy': False, 'model': 'synthetic-whisper',
                       'device': 'cpu', 'max_audio_seconds': 60, 'private': 'do not expose'}
        self.entered = asyncio.Event()
        self.release = None

        async def transcribe(request):
            body = await request.read()
            self.calls.append({'query': dict(request.query), 'content_type': request.content_type, 'body': body})
            self.entered.set()
            if self.release is not None:
                await self.release.wait()
            status = self.statuses.pop(0) if self.statuses else 200
            if status == 302:
                return web.Response(status=302, headers={'Location': '/forbidden'})
            return web.json_response(self.response, status=status)

        async def health(request):
            return web.json_response(self.health)

        app = web.Application()
        app.router.add_get('/health', health)
        app.router.add_post('/transcribe', transcribe)
        self.server = TestServer(app)
        await self.server.start_server()
        # Shared-host regression runs can be briefly CPU-starved by other
        # model tests. The separate slow-request test verifies a tight timeout.
        self.client = WakeTranscriptionClient(str(self.server.make_url('')), timeout_seconds=10, retry_delay=0)
        self.pcm = b'\x00\x10' * (1920 * 10)

    async def asyncTearDown(self):
        if self.release is not None:
            self.release.set()
        await self.client.close()
        await self.server.close()

    async def test_health_is_explicit_lazy_and_only_returns_service_metadata(self):
        self.assertIsNone(self.client.http)
        result = await self.client.check_health()
        self.assertTrue(result['ready'])
        self.assertEqual(result['model'], 'synthetic-whisper')
        self.assertNotIn('private', result)
        self.assertFalse(self.calls)

    async def test_transcription_sends_only_language_and_memory_wav_with_no_diarization(self):
        result = await self.client.transcribe(self.pcm, wake_phrase='嘿四零一')
        self.assertEqual(result.raw_text, '嘿四零一，今天幫我測試')
        self.assertEqual(result.text, '今天幫我測試')
        self.assertFalse(result.empty)
        self.assertEqual(result.processing_seconds, .1)
        self.assertAlmostEqual(result.duration_seconds, .2)
        self.assertGreaterEqual(result.latency_seconds, 0)
        self.assertEqual(self.calls[0]['query'], {'language': 'zh'})
        self.assertEqual(self.calls[0]['content_type'], 'audio/wav')
        with wave.open(io.BytesIO(self.calls[0]['body'])) as audio:
            self.assertEqual(audio.readframes(audio.getnframes()), self.pcm)

    async def test_no_text_and_wake_only_are_empty_results_rather_than_service_errors(self):
        for text, reason in (('  ', 'no_text'), ('嘿401。', 'wake_only')):
            self.response['text'] = text
            result = await self.client.transcribe(self.pcm, wake_phrase='嘿四零一')
            self.assertTrue(result.empty)
            self.assertEqual(result.empty_reason, reason)
            self.assertEqual(result.text, '')

    async def test_2501_transcription_keeps_raw_text_and_cleans_only_selected_role(self):
        self.response['text'] = 'OK U-2501，請說明四零一剛剛的問題'
        result = await self.client.transcribe(self.pcm, wake_phrase='OK二五零一')
        self.assertEqual(result.raw_text, self.response['text'])
        self.assertEqual(result.text, '請說明四零一剛剛的問題')
        self.assertFalse(result.empty)
        self.assertEqual(self.calls[0]['query'], {'language': 'zh'})
        self.response['text'] = 'OK I-401，不能改派收件者'
        result = await self.client.transcribe(self.pcm, wake_phrase='OK二五零一')
        self.assertEqual(result.text, self.response['text'])

    async def test_2501_wake_only_is_empty_without_changing_401_default(self):
        self.response['text'] = '嘿Ｕ－２５０１。'
        result = await self.client.transcribe(self.pcm, wake_phrase='嘿二五零一')
        self.assertTrue(result.empty)
        self.assertEqual(result.empty_reason, 'wake_only')
        self.assertEqual(result.raw_text, self.response['text'])
        result = await self.client.transcribe(self.pcm)
        self.assertFalse(result.empty)
        self.assertEqual(result.text, self.response['text'])

    async def test_busy_service_retries_once_then_succeeds(self):
        self.statuses = [503, 200]
        await self.client.transcribe(self.pcm)
        self.assertEqual(len(self.calls), 2)

    async def test_busy_service_has_a_bounded_attempt_count(self):
        self.statuses = [503, 503, 200]
        with self.assertRaises(WakeTranscriptionBusy):
            await self.client.transcribe(self.pcm)
        self.assertEqual(len(self.calls), 2)
        self.assertFalse(self.client._busy)

    async def test_no_unbounded_queue_when_a_transcription_is_already_running(self):
        self.release = asyncio.Event()
        first = asyncio.create_task(self.client.transcribe(self.pcm))
        await self.entered.wait()
        with self.assertRaises(WakeTranscriptionBusy):
            await self.client.transcribe(self.pcm)
        self.assertEqual(len(self.calls), 1)
        self.release.set()
        await first

    async def test_invalid_session_before_request_does_not_send_audio(self):
        with self.assertRaises(WakeTranscriptionCancelled):
            await self.client.transcribe(self.pcm, still_valid=lambda: False)
        self.assertFalse(self.calls)
        self.assertIsNone(self.client.http)

    async def test_session_change_during_request_discards_the_response(self):
        self.release = asyncio.Event()
        valid = True
        task = asyncio.create_task(self.client.transcribe(self.pcm, still_valid=lambda: valid))
        await self.entered.wait()
        valid = False
        self.release.set()
        with self.assertRaises(WakeTranscriptionCancelled):
            await task
        self.assertFalse(self.client._busy)

    async def test_session_change_after_a_503_does_not_retry(self):
        self.statuses = [503, 200]
        with self.assertRaises(WakeTranscriptionCancelled):
            await self.client.transcribe(self.pcm, still_valid=lambda: not self.calls)
        self.assertEqual(len(self.calls), 1)

    async def test_close_cancels_http_inflight_and_prevents_new_requests(self):
        self.release = asyncio.Event()
        task = asyncio.create_task(self.client.transcribe(self.pcm))
        await self.entered.wait()
        await self.client.close()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(self.client.http.closed)
        self.assertFalse(self.client._busy)
        self.assertFalse(self.client._active)
        await self.client.close()
        with self.assertRaises(WakeTranscriptionError):
            await self.client.transcribe(self.pcm)

    async def test_redirect_and_http_errors_are_not_retried_or_followed(self):
        for status in (302, 400, 500):
            with self.subTest(status=status):
                count = len(self.calls)
                self.statuses = [status]
                with self.assertRaises(WakeTranscriptionError) as error:
                    await self.client.transcribe(self.pcm)
                self.assertEqual(error.exception.code, 'http_error')
                self.assertEqual(len(self.calls), count+1)

    async def test_invalid_response_payload_is_a_service_error_not_empty_success(self):
        for payload in ([], {}, {'text': 5}, {'text': 'hello', 'language': []},
                        {'text': 'hello', 'model': []}):
            self.response = payload
            with self.subTest(payload=payload), self.assertRaises(WakeTranscriptionError) as error:
                await self.client.transcribe(self.pcm)
            self.assertEqual(error.exception.code, 'invalid_response')

    async def test_unready_health_and_unsupported_language_fail_before_transcription(self):
        self.health['ready'] = False
        with self.assertRaises(WakeTranscriptionError):
            await self.client.check_health()
        with self.assertRaises(ValueError):
            await self.client.transcribe(self.pcm, language='unknown')
        self.assertFalse(self.calls)

    async def test_total_timeout_covers_a_slow_request(self):
        await self.client.close()
        self.client = WakeTranscriptionClient(str(self.server.make_url('')), timeout_seconds=.05)
        self.release = asyncio.Event()
        with self.assertRaises(WakeTranscriptionError) as error:
            await self.client.transcribe(self.pcm)
        self.assertEqual(error.exception.code, 'unavailable')
        self.assertFalse(self.client._busy)


if __name__ == '__main__':
    unittest.main()
