import unittest
from unittest.mock import patch
import app
from fastapi.testclient import TestClient


class JapaneseSearch(unittest.TestCase):
    def setUp(self):
        self.data = {'audios': [], 'clips': []}
        mocked = patch.object(app, 'load_data', return_value=self.data)
        mocked.start()
        self.addCleanup(mocked.stop)

    def add(self, text, name='', audio=None):
        index = str(len(self.data['clips']))
        if audio is None:
            audio = index
            self.data['audios'].append(dict(id=audio, orig_filename=name))
        self.data['clips'].append(dict(id=index, profile_id='p', audio_id=audio,
                                       transcript=text, jp_kana_norm='obsolete'))
        return index

    def find(self, query):
        return [c['id'] for c in app.search_clips(query, 'p', 'jp_sound')]

    def test_lexilogos_readings(self):
        for text, queries in [('星野', ['hosino','호시노','ほしの']),
                              ('ノゾミ',['노조미','nojomi']),
                              ('先生',['센세이','sensei']),
                              ('つ',['츠','cheu']),('す',['seu','스','수']),
                              ('きょう',['쿄우','kyou'])]:
            index = self.add(text)
            for q in queries:
                with self.subTest(q=q):
                    self.assertIn(index, self.find(q))
        self.assertEqual(self.find('hoshino'), [])
        self.assertEqual(self.find('nozomi'), [])
        self.assertEqual(self.find('e'), ['2'])

    def test_vowel_substrings_and_original_filename(self):
        for t in ['こ','と','ほ','も','よ','オ']:
            self.add(t)
        self.add('い','XneoreulX.wav')
        self.add('い','other.wav')
        for q in ['어','오','ㅗ','ㅓ','o','eo']:
            self.assertEqual(set(self.find(q)), set('0123456'))
        self.assertEqual(self.find('eo')[0], '6')
        self.assertEqual(self.find('o')[-1], '6')
        self.assertEqual(self.find('wav'), [])
        self.assertEqual(self.find('X'), [])
        self.assertEqual(self.find('e'), [])
        self.add('い', audio='6')
        self.assertEqual(self.find('neo'), [])

    def test_shared_paging_and_edited_reading(self):
        self.add('スド');self.add('ウド');self.add('く')
        client=TestClient(app.app)
        for q in ['으도','우도','ㅜ도','eu do','u do']:
            params=dict(mode='jp_sound', q=q, limit=1)
            page=client.get('/api/search',params=params).json()
            ids=client.get('/api/search/ids',params=params).json()
            self.assertEqual(page['total'],2)
            self.assertEqual(set(ids['ids']),{'0','1'})
        self.data['clips'][0]['transcript']='カ'
        self.assertEqual(self.find('eu do'),['1'])

    def test_unified_search_preserves_original_and_spoken_boundaries(self):
        self.add('何？')
        self.add('なに')
        self.add('ナニ')
        self.add('な')
        self.add('あんあ')
        self.add('力が抜けてくんだけど')
        client = TestClient(app.app)
        for q in ('nani','나니','나ㄴ','ㅏ니','何'):
            result = client.get('/api/search',params={'q':q}).json()
            self.assertEqual({c['id'] for c in result['results']}, {'0','1','2'}, q)
            self.assertEqual({c['display_name'] for c in result['results']}, {'nani'})
        self.assertEqual(client.get('/api/search/ids',params={'q':'ㄴ아'}).json()['ids'], ['4'])
        results = client.get('/api/search').json()['results']
        names = {c['transcript']: c['display_name'] for c in results}
        self.assertEqual(names['力が抜けてくんだけど'],'chikaraganuketekundakedo')
        self.assertEqual(names['何？'],'nani')
