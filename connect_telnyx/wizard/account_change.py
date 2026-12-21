import base64
import secrets
from urllib.parse import urlsplit

from telnyx import Telnyx

from odoo import api, models
from odoo.exceptions import AccessError, ValidationError

from ..models.settings import TELNYX_SYSTEM_VOICE_DEFAULT


class TelnyxAccountChange(models.Model):
    """Keep pending credentials in the dialog, never in a transient table."""

    _inherit = 'connect.settings'

    @api.model
    def _check_telnyx_admin(self):
        if not self.env.user.has_group('connect.group_admin'):
            raise AccessError(self.env._('Only Connect administrators can change Telnyx accounts.'))

    def action_change_telnyx_account(self):
        self._check_telnyx_admin()
        return {'type': 'ir.actions.client', 'tag': 'connect_telnyx.change_account'}

    def _telnyx_identity(self, key):
        data = self._telnyx_api_request('GET', 'whoami', api_key=key).get('data') or {}
        identity = data.get('organization_id') or data.get('user_id')
        if not identity:
            raise ValidationError(self.env._('Telnyx did not return an account ID.'))
        return str(identity)

    def _telnyx_account_preview(self, key, public):
        self.ensure_one()
        if not key or not key.strip('*') or any(c.isspace() for c in key):
            raise ValidationError(self.env._('Enter the new Telnyx API key.'))
        try:
            valid = len(base64.b64decode(public, validate=True)) == 32
        except ValueError:
            valid = False
        if not valid:
            raise ValidationError(self.env._('Enter the base64 public key from Telnyx Mission Control.'))
        if not (self.get_param('api_url') or '').startswith('https://') or self.check_api_url():
            raise ValidationError(self.env._('Configure a public HTTPS API URL before switching.'))
        try:
            target = self._telnyx_identity(key)
            client = Telnyx(api_key=key, public_key=public, timeout=20, max_retries=0)
            inventory = list(client.phone_numbers.list())
            numbers = sorted(item.phone_number for item in inventory)
            if (len(set(numbers)) != len(numbers)
                    or not all(item.id and item.phone_number for item in inventory)):
                raise ValueError('Incomplete number inventory')
        except Exception:
            # Never reflect a provider response, request body or secret to the browser.
            raise ValidationError(self.env._(
                'Cannot verify the new Telnyx account. Check its API key, connectivity '
                'and permission to read account details and phone numbers.'
            )) from None

        current = self.telnyx_account_sid or ''
        if not current and self.telnyx_api_key == key:
            current = target
        elif not current and self.telnyx_api_key:
            try:
                current = self._telnyx_identity(self.telnyx_api_key)
            except Exception:
                # A revoked key must not prevent recovery using a replacement.
                pass
        switching = target != current
        local = self.env['connect.telnyx.number'].search([])
        recordings = self.env['connect.recording']
        voicemails = self.env['connect.call']
        if switching:
            recordings = recordings.search([
                ('telnyx_recording_id', '!=', False), ('media_url', '!=', False),
                ('recording_attachment', '=', False),
            ])
            voicemails = voicemails.search([
                ('telnyx_voicemail_recording_id', '!=', False), ('voicemail_url', '!=', False),
            ])
        preview = {
            'current': current, 'target': target, 'switching': switching,
            'numbers': numbers,
            'missing': sorted(set(local.mapped('phone_number')) - set(numbers)),
            'recordings': len(recordings),
            'voicemails': len(voicemails),
            'domains': sorted(self.env['connect.telnyx.domain'].search([]).mapped('subdomain')),
        }
        return preview, inventory, recordings, voicemails

    def _telnyx_save_recordings(self, recordings, voicemails):
        for rec in [*recordings, *voicemails]:
            voicemail = rec._name == 'connect.call'
            try:
                sid = rec.telnyx_voicemail_recording_id if voicemail else rec.telnyx_recording_id
                url = self._telnyx_get_recording_download_url(sid)
                extension = 'wav' if urlsplit(url).path.lower().endswith('.wav') else 'mp3'
                if voicemail:
                    rec.write({
                        'telnyx_voicemail_audio': recordings._telnyx_download_audio(url),
                        'voicemail_url': '/web/content?model=connect.call&id={}&field='
                                         'telnyx_voicemail_audio&filename=voicemail.{}'.format(
                                             rec.id, extension),
                        'telnyx_voicemail_recording_id': False,
                    })
                else:
                    rec._telnyx_store_audio(url, sid, extension)
            except Exception:
                raise ValidationError(self.env._(
                    'Could not save recording %(number)s (%(kind)s). The account has not changed. '
                    'Check the old account or explicitly skip the backup.',
                    number=rec.id, kind='voicemail' if voicemail else 'call',
                )) from None

    def _telnyx_reset_bindings(self, numbers, subdomains):
        """Only change local bindings. Never revoke or delete old provider resources."""
        self.ensure_one()
        self.with_context(skip_protected_fields=True).write({
            'telnyx_account_sid': False, 'telnyx_balance': False,
            'telnyx_outbound_voice_profile_id': False, 'telnyx_outbound_destinations': False,
            'telnyx_messaging_profile_id': False, 'telnyx_tts_voices': False,
            'telnyx_system_voice': TELNYX_SYSTEM_VOICE_DEFAULT,
            'telnyx_system_voice_language': 'en-US', 'telnyx_system_voice_provider': 'aws',
            'telnyx_ai_summary_insight_id': False, 'telnyx_ai_summary_group_id': False,
        })
        env = self.with_context(active_test=False, skip_telnyx_sync=True, skip_telnyx_ai_sync=True).env
        env['connect.telnyx.texml'].search([]).write({'sid': False})
        for domain in env['connect.telnyx.domain'].search([]):
            domain.write({'sid': False, 'connection_username': False,
                          'subdomain': subdomains[domain.subdomain]})
        for user in env['connect.user'].search([]):
            user._clear_telnyx_credentials(('sip', 'client'), revoke=False)
        for assistant in env['connect.telnyx.ai_assistant'].search([]):
            assistant.write({
                'sid': False, 'version_id': False, 'last_sync_at': False,
                'transfer_tool_sid': False, 'imported': False,
                'tool_token': secrets.token_urlsafe(32),
            })

        # Preserve routing and message rules, including for numbers later ported back.
        local = env['connect.telnyx.number'].search([])
        local.write({'sid': False})
        local.filtered(lambda rec: rec.phone_number not in numbers).write({'active': False})
        callerids = env['connect.telnyx.outgoing_callerid'].search([])
        callerids.filtered(lambda rec: rec.number not in numbers).unlink()
        callerids.exists().write({'sid': False})
        # Sender and agent records are provider mirrors. Keep editable template text as drafts.
        env['connect.telnyx.whatsapp_sender'].search([]).unlink()
        env['connect.telnyx.rcs_agent'].search([]).unlink()
        env['connect.telnyx.whatsapp_template'].search([]).write({
            'telnyx_id': False, 'template_id': False, 'waba_id': False,
            'status': 'unsubmitted', 'rejection_reason': False, 'components': False,
        })

    @api.model
    def telnyx_change_account(self, api_key, public_key, preview=None, backup=True, subdomains=None):
        self._check_telnyx_admin()
        # Do not inherit client-supplied sync bypass flags or active_test=False.
        settings = self.with_context({}, lang=self.env.lang).sudo().search([], limit=1)
        settings.ensure_one()
        key, public = (api_key or '').strip(), (public_key or '').strip()
        if preview is not None:
            self.env.cr.execute('SELECT id FROM connect_settings WHERE id = %s FOR UPDATE NOWAIT',
                                [settings.id])
        verified, inventory, recordings, voicemails = settings._telnyx_account_preview(key, public)
        if preview is None:
            return verified
        if preview != verified or not isinstance(backup, bool):
            raise ValidationError(self.env._('Account details changed. Test the connection again.'))

        domains = verified['domains']
        names = domains if subdomains is None else subdomains
        if (not isinstance(names, list) or len(names) != len(domains)
                or any(not isinstance(n, str) or not n or any(c.isspace() for c in n) for n in names)
                or len(set(names)) != len(names)):
            raise ValidationError(self.env._('Choose a distinct SIP subdomain for each connection.'))
        with self.env.cr.savepoint():
            if verified['switching']:
                if backup:
                    settings._telnyx_save_recordings(recordings, voicemails)
                else:
                    # An expired link from the old account cannot be refreshed with the new key.
                    recordings.with_context(skip_transcription=True).write({'media_url': False})
                    voicemails.write({'voicemail_url': False})
                settings._telnyx_reset_bindings(set(verified['numbers']), dict(zip(domains, names)))
            settings.with_context(skip_protected_fields=True).write({
                'telnyx_api_key': key, 'display_telnyx_api_key': '*' * len(key),
                'telnyx_public_key': public, 'telnyx_account_sid': verified['target'],
                'telnyx_verify_requests': True,
            })
            try:
                warnings = settings.with_context(telnyx_switch_account=True)._sync_telnyx_account(
                    inventory=inventory)
            except Exception:
                raise ValidationError(self.env._(
                    'Telnyx sync failed. Odoo will keep its previous settings. Check voice, '
                    'messaging and assistant permissions and SIP subdomain availability. '
                    'Resources already created on the new account may remain there.'
                )) from None
        return {'saved': len(recordings) + len(voicemails) if backup else 0, 'warnings': warnings}
