"""FastAPI backend for the Grandpa web UI.

Endpoints:
  GET  /api/health                             liveness check
  GET  /api/status                             sync-status.json contents
  GET  /api/conversations                      list (id, title, updated_at, count)
  POST /api/conversations                      create; returns the new conversation
  GET  /api/conversations/{id}                 full conversation with messages
  POST /api/conversations/{id}/messages        send user message; SSE streams response
  DELETE /api/conversations/{id}               delete
  POST /api/sync                               start sync (also runs by itself every few hours)
  GET  /api/check                              run the Check screen's diagnostics
  POST /api/plaud/signin                       start Plaud sign-in; returns Plaud's sign-in URL
  GET  /api/plaud/callback                     where Plaud's sign-in page sends the browser back

Claude invocations:
  - Spawned as subprocess of `claude -p` with CWD = stories_root, prompt on stdin.
  - Prompt is built fresh each turn from the conversation's history (claude -p is
    stateless), via conversations.build_prompt.
  - Response is streamed to the client as Server-Sent Events; the full assistant
    message is appended to the conversation only after the stream completes.
  - A failure streams an `error` event of {help, detail}: help is for Grandpa,
    detail is claude's own message (see claude_cli).
"""
import asyncio
import json
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from datetime import datetime, timezone
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).parent.parent))
import requests

from sync import archive, plaud_auth
from sync.sync import load_config
from web import check, claude_cli, jobs
from web import conversations as convo
from web.prompts import compose_chat_prompt

import yaml

PROJECT_ROOT = Path(__file__).parent.parent
HOST = '127.0.0.1'
PORT = 8000
APP_URL = f'http://{HOST}:{PORT}/'
CLAUDE_TIMEOUT_SECONDS = 300
# stream-json puts each event on one line, and an event carrying a tool result
# (Claude reading a recording's data.json) runs far past asyncio's 64KB default
STREAM_LINE_LIMIT = 64 * 1024 * 1024

def log(message):
	print(f'{datetime.now().strftime("%Y-%m-%d %H:%M:%S")} {message}', flush=True)

def stories_root():
	root = Path(load_config()['stories_root'])
	root.mkdir(parents=True, exist_ok=True)
	return root

# Why sync runs on a schedule as well as from the button: ARCHITECTURE.md, "Sync"
AUTO_SYNC_FIRST_DELAY_SECONDS = 30
AUTO_SYNC_INTERVAL_SECONDS = 4 * 60 * 60

async def _auto_sync():
	await asyncio.sleep(AUTO_SYNC_FIRST_DELAY_SECONDS)
	while True:
		try:
			result = await asyncio.to_thread(jobs.start, 'sync', stories_root())
			log(f'auto sync: {result}')
		except Exception as e:
			log(f'auto sync failed to start: {type(e).__name__}: {e}')
		await asyncio.sleep(AUTO_SYNC_INTERVAL_SECONDS)

@asynccontextmanager
async def lifespan(app):
	task = asyncio.create_task(_auto_sync())
	yield
	task.cancel()

app = FastAPI(title='Grandpa Backend', lifespan=lifespan)
app.add_middleware(
	CORSMiddleware,
	allow_origins=['*'],
	allow_methods=['*'],
	allow_headers=['*'],
)

@app.middleware('http')
async def revalidate_static(request, call_next):
	"""Updates arrive by git pull; without this Chrome may keep running a cached
	app.js against the new server. no-cache still uses the cache, after asking."""
	response = await call_next(request)
	if not request.url.path.startswith('/api/'):
		response.headers['Cache-Control'] = 'no-cache'
	return response

class CreateConvRequest(BaseModel):
	title: Optional[str] = None

class MessageRequest(BaseModel):
	content: str

@app.get('/api/health')
def health():
	return {'ok': True}

@app.post('/api/shutdown')
def shutdown():
	"""Graceful shutdown — used instead of taskkill. Tells the running uvicorn
	Server to exit its loop after the current request; the event loop winds
	down normally. No orphaned workers, no zombie sockets."""
	server = getattr(app.state, 'uvicorn_server', None)
	if server is None:
		return {'status': 'no_server_reference'}
	server.should_exit = True
	return {'status': 'shutting_down'}

