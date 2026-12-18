import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from bot.services.music_requests import MusicRequests, song_query
from bot.services.music_candidates import MusicCandidate, canonical_song, match_tracks, submitted_video_url
from bot.cogs.music import Music
from bot.services.chat_identity import U2501, I401
from bot.services.ytdlp_audio import YtdlpAudioResolver


RAIN = MusicCandidate('楊丞琳 - 雨愛 (Official MV)', 'https://www.youtube.com/watch?v=RainieYang1', '楊丞琳')
MUSE = MusicCandidate('Muse - Hysteria [Official Music Video]', 'https://www.youtube.com/watch?v=abcdefghijk', 'Muse')
OTHER = MusicCandidate('Def Leppard - Hysteria', 'https://www.youtube.com/watch?v=bcdefghijkl', 'Def Leppard')
TRAILER = MusicCandidate('Hysteria – Official Trailer', 'https://www.youtube.com/watch?v=cdefghijklm', 'Studio')
AMANO = MusicCandidate('天ノ弱(ama no jaku)／164 ft.GUMI', 'https://www.youtube.com/watch?v=2-zPY0vrpjQ',
                       '164', view_count=64000000)
AMANO_ALBUM = MusicCandidate('天ノ弱', 'https://www.youtube.com/watch?v=ULt7q0EdARo',
                             '164 - Topic', view_count=2500000)


def music_fixture(*tracks):
    return NS(chat_voice_channel=Mock(return_value=NS(id=50)),
              resolver=NS(search_music=AsyncMock(return_value=tracks)),
              enqueue_from_chat=AsyncMock(return_value=NS(title='雨愛')))


class CandidateTests(unittest.TestCase):
    def test_verified_localized_title_matches_original_and_featured_credit(self):
        title, artist = canonical_song('天之弱', '')
        self.assertEqual((title, artist), ('天ノ弱', '164'))
        self.assertEqual(match_tracks((AMANO_ALBUM, AMANO), title, artist), (AMANO_ALBUM,))
        self.assertEqual(match_tracks((AMANO_ALBUM, AMANO), title, artist, keep_versions=True), (AMANO_ALBUM, AMANO))
        self.assertEqual(canonical_song('天之弱', '某位翻唱者'), ('天ノ弱', '某位翻唱者'))

    def test_first_result_trailer_does_not_hide_the_actual_song(self):
        duplicate = MusicCandidate('Hysteria', 'https://www.youtube.com/watch?v=defghijklmn', 'Muse - Topic')
        self.assertEqual(match_tracks((TRAILER, OTHER, MUSE, duplicate), 'Hysteria', 'Muse'), (MUSE,))
        self.assertEqual(match_tracks((TRAILER, OTHER, MUSE), 'Hysteria'), (OTHER, MUSE))
        self.assertEqual(match_tracks((TRAILER,), 'Hysteria', 'Muse'), ())
        self.assertEqual(match_tracks((MUSE,), 'Muse Hysteria'), (MUSE,))

    def test_canonicalize_only_supported_single_video_links(self):
        self.assertEqual(submitted_video_url('https://youtu.be/abcdefghijk?t=12'), MUSE.url)
        self.assertEqual(submitted_video_url('https://www.bilibili.com/video/BV1xx411c7mD?p=2&share=1'),
                         'https://www.bilibili.com/video/BV1xx411c7mD?p=2')
        for url in ('https://youtube.com.evil.test/watch?v=abcdefghijk',
                    'http://127.0.0.1:40201/', 'file:///etc/passwd', 'https://youtube.com/playlist?list=123'):
            self.assertIsNone(submitted_video_url(url))

    def test_search_uses_bounded_flat_metadata_and_canonical_video_id(self):
        resolver = YtdlpAudioResolver()
        with patch('bot.services.ytdlp_audio.yt_dlp.YoutubeDL') as factory:
            ydl = factory.return_value.__enter__.return_value
            ydl.extract_info.return_value = {'entries': [
                {'id': 'abcdefghijk', 'title': 'Muse - Hysteria [Official Music Video]', 'channel': 'Muse',
                 'url': 'http://localhost:40201/'},
                {'id': 'abcdefghijk', 'title': 'Duplicate'},
                {'id': 'bcdefghijkl', 'title': 'Live stream', 'live_status': 'is_live'},
                {'id': 'not-a-video-id', 'title': 'Unsupported URL'},
            ]}
            self.assertEqual(resolver._search_music_sync('Muse Hysteria', 'youtube'), (MUSE,))
            self.assertEqual(factory.call_args.args[0]['extract_flat'], 'in_playlist')
            ydl.extract_info.assert_called_once_with('ytsearch8:Muse Hysteria', download=False)


