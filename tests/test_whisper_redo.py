import unittest
from unittest.mock import patch
import test_profile_roundtrip as profiles
import app


class RedoTests(unittest.TestCase):
    def setUp(self):
        profiles.ProfileRoundtrip.setUp(self)
        self.data['clips'].extend([
            dict(id='manual', audio_id='a', profile_id='p', manual=True),
            dict(id='edited', audio_id='b', profile_id='p', original_transcript='old')
        ])
        app.save_data(self.data)
        self.url = '/api/profiles/p/reanalyze'
        jobs = patch.object(app, 'JOBS', {})
        jobs.start()
        self.addCleanup(jobs.stop)

    def exercise(self, status, clips, edit=False):
        plan = self.client.post(self.url,json={}).json()
        self.assertEqual((plan['count'],plan['edited']), (1,1))
        self.assertEqual(app.load_data(), self.data)
        def run(request, cancel, progress):
            self.assertEqual(request['redo_model'], plan['model'])
            if edit:
                data = app.load_data()
                data['clips'][0]['transcript_edited_at'] = 'now'
                app.save_data(data)
            return dict(status=status, clips=clips, message=status)
        with patch.object(app.STT_MANAGER,'run',side_effect=run) as worker:
            result = self.client.post(self.url,json={'confirm':plan}).json()
            job, = result['jobs']
            app._get_future(job['job_id']).result(5)
            worker.assert_called_once()
            self.assertEqual(app.get_job(job['job_id'])['status'],status)
        return [c['id'] for c in app.load_data()['clips']]

    def test_success(self):
        self.assertEqual(self.exercise('done',[dict(id='new',audio_id='a')]),['manual','edited','new'])

    def test_cancel(self):
        self.assertEqual(self.exercise('cancelled',[dict(id='partial')]),['c','manual','edited'])

    def test_empty(self):
        self.assertEqual(self.exercise('done',[]),['c','manual','edited'])

    def test_failure(self):
        self.assertEqual(self.exercise('error',[]),['c','manual','edited'])

    def test_edit_during_job(self):
        self.assertEqual(self.exercise('done',[dict(id='new',audio_id='a')],True),['c','manual','edited'])
