"""Diagnostics for the Check screen.

One row per thing the app depends on. Each row's summary and help are plain
enough for Grandpa to read out over the phone or photograph; detail holds the
raw output for Emerson. Checks only look: none signs in or out or starts a
sync (the Plaud check may renew its token, as any Plaud call does). The one
that costs anything is the test message to Claude.
"""
import json
import subprocess
import sys
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import requests

from sync import archive, plaud_auth
from sync.plaud_api import PlaudApi, PlaudApiError
from sync.sync import folder_for, scan_archive
from web import claude_cli, jobs

PROJECT_ROOT = Path(__file__).parent.parent
LAUNCHER_LOG = PROJECT_ROOT / 'launcher.log'
CLAUDE_TEST_TIMEOUT_SECONDS = 90

OK, WARN, FAIL = 'ok', 'warn', 'fail'

def _row(title, state, summary, help=None, detail='', action=None):
	return {'title': title, 'state': state, 'summary': summary, 'help': help, 'detail': detail, 'action': action}

def _when(value):
	"""Local, readable time from an ISO string or epoch seconds."""
	try:
		if isinstance(value, (int, float)):
			dt = datetime.fromtimestamp(value, tz=timezone.utc)
		else:
			dt = datetime.fromisoformat(value)
	except (TypeError, ValueError, OSError):
		return str(value)
	day = '%#d' if sys.platform == 'win32' else '%-d'
	hour = '%#I' if sys.platform == 'win32' else '%-I'
	return dt.astimezone().strftime(f'%b {day}, %Y {hour}:%M %p')

def _git(*args):
	try:
		r = subprocess.run(['git', '-C', str(PROJECT_ROOT), *args], capture_output=True, text=True, timeout=10)
	except (OSError, subprocess.TimeoutExpired):
		return None
	if r.returncode != 0:
		return None
	return r.stdout.strip()

def code_version():
	commit = _git('log', '-1', '--format=%h %cs %s')
	return commit or 'unknown (not a git checkout, or git missing)'

def check_app(stories_root, config):
	last_update = None
	if LAUNCHER_LOG.exists():
		for line in reversed(jobs.tail(LAUNCHER_LOG, 50).splitlines()):
			if ' update: ' in line:
				last_update = line
				break
	detail = '\n'.join([
		f'code: {code_version()}',
		f'last update check: {last_update or "none logged"}',
		'',
		'server.log:',
		jobs.tail(stories_root / 'server.log', 30),
	])
	summary = f'Version {code_version()}'
	if last_update and 'failed' in last_update:
		return _row('App updates', WARN, summary,
			help="The app couldn't download its latest updates. Ask Emerson.", detail=detail)
	return _row('App updates', OK, summary, detail=detail)

def check_claude(stories_root, config):
	claude = claude_cli.find_claude(config.get('claude_path'))
	if not claude:
		return _row('Claude sign-in', FAIL, "Claude's program wasn't found on this laptop.",
			help='Ask Emerson.')
	version = claude_cli.version(claude)
	auth = claude_cli.auth_status(claude)
	detail = f'path: {claude}\nversion: {version}\nauth status: {auth}'
	if not auth.get('loggedIn'):
		return _row('Claude sign-in', FAIL, 'Claude is not signed in.',
			help=claude_cli.LOGIN_HELP, detail=detail)
	who = auth.get('email') or auth.get('orgName') or 'an account'
	plan = auth.get('subscriptionType')
	return _row('Claude sign-in', OK, f'Signed in as {who}' + (f' ({plan} plan)' if plan else ''), detail=detail)

def check_claude_reply(stories_root, config):
	try:
		reply = claude_cli.run('Reply with only the word OK.', stories_root, CLAUDE_TEST_TIMEOUT_SECONDS,
			override=config.get('claude_path'))
	except claude_cli.ClaudeError as e:
		return _row('Claude answers', FAIL, "Claude didn't answer a test message.", help=e.help, detail=e.detail)
	return _row('Claude answers', OK, 'Claude answered a test message.', detail=f'reply: {reply[:200]}')

def check_internet(stories_root, config):
	results = []
	reachable = 0
	for url in ('https://api.anthropic.com', plaud_auth.BASE_URL):
		try:
			res = requests.get(url, timeout=8)
			results.append(f'{url}: HTTP {res.status_code}')
			reachable += 1
		except requests.RequestException as e:
			results.append(f'{url}: {type(e).__name__}: {e}')
	detail = '\n'.join(results)
	if reachable == 0:
		return _row('Internet', FAIL, "The laptop can't reach the internet.",
			help='Check the Wi-Fi, then tap Check again.', detail=detail)
	if reachable < len(results):
		return _row('Internet', WARN, "Some services can't be reached.", help='Try again in a few minutes.', detail=detail)
	return _row('Internet', OK, 'Online.', detail=detail)

PLAUD_SIGNIN_HELP = 'Tap Sign in to Plaud, then sign in the way you normally do (Apple or Google).'

