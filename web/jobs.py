"""Background jobs (sync, ideas) that the server starts as subprocesses.

Each job owns a status file in the stories root that the UI polls:
  {started_at, completed_at, pid, phase, error, help, action, ...job-specific}
started_at without completed_at means running.

The server writes a first "running" status itself, before the subprocess
exists: otherwise the UI, polling while Python starts up, reads the previous
run's result and looks as if the button did nothing. And because a job can
die without finishing (crash on import, laptop shut down), read_status checks
the process is still alive rather than trusting "running" forever.
"""
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
LOG_ROTATE_BYTES = 1_000_000

JOBS = {
	'sync': {
		'label': 'Sync',
		'script': PROJECT_ROOT / 'sync' / 'sync.py',
		'status': 'sync-status.json',
		'log': 'sync.log',
		'lock': 'sync.lock',
	},
	'ideas': {
		'label': 'Generating ideas',
		'script': PROJECT_ROOT / 'scripts' / 'generate_leading_questions.py',
		'status': 'ideas-status.json',
		'log': 'ideas.log',
		'lock': None,
	},
}

# A status with no pid and no process handle is the server's own first write
# from before a restart; its job had this long to write a status of its own.
UNCLAIMED_STATUS_SECONDS = 120

_procs = {}  # job name -> Popen, for jobs started by this server process
_start_lock = threading.Lock()

def now_iso():
	return datetime.now(timezone.utc).isoformat(timespec='seconds')

def replace(src, dst):
	"""os.replace, retried: on Windows it briefly fails while another process
	(a poll, the server, Claude reading a recording) holds dst open."""
	for attempt in range(10):
		try:
			os.replace(src, dst)
			return
		except PermissionError:
			if attempt == 9:
				raise
			time.sleep(0.05)

def write_json(path, data):
	"""Write via a temp file and rename, so a reader never sees half a file."""
	path = Path(path)
	tmp = path.with_name(path.name + '.tmp')
	tmp.write_text(json.dumps(data, indent=2, default=str), encoding='utf-8')
	replace(tmp, path)

def read_json(path):
	try:
		with open(path, encoding='utf-8') as f:
			return json.load(f)
	except (OSError, json.JSONDecodeError):
		return None

def tail(path, lines=40):
	path = Path(path)
	if not path.exists():
		return ''
	with open(path, 'rb') as f:
		f.seek(0, os.SEEK_END)
		size = f.tell()
		f.seek(max(0, size - 32_000))
		text = f.read().decode('utf-8', errors='replace')
	return '\n'.join(text.splitlines()[-lines:])

def rotate_log(path):
	path = Path(path)
	if path.exists() and path.stat().st_size > LOG_ROTATE_BYTES:
		os.replace(path, path.with_name(path.name + '.1'))

def _pid_alive(pid):
	if sys.platform != 'win32':
		try:
			os.kill(pid, 0)
			return True
		except OSError:
			return False
	import ctypes
	PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
	STILL_ACTIVE = 259
	kernel32 = ctypes.windll.kernel32
	handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
	if not handle:
		return False
	try:
		code = ctypes.c_ulong()
		if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
			return False
		return code.value == STILL_ACTIVE
	finally:
		kernel32.CloseHandle(handle)

def _age_seconds(iso):
	try:
		return (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds()
	except (TypeError, ValueError):
		return float('inf')

def _alive(name, status):
	proc = _procs.get(name)
	if proc is not None and proc.pid == status.get('pid', proc.pid):
		return proc.poll() is None
	pid = status.get('pid')
	if pid:
		return _pid_alive(pid)
	return _age_seconds(status.get('started_at')) < UNCLAIMED_STATUS_SECONDS

def status_path(name, stories_root):
	return Path(stories_root) / JOBS[name]['status']

def log_path(name, stories_root):
	return Path(stories_root) / JOBS[name]['log']

def read_status(name, stories_root):
	"""The job's status, with `running` resolved against the live process. A
	job that died mid-run is recorded as failed, with the end of its log."""
	path = status_path(name, stories_root)
	status = read_json(path)
	if status is None:
		return {'has_status': False, 'running': False}
	claims_running = bool(status.get('started_at')) and not status.get('completed_at')
	if claims_running and not _alive(name, status):
		# It may have written its final status and exited since the read above
		status = read_json(path) or status
		if not status.get('completed_at'):
			status.update({
				'completed_at': now_iso(),
				'error': 'process exited without finishing',
				'help': f"{JOBS[name]['label']} stopped before it finished. Try again; if it keeps happening, ask Emerson.",
				'action': None,
			})
			write_json(path, status)
		claims_running = False
	status['has_status'] = True
	status['running'] = claims_running
	if status.get('error'):
		status['log_tail'] = tail(log_path(name, stories_root), 15)
	return status

def start(name, stories_root, args=()):
	"""Start the job unless it's already running. Returns 'started' or 'already_running'."""
	# The server calls this from several threads (the button, auto-sync, sign-in);
	# check-then-start must not interleave or two runs start
	with _start_lock:
		return _start(name, Path(stories_root), args)

def _start(name, stories_root, args):
	job = JOBS[name]
	if read_status(name, stories_root)['running']:
		return 'already_running'
	# Nothing is running, so any lock is left over from a run that died
	if job['lock']:
		lock = stories_root / job['lock']
		if lock.exists():
			lock.unlink()
	write_json(status_path(name, stories_root), {
		'started_at': now_iso(),
		'completed_at': None,
		'phase': 'Starting',
		'error': None,
	})
	log = log_path(name, stories_root)
	rotate_log(log)
	exe = sys.executable
	flags = 0
	if sys.platform == 'win32':
		flags = subprocess.CREATE_NO_WINDOW
		# pythonw has no stdout; the job's output goes to its log
		if exe.lower().endswith('pythonw.exe'):
			exe = exe[:-len('pythonw.exe')] + 'python.exe'
	with open(log, 'ab') as log_file:
		log_file.write(f'\n=== {name} started {now_iso()} {" ".join(args)} ===\n'.encode('utf-8'))
		log_file.flush()
		_procs[name] = subprocess.Popen(
			[exe, str(job['script']), *args],
			cwd=str(PROJECT_ROOT),
			stdin=subprocess.DEVNULL,
			stdout=log_file,
			stderr=subprocess.STDOUT,
			creationflags=flags,
		)
	return 'started'

class Reporter:
	"""Job-side writer for a job's status file. Every write carries this
	process's pid, which is how the server tells a live job from a dead one."""

	def __init__(self, name, stories_root):
		self.path = status_path(name, stories_root)
		self.status = {
			'started_at': now_iso(),
			'completed_at': None,
			'pid': os.getpid(),
			'phase': None,
			'error': None,
			'help': None,
			'action': None,
		}
		self.save()

	def save(self):
		write_json(self.path, self.status)

	def update(self, **fields):
		self.status.update(fields)
		self.save()

	def finish(self, **fields):
		self.status.update(fields)
		self.status['completed_at'] = now_iso()
		self.status['phase'] = None
		self.save()

	def fail(self, detail, help, action=None):
		self.finish(error=detail, help=help, action=action)
