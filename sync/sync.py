"""Pull new Plaud recordings + metadata to the local filesystem, through
Plaud's official API (sync/plaud_api.py, signed in by sync/plaud_auth.py).

The server runs it at startup and every few hours while it's up, and from
the Sync button. Idempotent — safe to run repeatedly. A recording is fetched again only when Plaud's version stamp for
it changes (a transcript finishing, a summary regenerated) or its audio is
missing; everything else is skipped without a request.

Layout produced under <stories_root>/recordings/: see sync/archive.py.

Plus:
  <stories_root>/sync-status.json    <- read by the web UI status indicator
  <stories_root>/sync.lock           <- prevents concurrent runs
"""
import json
import os
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).parent.parent))

from sync import archive, plaud_auth
from sync.plaud_api import PlaudApi, PlaudApiError
from web.jobs import Reporter

PROJECT_ROOT = Path(__file__).parent.parent
CONFIG_PATH = PROJECT_ROOT / 'config.json'
# The server clears a leftover lock itself (it knows whether its sync is
# alive); this staleness covers sync.py run by hand from a console
LOCK_STALE_SECONDS = 30 * 60  # if older, assume previous sync died
AUDIO_TIMEOUT_SECONDS = 120

DEFAULT_CONFIG = {
	'stories_root': str(Path.home() / 'Documents' / 'Grandpa Stories'),
	'claude_path': None,
}

def load_config():
	if not CONFIG_PATH.exists():
		return dict(DEFAULT_CONFIG)
	with open(CONFIG_PATH, encoding='utf-8') as f:
		user = json.load(f)
	return {**DEFAULT_CONFIG, **user}

def now_iso():
	return datetime.now(timezone.utc).isoformat(timespec='seconds')

def acquire_lock(stories_root):
	lock = stories_root / 'sync.lock'
	if lock.exists():
		try:
			age = time.time() - lock.stat().st_mtime
		except OSError:
			age = 0
		if age < LOCK_STALE_SECONDS:
			return None
	lock.write_text(str(int(time.time())), encoding='utf-8')
	return lock

def release_lock(lock_path):
	if lock_path and lock_path.exists():
		try:
			lock_path.unlink()
		except OSError:
			pass

SIGN_IN = 'plaud_signin'

class UnmatchedArchiveError(Exception):
	"""Plaud's recordings don't line up with the ones already archived, so
	syncing would file every one of them again under a new folder."""

class EmptyPlaudListError(Exception):
	"""Plaud listed nothing while recordings are archived: most likely someone
	signed in with a different Plaud account. Finishing "successfully" here
	would be the silent nothing-synced failure all over again."""

def explain_failure(e):
	"""(what Grandpa should do, the button the UI should offer) for an
	exception that stopped a sync."""
	if isinstance(e, plaud_auth.PlaudSignedOut):
		return "Plaud needs you to sign in. Tap Sign in to Plaud, then sign in the way you normally do (Apple or Google).", SIGN_IN
	if isinstance(e, plaud_auth.PlaudAuthError):
		return "Couldn't renew the Plaud sign-in. Try Sync again in a few minutes; if it keeps happening, tap Sign in to Plaud.", SIGN_IN
	if isinstance(e, UnmatchedArchiveError):
		return "Sync stopped so it wouldn't download all your recordings a second time. Ask Emerson.", None
	if isinstance(e, EmptyPlaudListError):
		return "Plaud shows no recordings for the account that's signed in. If someone signed in with a different account, tap Sign in to Plaud and use Grandpa's.", SIGN_IN
	if isinstance(e, PlaudApiError) and e.status == 403:
		return "Plaud didn't allow access to your recordings. Tap Sign in to Plaud and sign in again.", SIGN_IN
	if isinstance(e, (requests.ConnectionError, requests.Timeout)):
		return "Couldn't reach Plaud. Check that the laptop is online, then tap Sync again.", None
	if isinstance(e, (requests.HTTPError, PlaudApiError)):
		return "Plaud's service answered with an error. Try again later; if it keeps happening, ask Emerson (Plaud may have changed something).", None
	return "Sync ran into an unexpected problem. Ask Emerson, and mention the details below.", None

def download_audio(recording, rec_dir):
	"""Save the recording's audio. False if Plaud lists no audio for it."""
	audio = next((c for c in recording.get('contents') or [] if isinstance(c, dict) and archive.is_audio(c)), None)
	if audio is None:
		return False
	url = audio.get('download_url')
	if not audio.get('download_available') or not url:
		raise PlaudApiError(f"audio isn't downloadable ({audio.get('download_unavailable_reason') or 'no link'})")
	# A presigned link: it carries its own authorization
	with requests.get(url, stream=True, timeout=AUDIO_TIMEOUT_SECONDS) as res:
		res.raise_for_status()
		ext = archive.extension_for(res.headers.get('Content-Type'), url)
		part = rec_dir / f'audio{ext}.part'
		with open(part, 'wb') as f:
			for chunk in res.iter_content(chunk_size=65536):
				if chunk:
					f.write(chunk)
	os.replace(part, rec_dir / f'audio{ext}')
	return True

