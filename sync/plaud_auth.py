"""Signing in to Plaud's official developer API, and keeping that sign-in alive.

OAuth 2.1 with PKCE against mcp.plaud.ai, the service Plaud's own CLI and MCP
sign in to. Each laptop registers itself as its own client (dynamic client
registration) rather than borrowing the CLI's client id. The user signs in on
Plaud's own page, so Sign in with Apple/Google works as it does on the web.

Tokens live in .plaud-tokens.json beside the code. Access tokens are short-
lived and renewed from the refresh token. Plaud may hand out a new refresh
token on each renewal and end the whole sign-in if a used one is presented
again, so renewal happens under a cross-process lock (the server and a sync
subprocess can both need a token at once) and re-reads the file first.
"""
import base64
import hashlib
import json
import secrets
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlencode

import requests

from web import jobs

PROJECT_ROOT = Path(__file__).parent.parent
BASE_URL = 'https://mcp.plaud.ai'
REGISTER_URL = f'{BASE_URL}/register'
AUTHORIZE_URL = f'{BASE_URL}/authorize'
TOKEN_URL = f'{BASE_URL}/token'
RESOURCE = f'{BASE_URL}/mcp'
SCOPE = 'files-all file-sources file-notes file-audio'
CLIENT_NAME = 'Grandpa Memoirs'

CLIENT_FILE = PROJECT_ROOT / '.plaud-client.json'
TOKEN_FILE = PROJECT_ROOT / '.plaud-tokens.json'
LOCK_FILE = PROJECT_ROOT / '.plaud-tokens.lock'

REFRESH_MARGIN_SECONDS = 60
LOCK_TIMEOUT_SECONDS = 60
HTTP_TIMEOUT_SECONDS = 30

class PlaudSignedOut(Exception):
	"""There is no usable sign-in: never signed in, or Plaud refused to renew it.
	Only a fresh sign-in on Plaud's page fixes this. A network failure is not
	this — it says nothing about the sign-in, and treating it as signed out
	would throw away tokens that still work."""

class PlaudAuthError(Exception):
	"""Registration or sign-in failed for a reason other than being signed out."""

TOKEN_READ_ATTEMPTS = 5

def _read_tokens():
	"""The saved tokens, None if there are none. A file that exists but can't
	be read is not "signed out" — it's usually mid-replace by another process —
	so after a few tries that raises PlaudAuthError instead."""
	for _ in range(TOKEN_READ_ATTEMPTS):
		if not TOKEN_FILE.exists():
			return None
		tokens = jobs.read_json(TOKEN_FILE)
		if tokens is not None:
			return tokens
		time.sleep(0.05)
	raise PlaudAuthError("couldn't read the saved Plaud sign-in (.plaud-tokens.json)")

def _error_text(res):
	try:
		body = res.json()
	except ValueError:
		return res.text[:300]
	if isinstance(body, dict) and isinstance(body.get('error'), str):
		description = body.get('error_description')
		return body['error'] + (f' ({description})' if description else '')
	return json.dumps(body)[:300]

def client_id(redirect_uri):
	"""This laptop's registered client id for redirect_uri, registering once."""
	cached = jobs.read_json(CLIENT_FILE)
	if cached and cached.get('redirect_uri') == redirect_uri and cached.get('client_id'):
		return cached['client_id']
	res = requests.post(
		REGISTER_URL,
		json={
			'client_name': CLIENT_NAME,
			'redirect_uris': [redirect_uri],
			'grant_types': ['authorization_code', 'refresh_token'],
			'response_types': ['code'],
			'token_endpoint_auth_method': 'none',
		},
		timeout=HTTP_TIMEOUT_SECONDS,
		allow_redirects=False,
	)
	if not res.ok:
		raise PlaudAuthError(f'client registration failed: HTTP {res.status_code} {_error_text(res)}')
	data = res.json()
	if not data.get('client_id'):
		raise PlaudAuthError(f'client registration returned no client_id: {json.dumps(data)[:300]}')
	jobs.write_json(CLIENT_FILE, {
		'client_id': data['client_id'],
		'redirect_uri': redirect_uri,
		'registered_at': int(time.time()),
		'response': data,
	})
	return data['client_id']

def start_sign_in(redirect_uri):
	"""(URL of Plaud's sign-in page, pending state for finish_sign_in)."""
	cid = client_id(redirect_uri)
	verifier = secrets.token_urlsafe(32)
	challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode('ascii')).digest()).rstrip(b'=').decode('ascii')
	state = secrets.token_urlsafe(16)
	params = {
		'client_id': cid,
		'redirect_uri': redirect_uri,
		'response_type': 'code',
		'code_challenge': challenge,
		'code_challenge_method': 'S256',
		'state': state,
		'scope': SCOPE,
		'resource': RESOURCE,
	}
	pending = {'state': state, 'verifier': verifier, 'redirect_uri': redirect_uri, 'client_id': cid}
	return f'{AUTHORIZE_URL}?{urlencode(params)}', pending

def _token_set(data, client, previous=None):
	"""Our stored form of a token-endpoint answer."""
	now = int(time.time())
	tokens = dict(previous or {})
	tokens.update({
		'client_id': client,
		'access_token': data['access_token'],
		# Rotated when Plaud returns a new one; otherwise the old one stays valid
		'refresh_token': data.get('refresh_token') or tokens.get('refresh_token'),
		'token_type': data.get('token_type') or 'Bearer',
		'scope': data.get('scope') or tokens.get('scope'),
		'expires_at': now + int(data['expires_in']) if data.get('expires_in') else None,
		'renewed_at': now,
	})
	tokens.setdefault('signed_in_at', now)
	return tokens