@app.get('/api/status')
def status():
	return jobs.read_status('sync', stories_root())

@app.post('/api/sync')
def trigger_sync():
	"""Kick off sync.py as a detached subprocess. Returns immediately.
	The sync writes progress to sync-status.json which the UI polls."""
	result = jobs.start('sync', stories_root())
	log(f'sync: {result}')
	return {'status': result}

@app.get('/api/check')
def run_check():
	return check.run_all(stories_root(), load_config())

# Plaud sign-in: the Check screen's button sends the tab to Plaud's own sign-in
# page, which sends it back here with a one-time code to exchange for tokens.
PLAUD_REDIRECT_URI = f'{APP_URL}api/plaud/callback'
SIGNIN_PENDING_SECONDS = 15 * 60
_pending_signins = {}  # state -> (started, pending), for sign-ins this server started
_last_signin = {}  # the most recent sign-in's outcome, for the Check screen

@app.post('/api/plaud/signin')
def plaud_signin():
	try:
		url, pending = plaud_auth.start_sign_in(PLAUD_REDIRECT_URI)
	except (plaud_auth.PlaudAuthError, requests.RequestException) as e:
		log(f'plaud sign-in start failed: {e}')
		raise HTTPException(status_code=502, detail=str(e))
	now = time.time()
	for state in [s for s, (started, _) in _pending_signins.items() if now - started > SIGNIN_PENDING_SECONDS]:
		del _pending_signins[state]
	_pending_signins[pending['state']] = (now, pending)
	return {'url': url}

@app.get('/api/plaud/callback')
def plaud_callback(state: str = '', code: str = '', error: str = '', error_description: str = ''):
	entry = _pending_signins.pop(state, None)
	if error:
		outcome = f'Plaud returned: {error} {error_description}'.strip()
	elif not entry:
		outcome = 'This sign-in link is stale or was already used. Tap Sign in to Plaud again.'
	elif not code:
		outcome = 'Plaud sent no sign-in code back.'
	else:
		try:
			plaud_auth.finish_sign_in(code, entry[1])
			outcome = None
		except (plaud_auth.PlaudAuthError, requests.RequestException) as e:
			outcome = str(e)
	_last_signin.clear()
	_last_signin.update({'ok': outcome is None, 'error': outcome, 'at': jobs.now_iso()})
	log(f'plaud sign-in: {"ok" if outcome is None else outcome}')
	if outcome is None:
		# Sign-in is usually the fix for a failed sync; show it working right away
		log(f'sync after sign-in: {jobs.start("sync", stories_root())}')
	return RedirectResponse('/#check', status_code=303)

@app.get('/api/plaud/last-signin')
def plaud_last_signin():
	return _last_signin or {'ok': None}

def safe_subpath(subdir_name, recording_or_memoir_id):
	"""Return the filesystem path for a user-provided id, rejecting anything
	that would escape the intended directory via path traversal."""
	if not recording_or_memoir_id or '/' in recording_or_memoir_id or '\\' in recording_or_memoir_id or '..' in recording_or_memoir_id:
		raise HTTPException(status_code=400, detail='invalid id')
	return stories_root() / subdir_name / recording_or_memoir_id

@app.get('/api/recordings')
def list_recordings():
	"""List all locally-archived recordings, most recent first."""
	root = stories_root() / 'recordings'
	items = []
	if not root.exists():
		return items
	for d in sorted(root.iterdir(), reverse=True):
		if not d.is_dir():
			continue
		rec = archive.load(d)
		if rec is None:
			continue
		items.append({
			'id': d.name,
			'title': rec.title,
			'duration_ms': rec.duration_ms,
			'start_time_ms': rec.start_ms,
			'has_transcript': bool(rec.transcript_segments),
			'has_audio': rec.audio is not None,
		})
	return items

