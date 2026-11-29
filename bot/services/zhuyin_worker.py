"""Isolated, bounded libchewing conversion. No network or personal IME history."""
import ctypes as C
import ctypes.util
import contextlib
import json
import os
import re
import sys
import tempfile
from collections import Counter

KEYS = dict(zip('1qaz2wsxedcrfv5tgbyhnujm8ik,9ol.0p;/-',
                'ㄅㄆㄇㄈㄉㄊㄋㄌㄍㄎㄏㄐㄑㄒㄓㄔㄕㄖㄗㄘㄙㄧㄨㄩㄚㄛㄜㄝㄞㄟㄠㄡㄢㄣㄤㄥㄦ'))
TONES = '3467'
MAX_SYLLABLES = 24


def extends_composition(before, after, key):
    # The IME may reorder symbols, but must not silently drop or overwrite one.
    return Counter(after) == Counter(before + KEYS[key])


def compatible_syllables(token):
    """Limited colloquial IME compatibility, not general phonetic spell-check."""
    chunks = []
    current = ''
    for key in token:
        if key in TONES or key == ' ':
            if not current:
                if key == ' ':
                    continue
                return None
            chunks.append(current + key)
            current = ''
        else:
            current += key
    if current:
        chunks.append(current + ' ')
    if not 2 <= len(chunks) <= MAX_SYLLABLES:
        return None
    for index, chunk in enumerate(chunks):
        # ㄕㄜˊ is accepted as 什 only before 麼; 蛇 elsewhere stays unchanged.
        if chunk == 'gk6' and index + 1 < len(chunks) and chunks[index + 1] in {'ai7', 'ak7'}:
            chunks[index] = 'gp6'
        # Old libchewing lacks colloquial ㄇㄛ˙ for 麼; use its dictionary form ㄇㄜ˙.
        if chunk == 'ai7':
            chunks[index] = 'ak7'
    return ''.join(chunks)


class Chewing:
    def __init__(self):
        path = ctypes.util.find_library('chewing')
        if not path:
            raise RuntimeError('libchewing is not installed')
        self.lib = C.CDLL(path)
        self.pointer = C.c_void_p
        self.new = self.bind('new2', [C.c_char_p, C.c_char_p, self.pointer, self.pointer], self.pointer)
        self.delete = self.bind('delete', [self.pointer], None)
        self.key = self.bind('handle_Default', [self.pointer, C.c_int])
        self.space = self.bind('handle_Space', [self.pointer])
        self.buffer = self.bind('buffer_String_static', [self.pointer], C.c_char_p)
        self.pending = self.bind('bopomofo_String_static', [self.pointer], C.c_char_p)

    def bind(self, name, args, result=C.c_int):
        fn = getattr(self.lib, 'chewing_' + name)
        fn.argtypes, fn.restype = args, result
        return fn

    @staticmethod
    def text(value):
        return (value or b'').decode('utf-8')

    def parse(self, token, userpath):
        ctx = self.new(None, userpath.encode(), None, None)
        if not ctx:
            raise RuntimeError('libchewing dictionary could not be loaded')
        try:
            self.bind('set_maxChiSymbolLen', [self.pointer, C.c_int])(ctx, 32)
            syllables = []
            current = ''
            for key in token:
                before = self.text(self.pending(ctx))
                length = len(self.text(self.buffer(ctx)))
                if key == ' ':
                    if not before:
                        continue
                    self.space(ctx)
                else:
                    self.key(ctx, ord(key))
                after = self.text(self.pending(ctx))
                if key in TONES or key == ' ':
                    if not before or after or len(self.text(self.buffer(ctx))) != length + 1:
                        return None
                    syllables.append(current + key)
                    current = ''
                    if len(syllables) > MAX_SYLLABLES:
                        return None
                elif not extends_composition(before, after, key):
                    return None
                else:
                    current += key
            if self.text(self.pending(ctx)):
                self.space(ctx)
                syllables.append(current + ' ')
            output = self.text(self.buffer(ctx))
            if not 2 <= len(syllables) <= MAX_SYLLABLES or len(output) != len(syllables) or not re.fullmatch(r'[\u3400-\u9fff]+', output):
                return None
            return output
        finally:
            self.delete(ctx)

    def convert_sentence(self, tokens, userpath):
        token = ' '.join(tokens)
        if not 4 <= len(token) <= 240 or not any(key in TONES for key in token):
            return None
        if any(key not in KEYS and key not in TONES and key != ' ' for key in token):
            return None
        token = compatible_syllables(token)
        if token is None:
            return None
        # Use the IME's complete preedit directly; no alternate candidate ranking.
        return self.parse(token, userpath)


def main():
    request = json.loads(sys.stdin.read(2048))
    tokens = request.get('tokens')
    if not isinstance(tokens, list) or not 1 <= len(tokens) <= 24 or any(not isinstance(token, str) for token in tokens):
        raise ValueError('Invalid token request')
    engine = Chewing()
    supplied = os.getenv('SOUNDER_IME_USERDIR')
    with (contextlib.nullcontext(supplied) if supplied else tempfile.TemporaryDirectory(prefix='sounder-ime-')) as directory:
        result = engine.convert_sentence(tokens, directory + '/phrases.dat')
    print(json.dumps({'text': result}, ensure_ascii=False))


if __name__ == '__main__':
    main()