def finish_sign_in(code, pending):
	res = requests.post(
		TOKEN_URL,
		data={
			'grant_type': 'authorization_code',
			'code': code,
			'redirect_uri': pending['redirect_uri'],
			'client_id': pending['client_id'],
			'code_verifier': pending['verifier'],
			'resource': RESOURCE,
		},
		headers={'Accept': 'application/json'},
		timeout=HTTP_TIMEOUT_SECONDS,
	)
	if not res.ok:
		detail = _error_text(res)
		_forget_dead_client(detail)
		raise PlaudAuthError(f'sign-in failed at the token exchange: HTTP {res.status_code} {detail}')
	data = res.json()
	if not data.get('access_token'):
		raise PlaudAuthError('sign-in returned no access token')
	with _token_lock():
		tokens = _token_set(data, pending['client_id'])
		tokens['signed_in_at'] = tokens['renewed_at']
		jobs.write_json(TOKEN_FILE, tokens)
	return tokens

def _forget_dead_client(oauth_error):
	"""Plaud no longer knows our registered client (it may expire registrations;
	undocumented). Drop the cached registration so the next sign-in registers
	afresh instead of failing on Plaud's page with the dead id."""
	if oauth_error.startswith('invalid_client') and CLIENT_FILE.exists():
		CLIENT_FILE.unlink()

@contextmanager
def _token_lock():
	"""Cross-process exclusive lock around reading-and-renewing the tokens."""
	LOCK_FILE.touch(exist_ok=True)
	with open(LOCK_FILE, 'r+') as f:
		deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
		while True:
			try:
				if sys.platform == 'win32':
					import msvcrt
					msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
				else:
					import fcntl
					fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
				break
			except OSError:
				if time.monotonic() > deadline:
					raise PlaudAuthError('timed out waiting for another process to finish renewing the Plaud sign-in')
				time.sleep(0.2)
		try:
			yield
		finally:
			if sys.platform == 'win32':
				import msvcrt
				f.seek(0)
				msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
			else:
				import fcntl
				fcntl.flock(f.fileno(), fcntl.LOCK_UN)

def _needs_renewal(tokens):
	expires_at = tokens.get('expires_at')
	return bool(expires_at) and time.time() > expires_at - REFRESH_MARGIN_SECONDS

def _renew(tokens):
	if not tokens.get('refresh_token'):
		raise PlaudSignedOut('the Plaud sign-in expired and has no refresh token')
	res = requests.post(
		TOKEN_URL,
		data={
			'grant_type': 'refresh_token',
			'refresh_token': tokens['refresh_token'],
			'client_id': tokens['client_id'],
			'resource': RESOURCE,
		},
		headers={'Accept': 'application/json'},
		timeout=HTTP_TIMEOUT_SECONDS,
	)
	if not res.ok:
		detail = _error_text(res)
		# Tokens issued to a client Plaud has dropped are as dead as a refused grant
		dead_client = detail.startswith('invalid_client')
		_forget_dead_client(detail)
		rejected = res.status_code in (401, 403) or (res.status_code == 400 and (detail.startswith('invalid_grant') or dead_client))
		if rejected:
			raise PlaudSignedOut(f'Plaud refused to renew the sign-in: HTTP {res.status_code} {detail}')
		raise PlaudAuthError(f'renewing the Plaud sign-in failed: HTTP {res.status_code} {detail}')
	data = res.json()
	if not data.get('access_token'):
		raise PlaudAuthError('renewal returned no access token')
	renewed = _token_set(data, tokens['client_id'], previous=tokens)
	jobs.write_json(TOKEN_FILE, renewed)
	return renewed

def access_token(force_renewal=False):
	"""A current access token, renewing it first when it's about to expire (or
	when force_renewal says Plaud just rejected it). Raises PlaudSignedOut."""
	tokens = _read_tokens()
	if not tokens or not tokens.get('access_token'):
		raise PlaudSignedOut('not signed in to Plaud')
	if not force_renewal and not _needs_renewal(tokens):
		return tokens['access_token']
	rejected_token = tokens['access_token']
	with _token_lock():
		# Another process may have renewed while we waited for the lock. Never
		# fall back to the copy read before it: its refresh token may be spent.
		tokens = _read_tokens()
		if not tokens or not tokens.get('access_token'):
			raise PlaudSignedOut('not signed in to Plaud')
		fresh = not _needs_renewal(tokens)
		renewed_elsewhere = tokens.get('access_token') != rejected_token
		if fresh and (renewed_elsewhere or not force_renewal):
			return tokens['access_token']
		return _renew(tokens)['access_token']

def status():
	"""What the stored sign-in looks like, without contacting Plaud. Raises
	PlaudAuthError if the token file exists but can't be read."""
	tokens = _read_tokens()
	if not tokens or not tokens.get('access_token'):
		return {'signed_in': False}
	return {
		'signed_in': True,
		'signed_in_at': tokens.get('signed_in_at'),
		'renewed_at': tokens.get('renewed_at'),
		'expires_at': tokens.get('expires_at'),
		'has_refresh_token': bool(tokens.get('refresh_token')),
		'scope': tokens.get('scope'),
	}
