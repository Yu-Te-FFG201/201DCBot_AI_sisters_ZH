"""Memory inspection HTTP adapter; no write operations are exposed."""
import sqlite3
from pathlib import Path
from aiohttp import web
from bot.services.chat_identity import IDENTITIES, discord_address
from bot.application.memory_catalog import TABLES
from bot.runtime.workers import run_blocking, WorkerBusyError, WorkerClosedError

class MemoryRoutes:
    def __init__(self, inspector, *, static_dir):
        self.inspector = inspector
        self.static_dir = static_dir

    async def page(self, request):
        return web.FileResponse(self.static_dir / 'memory.html', headers={'Cache-Control': 'no-store'})

    async def script(self, request):
        return web.FileResponse(self.static_dir / 'memory.js', headers={'Cache-Control': 'no-store'})

    async def styles(self, request):
        return web.FileResponse(self.static_dir / 'memory.css', headers={'Cache-Control': 'no-store'})

    def bot_labels(self, role, guild_id):
        labels = []
        for key, (bot, _) in self.inspector.sources.items():
            if key not in IDENTITIES:
                continue
            guild = next((g for g in getattr(bot, 'guilds', ()) if str(g.id) == guild_id), None)
            address = discord_address(bot, guild, identity=IDENTITIES[key])
            labels.append({'key': key, 'name': address.name,
                           'role': '語音服務' if key == 'i401' else '音樂與管理'})
        return dict(bot=next(item for item in labels if item['key'] == role), bots=labels)

    async def mood(self, request):
        try:
            role = request.query.get('bot', 'i401')
            if role not in self.inspector.sources or role not in IDENTITIES:
                raise ValueError('未知機器人')
            bot, database = self.inspector.sources[role]
            guild = request.query.get('guild', '')
            if guild and (not guild.isdecimal() or not 0 < int(guild) < 2**63):
                raise ValueError('伺服器 ID 必須是有效數字')
            hours = int(request.query.get('hours', '24'))
            if hours not in {1,6,24,168,720}:
                raise ValueError('未知歷史時間範圍')
            names = {str(g.id):g.name for g in getattr(bot,'guilds',[])}
            result = await run_blocking(
                'inspection', self.inspector.inspection.read_mood, role, int(guild) if guild else None,
                hours, [int(value) for value in names], database=database,
            )
            result['bot'] = self.bot_labels(role, result['guild_id'])['bot']
            result['guild_names'] = names
            selected = next((g for g in getattr(bot,'guilds',[]) if str(g.id)==result['guild_id']),None)
            result['channel_names'] = {
                str(channel.id): channel.name for channel in
                [*getattr(selected,'channels',[]),*getattr(selected,'threads',[])]
            }
            return web.json_response(result, headers={'Cache-Control':'no-store'})
        except ValueError as exc:
            return web.json_response({'error':str(exc)}, status=400, headers={'Cache-Control':'no-store'})
        except (sqlite3.Error, WorkerBusyError, WorkerClosedError):
            return web.json_response({'error':'暫時無法讀取心情資料。'}, status=503,
                                     headers={'Cache-Control':'no-store'})

    async def data(self, request):
        try:
            role = request.query.get('bot', 'i401')
            if role not in self.inspector.sources or role not in IDENTITIES:
                raise ValueError('未知機器人')
            selected_bot, database = self.inspector.sources[role]
            table = request.query.get('table', '')
            if table and table not in TABLES:
                raise ValueError('未知資料分類')
            page = max(1, int(request.query.get('page', '1')))
            search = request.query.get('q', '')[:200]
            guild = request.query.get('guild', '')
            user = request.query.get('user', '')
            labels = self.bot_labels(role, guild)
            result = await run_blocking('inspection', self.inspector.read, table, page, search, guild, user, database=database)
            result.update(labels)
            result['shared_catalog'] = self.inspector.shared_database is not None
            result['shared_people'] = self.inspector.people_database is not None
            # Resolve cached Discord entities on the bot's own event loop.
            result['entities'] = {}
            for g in getattr(selected_bot, 'guilds', []):
                result['entities'][str(g.id)] = g.name
                for entity in [*g.channels, *g.members]:
                    result['entities'][str(entity.id)] = getattr(entity, 'display_name', entity.name)
            return web.json_response(result, headers={'Cache-Control': 'no-store'})
        except ValueError as exc:
            return web.json_response({'error': str(exc)}, status=400, headers={'Cache-Control': 'no-store'})
        except (sqlite3.Error, WorkerBusyError, WorkerClosedError) as exc:
            message = '資料庫暫時無法讀取，請稍後重試。'
            if isinstance(exc, sqlite3.OperationalError) and not Path(database).exists():
                message = '這台機器人尚未建立記憶庫。請確認已啟用這台機器人的 AI 聊天。'
            return web.json_response({'error': message, **labels}, status=503,
                                     headers={'Cache-Control': 'no-store'})
