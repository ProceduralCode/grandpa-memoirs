"""The on-disk recording archive: what sync writes, what everything else reads.

  recordings/<YYYY-MM-DD_HH-MM-SS>/   folder named by recording start (local time)
    audio.<ext>        original audio as Plaud serves it (mp3 for older recordings)
    data.json          {'api': 'plaud-v2', 'fetched_at', 'listing', 'recording', 'contents'}
    data-v1.json       the same recording as the retired web API returned it, if
                       it was archived before the move to the official API

data.json keeps Plaud's responses raw, minus only the download links (they
expire within a day): `listing` is the recording's row from list_recordings,
`recording` is get_recording, and `contents` holds every text content object
(transcript, summary, notes) as the raw pages read_content returned. Nothing
is decomposed at ingest — later needs may want fields nobody thought
important now — so interpretation happens here, at read time.

Field names the readers below rely on beyond `name`/`file_id`/`*_ms` were
taken from Plaud's CLI source, not observed; each reader tries the likely
names, and a wrong guess only needs a change here, never a re-download.

Records written by the retired web API (data.json without an 'api' key, or
data-v1.json) are still read, so a recording the official API can't return
keeps working.
"""
import json
from datetime import datetime, timezone
from pathlib import Path

from web import jobs

FORMAT = 'plaud-v2'
AUDIO_MEDIA_TYPES = {
	'.mp3': 'audio/mpeg',
	'.m4a': 'audio/mp4',
	'.mp4': 'audio/mp4',
	'.ogg': 'audio/ogg',
	'.opus': 'audio/ogg',
	'.wav': 'audio/wav',
	'.webm': 'audio/webm',
	'.aac': 'audio/aac',
}
EXTENSION_FOR_MEDIA_TYPE = {
	'audio/mpeg': '.mp3',
	'audio/mp3': '.mp3',
	'audio/mp4': '.m4a',
	'audio/x-m4a': '.m4a',
	'audio/aac': '.aac',
	'audio/ogg': '.ogg',
	'audio/opus': '.opus',
	'audio/wav': '.wav',
	'audio/x-wav': '.wav',
	'audio/webm': '.webm',
}
EPHEMERAL_KEYS = ('download_url', 'download_expires_at')

def _first(d, *keys):
	for key in keys:
		value = (d or {}).get(key)
		if value not in (None, ''):
			return value
	return None

def _as_ms(value):
	"""Epoch milliseconds from a number (ms or s) or an ISO string."""
	if value in (None, ''):
		return 0
	if isinstance(value, (int, float)):
		return int(value if value > 1e11 else value * 1000)
	try:
		return int(float(value) if float(value) > 1e11 else float(value) * 1000)
	except ValueError:
		pass
	try:
		dt = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
	except ValueError:
		return 0
	if dt.tzinfo is None:
		dt = dt.replace(tzinfo=timezone.utc)
	return int(dt.timestamp() * 1000)

# Listing rows (list_recordings)

def listing_id(row):
	return _first(row, 'file_id', 'id')

def listing_start_ms(row):
	# start_at_ms is the recording start; created_at_ms is ingest time, close but not equal
	return _as_ms(_first(row, 'start_at_ms', 'start_at', 'start_time', 'created_at_ms'))

def listing_version(row):
	"""Changes whenever Plaud updates the recording (a transcript finishing,
	a summary regenerated), which is when it needs fetching again."""
	return _first(row, 'version_ms', 'updated_at_ms', 'version')

def dirname_for(start_ms):
	if not start_ms:
		return None
	return datetime.fromtimestamp(start_ms / 1000).strftime('%Y-%m-%d_%H-%M-%S')

# Content objects (get_recording's inventory)

def content_type(content):
	return str((content or {}).get('content_type') or '').lower()

def is_audio(content):
	return content_type(content) == 'audio'

def strip_ephemeral(recording):
	"""get_recording minus its expiring download links."""
	cleaned = json.loads(json.dumps(recording))
	for content in cleaned.get('contents') or []:
		if isinstance(content, dict):
			for key in EPHEMERAL_KEYS:
				content.pop(key, None)
	return cleaned

# Writing

def write(rec_dir, listing, recording, contents):
	"""Store a recording's official-API responses as data.json. A retired-API
	data.json is moved aside to data-v1.json — after the new file is fully
	written, so a failure part-way leaves the old record in place."""
	rec_dir = Path(rec_dir)
	rec_dir.mkdir(parents=True, exist_ok=True)
	data = {
		'api': FORMAT,
		'fetched_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
		'listing': listing,
		'recording': strip_ephemeral(recording),
		'contents': contents,
	}
	path = rec_dir / 'data.json'
	tmp = rec_dir / 'data.json.new'
	tmp.write_text(json.dumps(data, indent=2, default=str), encoding='utf-8')
	old = jobs.read_json(path)
	v1_path = rec_dir / 'data-v1.json'
	if old is not None and old.get('api') != FORMAT and not v1_path.exists():
		jobs.replace(path, v1_path)
	jobs.replace(tmp, path)
	return load(rec_dir)