@app.get('/api/recordings/{recording_id}')
def get_recording(recording_id: str):
	rec = archive.load(safe_subpath('recordings', recording_id))
	if rec is None:
		raise HTTPException(status_code=404, detail='recording not found')
	return {
		'id': recording_id,
		'title': rec.title,
		'duration_ms': rec.duration_ms,
		'start_time_ms': rec.start_ms,
		'transcript_segments': rec.transcript_segments,
		'summary_markdown': rec.summary_markdown,
		'has_audio': rec.audio is not None,
	}

@app.get('/api/recordings/{recording_id}/audio')
def get_recording_audio(recording_id: str):
	audio_path = archive.audio_path(safe_subpath('recordings', recording_id))
	if audio_path is None:
		raise HTTPException(status_code=404, detail='audio not found')
	return FileResponse(str(audio_path), media_type=archive.audio_media_type(audio_path))

def _split_frontmatter(text):
	"""Split '---\\nkey: val\\n...\\n---\\nbody' into (meta_dict, body_str).
	If the file has no frontmatter, returns ({}, original_text)."""
	if not text.startswith('---'):
		return {}, text
	try:
		_, fm, body = text.split('---', 2)
		meta = yaml.safe_load(fm) or {}
		if not isinstance(meta, dict):
			meta = {}
		return meta, body.lstrip('\n')
	except (ValueError, yaml.YAMLError):
		return {}, text

def _memoir_summary_from_meta_or_body(meta, body):
	"""Prefer the summary from frontmatter; else take the first prose line."""
	s = meta.get('summary')
	if s:
		return str(s)
	for raw in body.splitlines():
		line = raw.strip()
		if not line or line.startswith('#') or line.startswith('---'):
			continue
		return line[:200]
	return ''

@app.get('/api/ideas')
def get_ideas():
	"""Read the latest leading-questions/current.md for the Ideas screen, plus
	the state of the last generation run."""
	path = stories_root() / 'leading-questions' / 'current.md'
	job = jobs.read_status('ideas', stories_root())
	if not path.exists():
		return {'exists': False, 'content': '', 'updated_at': None, 'job': job}
	try:
		content = path.read_text(encoding='utf-8')
	except OSError as e:
		raise HTTPException(status_code=500, detail=str(e))
	return {
		'exists': True,
		'content': content,
		'updated_at': datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat(timespec='seconds'),
		'job': job,
	}

def _split_ideas_sections(text):
	"""Break current.md into sections that mirror what the UI renders.
	Section 0 is everything before the first '## ' line (the pre-header intro
	or a legacy un-headered batch); sections 1..N are each '## ' block.
	Returns a list of strings. Empty leading section is included only if it has
	any content beyond whitespace/comments."""
	lines = text.splitlines(keepends=True)
	sections = []
	current = []
	for line in lines:
		if line.startswith('## '):
			if current:
				sections.append(''.join(current))
				current = []
		current.append(line)
	if current:
		sections.append(''.join(current))
	# Drop a leading section that's empty or comment-only — it isn't rendered either
	if sections and not sections[0].lstrip().startswith('## '):
		meaningful = any(
			line.strip() and not line.lstrip().startswith('<!--')
			for line in sections[0].splitlines()
		)
		if not meaningful:
			sections = sections[1:]
	return sections

@app.delete('/api/ideas/sections/{index}')
def delete_idea_section(index: int):
	"""Remove one section from leading-questions/current.md. Sections are
	numbered top-down (newest first, matching the UI render order)."""
	path = stories_root() / 'leading-questions' / 'current.md'
	if not path.exists():
		raise HTTPException(status_code=404, detail='no ideas file')
	text = path.read_text(encoding='utf-8')
	sections = _split_ideas_sections(text)
	if index < 0 or index >= len(sections):
		raise HTTPException(status_code=404, detail=f'section {index} out of range ({len(sections)} sections)')
	sections.pop(index)
	path.write_text(''.join(sections).rstrip() + '\n' if sections else '', encoding='utf-8')
	return {'deleted': index, 'remaining': len(sections)}