class SongQueryTests(unittest.TestCase):
    def test_titles_and_youtube_requests(self):
        for text, query in [('我想點youtube的雨愛','雨愛'), ('幫我播放 YouTube 上的雨愛','雨愛'),
                            ('請播放「雨愛」','雨愛'), ('我要點歌 楊丞琳 雨愛','楊丞琳 雨愛'),
                            ('我想聽 如果可以','如果可以')]:
            self.assertEqual(song_query(text), query)

    def test_discussion_negation_and_missing_title(self):
        for text in ['如果我說我想點雨愛', '他說我想點雨愛', '不要播放雨愛',
                     '我想點雨愛但先不要播放', '你知道雨愛嗎', '「播放雨愛」是範例']:
            self.assertIsNone(song_query(text))
        self.assertEqual(song_query('我想點歌'), '')

    def test_non_music_imperatives_do_not_become_song_searches(self):
        for text in ('聽我說', '放輕鬆', '放假了', '點這裡', '請聽我說',
                     '我想放輕鬆', '幫我放下', '我想聽你說'):
            self.assertIsNone(song_query(text), text)
        for text in ('我想點youtube的雨愛', '請播放雨愛', '我想聽雨愛', '幫我放雨愛'):
            self.assertEqual(song_query(text), '雨愛')

    def test_titles_are_not_rejected_by_their_first_character(self):
        for text, title in (('我想聽下一站天后', '下一站天后'), ('我想聽心如刀割', '心如刀割'),
                            ('我想點假如', '假如'), ('幫我放下雨天', '下雨天'),
                            ('我想聽放下', '放下')):
            self.assertEqual(song_query(text), title)


class MusicRequestTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_title_gives_an_actionable_followup_format(self):
        music=music_fixture(RAIN)
        service=MusicRequests(NS(identity=U2501,bot=NS(get_cog=lambda name:music)))
        member=NS(bot=False,guild=NS(id=1))
        response=await service.execute(member,NS(),10,'我想點歌')
        self.assertIn('請回覆「播放＋歌名」', response.text)
        music.enqueue_from_chat.assert_not_awaited()
        response=await service.execute(member,NS(),11,'播放 雨愛')
        self.assertIn('已加入播放清單', response.text)
        self.assertEqual(music.enqueue_from_chat.await_args.args[-1], RAIN.url)

    async def test_normal_chat_never_invokes_music_even_in_voice(self):
        music=music_fixture()
        chat=NS(identity=U2501,bot=NS(get_cog=lambda name:music))
        service=MusicRequests(chat)
        member=NS(bot=False,guild=NS(id=1),voice=NS(channel=NS(id=10)))
        for source, text in enumerate(('聽我說', '放輕鬆', '放假了'), 100):
            self.assertIsNone(await service.execute(member,NS(),source,text))
        music.enqueue_from_chat.assert_not_awaited()

    async def test_only_2501_humans_execute_once(self):
        music = music_fixture(RAIN)
        chat = NS(identity=U2501, bot=NS(get_cog=lambda name:music))
        service = MusicRequests(chat)
        member = NS(bot=False,guild=NS(id=1))
        channel=NS()
        self.assertIn('已加入', (await service.execute(member,channel,10,'我想點youtube的雨愛')).text)
        await service.execute(member,channel,10,'我想點youtube的雨愛')
        music.enqueue_from_chat.assert_awaited_once_with(member, channel, RAIN.url,
                                                        expected_voice_channel=music.chat_voice_channel.return_value)
        chat.identity=I401
        self.assertIsNone(await service.execute(member,channel,11,'我想點雨愛'))
        chat.identity=U2501;member.bot=True
        self.assertIsNone(await service.execute(member,channel,12,'我想點雨愛'))

    async def test_real_queue_path_starts_idle_and_preserves_playing_track(self):
        for occupied in (False,True):
            voice=NS(is_playing=lambda:occupied,is_paused=lambda:False)
            guild=NS(me=NS(),voice_client=voice)
            target=NS(permissions_for=lambda member:NS(view_channel=True,connect=True,speak=True))
            voice.channel=target
            member=NS(id=7,guild=guild,voice=NS(channel=target),display_name='真人')
            channel=NS(guild=guild)
            info=NS(title='雨愛')
            cog=Music.__new__(Music)
            from bot.application.music import MusicApplication
            from bot.cogs.music import DEFAULT_VOLUME, QueuedTrack
            cog.application=MusicApplication(cog, default_volume=DEFAULT_VOLUME, track_factory=QueuedTrack)
            cog.bot=NS();cog.resolver=NS(resolve=AsyncMock(return_value=info))
            current=NS() if occupied else None
            state=NS(queue=[],current=current)
            cog.get_state=lambda guild:state
            cog.cancel_idle_disconnect=Mock();cog.play_next=AsyncMock()
            with patch('bot.cogs.music.ensure_voice_channel',new=AsyncMock(return_value=voice)) as connect:
                self.assertIs(await cog.enqueue_from_chat(member,channel,'雨愛'), info)
            self.assertEqual(len(state.queue),1)
            self.assertIs(state.current,current)
            self.assertEqual(cog.play_next.await_count,0 if occupied else 1)
            connect.assert_awaited_once_with(cog.bot,target,allow_move=False)

    async def test_voice_connection_failure_reports_failure_not_success(self):
        import discord
        music=music_fixture(RAIN)
        music.enqueue_from_chat.side_effect=discord.ClientException('synthetic')
        service=MusicRequests(NS(identity=U2501,bot=NS(get_cog=lambda name:music)))
        result=await service.execute(NS(bot=False,guild=NS(id=1)),NS(),20,'我想點雨愛')
        self.assertIn('未能', result.text)
        self.assertNotIn('已加入', result.text)

    def conversation(self, *tracks, action='recommend', clock=lambda: 1):
        music = music_fixture(*tracks)
        generate = AsyncMock(return_value=json.dumps({'action': action, 'title': 'Hysteria', 'artist': 'Muse'}))
        chat = NS(identity=U2501, bot=NS(get_cog=lambda _: music),
                  gemini=NS(generate=generate, routing=NS(get=lambda *_: 'openai')))
        guild = NS(id=1)
        return MusicRequests(chat, clock=clock), music, NS(bot=False, id=7, guild=guild), NS(id=10, guild=guild)

    async def test_delivered_recommendation_is_played_once_only_on_explicit_followup(self):
        service, music, member, channel = self.conversation(TRAILER, OTHER, MUSE)
        reply = await service.execute(member, channel, 100, '那你給我推薦一首搖滾樂吧 咖啡先放一放')
        self.assertIn('Hysteria', reply.text)
        self.assertEqual(reply.choices, (MUSE,))
        music.enqueue_from_chat.assert_not_awaited()
        self.assertFalse(service.is_followup(member, channel, '播放它'))
        service.delivered(member, channel, NS(id=200), reply)
        self.assertTrue(service.is_followup(member, channel, '播放它'))
        reply = await service.execute(member, channel, 201, '播放它')
        self.assertIn('已加入', reply.text)
        music.resolver.search_music.assert_awaited_once_with('Muse Hysteria', 'youtube')
        music.enqueue_from_chat.assert_awaited_once_with(member, channel, MUSE.url,
                                                        expected_voice_channel=music.chat_voice_channel.return_value)

    async def test_natural_followup_preserves_candidates_then_plays_verified_url(self):
        service, music, member, channel = self.conversation(OTHER, MUSE, action='search')
        generate = service.chat.gemini.generate
        generate.return_value = json.dumps({'action': 'search', 'title': 'Hysteria', 'artist': ''})
        found = await service.execute(member, channel, 100, '搜尋《Hysteria》')
        service.delivered(member, channel, NS(id=200), found)
        generate.return_value = json.dumps({'reply': '是第一首', 'play_url': None})
        confirmation = await service.execute(member, channel, 201, '應該是第一首吧？', reference_id=200)
        service.delivered(member, channel, NS(id=300), confirmation)
        music.enqueue_from_chat.assert_not_awaited()
        generate.return_value = json.dumps({'reply': '好', 'play_url': OTHER.url})
        self.assertTrue(service.is_followup(member, channel, '放看看第一首吧'))
        played = await service.execute(member, channel, 301, '放看看第一首吧', reference_id=300)
        self.assertIn('已加入', played.text)
        data = json.loads(generate.await_args.args[0][0]['parts'][0]['text'])
        self.assertIn('應該是第一首', data['previous'])
        music.enqueue_from_chat.assert_awaited_once_with(member, channel, OTHER.url,
                                                        expected_voice_channel=music.chat_voice_channel.return_value)

    async def test_followup_url_must_come_from_candidates_or_pasted_link(self):
        service, music, member, channel = self.conversation(MUSE)
        found = await service.execute(member, channel, 100, '推薦一首歌')
        service.delivered(member, channel, NS(id=200), found)
        generate = service.chat.gemini.generate
        generate.return_value = json.dumps({'reply': '好', 'play_url': OTHER.url})
        await service.execute(member, channel, 201, '放看看第一首吧', reference_id=200)
        music.enqueue_from_chat.assert_not_awaited()
        await service.execute(member, channel, 202, '應該是第一首吧？', reference_id=200)
        music.enqueue_from_chat.assert_not_awaited()
        played = await service.execute(member, channel, 203, f'可以把這個連結播放一下嗎？ {OTHER.url}')
        self.assertIn('已加入', played.text)
        self.assertEqual(music.enqueue_from_chat.await_args.args[-1], OTHER.url)

    async def test_reply_to_ordinary_chat_resolves_song_without_using_its_search_link(self):
        service, music, member, channel = self.conversation(TRAILER, OTHER, MUSE, action='play')
        quote = '對，是 Muse 的〈Hysteria〉。搜尋頁：https://www.youtube.com/results?search_query=Muse'
        for ident, request in enumerate(('播放看看？', '我是指，幫我播放這首歌看看'), 301):
            with self.subTest(request=request):
                played = await service.execute(member, channel, ident, request, reference_id=200, quoted_reply=quote)
                self.assertIn('已加入', played.text)
                self.assertEqual(music.enqueue_from_chat.await_args.args[-1], MUSE.url)
        self.assertEqual(music.resolver.search_music.await_count, 2)

    async def test_bare_play_without_context_and_invented_quoted_title_do_not_search(self):
        service, music, member, channel = self.conversation(MUSE, action='play')
        reply = await service.execute(member, channel, 301, '播放看看？')
        self.assertIn('你想播哪一首', reply.text)
        reply = await service.execute(member, channel, 302, '播放看看？', reference_id=200,
                                      quoted_reply='我推薦 Muse 的〈Starlight〉。')
        self.assertIn('還沒確定', reply.text)
        music.resolver.search_music.assert_not_awaited()
        music.enqueue_from_chat.assert_not_awaited()

    async def test_localized_title_plays_verified_video_without_model(self):
        service, music, member, channel = self.conversation(AMANO)
        reply = await service.execute(member, channel, 100, '我想聽天之弱~~~')
        self.assertIn('已加入播放清單', reply.text)
        music.resolver.search_music.assert_awaited_once_with('164 天ノ弱', 'youtube')
        music.enqueue_from_chat.assert_awaited_once_with(member, channel, AMANO.url,
                                                        expected_voice_channel=music.chat_voice_channel.return_value)
        service.chat.gemini.generate.assert_not_awaited()

    async def test_most_viewed_followup_continues_failed_lookup_and_reads_or_plays_as_requested(self):
        service, music, member, channel = self.conversation()
        failed = await service.execute(member, channel, 100, '我想聽天之弱~~~')
        self.assertIn('找不到能核對', failed.text)
        service.delivered(member, channel, NS(id=200), failed)
        music.resolver.search_music.return_value = (AMANO_ALBUM, AMANO)
        title_only = '我也不確定，可以幫我找播放次數最高的版本嗎？'
        self.assertTrue(service.is_followup(member, channel, title_only))
        found = await service.execute(member, channel, 201, title_only, reference_id=200)
        self.assertIn('相符候選中播放次數最高', found.text)
        self.assertEqual(found.choices, (AMANO,))
        music.enqueue_from_chat.assert_not_awaited()
        service.delivered(member, channel, NS(id=300), found)
        reply = await service.execute(member, channel, 301, '對，幫我播放他', reference_id=300)
        self.assertIn('已加入播放清單', reply.text)
        self.assertEqual(music.enqueue_from_chat.await_args.args[-1], AMANO.url)

    async def test_search_and_play_requests_skip_confirmation_but_missing_views_do_not_guess(self):
        service, music, member, channel = self.conversation()
        failed = await service.execute(member, channel, 100, '我想聽天之弱~~~')
        service.delivered(member, channel, NS(id=200), failed)
        request = '我也不確定，可以幫我找播放次數最高的播放嗎？'
        unknown = MusicCandidate('天ノ弱', AMANO_ALBUM.url, '164 - Topic')
        music.resolver.search_music.return_value = (unknown, AMANO)
        reply = await service.execute(member, channel, 201, request, reference_id=200)
        self.assertIn('無法確定哪個最高', reply.text)
        music.enqueue_from_chat.assert_not_awaited()
        service.delivered(member, channel, NS(id=300), reply)
        music.resolver.search_music.return_value = (AMANO_ALBUM, AMANO)
        reply = await service.execute(member, channel, 301, request, reference_id=300)
        self.assertIn('已加入播放清單', reply.text)
        self.assertEqual(music.enqueue_from_chat.await_args.args[-1], AMANO.url)
        service.chat.gemini.generate.assert_not_awaited()

    async def test_read_only_search_keeps_choices_and_no_match_never_autoplays(self):
        service, music, member, channel = self.conversation(TRAILER, OTHER, MUSE, action='search')
        service.chat.gemini.generate.return_value = json.dumps({'action': 'search', 'title': 'Hysteria', 'artist': ''})
        reply = await service.execute(member, channel, 100, '搜尋《Hysteria》')
        self.assertEqual(reply.choices, (OTHER, MUSE))
        service.delivered(member, channel, NS(id=200), reply)
        self.assertIn('想要哪一首', (await service.execute(member, channel, 201, '播放它')).text)
        music.enqueue_from_chat.assert_not_awaited()
        self.assertIn('已加入', (await service.execute(member, channel, 202, '播放第 2 首')).text)
        self.assertEqual(music.enqueue_from_chat.await_args.args[-1], MUSE.url)
        music.enqueue_from_chat.reset_mock()
        music.resolver.search_music.return_value = (TRAILER,)
        reply = await service.execute(member, channel, 203, '播放完全沒有匹配的曲名')
        self.assertIn('找不到能核對', reply.text)
        music.enqueue_from_chat.assert_not_awaited()

    async def test_typo_can_use_ranked_music_result_and_skip_unrequested_trailer(self):
        service, music, member, channel = self.conversation(TRAILER, MUSE)
        reply = await service.execute(member, channel, 100, '我想聽 Hystera')
        self.assertIn('已加入', reply.text)
        self.assertEqual(music.enqueue_from_chat.await_args.args[-1], MUSE.url)

    async def test_reply_with_theme_hint_continues_only_the_original_users_play_request(self):
        service, music, member, channel = self.conversation()
        failed = await service.execute(member, channel, 100, '我想聽 Wing of theve')
        service.delivered(member, channel, NS(id=200), failed)
        candidate = MusicCandidate('Wings of Theve - Ace Combat 8 Main Theme', MUSE.url, 'Music Channel')
        music.resolver.search_music.return_value = (TRAILER, candidate)
        hint = 'ace combat 8的主題曲'
        other = NS(bot=False, id=8, guild=member.guild)
        self.assertIsNone(await service.execute(other, channel, 201, hint, reference_id=200))
        self.assertIsNone(await service.execute(member, channel, 202, hint, reference_id=199))
        self.assertIsNone(await service.execute(member, channel, 203, '先不要播放這首主題曲', reference_id=200))
        music.enqueue_from_chat.assert_not_awaited()
        reply = await service.execute(member, channel, 204, hint, reference_id=200)
        self.assertIn('已加入', reply.text)
        music.resolver.search_music.assert_awaited_with('ace combat 8 主題曲', 'youtube')
        self.assertEqual(music.enqueue_from_chat.await_args.args[-1], candidate.url)

    async def test_direct_play_queues_first_relevant_result_without_asking_for_a_version(self):
        unrelated = MusicCandidate('Super Mega Gay | Official Trailer', TRAILER.url, 'Studio')
        highest = MusicCandidate('Super Mega Gay | One More Lawn | 歌詞翻譯', MUSE.url, 'shelly')
        other = MusicCandidate('Super Mega Gay (Lyrics) - ONE MORE LAWN', OTHER.url, 'Amazon Noir Beats')
        service, music, member, channel = self.conversation(unrelated, highest, other)
        reply = await service.execute(member, channel, 100, '播放 Super mega gay')
        self.assertIn('已加入播放清單', reply.text)
        music.enqueue_from_chat.assert_awaited_once_with(member, channel, highest.url,
                                                        expected_voice_channel=music.chat_voice_channel.return_value)
        service.chat.gemini.generate.assert_not_awaited()

    async def test_scoped_expiring_offer_and_wrong_reference_never_search_for_pronoun(self):
        clock = Mock(return_value=10)
        service, music, member, channel = self.conversation(MUSE, clock=clock)
        reply = await service.execute(member, channel, 100, '推薦一首歌')
        service.delivered(member, channel, NS(id=200), reply)
        another = NS(bot=False, id=8, guild=member.guild)
        another_channel = NS(id=11, guild=member.guild)
        self.assertFalse(service.is_followup(another, channel, '播放它'))
        self.assertFalse(service.is_followup(member, another_channel, '播放它'))
        self.assertIn('找不到', (await service.execute(member, channel, 201, '播放它', reference_id=199)).text)
        clock.return_value = 311
        self.assertIn('找不到', (await service.execute(member, channel, 202, '播放它')).text)
        music.resolver.search_music.assert_awaited_once()
        music.enqueue_from_chat.assert_not_awaited()

    async def test_play_delegation_can_choose_but_read_only_can_never_escalate(self):
        service, music, member, channel = self.conversation(TRAILER, OTHER, MUSE, action='play')
        self.assertIn('已加入', (await service.execute(member, channel, 100, '隨便播一首 Muse')).text)
        music.enqueue_from_chat.assert_awaited_once()
        self.assertEqual(music.enqueue_from_chat.await_args.args[-1], MUSE.url)
        music.enqueue_from_chat.reset_mock()
        music.resolver.search_music.reset_mock()
        for ident, text in enumerate(('推薦一首搖滾歌，不要直接播放', '幫我搜尋一首搖滾歌'), 101):
            reply = await service.execute(member, channel, ident, text)
            self.assertIn('還沒確定', reply.text)
        music.resolver.search_music.assert_not_awaited()
        music.enqueue_from_chat.assert_not_awaited()

    async def test_unsupported_or_hallucinated_urls_do_not_reach_resolver(self):
        service, music, member, channel = self.conversation(MUSE, action='play')
        service.chat.gemini.generate.return_value = json.dumps({'action': 'play', 'title': 'https://127.0.0.1/', 'artist': ''})
        self.assertIn('還沒確定', (await service.execute(member, channel, 100, '隨便播一首 Muse')).text)
        self.assertIn('請提供單首', (await service.execute(member, channel, 101, '播放 http://127.0.0.1/')).text)
        music.resolver.search_music.assert_not_awaited()
        music.enqueue_from_chat.assert_not_awaited()

    async def test_no_voice_or_different_bot_channel_does_not_search(self):
        cog=Music.__new__(Music)
        cog.resolver=NS(resolve=AsyncMock())
        guild=NS(me=NS(),voice_client=NS(channel=object()))
        channel=NS(guild=guild)
        member=NS(guild=guild,voice=None)
        with self.assertRaises(RuntimeError):
            await cog.enqueue_from_chat(member,channel,'雨愛')
        member.voice=NS(channel=NS(permissions_for=lambda member:NS(view_channel=True,connect=True,speak=True)))
        with self.assertRaises(RuntimeError):
            await cog.enqueue_from_chat(member,channel,'雨愛')
        cog.resolver.resolve.assert_not_awaited()

    async def test_voice_change_during_catalog_search_cannot_enqueue_in_new_room(self):
        cog = Music.__new__(Music)
        cog.resolver = NS(resolve=AsyncMock())
        guild = NS(me=NS(), voice_client=None)
        channel = NS(guild=guild)
        original = NS(id=10)
        moved = NS(id=11, permissions_for=lambda _: NS(view_channel=True, connect=True, speak=True))
        member = NS(guild=guild, voice=NS(channel=moved))
        with self.assertRaisesRegex(RuntimeError, '離開原本'):
            await cog.enqueue_from_chat(member, channel, MUSE.url, expected_voice_channel=original)
        cog.resolver.resolve.assert_not_awaited()