def fetch_contents(api, file_id, recording):
	"""Every text content object of the recording, raw, as archive.write stores them."""
	contents = []
	for content in recording.get('contents') or []:
		if not isinstance(content, dict) or archive.is_audio(content) or not content.get('content_id'):
			continue
		entry = {k: v for k, v in content.items() if k not in archive.EPHEMERAL_KEYS}
		try:
			entry['pages'] = api.read_content(file_id, content['content_id'])
		except PlaudApiError as e:
			# Still processing, or not text. When it changes, so does the
			# recording's version stamp, and the next sync fetches it again.
			entry['error'] = str(e)
		contents.append(entry)
	return contents

def folder_for(recordings_root, row, dirs_by_id):
	"""The folder name a listed recording lives in.

	Found by Plaud id first: a start time that comes back rounded differently
	would otherwise miss its folder, or land in a neighbour's (some recordings
	start a second apart). Otherwise named by start time — and if that folder
	already holds a different recording in the official format (two started in
	the same second), the id is added to keep them apart. A retired-API record
	there is never treated as a different recording: its id may not carry over
	to the new API, and matching by time is how it migrates."""
	file_id = archive.listing_id(row)
	known = dirs_by_id.get(file_id)
	if known:
		return known
	name = archive.dirname_for(archive.listing_start_ms(row)) or f'unknown-time_{file_id}'
	stored = archive.load(recordings_root / name)
	if stored is not None and stored.format == archive.FORMAT and stored.plaud_id and stored.plaud_id != file_id:
		return f'{name}_{file_id[:8]}'
	return name

def _is_stale(stored, version):
	if stored is None or stored.format != archive.FORMAT:
		return True
	if version is not None:
		return str(stored.version) != str(version)
	# No version stamp to compare (its field name is a guess): keep fetching a
	# recording until its transcript and every content object have arrived
	incomplete = any(c.get('error') for c in stored.data.get('contents') or [])
	return incomplete or not stored.transcript_segments

def sync_one(api, row, recordings_root, dirs_by_id):
	"""Bring one recording up to date. Returns the list of what was done
	('new' | 'migrated' | 'updated', 'audio' or 'no_audio', 'transcript');
	empty if nothing."""
	file_id = archive.listing_id(row)
	if not file_id:
		raise PlaudApiError("a recording in Plaud's list has no id")
	rec_dir = recordings_root / folder_for(recordings_root, row, dirs_by_id)
	stored = archive.load(rec_dir)
	stale = _is_stale(stored, archive.listing_version(row))
	need_audio = archive.audio_path(rec_dir) is None
	if not stale and not need_audio:
		return []

	rec_dir.mkdir(parents=True, exist_ok=True)
	recording = api.get_recording(file_id, include_downloads=need_audio)
	actions = []
	if stale:
		previous = stored.format if stored else None
		saved = archive.write(rec_dir, row, recording, fetch_contents(api, file_id, recording))
		if previous is None:
			actions.append('new')
		elif previous == archive.FORMAT:
			actions.append('updated')
		else:
			actions.append('migrated')
		if saved.transcript_segments:
			actions.append('transcript')
	if need_audio:
		actions.append('audio' if download_audio(recording, rec_dir) else 'no_audio')
	return actions

def scan_archive(recordings_root):
	"""({Plaud id: folder name} for every archived recording, {folders still
	holding only a record from the retired web API})."""
	dirs_by_id = {}
	legacy = set()
	for d in recordings_root.iterdir():
		if not d.is_dir():
			continue
		stored = archive.load(d)
		if stored is None:
			continue
		if stored.plaud_id:
			dirs_by_id[stored.plaud_id] = d.name
		if stored.format != archive.FORMAT:
			legacy.add(d.name)
	return dirs_by_id, legacy

def check_archive_matches(rows, dirs_by_id, legacy):
	"""Recordings archived before the move to the official API are matched by
	Plaud id, else by recording time (their folder names). If not one of them
	matches either way, the new API identifies recordings differently and
	syncing would file every one again under a new folder."""
	if not legacy:
		return
	for row in rows:
		file_id = archive.listing_id(row)
		if dirs_by_id.get(file_id) in legacy:
			return
		if archive.dirname_for(archive.listing_start_ms(row)) in legacy:
			return
	remote = sorted(name for name in (archive.dirname_for(archive.listing_start_ms(r)) for r in rows) if name)
	raise UnmatchedArchiveError(
		f"none of Plaud's {len(rows)} recordings match the {len(legacy)} archived folders by id or recording time "
		f"(e.g. local {sorted(legacy)[0]}, Plaud {remote[0] if remote else 'no start times'}, "
		f"Plaud id {archive.listing_id(rows[0]) if rows else 'none'})"
	)