def audio_path(rec_dir):
	for path in sorted(Path(rec_dir).glob('audio.*')):
		if path.suffix.lower() in AUDIO_MEDIA_TYPES:
			return path
	return None

def audio_media_type(path):
	return AUDIO_MEDIA_TYPES.get(Path(path).suffix.lower(), 'application/octet-stream')

def extension_for(media_type, url=''):
	media_type = (media_type or '').split(';')[0].strip().lower()
	if media_type in EXTENSION_FOR_MEDIA_TYPE:
		return EXTENSION_FOR_MEDIA_TYPE[media_type]
	suffix = Path(url.split('?')[0]).suffix.lower()
	return suffix if suffix in AUDIO_MEDIA_TYPES else '.mp3'

# Reading

def load(rec_dir):
	"""The recording in rec_dir as a Recording, or None if it has no data."""
	rec_dir = Path(rec_dir)
	# A write interrupted between moving the old record aside and putting the
	# new one in place leaves only data-v1.json; the recording stays readable
	data = jobs.read_json(rec_dir / 'data.json') or jobs.read_json(rec_dir / 'data-v1.json')
	if data is None:
		return None
	if data.get('api') == FORMAT:
		return _OfficialRecording(rec_dir, data)
	return _RetiredRecording(rec_dir, data)

class Recording:
	format = None

	def __init__(self, rec_dir, data):
		self.dir = Path(rec_dir)
		self.id = self.dir.name
		self.data = data

	@property
	def audio(self):
		return audio_path(self.dir)

class _OfficialRecording(Recording):
	format = FORMAT

	@property
	def _meta(self):
		recording = self.data.get('recording') or {}
		return recording.get('metadata') or recording

	@property
	def plaud_id(self):
		return listing_id(self.data.get('listing'))

	@property
	def title(self):
		return _first(self.data.get('listing'), 'name', 'file_name', 'title') or _first(self._meta, 'name', 'file_name', 'title') or self.id

	@property
	def start_ms(self):
		return listing_start_ms(self.data.get('listing')) or listing_start_ms(self._meta)

	@property
	def duration_ms(self):
		return _as_ms(_first(self.data.get('listing'), 'duration_ms')) or _as_ms(_first(self._meta, 'duration_ms', 'duration'))

	@property
	def version(self):
		return listing_version(self.data.get('listing'))

	def _contents(self, *needles, exclude=()):
		found = []
		for content in self.data.get('contents') or []:
			kind = content_type(content)
			if any(n in kind for n in needles) and not any(x in kind for x in exclude):
				found.append(content)
		return found

	@property
	def transcript_segments(self):
		# Prefer the raw transcript over an AI-polished one
		candidates = self._contents('transcri', exclude=('polish',)) or self._contents('transcri')
		for content in candidates:
			segments = _segments_from_pages(content.get('pages') or [])
			if segments:
				return segments
		return []

	@property
	def summary_markdown(self):
		for content in self._contents('summar') + self._contents('note'):
			text = _text_from_pages(content.get('pages') or [])
			if text.strip():
				return text
		return ''

class _RetiredRecording(Recording):
	format = 'plaud-web-v1'

	@property
	def _detail(self):
		return self.data.get('detail') or {}

	@property
	def plaud_id(self):
		return self._detail.get('file_id') or self._detail.get('id')

	@property
	def title(self):
		return self._detail.get('file_name') or self.id

	@property
	def start_ms(self):
		return self._detail.get('start_time') or 0

	@property
	def duration_ms(self):
		return self._detail.get('duration') or 0

	@property
	def version(self):
		return None

	@property
	def transcript_segments(self):
		for key, value in (self.data.get('fetched_content') or {}).items():
			if key.startswith('source_transaction:') and isinstance(value, list) and value:
				return value
		return []

	@property
	def summary_markdown(self):
		for key, value in (self.data.get('fetched_content') or {}).items():
			if key.startswith('auto_sum:') and isinstance(value, str) and value:
				return value
		return ''

def _page_body(page):
	return _first(page, 'items', 'content', 'data_content', 'text')

def _segments_from_pages(pages):
	segments = []
	for page in pages:
		body = _page_body(page)
		if isinstance(body, str) and body.lstrip()[:1] == '[':
			try:
				body = json.loads(body)
			except json.JSONDecodeError:
				pass
		if not isinstance(body, list):
			continue
		for seg in body:
			if not isinstance(seg, dict):
				continue
			segments.append({
				'speaker': _first(seg, 'speaker', 'speaker_name') or 'Speaker',
				'content': _first(seg, 'content', 'text', 'topic') or '',
				'start_time': _offset_ms(_first(seg, 'start_time', 'start_ms', 'start')),
			})
	return segments

def _offset_ms(value):
	# Milliseconds into the recording, as the retired API and Plaud's CLI both use
	try:
		return int(float(value))
	except (TypeError, ValueError):
		return 0

def _text_from_pages(pages):
	parts = []
	for page in pages:
		body = _page_body(page)
		if isinstance(body, str):
			parts.append(body)
	return ''.join(parts)
