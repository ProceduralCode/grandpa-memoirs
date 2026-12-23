"""One-click launcher.

Self-healing: detects stuck backends from prior runs and cleans them up.
Source of truth is "what's actually listening on port 8000," verified to be a
python.exe process so we never kill anything unrelated.
"""
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent
SERVER_SCRIPT = PROJECT_ROOT / 'web' / 'server.py'
HOST = '127.0.0.1'
PORT = 8000
URL = f'http://{HOST}:{PORT}/'
HEALTH_URL = f'{URL}api/health'
START_WAIT_SECONDS = 10
# Beside the launcher rather than in the stories folder: the launcher must
# work even when config.json is missing or broken
LAUNCHER_LOG = PROJECT_ROOT / 'launcher.log'
LAUNCHER_LOG_MAX_BYTES = 200_000

def is_port_listening(host, port):
	with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
		s.settimeout(0.5)
		return s.connect_ex((host, port)) == 0

def health_ok():
	try:
		with urllib.request.urlopen(HEALTH_URL, timeout=1) as res:
			return res.status == 200
	except (urllib.error.URLError, OSError, TimeoutError):
		return False

def pid_on_port(port):
	"""Return the PID listening on the given port, or None."""
	try:
		result = subprocess.run(
			['netstat', '-ano', '-p', 'tcp'],
			capture_output=True, text=True, timeout=5,
		)
	except (subprocess.TimeoutExpired, OSError):
		return None
	needle = f':{port}'
	for line in result.stdout.splitlines():
		if needle in line and 'LISTENING' in line:
			parts = line.split()
			if parts and parts[-1].isdigit():
				return int(parts[-1])
	return None

def process_image_name(pid):
	"""Return tasklist's image name for the PID (e.g. 'python.exe'), or None
	if the process doesn't exist."""
	try:
		result = subprocess.run(
			['tasklist', '/FI', f'PID eq {pid}', '/FO', 'CSV', '/NH'],
			capture_output=True, text=True, timeout=5,
		)
	except (subprocess.TimeoutExpired, OSError):
		return None
	line = (result.stdout or '').strip()
	if not line or line.startswith('INFO:'):
		return None
	# CSV: "image","pid","session","sess#","mem"
	first = line.split(',', 1)[0].strip().strip('"')
	return first or None

def kill_pid(pid):
	try:
		subprocess.run(['taskkill', '/F', '/PID', str(pid)], capture_output=True, timeout=5)
		return True
	except (subprocess.TimeoutExpired, OSError):
		return False

def head_commit():
	"""Current git HEAD short hash, or None if not a git checkout / git missing."""
	try:
		r = subprocess.run(
			['git', '-C', str(PROJECT_ROOT), 'rev-parse', 'HEAD'],
			capture_output=True, text=True, timeout=5,
		)
	except (subprocess.TimeoutExpired, OSError, FileNotFoundError):
		return None
	if r.returncode != 0:
		return None
	return (r.stdout or '').strip() or None

def log_launcher(message):
	"""Append to launcher.log, which the app's Check screen reads. A launcher
	that can't write its log must still launch."""
	try:
		if LAUNCHER_LOG.exists() and LAUNCHER_LOG.stat().st_size > LAUNCHER_LOG_MAX_BYTES:
			LAUNCHER_LOG.replace(LAUNCHER_LOG.with_name(LAUNCHER_LOG.name + '.1'))
		with open(LAUNCHER_LOG, 'a', encoding='utf-8') as f:
			f.write(f'{time.strftime("%Y-%m-%d %H:%M:%S")} {message}\n')
	except OSError:
		pass

