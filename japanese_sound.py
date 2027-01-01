"""Japanese readings searched as Korean-style Latin substrings, not Hepburn."""
from functools import lru_cache
import re
import threading
import unicodedata

_ONSET = 'g kk n d tt r m b pp s ss - j jj ch k t p h'.split()
_VOWEL = 'a ae ya yae eo e yeo ye o wa wae oe yo u wo we wi yu eu ui i'.split()
_FINAL = '- k k k n n n t l k m l l l p l m p p t t ng t t k t p t'.split()
_JAMO = dict(zip('ㄱㄲㄴㄷㄸㄹㅁㅂㅃㅅㅆㅇㅈㅉㅊㅋㅌㅍㅎ', _ONSET))
_JAMO.update(zip('ㅏㅐㅑㅒㅓㅔㅕㅖㅗㅘㅙㅚㅛㅜㅝㅞㅟㅠㅡㅢㅣ', _VOWEL))
_JAMO['ㅇ'] = 'ng'
_KANA = {}
for row, sounds in (
    ('あいうえお', 'a i u e o'), ('かきくけこ', 'ka ki ku ke ko'),
    ('がぎぐげご', 'ga gi gu ge go'), ('さしすせそ', 'sa si seu se so'),
    ('ざじずぜぞ', 'ja ji jeu je jo'), ('たちつてと', 'ta chi cheu te to'),
    ('だぢづでど', 'da ji jeu de do'), ('なにぬねの', 'na ni nu ne no'),
    ('はひふへほ', 'ha hi hu he ho'), ('ばびぶべぼ', 'ba bi bu be bo'),
    ('ぱぴぷぺぽ', 'pa pi pu pe po'), ('まみむめも', 'ma mi mu me mo'),
    ('らりるれろ', 'ra ri ru re ro'), ('やゆよわをん', 'ya yu yo wa o n'),
    ('ぁぃぅぇぉゃゅょゔ', 'a i u e o ya yu yo bu'),
):
    _KANA.update(zip(row, sounds.split()))
for kana, base in zip('きぎしじちぢにひびぴみり', 'k g s j ch j n h b p m r'.split()):
    for small, vowel in zip('ゃゅょ', 'auo'):
        _KANA[kana+small] = base + ('' if base in ('j','ch') else 'y') + vowel
_KANA.update({'しぇ':'sye','ちぇ':'che','じぇ':'je','てぃ':'ti','でぃ':'di',
              'ふぁ':'pa','ふぃ':'pi','ふぇ':'pe','ふぉ':'po','うぃ':'wi','うぇ':'we'})
_JP = re.compile(r'[ぁ-ゖァ-ヶー一-鿿々]+')
_lock = threading.Lock()
_reader = None


def _hiragana(run):
    if re.search('[一-鿿々]', run):
        global _reader
        with _lock:
            if _reader is None:
                from pykakasi import kakasi
                _reader = kakasi()
            return ''.join(part['hira'] for part in _reader.convert(run))
    return ''.join(chr(ord(c)-96) if 'ァ' <= c <= 'ヶ' else c for c in run)


def _reading(run):
    kana = _hiragana(run)
    result = []
    i = 0
    while i < len(kana):
        pair = kana[i:i+2]
        if len(pair)==2 and pair in _KANA:
            result.append(_KANA[pair])
            i += 2
            continue
        c = kana[i]
        if c == 'っ':
            following = _KANA.get(kana[i+1:i+2], '')
            result.append('k' if following.startswith('k') else 'p' if following.startswith('p') else 't')
        elif c == 'ー':
            if result and result[-1][-1:] in 'aeiou':
                result.append(result[-1][-1])
        else:
            result.append(_KANA.get(c, '|'))
        i += 1
    return ''.join(result)


def _fold(s):
    return s.replace('eo','o').replace('eu','u').replace('ae','e')


def _keys(s):
    # Keep eo/eu/ae atomic for literal ranking: 'e' must not match 'seu'.
    return (s.replace('eo','ㅓ').replace('eu','ㅡ').replace('ae','ㅐ'), _fold(s))


@lru_cache(maxsize=32768)
def transcript_keys(text):
    text = unicodedata.normalize('NFKC', text)
    # Never concatenate kana across an unreadable word or another script.
    text = re.sub(r'[\s、。！？!?.,…]+', '', text)
    return _keys('|'.join(_reading(m.group()) for m in _JP.finditer(text)))


def query_keys(text):
    text = unicodedata.normalize('NFC', text.strip().lower())
    text = _JP.sub(lambda m: _reading(m.group()), text)
    out = []
    for ch in text:
        if '가' <= ch <= '힣':
            n = ord(ch)-0xac00
            out.extend((_ONSET[n//588], _VOWEL[n//28%21], _FINAL[n%28]))
        elif ch in _JAMO:
            out.append(_JAMO[ch])
        elif 'a' <= ch <= 'z':
            out.append(ch)
        elif not ch.isspace() and ch not in "-'":
            return '', ''
    return _keys(''.join(out).replace('-', ''))


def filename_keys(name):
    stem = re.split(r'[/\\]', name or '')[-1].rsplit('.', 1)[0]
    match = re.fullmatch(r'X([a-zA-Z -]+)X', stem)
    return query_keys(match[1]) if match else ('', '')


def score(query, keys):
    literal, folded = query
    if not folded or folded not in keys[1]:
        return 0
    return 110 if literal in keys[0] else 100


@lru_cache(maxsize=16384)
def display_name(text):
    """Derive the visible/export name without changing the editable original."""
    if not _JP.search(text):
        return text
    name = _JP.sub(lambda m: _reading(m.group()).replace('|', '') or m.group(), text)
    return re.sub(r'[、。！？!?「」『』…]+', '', name).strip() or text


def boundary_match(text, tail):
    # Only a written ん counts as a nasal coda, never the n onset in な.
    for run in _JP.findall(text):
        kana = _hiragana(run)
        for match in re.finditer('ん', kana):
            if _fold(_reading(kana[match.end():])).startswith(tail):
                return True
    return False
