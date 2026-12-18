"""One bounded DeepSeek fallback attempt, sharing watch budgets without Gemini accounting."""
from bot.services.round_runtime import timed_post
import asyncio
import base64
import binascii
from copy import copy
import hashlib
import json
import os
import re
import logging
from time import monotonic
from bot.services.chat_config import CHAT_IMAGE_MAX_BYTES, CHAT_IMAGE_MIME
from bot.services.gemini_keys import KeyPoolUnavailable
from bot.services.gemini_output import GeminiEmptyResponse, GeminiInvalidResponse
from bot.services.gemini_response import GeminiResponseDecoder
from bot.services.deepseek_contract import contract_prompt
import httpx

URL = 'https://api.deepseek.com/chat/completions'
FALLBACK_NOTE = '(鯨魚入替中)'
LOGGER = logging.getLogger(__name__)


def deepseek_configuration() -> tuple[str, str]:
    model = os.getenv('DEEPSEEK_MODEL', 'deepseek-flash').strip()
    enabled = os.getenv('DEEPSEEK_FALLBACK_ENABLED', 'true').lower() in {'1', 'true', 'yes'}
    key = os.getenv('DEEPSEEK_API_KEY', '').strip()
    return (key if enabled and re.fullmatch(r'[a-zA-Z0-9._-]{1,80}', model) else ''), model


class DeepSeekBlankResponse(KeyPoolUnavailable):
    """A paid but empty output, eligible for one budgeted repair."""