def check_plaud(stories_root, config):
	title = 'Plaud sign-in'
	try:
		auth = plaud_auth.status()
	except plaud_auth.PlaudAuthError as e:
		return _row(title, FAIL, "Couldn't read the saved Plaud sign-in.",
			help='Tap Check again; if it keeps happening, ask Emerson.', detail=str(e))
	if not auth['signed_in']:
		return _row(title, FAIL, 'Not signed in to Plaud.', help=PLAUD_SIGNIN_HELP, action='plaud_signin')
	expiry = f"access expires {_when(auth['expires_at'])}" if auth['expires_at'] else 'access has no stated expiry'
	auth_lines = [
		f"signed in {_when(auth['signed_in_at'])}",
		f"last renewed {_when(auth['renewed_at'])}",
		expiry,
		f"refresh token: {'yes' if auth['has_refresh_token'] else 'no'}",
		f"scope: {auth['scope']}",
	]
	try:
		recs = PlaudApi(rate_limit_waits=0).list_recordings()
	except plaud_auth.PlaudSignedOut as e:
		return _row(title, FAIL, 'Plaud needs you to sign in again.', help=PLAUD_SIGNIN_HELP,
			detail='\n'.join(auth_lines + [f'{type(e).__name__}: {e}']), action='plaud_signin')
	except (requests.ConnectionError, requests.Timeout) as e:
		return _row(title, FAIL, "Couldn't reach Plaud.", help='Check the internet, then tap Check again.',
			detail='\n'.join(auth_lines + [f'{type(e).__name__}: {e}']))
	except Exception as e:
		if isinstance(e, PlaudApiError) and e.status == 429:
			return _row(title, WARN, 'Plaud asked us to slow down (a sync may be running).',
				help='Tap Check again in a minute.', detail='\n'.join(auth_lines + [str(e)]))
		return _row(title, FAIL, 'Plaud gave an unexpected answer.',
			help='Ask Emerson (Plaud may have changed something).',
			detail='\n'.join(auth_lines + [f'{type(e).__name__}: {e}']))
	recordings_root = stories_root / 'recordings'
	dirs_by_id = scan_archive(recordings_root)[0] if recordings_root.exists() else {}
	missing = []
	for row in recs:
		stored = archive.load(recordings_root / folder_for(recordings_root, row, dirs_by_id))
		if stored is None or stored.format != archive.FORMAT or stored.audio is None:
			missing.append(row)
	newest = max((archive.listing_start_ms(r) for r in recs), default=0)
	newest_text = f'newest recording on Plaud: {_when(newest / 1000)}' if newest else 'no recordings on Plaud'
	summary = f'Signed in. {len(recs)} recordings on Plaud; {newest_text}.'
	# The raw listing row, for checking what the archive's readers assume about it
	sample = json.dumps(recs[0], indent=1, default=str)[:1500] if recs else '(none)'
	detail = '\n'.join(auth_lines + [f'{len(missing)} not fully downloaded yet', '', 'newest recording as Plaud lists it:', sample])
	if missing:
		return _row(title, WARN, summary + f' {len(missing)} not downloaded yet.',
			help='Tap Sync to download them.', detail=detail)
	return _row(title, OK, summary, detail=detail)

def _job_row(title, name, stories_root):
	status = jobs.read_status(name, stories_root)
	detail = jobs.tail(jobs.log_path(name, stories_root), 40)
	if not status['has_status']:
		return _row(title, WARN, 'Never run.', detail=detail)
	if status['running']:
		return _row(title, OK, f"Running now: {status.get('phase') or 'starting'}.", detail=detail)
	when = _when(status.get('completed_at'))
	if status.get('error'):
		return _row(title, FAIL, f'Failed {when}.', help=status.get('help'),
			detail=f"{status['error']}\n\n{detail}", action=status.get('action'))
	warnings = status.get('warnings') or []
	if warnings:
		return _row(title, WARN, f'Finished {when}, with problems.', help=' '.join(warnings), detail=detail)
	return _row(title, OK, f'Finished {when}.', detail=detail)

def check_sync(stories_root, config):
	return _job_row('Last sync', 'sync', stories_root)

def check_ideas(stories_root, config):
	return _job_row('Last ideas', 'ideas', stories_root)

CHECKS = [
	check_internet,
	check_claude,
	check_claude_reply,
	check_plaud,
	check_sync,
	check_ideas,
	check_app,
]

def _safe(fn, stories_root, config):
	try:
		return fn(stories_root, config)
	except Exception:
		return _row(fn.__name__.removeprefix('check_').replace('_', ' ').capitalize(), FAIL,
			'This check itself failed.', help='Ask Emerson.', detail=traceback.format_exc())

def run_all(stories_root, config):
	stories_root = Path(stories_root)
	with ThreadPoolExecutor(max_workers=len(CHECKS)) as pool:
		futures = [pool.submit(_safe, fn, stories_root, config) for fn in CHECKS]
		rows = [f.result() for f in futures]
	return {'checked_at': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'rows': rows}