@app.post('/api/ideas/regenerate')
def regenerate_ideas():
	"""Spawn the leading-questions generator as a detached subprocess. Returns
	immediately; UI polls /api/ideas until its job finishes."""
	result = jobs.start('ideas', stories_root())
	log(f'ideas: {result}')
	return {'status': result}

@app.get('/api/memoirs')
def list_memoirs():
	root = stories_root() / 'memoirs'
	root.mkdir(parents=True, exist_ok=True)
	items = []
	for f in sorted(root.glob('*.md'), key=lambda p: p.stat().st_mtime, reverse=True):
		try:
			text = f.read_text(encoding='utf-8')
		except OSError:
			continue
		meta, body = _split_frontmatter(text)
		items.append({
			'id': f.name,
			'title': meta.get('title') or f.stem.replace('-', ' ').replace('_', ' '),
			'summary': _memoir_summary_from_meta_or_body(meta, body),
			'era': meta.get('era'),
			'topics': meta.get('topics') or [],
			'date_written': str(meta.get('date_written')) if meta.get('date_written') else None,
			'updated_at': datetime.fromtimestamp(f.stat().st_mtime, tz=timezone.utc).isoformat(timespec='seconds'),
		})
	return items

@app.get('/api/memoirs/{memoir_id}')
def get_memoir(memoir_id: str):
	if not memoir_id.endswith('.md'):
		memoir_id = memoir_id + '.md'
	path = safe_subpath('memoirs', memoir_id)
	if not path.exists() or not path.is_file():
		raise HTTPException(status_code=404, detail='memoir not found')
	text = path.read_text(encoding='utf-8')
	meta, body = _split_frontmatter(text)
	return {
		'id': memoir_id,
		'title': meta.get('title') or path.stem.replace('-', ' ').replace('_', ' '),
		'summary': _memoir_summary_from_meta_or_body(meta, body),
		'era': meta.get('era'),
		'topics': meta.get('topics') or [],
		'date_written': str(meta.get('date_written')) if meta.get('date_written') else None,
		'source_recordings': meta.get('source_recordings') or [],
		'content': body,
		'updated_at': datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat(timespec='seconds'),
	}

@app.get('/api/conversations')
def list_conversations():
	return convo.list_all(stories_root())

@app.post('/api/conversations')
def create_conversation(req: CreateConvRequest):
	return convo.create(stories_root(), title=req.title)

@app.get('/api/conversations/{conv_id}')
def get_conversation(conv_id: str):
	c = convo.load(stories_root(), conv_id)
	if not c:
		raise HTTPException(status_code=404, detail='conversation not found')
	return c

@app.delete('/api/conversations/{conv_id}')
def delete_conversation(conv_id: str):
	ok = convo.delete(stories_root(), conv_id)
	if not ok:
		raise HTTPException(status_code=404, detail='conversation not found')
	return {'deleted': conv_id}

def sse(event_type, content):
	return f'data: {json.dumps({"type": event_type, "content": content})}\n\n'

