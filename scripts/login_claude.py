"""Sign Claude in on this laptop, or switch it to a different account.

Run through login-claude.bat. Shows who's signed in now, offers to sign out
and in again (switching accounts needs the sign-out; so does replacing a
login the server has revoked), then runs `claude auth login`, which opens the
browser to sign in.
"""
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from sync.sync import load_config
from web import claude_cli

def describe(status):
	if not status.get('loggedIn'):
		return 'Not signed in.'
	who = status.get('email') or status.get('orgName') or 'an account'
	plan = status.get('subscriptionType')
	return f'Signed in as {who}' + (f' ({plan} plan).' if plan else '.')

def main():
	claude = claude_cli.find_claude(load_config().get('claude_path'))
	if not claude:
		print("Couldn't find Claude's program on this laptop. Ask Emerson.")
		sys.exit(1)

	status = claude_cli.auth_status(claude)
	print(f'Right now: {describe(status)}')
	print()
	if status.get('loggedIn'):
		# A login the server has revoked still shows as signed in here, so the
		# question covers fixing that as well as switching accounts
		answer = input('Sign in again? This fixes Claude not answering, or switches to a different account. (y/n): ').strip().lower()
		if answer != 'y':
			print('Nothing changed.')
			return
		subprocess.run([claude, 'auth', 'logout'])
		print()

	print('A browser window will open. Sign in there, then come back to this window.')
	print()
	subprocess.run([claude, 'auth', 'login'])
	print()
	print(f'Now: {describe(claude_cli.auth_status(claude))}')

if __name__ == '__main__':
	main()