class DeepSeekFallback:
    def __init__(self, store, *, clock):
        self.store,self.db,self.clock=store,store.connection,clock
        self.key, self.model = deepseek_configuration()
        self.enabled = bool(self.key)
        try:self.daily_limit=max(0,int(os.getenv('DEEPSEEK_DAILY_LIMIT','24')))
        except ValueError:self.daily_limit=0
        self.key_id=hashlib.sha256(self.key.encode()).hexdigest()[:16]
        self.db.execute('CREATE TABLE IF NOT EXISTS deepseek_fallback_state ('
                        'key_id TEXT PRIMARY KEY,cooldown_until REAL NOT NULL,reason TEXT NOT NULL)')
        columns={r[1] for r in self.db.execute('PRAGMA table_info(llm_provider_requests)')}
        for name in ('detail','finish_reason'):
            if name not in columns:self.db.execute('ALTER TABLE llm_provider_requests ADD COLUMN '+name+" TEXT NOT NULL DEFAULT ''")
        self.db.execute("DELETE FROM deepseek_fallback_state WHERE reason='output'")
        self.db.commit()

    def usage(self):
        return self.db.execute('SELECT COUNT(*),COALESCE(SUM(r.input_tokens),0),COALESCE(SUM(r.total_tokens),0) '
            'FROM requests r JOIN llm_provider_requests p ON p.request_id=r.id '
            "WHERE p.provider='deepseek' AND r.started_at>?",(self.clock()-86400,)).fetchone()

    def cooldown(self):
        row=self.db.execute('SELECT cooldown_until FROM deepseek_fallback_state WHERE key_id=?',(self.key_id,)).fetchone()
        return max(0,int(row[0]-self.clock()+.999)) if row else 0

    def fail(self,reason,seconds=60):
        with self.db:self.db.execute('INSERT OR REPLACE INTO deepseek_fallback_state VALUES (?,?,?)',
                                    (self.key_id,self.clock()+seconds,reason))

    def record(self,request_id,kind,payload=None,detail=''):
        # Decoder interface: persist fixed outcome codes, never response bodies or prompts.
        detail=detail if detail in {'','json','schema','no_text','empty_reply','empty_cleaned','oversized','incomplete'} else ''
        with self.db:self.db.execute('UPDATE llm_provider_requests SET outcome=?,detail=? WHERE request_id=?',(kind,detail,request_id))

    @staticmethod
    def discard_learning(request):
        if request is None:return
        request.persona_learning=False
        for name in ('food_image_observation','mutations','memory_updates','persona_update','relationship_update','tone_update',
                     'experience_update','consolidation_update','requested_profile','episode_event_id',
                     'sibling_consultation','mood_update','mood_sticker_id'):
            setattr(request,name,None)
        request.speech_style = 'normal'

    def unavailable(self):
        if not self.enabled:return 'DeepSeek 尚未設定或已停用。'
        if self.cooldown():
            row=self.db.execute('SELECT reason FROM deepseek_fallback_state WHERE key_id=?',(self.key_id,)).fetchone()
            reason=row[0] if row else ''
            label={'http_401':'金鑰無效','http_402':'帳戶餘額不足','http_403':'存取被拒絕',
                   'http_429':'API 限流','network':'網路連線異常'}.get(reason,'API 服務異常')
            return f'DeepSeek 上次發生{label}，冷卻還剩 {self.cooldown()} 秒。'
        if self.usage()[0]>=self.daily_limit:
            return f'DeepSeek 本機滾動24小時額度已達 {self.usage()[0]}/{self.daily_limit} 次，可用 /ai action:quota（維運者） 查看。'
        return None

    def status(self):
        count,inputs,total=self.usage()
        state=self.unavailable() or '可備援'
        return (f'DeepSeek 圖文備援：{state} · `{self.model}`\n'
                f'滾動24小時 {count}/{self.daily_limit} 次，輸入 {inputs:,}／總計 {total:,} token；每輪一次，空回覆最多修復一次，每次均計入額度。')

    def payload(self,prepared):
        source=prepared.payload
        system='\n'.join(p.get('text','') for p in source.get('systemInstruction',{}).get('parts',[]))
        messages=[{'role':'system','content':system}]
        config=source['generationConfig']
        for turn in source['contents']:
            blocks=[];has_image=False
            for part in turn['parts']:
                if set(part)=={'text'} and isinstance(part['text'],str):
                    blocks.append({'type':'text','text':part['text']})
                elif set(part)=={'inlineData'} and turn['role']=='user':
                    image=part['inlineData']
                    if not isinstance(image,dict) or image.get('mimeType') not in CHAT_IMAGE_MIME:
                        raise ValueError('Unsupported image')
                    data=image.get('data')
                    if not isinstance(data,str) or len(data)>4*((CHAT_IMAGE_MAX_BYTES+2)//3):
                        raise ValueError('Invalid image size')
                    try:decoded=base64.b64decode(data,validate=True)
                    except (ValueError,binascii.Error):raise ValueError('Invalid image encoding') from None
                    if not decoded or len(decoded)>CHAT_IMAGE_MAX_BYTES:raise ValueError('Invalid image size')
                    detail='high' if config.get('mediaResolution')=='MEDIA_RESOLUTION_HIGH' else 'low'
                    blocks.append({'type':'image_url','image_url':{
                        'url':'data:'+image['mimeType']+';base64,'+data,'detail':detail}})
                    has_image=True
                else:
                    raise ValueError('Unsupported content part')
            messages.append({'role':'assistant' if turn['role']=='model' else 'user',
                             'content':blocks if has_image else '\n'.join(b['text'] for b in blocks)})
        payload={'model':self.model,'messages':messages,'stream':False,'max_tokens':min(1536,config.get('maxOutputTokens',1024)),
                 'thinking':{'type':'disabled'}}
        if config.get('responseJsonSchema'):
            # Keep every learning instruction/constraint, but avoid the provider's
            # JSON-mode whitespace substitution. Validate the JSON locally as before.
            messages[0]['content']+=contract_prompt(config['responseJsonSchema'])
        return payload

    async def generate(self,prepared,request_mode,event_request,*,client,budgets):
        deadline=monotonic()+25
        for attempt in range(2):
            try:
                return await self._generate_once(prepared,request_mode,event_request,
                    client=client,budgets=budgets,repair=bool(attempt),deadline=deadline)
            except DeepSeekBlankResponse:
                if attempt:
                    raise

    async def _generate_once(self,prepared,request_mode,event_request,*,client,budgets,repair,deadline):
        unavailable=self.unavailable()
        if unavailable:raise KeyPoolUnavailable(unavailable)
        if request_mode in budgets:
            limit,window=budgets[request_mode]
            if self.store.request_usage(self.clock(),request_mode,window)[0]>=limit:
                raise KeyPoolUnavailable('主動接話額度已用完，已停止 DeepSeek 備援；可用 /ai action:quota（維運者） 查看。')
        try:payload=self.payload(prepared)
        except ValueError:
            raise KeyPoolUnavailable('這次圖片或訊息格式無法送到 DeepSeek，請重新貼圖後再試。') from None
        if repair:
            payload['messages'][0]['content']+='\n上一次輸出為空白或reply為空。本次完整輸出上列JSON，reply必須非空；保留全部學習欄位與證據規則，不要只輸出空白。'
        remaining=deadline-monotonic()
        if remaining<=0:
            raise KeyPoolUnavailable('DeepSeek 空回覆修復已達整輪25秒上限，未再送出請求。')
        ident=self.store.reserve_request(self.clock(),request_mode,provider='deepseek',model=self.model)
        try:
            async with asyncio.timeout(remaining):
                response=await timed_post(client,URL,headers={'Authorization':'Bearer '+self.key},json=payload,timeout=remaining)
                response.raise_for_status()
            if len(response.content)>262144:raise ValueError("oversized")
            data=response.json()
            if not isinstance(data,dict):raise ValueError("schema")
            usage=data.get('usage') or {}
            if isinstance(usage,dict):self.store.record_request_usage(ident,{
                'promptTokenCount':usage.get('prompt_tokens'),'totalTokenCount':usage.get('total_tokens')})
            choice=data['choices'][0]
            if not isinstance(choice,dict):raise ValueError('schema')
            finish=choice.get('finish_reason')
            safe_finish=finish if finish in {'stop','length','content_filter','tool_calls','insufficient_system_resource'} else 'unknown'
            with self.db:self.db.execute('UPDATE llm_provider_requests SET finish_reason=? WHERE request_id=?',(safe_finish,ident))
            message=choice.get('message')
            if not isinstance(message,dict):raise ValueError('schema')
            text=message.get('content')
            LOGGER.info('DeepSeek response metadata: request=%s finish=%s chars=%s',ident,safe_finish,len(text) if isinstance(text,str) else 0)
            if finish=='content_filter':
                # Provider refusals are real responses, never transport outages or learning evidence.
                answer=text.strip() if isinstance(text,str) and text.strip() else 'DeepSeek 沒有提供這次內容的回覆，請換個方式提問。'
                self.discard_learning(event_request)
                self.record(ident,'refusal')
            else:
                if finish!='stop':raise ValueError('incomplete')
                if not isinstance(text,str) or not text.strip():raise ValueError('no_text')
                text=text.strip()
                if text.startswith('```'):
                    fenced=re.fullmatch(r'```(?:json)?\s*\n?(.*?)\n?```',text,re.S|re.I)
                    if fenced:text=fenced[1].strip()
                structured=bool(prepared.learn_event or prepared.learn_memory or prepared.classify_profile
                                or prepared.sibling_consultation or getattr(prepared,"food_image_dialogue",False))
                plain=False
                if structured:
                    try:json.loads(text)
                    except ValueError:
                        if text.startswith(('{','[')):raise ValueError('json') from None
                        plain=True
                if plain:
                    # JSON mode can return a natural reply/refusal. Display it once,
                    # but accept no event/memory/persona/relationship proposals.
                    answer=text
                    self.discard_learning(event_request)
                    self.record(ident,'text_fallback')
                else:
                    proposal=copy(event_request) if event_request is not None else None
                    answer=GeminiResponseDecoder(self).decode({'candidates':[{'content':{'parts':[{'text':text}]}}]},ident,prepared,proposal)
                    if event_request is not None:event_request.__dict__.update(proposal.__dict__)
            if getattr(prepared, 'music_plan', False) or answer.upper().rstrip('.。')=='SKIP':return answer
            answer=answer.removesuffix(FALLBACK_NOTE).rstrip()
            if len(answer)>1870:answer=answer[:1869]+'…'
            return answer+'\n\n'+FALLBACK_NOTE
        except asyncio.CancelledError:
            self.record(ident,'cancelled');raise
        except httpx.HTTPStatusError as exc:
            self.record(ident,'api_error')
            self.fail('http_'+str(exc.response.status_code),300 if exc.response.status_code in {401,402,403} else 60)
            raise KeyPoolUnavailable(f'DeepSeek API 回傳 HTTP {exc.response.status_code}。'+self.unavailable()) from None
        except (httpx.RequestError,TimeoutError):
            self.record(ident,'api_error');self.fail('network')
            raise KeyPoolUnavailable(self.unavailable()) from None
        except (ValueError,TypeError,KeyError,IndexError) as exc:
            code=str(exc) if str(exc) in {'json','schema','no_text','oversized','incomplete'} else 'schema'
            if isinstance(exc,GeminiEmptyResponse):code='no_text'
            self.record(ident,'invalid',detail=code)
            LOGGER.warning('DeepSeek output invalid: request=%s code=%s',ident,code)
            if code=='no_text':
                raise DeepSeekBlankResponse('DeepSeek 仍未提供有效回覆；未寫入學習資料，修復最多一次且每次計入額度。') from None
            raise KeyPoolUnavailable(f'DeepSeek 已回應，但回覆格式無法讀取（{code}）；本次不重送，也不啟動 API 故障冷卻。') from None