@app.post('/api/conversations/{conv_id}/messages')
async def send_message(conv_id: str, req: MessageRequest):
	if not req.content.strip():
		raise HTTPException(status_code=400, detail='empty message')
	conv = convo.load(stories_root(), conv_id)
	if not conv:
		raise HTTPException(status_code=404, detail='conversation not found')

	# Build prompt from existing history before appending the new user message;
	# compose_chat_prompt concatenates system + bio + recording index + skill +
	# task + conversation so far + new user message.
	prompt = compose_chat_prompt(stories_root(), conv, req.content)
	conv['messages'].append({
		'role': 'user',
		'content': req.content,
		'timestamp': convo.now_iso(),
	})
	conv['updated_at'] = convo.now_iso()
	convo.save(stories_root(), conv)

	async def event_stream():
		# Claude Code's default `-p` output is buffered — the full response arrives
		# only after the prompt completes. For real streaming we use the
		# stream-json format, which emits one JSON event per line: message_start,
		# content_block_start, content_block_delta (text/thinking/tool/signature),
		# content_block_stop, message_stop. We forward only text_delta content to
		# the client; other deltas (thinking, tool use) are ignored for now.
		proc = None
		try:
			claude = claude_cli.require_claude(load_config().get('claude_path'))
			proc = await asyncio.create_subprocess_exec(
				*claude_cli.stream_command(claude),
				'--include-partial-messages',
				'--permission-mode', 'acceptEdits',
				cwd=str(stories_root()),
				stdin=asyncio.subprocess.PIPE,
				stdout=asyncio.subprocess.PIPE,
				stderr=asyncio.subprocess.PIPE,
				limit=STREAM_LINE_LIMIT,
			)
			proc.stdin.write(prompt.encode('utf-8'))
			proc.stdin.close()
			# Drain stderr alongside stdout, or a full stderr pipe stalls claude
			stderr_task = asyncio.create_task(proc.stderr.read())
			reader = claude_cli.StreamReader()
			full = []
			deadline = time.monotonic() + CLAUDE_TIMEOUT_SECONDS
			while True:
				remaining = deadline - time.monotonic()
				try:
					raw_line = await asyncio.wait_for(proc.stdout.readline(), max(remaining, 0))
				except asyncio.TimeoutError:
					raise claude_cli.ClaudeError(
						f'no reply within {CLAUDE_TIMEOUT_SECONDS} seconds',
						help="Claude took too long to answer. Try again in a few minutes.",
					)
				if not raw_line:
					break
				for text in reader.feed(raw_line):
					full.append(text)
					yield sse('text', text)
			await proc.wait()
			stderr = (await stderr_task).decode('utf-8', errors='replace')
			failure = reader.failure(proc.returncode, stderr)
			if failure:
				raise failure
			conv['messages'].append({
				'role': 'assistant',
				'content': ''.join(full),
				'timestamp': convo.now_iso(),
			})
			conv['updated_at'] = convo.now_iso()
			convo.save(stories_root(), conv)
			yield sse('done', '')
		except claude_cli.ClaudeError as e:
			log(f'chat {conv_id}: claude failed: {e.detail}')
			yield sse('error', {'help': e.help, 'detail': e.detail})
		except Exception as e:
			log(f'chat {conv_id}: {type(e).__name__}: {e}')
			yield sse('error', {'help': claude_cli.GENERIC_HELP, 'detail': f'{type(e).__name__}: {e}'})
		finally:
			if proc and proc.returncode is None:
				try:
					proc.kill()
				except ProcessLookupError:
					pass

	return StreamingResponse(event_stream(), media_type='text/event-stream')

# Static files mount MUST come after the API routes so those match first.
# html=True makes `/` serve index.html.
app.mount('/', StaticFiles(directory=str(Path(__file__).parent / 'static'), html=True), name='static')

class _Tee:
	"""Copies console output into server.log, so a failure can be read after
	the console window is gone."""
	def __init__(self, *streams):
		self.streams = [s for s in streams if s]

	def write(self, text):
		for s in self.streams:
			try:
				s.write(text)
				s.flush()
			except (OSError, ValueError):
				pass
		return len(text)

	def flush(self):
		for s in self.streams:
			try:
				s.flush()
			except (OSError, ValueError):
				pass

	def isatty(self):
		return False

def _log_to_file():
	path = stories_root() / 'server.log'
	jobs.rotate_log(path)
	log_file = open(path, 'a', encoding='utf-8', errors='replace')
	sys.stdout = _Tee(sys.__stdout__, log_file)
	sys.stderr = _Tee(sys.__stderr__, log_file)

if __name__ == '__main__':
	import uvicorn
	_log_to_file()
	log(f'server starting, code {check.code_version()}')
	# We intentionally don't use uvicorn's --reload: it's flaky on Windows and
	# has spawned orphaned workers that kept stale code serving on the port.
	# Restart the process after code changes — or POST /api/shutdown for a
	# graceful exit.
	# No access log: the UI polls /api/status every few seconds, which would bury everything else
	config = uvicorn.Config(app, host=HOST, port=PORT, log_level='info', access_log=False)
	server = uvicorn.Server(config)
	app.state.uvicorn_server = server
	server.run()
