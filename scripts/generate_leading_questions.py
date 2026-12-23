"""Generate leading questions for the Ideas screen.

Runs a `claude -p` subprocess with the leading-questions prompt (composed from
_system.md + bio + recording-summaries + leading-questions.md). Writes the
model's output to `<stories_root>/leading-questions/current.md`. Called either
manually, from the UI's Regenerate button, or automatically at end of sync.
Progress and failures go to ideas-status.json, which the Ideas screen shows.
"""
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from sync.sync import load_config
from web import claude_cli
from web.jobs import Reporter
from web.prompts import compose_leading_questions_prompt

CLAUDE_TIMEOUT_SECONDS = 300

def _trim_to_list(text):
	"""Claude sometimes ignores 'no preamble' and writes prose before the list.
	Trim everything before the first markdown list item."""
	lines = text.splitlines()
	for i, line in enumerate(lines):
		stripped = line.lstrip()
		if stripped.startswith('- ') or stripped.startswith('* '):
			return '\n'.join(lines[i:]).rstrip()
		if stripped[:2].isdigit() or (stripped[:1].isdigit() and stripped[1:3] in ('. ', ') ')):
			return '\n'.join(lines[i:]).rstrip()
	return text

def _extract_prior_questions(path):
	"""Collect every markdown list item from prior batches in current.md so we
	can tell Claude not to repeat them. Returns a de-duplicated list preserving
	order of appearance."""
	if not path.exists():
		return []
	try:
		text = path.read_text(encoding='utf-8')
	except OSError:
		return []
	seen = set()
	result = []
	for line in text.splitlines():
		stripped = line.lstrip()
		if stripped.startswith('- '):
			q = stripped[2:].strip()
		elif stripped.startswith('* '):
			q = stripped[2:].strip()
		else:
			continue
		if q and q not in seen:
			seen.add(q)
			result.append(q)
	return result

def generate(stories_root):
	"""Raises claude_cli.ClaudeError (or anything else) after recording it in
	ideas-status.json."""
	report = Reporter('ideas', stories_root)
	try:
		_generate(stories_root)
	except claude_cli.ClaudeError as e:
		report.fail(e.detail, e.help)
		raise
	except Exception as e:
		report.fail(f'{type(e).__name__}: {e}', "Generating ideas ran into an unexpected problem. Ask Emerson.")
		raise
	report.finish()

def _generate(stories_root):
	prompt = compose_leading_questions_prompt(stories_root)

	# Feed prior questions back in as a "don't repeat" list so each regeneration
	# pushes for genuinely new angles rather than rehashing the same obvious ones.
	out_path_preview = stories_root / 'leading-questions' / 'current.md'
	prior = _extract_prior_questions(out_path_preview)
	if prior:
		avoid = [
			'',
			'---',
			'',
			'# Previously-suggested questions — do NOT repeat any of these',
			'',
			'This batch is the Nth regeneration in a running series; Grandpa has already seen the questions below. Produce this round from DIFFERENT angles, eras, people, or sensory details. If the well is genuinely dry in some area, pivot to another era or a less-covered theme rather than rephrasing a question below.',
			'',
		] + [f'- {q}' for q in prior]
		prompt = prompt + '\n' + '\n'.join(avoid)
		print(f"  (feeding back {len(prior)} prior questions to avoid)")

	print(f"Running claude to generate leading questions (~{len(prompt)} chars of context)...")
	output = claude_cli.run(prompt, stories_root, CLAUDE_TIMEOUT_SECONDS, override=load_config().get('claude_path')).strip()
	if not output:
		raise claude_cli.ClaudeError('claude returned no output')
	output = _trim_to_list(output)

	out_dir = stories_root / 'leading-questions'
	out_dir.mkdir(parents=True, exist_ok=True)
	out_path = out_dir / 'current.md'

	# Prepend the new set as a dated section; keep prior sets below.
	local_now = datetime.now()
	section_header = f"## {local_now.strftime('%b %-d, %Y · %-I:%M %p')}" if sys.platform != 'win32' else \
		f"## {local_now.strftime('%b %#d, %Y · %#I:%M %p')}"
	new_section = f"{section_header}\n\n{output}\n"

	prior = ''
	if out_path.exists():
		try:
			existing = out_path.read_text(encoding='utf-8')
		except OSError:
			existing = ''
		# Drop any legacy HTML comment lines at the top
		lines = existing.splitlines()
		while lines and (not lines[0].strip() or lines[0].lstrip().startswith('<!--')):
			lines.pop(0)
		prior = '\n'.join(lines).strip()

	combined = new_section + ('\n' + prior + '\n' if prior else '')
	out_path.write_text(combined, encoding='utf-8')
	print(f"Wrote {out_path} (+{len(output)} chars, total {len(combined)})")

def main():
	config = load_config()
	stories_root = Path(config['stories_root'])
	try:
		generate(stories_root)
	except claude_cli.ClaudeError as e:
		print(f"FAILED: {e}")
		sys.exit(1)

if __name__ == '__main__':
	main()
