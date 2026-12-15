"""Read-only Gmail adapter for approved metadata sync and scoped imports; no send methods."""
from urllib.parse import urlencode, quote
from calendar_integrations.services.google import http_json, ProviderError
from booking.models import BookingGmailConnection, BookingResearchRun
from .connections import authorized, gmail_refresh_parameters, GMAIL_READ_SCOPE


class GmailReadClient:
    """Read transport. Each workflow rechecks its own live authorization."""

    token = None

    def check(self):
        raise NotImplementedError

    def request(self, path, **params):
        connection = self.check()
        try:
            if not self.token:
                result = http_json('https://oauth2.googleapis.com/token', method='POST', form=True, body=gmail_refresh_parameters(connection))
                self.token = result.get('access_token')
                if not isinstance(self.token, str) or not self.token:
                    raise ProviderError('invalid_token_response')
            self.check()
            url = 'https://gmail.googleapis.com/gmail/v1/users/me/' + path
            if params:
                url += '?' + urlencode(params, doseq=True)
            return http_json(url, token=self.token)
        except ProviderError as exc:
            if exc.status in (400, 401) and (not self.token or exc.status == 401):
                BookingGmailConnection.objects.filter(pk=connection.pk, generation=connection.generation).update(
                    is_connected=False, last_error_code='reauthorization_required')
            raise

    def profile(self):
        data = self.request('profile')
        if data.get('emailAddress', '').strip().lower() != self.check().mailbox:
            raise ProviderError('mailbox_identity_changed')
        if not isinstance(data.get('historyId'), str):
            raise ProviderError('invalid_history_cursor')
        self.profile_data = data
        return data


class GmailReader(GmailReadClient):
    def __init__(self, job):
        self.job, self.token, self.profile_data = job, None, None

    def check(self):
        authorized(self.job)
        run = BookingResearchRun.objects.filter(job=self.job, group_id=self.job.group_id, status='running').first()
        if not run:
            raise ProviderError('import_cancelled')
        generation = run.scope['gmail_generation'] if run.kind == 'ai_gmail' else self.job.credential_generation
        connection = BookingGmailConnection.objects.filter(group_id=self.job.group_id,
            generation=generation, is_connected=True).first()
        if not connection or GMAIL_READ_SCOPE not in connection.granted_scopes:
            raise ProviderError('gmail_disconnected')
        return connection

    def messages(self, query, page=''):
        return self.request('messages', q=query, maxResults=5, includeSpamTrash='false', **({'pageToken': page} if page else {}))

    def message(self, message_id):
        return self.request('messages/' + quote(message_id, safe=''), format='metadata',
            metadataHeaders=['From', 'To', 'Subject', 'Date'])

    def message_text(self, message_id):
        return self.request('messages/' + quote(message_id, safe=''), format='full',
            fields='id,threadId,internalDate,snippet,payload')

    def history(self, start, page=''):
        return self.request('history', startHistoryId=start, historyTypes=['messageAdded', 'messageDeleted'], maxResults=100,
            **({'pageToken': page} if page else {}))
