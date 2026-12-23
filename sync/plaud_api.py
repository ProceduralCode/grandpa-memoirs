"""Plaud's official read API (the "V2" operations its CLI and MCP use).

Every call is `POST https://mcp.plaud.ai/api/v2/read/<operation>` with JSON
arguments. Failures are HTTP statuses with {"error": {"code", "message"}}.
"""
import time

import requests

from sync import plaud_auth

READ_URL = f'{plaud_auth.BASE_URL}/api/v2/read'
HTTP_TIMEOUT_SECONDS = 60
LIST_PAGE_SIZE = 100  # the API's maximum
CONTENT_PAGE_SIZE = 500  # items per page, the API's maximum for array content
# Plaud doesn't document its rate limit; its CLI reads the absence of
# Retry-After as "wait for the next one-minute window"
DEFAULT_RETRY_AFTER_SECONDS = 60
MAX_RATE_LIMIT_WAITS = 10

class PlaudApiError(Exception):
	def __init__(self, message, status=None, code=None):
		super().__init__(message)
		self.status = status
		self.code = code

def _error_of(res):
	try:
		error = (res.json() or {}).get('error') or {}
	except ValueError:
		return None, res.text[:300]
	if isinstance(error, dict):
		return error.get('code'), error.get('message')
	return None, str(error)[:300]

class PlaudApi:
	def __init__(self, on_wait=None, rate_limit_waits=MAX_RATE_LIMIT_WAITS):
		"""on_wait(seconds) is told when a rate limit makes the client pause.
		rate_limit_waits=0 raises on a rate limit instead — for callers someone
		is watching, which shouldn't sit for minutes."""
		self.on_wait = on_wait
		self.rate_limit_waits = rate_limit_waits

	def read(self, operation, **args):
		renewed = False
		waits = 0
		while True:
			token = plaud_auth.access_token(force_renewal=renewed)
			res = requests.post(
				f'{READ_URL}/{operation}',
				json=args,
				headers={'Authorization': f'Bearer {token}', 'Accept': 'application/json'},
				timeout=HTTP_TIMEOUT_SECONDS,
			)
			if res.status_code == 401 and not renewed:
				# Rejected before its clock ran out (revoked, or clocks disagree): renew once
				renewed = True
				continue
			if res.status_code == 401:
				raise plaud_auth.PlaudSignedOut(f'Plaud rejected the sign-in even after renewing it ({operation})')
			if res.status_code == 429 and waits < self.rate_limit_waits:
				waits += 1
				seconds = _retry_after(res)
				if self.on_wait:
					self.on_wait(seconds)
				time.sleep(seconds)
				continue
			if not res.ok:
				code, message = _error_of(res)
				raise PlaudApiError(f'Plaud {operation}: HTTP {res.status_code} {code or ""} {message or ""}'.strip(), res.status_code, code)
			return res.json()

	def list_recordings(self):
		"""Every recording, newest first, across all pages."""
		recordings = []
		cursor = None
		while True:
			args = {'limit': LIST_PAGE_SIZE}
			if cursor:
				args['cursor'] = cursor
			page = self.read('list_recordings', **args)
			# The key's name comes from Plaud's CLI source, not observation. If it's
			# wrong, say so: reading its absence as "no recordings" is how sync
			# once failed silently for months.
			if 'recordings' not in page:
				raise PlaudApiError(f"list_recordings answered without 'recordings'; keys: {sorted(page)}")
			batch = page.get('recordings') or []
			recordings.extend(batch)
			cursor = page.get('next_cursor')
			if not cursor or not batch:
				return recordings

	def get_recording(self, file_id, include_downloads=False):
		args = {'file_id': file_id}
		if include_downloads:
			args['include_downloads'] = True
		return self.read('get_recording', **args)

	def read_content(self, file_id, content_id):
		"""Every page of one content object (a transcript, a summary), raw."""
		pages = []
		cursor = None
		while True:
			args = {'file_id': file_id, 'content_id': content_id, 'limit': CONTENT_PAGE_SIZE}
			if cursor:
				args['cursor'] = cursor
			page = self.read('read_content', **args)
			pages.append(page)
			cursor = page.get('next_cursor')
			if not cursor:
				break
		return pages

def _retry_after(res):
	try:
		return max(1, int(res.headers.get('Retry-After', '')))
	except ValueError:
		return DEFAULT_RETRY_AFTER_SECONDS
