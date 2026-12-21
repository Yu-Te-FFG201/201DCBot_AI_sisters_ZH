"""Memory inspection and local-network review HTTP adapter."""
import sqlite3
from ipaddress import ip_address, ip_network
from urllib.parse import urlsplit
from pathlib import Path
from aiohttp import web
from bot.services.chat_identity import IDENTITIES, discord_address
from bot.application.memory_catalog import TABLES
from bot.runtime.workers import run_blocking, WorkerBusyError, WorkerClosedError

LAN_NETWORKS = tuple(ip_network(value) for value in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "::1/128", "fc00::/7",
))


def is_lan_address(value):
    try:
        address = ip_address(value)
    except (TypeError, ValueError):
        return False
    if getattr(address, "ipv4_mapped", None) is not None:
        address = address.ipv4_mapped
    return any(address in network for network in LAN_NETWORKS)


def is_direct_lan(request):
    # Do not authorize requests arriving through a reverse proxy or public hostname.
    if any(name.lower() == "forwarded" or name.lower().startswith("x-forwarded-")
           or name.lower() == "x-real-ip" for name in request.headers):
        return False
    try:
        url = urlsplit("//" + request.host)
        host = url.hostname
        if url.username or url.password or url.path or url.query or url.fragment:
            return False
    except ValueError:
        return False
    return is_lan_address(request.remote) and (host == "localhost" or is_lan_address(host))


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

    async def review(self, request):
        if not is_direct_lan(request):
            return web.json_response({"error": "請從區域網路或本機直接開啟記憶檢查室"}, status=403)
        if (request.headers.get("Origin") != f"{request.scheme}://{request.host}"
                or request.content_type != "application/json"):
            return web.json_response({"error": "請從記憶檢查室送出同來源裁決"}, status=403)
        try:
            body = await request.json()
            role = body["bot"]
            bot, _ = self.inspector.sources[role]
            guild, user = int(body["guild_id"]), int(body["user_id"])
            fact, status, note = body["fact"], body["status"], body.get("note", "")
            if not (0 < guild < 2**63 and 0 < user < 2**63 and isinstance(fact,str)
                    and 0 < len(fact) <= 160 and isinstance(status,str) and isinstance(note,str)):
                raise ValueError("無效的記憶資料")
            chat = bot.get_cog("GeminiChat")
            if chat is None:
                return web.json_response({"error": "聊天服務尚未就緒"}, status=503)
            chat.personal_memory.review(guild,user,fact,status,note)
            return web.json_response({"ok": True}, headers={"Cache-Control":"no-store"})
        except (KeyError, AttributeError, TypeError, ValueError):
            return web.json_response({"error": "無效的記憶裁決"}, status=400)
        except sqlite3.Error:
            return web.json_response({"error": "記憶資料庫暫時無法寫入"}, status=503)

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
            if table == 'chat_memories':
                chat = getattr(selected_bot, 'get_cog', lambda _: None)('GeminiChat')
                for row in result.get('rows', []):
                    if chat is not None:
                        review = chat.personal_memory.confidence.details(int(row['guild_id']),int(row['user_id']),row['fact'])
                    else:
                        review = dict(score=40,status='pending',basis='等待來源審核',note='')
                    row['review'] = review
                result['review_enabled'] = is_direct_lan(request) and chat is not None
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
