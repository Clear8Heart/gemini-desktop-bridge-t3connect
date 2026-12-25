import base64
import hashlib
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bridge'))
import acp
import doctor
import server


class BridgeDeliveryTests(unittest.TestCase):
    def test_image_blocks_and_extensionless_embedded_images(self):
        payload = base64.b64encode(b'\x89PNG\r\n\x1a\n').decode()
        with tempfile.TemporaryDirectory() as tmp:
            files, _ = acp.prompt_attachments([
                {'type':'image', 'mimeType':'image/png', 'data':payload},
                {'type':'resource', 'resource':{'mimeType':'image/png','blob':payload}},
                {'type':'resource', 'resource':{'name':'report','text':'text'}},
            ], Path(tmp))
            images, docs = server.split_bridge_and_native_files(files)
            self.assertEqual([Path(p).suffix for p in images], ['.png','.png'])
            self.assertEqual(len(docs), 1)
            self.assertNotIn(images[0], server.bridge_file_message('inspect', files))

    def test_failed_ping_is_not_healthy(self):
        status, reasons = doctor.classify_health({'daemon':{'ok':True}, 'daemon_ping':{'ok':False},
                                                   'gemini_process':{'running':True}})
        self.assertEqual(status,'unhealthy')
        self.assertIn('daemon_ping_failed',reasons)

    def test_no_false_completion_after_repeated_prompt(self):
        now=time.time()
        old='previous answer'
        item={'task_id':'review','mode':'task','status':'running','prompt_text':'ok','marker':'[marker]',
              'conversation_id':'sidebar.conversation.c','binding_id':'test','turn_observed':True,
              'submitted_at':now-135,'expires_at':now+120,'not_found_since':now-125,'not_found_checks':3,
              'cached_prior_matches':1,'previous_reply_hash':hashlib.sha256(old.encode()).hexdigest()}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(server,'SUPPORT',Path(tmp)):
            with server.journal() as db:
                server.save(db,item)
            with mock.patch.object(server,'invoke',return_value={'status':'conversation_not_found'}), \
                 mock.patch.object(server,'_chatstore_activity_for_conversation',return_value={'has_new_assistant_turn':False,'chat_silent_seconds':180}), \
                 mock.patch.object(server,'read_conversation',return_value={'status':'ready','messages':[{'role':'user','text':'ok'},{'role':'assistant','text':old}]}):
                self.assertNotEqual(server.get_result('review',force_lookup=True)['status'],'completed')
            with server.read_journal() as db:
                self.assertNotEqual(server.read_task(db,'review')['status'],'completed')

    def test_recovery_requires_an_unambiguous_finished_pair(self):
        item={'binding_id':'id','prompt_text':'ok','cached_prior_matches':0}
        def recover(messages, status='ready'):
            with mock.patch.object(server,'read_conversation',return_value={'status':status,'messages':[
                    {'role':role,'text':text} for role,text in messages]}):
                return server._try_recover_observed_turn_via_sync(item,has_new_assistant_turn=True)
        pair=[('user','ok'),('assistant','new')]
        self.assertEqual(recover(pair),'new')
        self.assertIsNone(recover(pair+[('user','q2'),('assistant','wrong')]))
        self.assertIsNone(recover(pair,'history_gap'))
        self.assertIsNone(recover(pair,'running'))
        self.assertIsNone(recover([('assistant','wrong')]))
        item['cached_prior_matches']=1
        self.assertIsNone(recover(pair))
        self.assertEqual(recover(pair+pair),'new')