def try_auto_update():
	"""Best-effort `git pull --ff-only`. Returns True if the working tree
	actually moved to a new commit. Failures (no network, no git, local
	modifications, not a git checkout) don't stop the launch — we just launch
	with whatever code is currently on disk — but they're logged, since a
	laptop that silently stopped updating never receives a fix."""
	if not (PROJECT_ROOT / '.git').exists():
		log_launcher('update: failed — not a git checkout')
		return False
	before = head_commit()
	if not before:
		log_launcher('update: failed — git not found or not working')
		return False
	try:
		r = subprocess.run(
			['git', '-C', str(PROJECT_ROOT), 'pull', '--ff-only'],
			capture_output=True, text=True, timeout=10,
		)
	except subprocess.TimeoutExpired:
		log_launcher('update: failed — git pull timed out')
		return False
	except (OSError, FileNotFoundError) as e:
		log_launcher(f'update: failed — {e}')
		return False
	after = head_commit()
	if r.returncode != 0:
		reason = (r.stderr or r.stdout or '').strip().replace('\n', ' | ')[:300]
		log_launcher(f'update: failed — {reason}')
		return False
	if after and after != before:
		log_launcher(f'update: updated {before[:7]} -> {after[:7]}')
		return True
	log_launcher(f'update: up to date at {before[:7]}')
	return False

def shutdown_backend_if_running():
	"""Politely tell the running backend to exit (POST /api/shutdown), with a
	taskkill fallback. Used after an auto-update brings new code so the next
	start_backend picks up the new revision."""
	pid = pid_on_port(PORT)
	if not pid:
		return
	try:
		req = urllib.request.Request(f'{URL}api/shutdown', method='POST', data=b'')
		urllib.request.urlopen(req, timeout=3).read()
	except (urllib.error.URLError, OSError, TimeoutError):
		pass
	# Wait for graceful exit
	for _ in range(20):
		if pid_on_port(PORT) != pid:
			return
		time.sleep(0.25)
	# Still there — only kill if it's our python process
	name = process_image_name(pid)
	if name and name.lower() == 'python.exe':
		kill_pid(pid)
		time.sleep(1)

def reclaim_port_if_orphan(port):
	"""If something's listening on `port` but not responding to /api/health,
	verify it's a python.exe (i.e. our server) and kill it. Returns True if
	the port is now free (or already was), False if held by something we
	shouldn't touch."""
	pid = pid_on_port(port)
	if pid is None:
		return True
	if health_ok():
		return False  # healthy server, nothing to reclaim
	name = process_image_name(pid)
	if not name:
		return True  # PID disappeared between checks
	if name.lower() != 'python.exe':
		print(f"Port {port} is held by '{name}' (PID {pid}). That's not our backend; refusing to touch it.")
		return False
	print(f"Stale backend on port {port} (PID {pid}, {name}). Killing it.")
	kill_pid(pid)
	time.sleep(1.5)  # let the OS release the socket
	return True

def start_backend():
	flags = 0
	exe = sys.executable
	if sys.platform == 'win32':
		flags = subprocess.CREATE_NEW_CONSOLE
		# Force a visible console even if launcher was invoked via pythonw
		if exe.lower().endswith('pythonw.exe'):
			exe = exe[:-len('pythonw.exe')] + 'python.exe'
	subprocess.Popen(
		[exe, str(SERVER_SCRIPT)],
		creationflags=flags,
		cwd=str(PROJECT_ROOT),
		close_fds=True,
	)

def wait_for_health(deadline_seconds):
	end = time.time() + deadline_seconds
	while time.time() < end:
		if health_ok():
			return True
		time.sleep(0.3)
	return False

def main():
	# Check for updates from origin first. If new commits arrived, shut down
	# any running backend so the fresh start picks up the new code.
	if try_auto_update():
		print("Updated to a new revision from origin. Restarting backend.")
		shutdown_backend_if_running()

	if is_port_listening(HOST, PORT) and health_ok():
		print(f"Backend already running on port {PORT}; opening browser.")
		webbrowser.open(URL)
		return

	if not reclaim_port_if_orphan(PORT):
		log_launcher(f'port {PORT} held by an unrelated process; not started')
		print("Cannot start: port held by an unrelated process. Aborting.")
		return

	print(f"Starting backend on port {PORT}...")
	start_backend()
	if not wait_for_health(START_WAIT_SECONDS):
		log_launcher(f"backend didn't answer within {START_WAIT_SECONDS}s")
		print(f"Backend didn't come up within {START_WAIT_SECONDS}s. Opening browser anyway; check the server console for errors.")
	webbrowser.open(URL)

if __name__ == '__main__':
	main()
