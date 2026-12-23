"""Finding and running the claude CLI, and explaining its failures.

claude -p reports nearly every failure (not signed in, usage limit, no
network, unknown model) as its final `result` event with is_error set — on
stdout, with exit code 1 and an empty stderr. Anything reading claude's output
has to take the reason from there; stderr alone says nothing.
"""
import json
import os
import shutil
import subprocess
from collections import deque
from pathlib import Path

LOGIN_HELP = "Claude isn't signed in on this computer. Double-click login-claude.bat in the grandpa-memoirs folder, or ask Emerson."

# (substrings of claude's own message, what Grandpa should do). First match
# wins. The raw message is always shown beside this, so an unmatched or
# mismatched case loses nothing.
KNOWN_FAILURES = [
	(('not logged in', '/login', 'invalid api key', 'oauth', 'authentication_error', 'token has expired', 'revoked'), LOGIN_HELP),
	(('usage limit', 'limit reached', 'credit balance', 'rate limit', 'rate_limit', 'extra usage'), "Claude's account has used up its allowance for now. Try again later, or ask Emerson to check the account."),
	(('connection error', 'econnrefused', 'enotfound', 'etimedout', 'getaddrinfo', 'unable to connect', 'fetch failed', 'network'), "Claude couldn't reach the internet. Check that the laptop is online, then try again."),
	(('overloaded', 'internal server error', 'api error: 5'), "Claude's service is having trouble right now. Try again in a few minutes."),
	(('selected model', 'model_not_found', 'not_found_error'), "Claude's program on this laptop needs updating. Ask Emerson."),
]

GENERIC_HELP = "Claude ran into a problem. Ask Emerson, and mention the details below."

class ClaudeError(Exception):
	"""`help` is for Grandpa; `detail` is claude's own words, for Emerson."""
	def __init__(self, detail, help=None):
		self.detail = detail
		self.help = help or explain(detail)
		super().__init__(f'{self.help} [{detail}]')

def explain(detail):
	lowered = (detail or '').lower()
	for needles, help in KNOWN_FAILURES:
		if any(n in lowered for n in needles):
			return help
	return GENERIC_HELP

def _version_key(path):
	# Version folders sort as numbers: 2.1.100 is newer than 2.1.87
	parts = []
	for piece in path.name.split('.'):
		parts.append(int(piece) if piece.isdigit() else -1)
	return parts

def find_claude(override=None):
	if override and Path(override).exists():
		return override
	which = shutil.which('claude')
	if which:
		return which
	# The Claude desktop app bundles the CLI under a versioned folder
	local_appdata = os.environ.get('LOCALAPPDATA')
	if not local_appdata:
		return None
	for pkg in (Path(local_appdata) / 'Packages').glob('Claude_*'):
		versions_dir = pkg / 'LocalCache' / 'Roaming' / 'Claude' / 'claude-code'
		if not versions_dir.exists():
			continue
		version_dirs = [d for d in versions_dir.iterdir() if d.is_dir()]
		for d in sorted(version_dirs, key=_version_key, reverse=True):
			candidate = d / 'claude.exe'
			if candidate.exists():
				return str(candidate)
	return None

def require_claude(override=None):
	claude = find_claude(override)
	if not claude:
		raise ClaudeError(
			'claude CLI not found (set claude_path in config.json)',
			help="Claude's program wasn't found on this laptop. Ask Emerson.",
		)
	return claude

def stream_command(claude):
	"""Prompt goes on stdin, never argv: composed prompts run past 30KB and
	Windows caps a command line at ~32KB ([WinError 206])."""
	return [claude, '-p', '--output-format', 'stream-json', '--verbose']

class StreamReader:
	"""Reads claude's stream-json output one line at a time. feed() returns the
	text to show as it streams; failure() says afterwards whether the run failed
	and why."""

	def __init__(self):
		self.text_blocks = 0
		self.result = None
		self.stray = deque(maxlen=20)  # non-JSON output, e.g. a crash before any events

	def feed(self, raw_line):
		line = raw_line.decode('utf-8', errors='replace') if isinstance(raw_line, bytes) else raw_line
		line = line.strip()
		if not line:
			return []
		try:
			event = json.loads(line)
		except json.JSONDecodeError:
			self.stray.append(line)
			return []
		kind = event.get('type')
		if kind == 'result':
			self.result = event
			return []
		if kind != 'stream_event':
			return []
		inner = event.get('event') or {}
		inner_type = inner.get('type')
		if inner_type == 'content_block_start':
			# A turn can hold several text blocks split by tool calls. Without a
			# separator the second runs straight onto the first ("Sure, let me…Done — saved.").
			block = inner.get('content_block') or {}
			if block.get('type') != 'text':
				return []
			self.text_blocks += 1
			return ['\n\n'] if self.text_blocks > 1 else []
		if inner_type != 'content_block_delta':
			return []
		delta = inner.get('delta') or {}
		if delta.get('type') != 'text_delta':
			return []
		text = delta.get('text') or ''
		return [text] if text else []

	def failure(self, returncode, stderr=''):
		"""ClaudeError describing why the run failed, or None if it succeeded."""
		if self.result and self.result.get('is_error'):
			detail = self.result.get('result') or self.result.get('subtype') or 'error'
			return ClaudeError(str(detail))
		if returncode == 0 and self.result:
			return None
		stderr = (stderr or '').strip()
		if stderr:
			return ClaudeError(stderr[-1000:])
		if self.stray:
			return ClaudeError('\n'.join(self.stray)[-1000:])
		if returncode != 0:
			return ClaudeError(f'claude exited with code {returncode} and gave no reason')
		return ClaudeError('claude stopped without finishing its reply')

	def final_text(self):
		return (self.result or {}).get('result') or ''

def run(prompt, cwd, timeout, override=None):
	"""Run one prompt to completion. Returns the reply text; raises ClaudeError."""
	claude = require_claude(override)
	try:
		proc = subprocess.run(
			stream_command(claude),
			cwd=str(cwd),
			input=prompt,
			capture_output=True,
			text=True,
			encoding='utf-8',
			errors='replace',
			timeout=timeout,
		)
	except subprocess.TimeoutExpired:
		raise ClaudeError(f'no reply within {timeout} seconds', help="Claude took too long to answer. Try again in a few minutes.")
	reader = StreamReader()
	for line in (proc.stdout or '').splitlines():
		reader.feed(line)
	err = reader.failure(proc.returncode, proc.stderr)
	if err:
		raise err
	return reader.final_text()

def version(claude):
	try:
		proc = subprocess.run([claude, '--version'], capture_output=True, text=True, timeout=15)
	except (subprocess.TimeoutExpired, OSError) as e:
		return f'unknown ({e})'
	return (proc.stdout or proc.stderr or '').strip()

def auth_status(claude):
	"""`claude auth status` as a dict ({'loggedIn': bool, 'email': ..., ...}).
	Reads the stored login only — a login the server has since revoked still
	shows as signed in, which is why the Check screen also sends a test message."""
	try:
		proc = subprocess.run([claude, 'auth', 'status'], capture_output=True, text=True, timeout=15)
	except (subprocess.TimeoutExpired, OSError) as e:
		return {'loggedIn': False, 'error': str(e)}
	try:
		return json.loads(proc.stdout)
	except json.JSONDecodeError:
		return {'loggedIn': False, 'error': (proc.stdout or proc.stderr or '').strip()[:500]}