def sync():
	config = load_config()
	stories_root = Path(config['stories_root'])
	stories_root.mkdir(parents=True, exist_ok=True)
	recordings_root = stories_root / 'recordings'
	recordings_root.mkdir(parents=True, exist_ok=True)

	print(f"Stories root: {stories_root}")

	# Lock before touching the status file: a second sync must not overwrite
	# the running one's progress
	lock = acquire_lock(stories_root)
	if lock is None:
		print('Another sync already in progress (sync.lock held)')
		return

	report = Reporter('sync', stories_root)
	phase = {'text': ''}

	def set_phase(text, **fields):
		phase['text'] = text
		report.update(phase=text, **fields)

	def on_wait(seconds):
		report.update(phase=f"{phase['text']} (Plaud asked us to slow down; waiting {seconds}s)")

	try:
		api = PlaudApi(on_wait=on_wait)
		set_phase('Asking Plaud for the list of recordings')
		rows = api.list_recordings()
		total_remote = len(rows)
		print(f"Remote: {total_remote} recordings")

		limit = os.environ.get('GRANDPA_SYNC_LIMIT')
		if limit:
			rows = rows[:int(limit)]
			print(f"(limited to first {len(rows)} for this run)")

		dirs_by_id, legacy = scan_archive(recordings_root)
		if total_remote == 0 and dirs_by_id:
			raise EmptyPlaudListError(f'Plaud listed no recordings, but {len(dirs_by_id)} are archived')
		check_archive_matches(rows, dirs_by_id, legacy)
		catching_up = ' — catching up on older recordings, this first sync takes a while' if legacy else ''

		counts = {'new': 0, 'migrated': 0, 'updated': 0, 'audio': 0, 'no_audio': 0, 'with_transcript': 0, 'skipped': 0, 'errors': 0}
		item_errors = []
		for i, row in enumerate(rows, 1):
			set_phase(f'Checking recording {i} of {len(rows)}{catching_up}', total_remote=total_remote, **counts)
			try:
				actions = sync_one(api, row, recordings_root, dirs_by_id)
			except (plaud_auth.PlaudSignedOut, plaud_auth.PlaudAuthError):
				# About the sign-in, not this recording: every other one would fail the same way
				raise
			except PlaudApiError as e:
				if e.status in (401, 403):
					raise
				counts['errors'] += 1
				item_errors.append(f"{archive.listing_id(row)}: {type(e).__name__}: {e}")
				print(f"  ! {archive.listing_id(row)}: {e}")
				continue
			except Exception as e:
				counts['errors'] += 1
				item_errors.append(f"{archive.listing_id(row)}: {type(e).__name__}: {e}")
				print(f"  ! {archive.listing_id(row)}: {e}")
				traceback.print_exc()
				continue
			if not actions:
				counts['skipped'] += 1
				continue
			for action in ('new', 'migrated', 'updated', 'audio', 'no_audio'):
				if action in actions:
					counts[action] += 1
			if 'transcript' in actions:
				counts['with_transcript'] += 1
			print(f"  {folder_for(recordings_root, row, dirs_by_id)}: {', '.join(actions)}")

		warnings = []
		if counts['errors']:
			warnings.append(f"{counts['errors']} recording(s) couldn't be downloaded; the next sync will try them again.")
		if counts['no_audio']:
			warnings.append(f"{counts['no_audio']} recording(s) came without audio. Ask Emerson.")

		# Regenerate the one-line-per-recording index that Claude sees in context
		set_phase('Updating the recording list for Claude', **counts)
		try:
			from scripts.generate_summaries import generate as generate_summaries
			generate_summaries(stories_root)
		except Exception as e:
			warnings.append(f"The recording list for Claude wasn't updated ({type(e).__name__}: {e}).")
			print(f"  ! summary generation failed: {e}")

		# Refresh the Ideas screen if this sync brought new recording content
		# (re-filing old recordings under the new API brings nothing new)
		brought_new = counts['new'] > 0 or counts['updated'] > 0
		if brought_new:
			set_phase('Writing new ideas')
			try:
				from scripts.generate_leading_questions import generate as generate_ideas
				generate_ideas(stories_root)
			except Exception as e:
				warnings.append(f"New ideas weren't written: {getattr(e, 'help', None) or e}")
				print(f"  ! leading-questions generation failed: {e}")

		report.finish(
			total_remote=total_remote,
			warnings=warnings,
			item_errors=item_errors[-5:],
			**counts,
		)
		print(f"Done: {counts}")
	except Exception as e:
		help, action = explain_failure(e)
		report.fail(f"{type(e).__name__}: {e}", help, action)
		traceback.print_exc()
		raise
	finally:
		release_lock(lock)

if __name__ == '__main__':
	sync()
