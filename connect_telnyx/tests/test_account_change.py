import base64
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from odoo.exceptions import AccessError, ValidationError
from odoo.tests import new_test_user, tagged

from .common import TelnyxTestCommon


@tagged('post_install', '-at_install')
class TestAccountChange(TelnyxTestCommon):
    key = 'new-test-key'
    public = base64.b64encode(bytes(range(32))).decode()

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.settings = cls.env['connect.settings'].sudo().search([], limit=1)
        cls.settings.with_context(skip_protected_fields=True).write({
            'telnyx_api_key': 'old-test-key', 'telnyx_account_sid': 'old',
            'telnyx_outbound_voice_profile_id': 'old-voice',
            'telnyx_messaging_profile_id': 'old-msg',
        })
        admin = new_test_user(cls.env, login='switch-admin',
                              groups='base.group_user,connect.group_admin')
        cls.wizard = cls.settings.with_user(admin)
        cls.remote = cls.env['connect.recording'].with_context(skip_transcription=True).create({
            'telnyx_recording_id': 'archive-test', 'media_url': 'https://example.test/old',
        })
        cls.voicemail = cls.env['connect.call'].create({
            'caller': '+15550000005', 'called': '+15550000006', 'direction': 'incoming',
            'status': 'completed', 'telnyx_voicemail_recording_id': 'archive-voicemail',
            'voicemail_url': 'https://example.test/voicemail',
        })

    def _mock(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def setUp(self):
        super().setUp()
        self.client = MagicMock()
        self.inventory = [SimpleNamespace(
            id='new-id', phone_number='+15550000001', customer_reference='Test')]
        self.client.phone_numbers.list.return_value = self.inventory
        self._mock(patch('odoo.addons.connect_telnyx.wizard.account_change.Telnyx',
                         return_value=self.client))
        self._mock(patch.object(type(self.settings), 'get_telnyx_client', return_value=self.client))
        self.request = self._mock(patch.object(type(self.settings), '_telnyx_api_request',
                                               return_value={'data': {'organization_id': 'new'}}))
        self.url = self._mock(patch.object(type(self.settings), '_telnyx_get_recording_download_url',
                                          return_value='https://example.test/audio.wav'))
        self.download = self._mock(patch('odoo.addons.connect_telnyx.models.recording.requests.get'))
        self.download.return_value.headers = {'Content-Length': '5'}
        self.download.return_value.iter_content.return_value = [b'AUDIO']

    def change(self, *args, **kwargs):
        return self.wizard.telnyx_change_account(self.key, self.public, *args, **kwargs)

    def test_restricted_to_admins(self):
        other = new_test_user(self.env, login='switch-other')
        with self.assertRaises(AccessError):
            self.wizard.with_user(other).telnyx_change_account(self.key, self.public)
        self.request.assert_not_called()

    def test_invalid_keys_and_read_only_preview(self):
        with self.assertRaises(ValidationError):
            self.wizard.telnyx_change_account(self.key, 'bad')
        self.request.assert_not_called()
        self.client.phone_numbers.list.side_effect = ValueError(self.key)
        with self.assertRaises(ValidationError) as caught:
            self.change()
        self.assertNotIn(self.key, str(caught.exception))
        self.client.phone_numbers.list.side_effect = None
        preview = self.change()
        self.assertTrue(preview['switching'])
        self.assertGreaterEqual(preview['recordings'], 1)
        self.assertNotIn(self.key, str(preview))
        self.assertEqual(self.settings.telnyx_api_key, 'old-test-key')
        self.request.assert_called_with('GET', 'whoami', api_key=self.key)
        self.url.assert_not_called()

    def test_inventory_changed(self):
        preview = self.change()
        self.inventory.clear()
        with self.assertRaisesRegex(ValidationError, 'Test the connection again'):
            self.change(preview)
        self.assertEqual(self.settings.telnyx_account_sid, 'old')
        self.url.assert_not_called()

    def test_failed_backup_stops_switch(self):
        self.download.return_value.iter_content.return_value = [b'cut']
        with self.assertRaisesRegex(ValidationError, 'Could not save recording'):
            self.change(self.change())
        self.assertEqual(self.settings.telnyx_api_key, 'old-test-key')
        self.assertEqual(self.domain.sid, 'connection-test')
        self.assertTrue(self.remote.media_url)

    def test_sync_failure_restores_settings_and_audio(self):
        with patch.object(type(self.settings), '_sync_telnyx_account', side_effect=ValueError(self.key)):
            with self.assertRaisesRegex(ValidationError, 'sync failed') as caught:
                self.change(self.change())
        self.assertNotIn(self.key, str(caught.exception))
        self.download.assert_called()
        self.assertEqual(self.settings.telnyx_account_sid, 'old')
        self.assertEqual(self.settings.telnyx_outbound_voice_profile_id, 'old-voice')
        self.assertEqual(self.domain.sid, 'connection-test')
        self.assertFalse(self.remote.recording_attachment)
        self.assertTrue(self.remote.media_url)

    def test_key_rotation_skips_reset(self):
        self.request.return_value = {'data': {'organization_id': 'old'}}
        preview = self.change()
        self.assertFalse(preview['switching'])
        with patch.object(type(self.settings), '_sync_telnyx_account', return_value=[]) as sync:
            self.change(preview)
        sync.assert_called_once()
        self.assertEqual(self.settings.telnyx_api_key, self.key)
        self.assertEqual(self.settings.telnyx_public_key, self.public)
        self.assertEqual(self.settings.telnyx_outbound_voice_profile_id, 'old-voice')
        self.assertEqual(self.domain.sid, 'connection-test')
        self.assertTrue(self.remote.media_url)
        self.url.assert_not_called()

    def test_wizard_sync_archives_a_ported_number_even_for_key_rotation(self):
        numbers = self.env['connect.telnyx.number'].with_context(telnyx_switch_account=True)
        ported = numbers.create({'phone_number': '+15550000003', 'sid': 'old-ported',
                                 'destination': 'texml', 'texml': self.domain.application.id})
        numbers._sync_numbers([])
        self.assertTrue(ported.exists())
        self.assertFalse(ported.active)
        self.assertFalse(ported.sid)
        self.assertEqual(ported.texml, self.domain.application)

    def test_skip_backup_and_reset_assistant(self):
        assistant = self.env['connect.telnyx.ai_assistant'].with_context(
            skip_telnyx_ai_sync=True).create({
                'name': 'Switch Test', 'instructions': 'Take messages', 'sid': 'old-assistant',
            })
        token = assistant.tool_token
        with patch.object(type(self.settings), '_sync_telnyx_account', return_value=[]):
            result = self.change(self.change(), backup=False)
        self.assertEqual(result['saved'], 0)
        self.assertFalse(self.voicemail.voicemail_url)
        self.assertFalse(self.remote.media_url)
        self.assertTrue(self.remote.exists())
        self.url.assert_not_called()
        self.assertFalse(assistant.sid)
        self.assertNotEqual(assistant.tool_token, token)
        self.assertEqual(assistant.instructions, 'Take messages')

    def test_switch_rebuilds_phones_and_restores_matching_routes(self):
        user = self._create_web_phone_user('switch-phone', telnyx_client_credential_sid='old-user')
        numbers = self.env['connect.telnyx.number']
        matched, missing = numbers.create([{
            'phone_number': '+1555000000' + digit, 'sid': 'old-' + digit,
            'destination': 'user', 'user': user.id,
        } for digit in ('1', '2')])
        self.settings.set_param('telnyx_auto_sync', True)
        self.client.messaging_profiles.create.return_value.data.id = 'new-msg'
        self.client.texml_applications.create.return_value.data.id = 'new-app'
        self.client.credential_connections.create.return_value.data.id = 'new-connection'
        self.client.telephony_credentials.create.side_effect = lambda **kw: SimpleNamespace(
            data=SimpleNamespace(id='new-' + kw['name'], sip_username='sip-' + kw['name'],
                                 sip_password='fake'))
        self.request.side_effect = lambda method, path, **kw: {
            'whoami': {'data': {'organization_id': 'new'}},
            'outbound_voice_profiles': {'data': [{'id': 'new-voice'}]},
            'outbound_voice_profiles/new-voice': {'data': {'whitelisted_destinations': ['US']}},
        }[path]
        for model in ('ai_assistant', 'whatsapp_sender', 'whatsapp_template', 'rcs_agent'):
            self._mock(patch.object(type(self.env['connect.telnyx.' + model]), 'sync'))
        self._mock(patch.object(type(self.settings), '_sync_telnyx_tts_voices', side_effect=ValueError()))
        preview = self.change()
        self.assertIn(missing.phone_number, preview['missing'])
        domains = ['new-' + domain for domain in preview['domains']]
        result = self.change(preview, subdomains=domains)
        self.assertIn('Voice catalog', result['warnings'])
        self.assertEqual(result['saved'], preview['recordings'] + preview['voicemails'])
        self.assertEqual(base64.b64decode(self.voicemail.telnyx_voicemail_audio), b'AUDIO')
        self.assertIn('field=telnyx_voicemail_audio', self.voicemail._get_voicemail_src(True))
        self.assertFalse(self.voicemail._get_voicemail_download_url())
        self.assertEqual(base64.b64decode(self.remote.recording_attachment), b'AUDIO')
        self.assertFalse(self.remote.media_url)
        self.assertEqual(self.settings.telnyx_outbound_voice_profile_id, 'new-voice')
        self.assertEqual(self.settings.telnyx_messaging_profile_id, 'new-msg')
        self.assertEqual(self.domain.subdomain, 'new-test-connect')
        self.assertEqual(self.domain.sid, 'new-connection')
        self.assertEqual(user.telnyx_client_credential_sid, 'new-odoo-client-%s' % user.id)
        self.client.telephony_credentials.delete.assert_not_called()
        self.client.credential_connections.delete.assert_not_called()
        self.assertEqual(matched.sid, 'new-id')
        self.assertEqual(matched.user, user)
        self.assertFalse(missing.active)
        self.assertFalse(missing.sid)
        self.inventory.append(SimpleNamespace(id='ported', phone_number=missing.phone_number,
                                              customer_reference=''))
        numbers.sync()
        self.assertTrue(missing.active)
        self.assertEqual(missing.sid, 'ported')
        self.assertEqual(missing.user, user)
