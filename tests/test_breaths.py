from unittest.mock import patch
import test_profile_roundtrip as profiles
from app import BREATHS, load_data
from breaths import Breaths, intervals
import app


class BreathTests(profiles.unittest.TestCase):
    def setUp(self):
        profiles.ProfileRoundtrip.setUp(self)

    def test_backfill_only_missing_and_restart(self):
        with patch.object(app, 'submit_audio_job') as stt:
            before = load_data()
            BREATHS.unpack([dict(id='a', breath_v1=['00'*100, []])])
            self.client.post('/api/breaths/control?profile_id=p&action=start').raise_for_status()
            m = Breaths(app)
            self.assertEqual(m.status('p')['pending'], 1)
            self.assertEqual(m.status('p')['done'], 1)
            m.control('p','stop')
            self.assertEqual(m.status('p')['pending'], 0)
            m.control('p','start')
            self.assertEqual(m.status('p')['pending'], 1)
            self.assertEqual(load_data(), before)
            stt.assert_not_called()

    def test_auto_and_favorites_roundtrip(self):
        BREATHS.settings(False)
        BREATHS.uploaded('a')
        self.assertEqual(BREATHS.status('p')['pending'], 0)
        BREATHS.settings(True)
        BREATHS.uploaded('a')
        self.assertEqual(BREATHS.status('p')['pending'], 1)
        BREATHS.unpack([dict(id='a', breath_v1=['00'*5+'ff'*20+'00'*5, []])])
        self.client.post('/api/breaths/star?audio_id=a&start=5&end=25&favorite=true').raise_for_status()
        export = self.client.get('/api/export/profile/p')
        result = self.client.post('/api/import',files={'file':('test.zip',export.content,'application/zip')})
        pid = result.json()['imported_profile']['id']
        info = self.client.get('/api/breaths',params={'profile_id':pid}).json()
        self.assertEqual(info['done'],1)
        hit, = info['results']
        self.assertTrue(hit['favorite'])
        self.assertNotEqual(hit['audio_id'],'a')
        self.assertEqual((hit['start_s'],hit['end_s']),(.05,.25))
        self.assertNotIn('breath_v1',str(load_data()))

    def test_merge_short_gap_and_ignore_click(self):
        self.assertEqual(list(intervals([255]*2+[0]*8+[100]*10+[0]*3+[90]*12,42)),[(10,35)])
