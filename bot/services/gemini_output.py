"""Output diagnostics without saving prompts, generated text or credentials."""
import logging
import sqlite3
from time import time

LOGGER = logging.getLogger(__name__)


class GeminiEmptyResponse(ValueError):
    pass


class GeminiInvalidResponse(ValueError):
    pass


class GeminiOutputLog:
    def __init__(self, connection, *, clock=time):
        self.connection, self.clock = connection, clock
        connection.execute('CREATE TABLE IF NOT EXISTS gemini_response_outcomes ('
                           'request_id INTEGER PRIMARY KEY, recorded_at REAL NOT NULL, '
                           'kind TEXT NOT NULL, detail TEXT NOT NULL, finish_reason TEXT NOT NULL, '
                           'block_reason TEXT NOT NULL)')
        connection.commit()

    def record(self, request_id, kind, payload=None, detail=''):
        assert kind in {'answer','skip','empty','invalid','api_error'}
        payload = payload if isinstance(payload,dict) else {}
        candidates = payload.get('candidates')
        candidate = candidates[0] if isinstance(candidates,list) and candidates and isinstance(candidates[0],dict) else {}
        feedback = payload.get('promptFeedback')
        feedback = feedback if isinstance(feedback,dict) else {}
        allowed = {'STOP','MAX_TOKENS','SAFETY','RECITATION','OTHER','BLOCKLIST','PROHIBITED_CONTENT',
                   'SPII','MALFORMED_FUNCTION_CALL','UNEXPECTED_TOOL_CALL','FINISH_REASON_UNSPECIFIED'}
        finish = candidate.get('finishReason','')
        finish = finish if isinstance(finish,str) and finish in allowed else ('OTHER' if finish else '')
        block = feedback.get('blockReason','')
        block = block if isinstance(block,str) and block in allowed else ('OTHER' if block else '')
        allowed_details = {'','no_candidates','no_text','empty_reply','empty_cleaned','json','schema','network',
                           *('http_'+str(x) for x in (400,401,403,404,408,429,500,502,503,504))}
        detail = detail if detail in allowed_details else ''
        try:
            with self.connection:
                self.connection.execute('DELETE FROM gemini_response_outcomes WHERE recorded_at<=?',
                                        (self.clock()-86400,))
                self.connection.execute('INSERT OR REPLACE INTO gemini_response_outcomes VALUES (?,?,?,?,?,?)',
                                        (request_id,self.clock(),kind,detail,finish,block))
                self.connection.execute('DELETE FROM gemini_response_outcomes WHERE request_id NOT IN '
                                        '(SELECT request_id FROM gemini_response_outcomes ORDER BY recorded_at DESC LIMIT 10000)')
        except sqlite3.Error:
            LOGGER.warning('Unable to record Gemini output metadata')
        if kind in {'empty','invalid'}:
            LOGGER.warning('Gemini output %s: detail=%s finish=%s block=%s',kind,detail,finish,block)

    def summary(self):
        counts = dict(self.connection.execute('SELECT kind,COUNT(*) FROM gemini_response_outcomes '
                                             'WHERE recorded_at>? GROUP BY kind',(self.clock()-86400,)))
        labels = {'answer':'文字回覆','skip':'選擇安靜','empty':'空回覆','invalid':'格式異常','api_error':'API 嘗試失敗'}
        return '近24小時各次API嘗試結果：'+'、'.join(f'{label} {counts.get(kind,0)}' for kind,label in labels.items())+'。'
