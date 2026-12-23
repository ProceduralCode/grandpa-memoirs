const API = '/api';

const screens = {
	home: document.getElementById('home-screen'),
	convList: document.getElementById('conv-list-screen'),
	conv: document.getElementById('conv-screen'),
	recordings: document.getElementById('recordings-screen'),
	recordingDetail: document.getElementById('recording-detail-screen'),
	memoirs: document.getElementById('memoirs-screen'),
	memoirDetail: document.getElementById('memoir-detail-screen'),
	ideas: document.getElementById('ideas-screen'),
	check: document.getElementById('check-screen'),
};

const els = {
	appTitle: document.getElementById('app-title'),
	backBtn: document.getElementById('back-btn'),
	statusIndicator: document.getElementById('status-indicator'),
	syncBtn: document.getElementById('sync-btn'),
	newConvBtn: document.getElementById('new-conv-btn'),
	convList: document.getElementById('conv-list'),
	convListEmpty: document.getElementById('conv-list-empty'),
	messages: document.getElementById('messages'),
	sendForm: document.getElementById('send-form'),
	msgInput: document.getElementById('msg-input'),
	sendBtn: document.getElementById('send-btn'),
	recordingList: document.getElementById('recording-list'),
	recordingListEmpty: document.getElementById('recording-list-empty'),
	recordingDetailMeta: document.getElementById('recording-detail-meta'),
	recordingAudio: document.getElementById('recording-audio'),
	recordingSummaryWrap: document.getElementById('recording-summary-wrap'),
	recordingSummary: document.getElementById('recording-summary'),
	recordingTranscriptWrap: document.getElementById('recording-transcript-wrap'),
	recordingTranscript: document.getElementById('recording-transcript'),
	recordingTranscriptEmpty: document.getElementById('recording-transcript-empty'),
	memoirList: document.getElementById('memoir-list'),
	memoirListEmpty: document.getElementById('memoir-list-empty'),
	memoirDetailContent: document.getElementById('memoir-detail-content'),
	micBtn: document.getElementById('mic-btn'),
	ideasContent: document.getElementById('ideas-content'),
	ideasMeta: document.getElementById('ideas-meta'),
	ideasEmpty: document.getElementById('ideas-empty'),
	ideasRegenBtn: document.getElementById('ideas-regen-btn'),
	checkSyncState: document.getElementById('check-sync-state'),
	checkSyncHelp: document.getElementById('check-sync-help'),
	checkSyncBtn: document.getElementById('check-sync-btn'),
	plaudSigninBtn: document.getElementById('plaud-signin-btn'),
	plaudSigninResult: document.getElementById('plaud-signin-result'),
	checkMeta: document.getElementById('check-meta'),
	checkAgainBtn: document.getElementById('check-again-btn'),
	checkList: document.getElementById('check-list'),
};
const md = window.markdownit({linkify: true, breaks: true});

const state = {
	currentScreen: 'home',
	currentConvId: null,
	streaming: false,
};

const SCREEN_TITLES = {
	home: 'Home',
	convList: 'Talk with Claude',
	conv: 'Conversation',
	recordings: 'My Recordings',
	recordingDetail: 'Recording',
	memoirs: 'My Memoirs',
	memoirDetail: 'Memoir',
	ideas: 'Ideas',
	check: 'Check',
};

// Back navigation map: each screen says where "back" takes you
const BACK_TARGETS = {
	home: null,
	convList: 'home',
	conv: 'convList',
	recordings: 'home',
	recordingDetail: 'recordings',
	memoirs: 'home',
	memoirDetail: 'memoirs',
	ideas: 'home',
	check: 'home',
};

let statusTimer = null;

function showScreen(name) {
	state.currentScreen = name;
	for (const [key, el] of Object.entries(screens)) {
		el.hidden = (key !== name);
	}
	els.appTitle.textContent = SCREEN_TITLES[name] || '';
	els.backBtn.hidden = (name === 'home');
	if (name === 'home') {
		state.currentConvId = null;
	}
	if (name === 'convList') { loadConvList(); }
	if (name === 'recordings') { loadRecordingsList(); }
	if (name === 'memoirs') { loadMemoirsList(); }
	if (name === 'ideas') { loadIdeas(); }
	if (name === 'check') { runChecks(); }
}

function makeItem(title, metaText, badges, onClick, onDelete) {
	const li = document.createElement('li');
	li.className = 'item';
	const body = document.createElement('div');
	body.className = 'item-body';
	const titleEl = document.createElement('div');
	titleEl.className = 'item-title';
	titleEl.textContent = title;
	body.appendChild(titleEl);
	if (metaText) {
		const metaEl = document.createElement('div');
		metaEl.className = 'item-meta';
		metaEl.textContent = metaText;
		body.appendChild(metaEl);
	}
	if (badges && badges.length) {
		const bar = document.createElement('div');
		bar.className = 'item-badges';
		for (const b of badges) {
			const span = document.createElement('span');
			span.className = `badge ${b.kind || ''}`;
			span.textContent = b.text;
			bar.appendChild(span);
		}
		body.appendChild(bar);
	}
	body.addEventListener('click', onClick);
	li.appendChild(body);
	if (onDelete) {
		const trash = document.createElement('button');
		trash.type = 'button';
		trash.className = 'item-trash';
		trash.textContent = '🗑';
		trash.title = 'Delete';
		trash.addEventListener('click', (e) => {
			e.stopPropagation();
			onDelete();
		});
		li.appendChild(trash);
	}
	return li;
}

async function loadConvList() {
	try {
		const conversations = await api('/conversations');
		els.convList.innerHTML = '';
		if (!conversations.length) {
			els.convListEmpty.hidden = false;
			return;
		}
		els.convListEmpty.hidden = true;
		for (const c of conversations) {
			const meta = `${c.message_count} message${c.message_count === 1 ? '' : 's'} · ${formatRelativeTime(c.updated_at)}`;
			els.convList.appendChild(makeItem(
				c.title || 'Untitled',
				meta,
				null,
				() => openConversation(c.id),
				async () => {
					if (!confirm(`Delete "${c.title || 'Untitled'}"? This cannot be undone.`)) { return; }
					try {
						await api(`/conversations/${encodeURIComponent(c.id)}`, {method: 'DELETE'});
						loadConvList();
					} catch (err) {
						alert(`Could not delete: ${err.message}`);
					}
				},
			));
		}
	} catch (err) {
		console.error('load conversations failed:', err);
		els.convList.innerHTML = '';
		els.convListEmpty.hidden = false;
		els.convListEmpty.textContent = 'Could not load conversations.';
	}
}

function formatDuration(ms) {
	if (!ms) { return ''; }
	const totalSec = Math.round(ms / 1000);
	const m = Math.floor(totalSec / 60);
	const s = totalSec % 60;
	return `${m}:${s.toString().padStart(2, '0')}`;
}

function formatRecordingDate(ms) {
	if (!ms) { return ''; }
	const d = new Date(ms);
	return d.toLocaleDateString(undefined, {year: 'numeric', month: 'short', day: 'numeric'}) +
		' · ' + d.toLocaleTimeString(undefined, {hour: 'numeric', minute: '2-digit'});
}

async function loadRecordingsList() {
	try {
		const recordings = await api('/recordings');
		els.recordingList.innerHTML = '';
		if (!recordings.length) {
			els.recordingListEmpty.hidden = false;
			return;
		}
		els.recordingListEmpty.hidden = true;
		for (const r of recordings) {
			const parts = [];
			if (r.start_time_ms) { parts.push(formatRecordingDate(r.start_time_ms)); }
			if (r.duration_ms) { parts.push(formatDuration(r.duration_ms)); }
			const badges = [
				r.has_transcript ? {kind: 'transcript', text: 'transcript'} : {kind: 'pending', text: 'transcript pending'},
			];
			els.recordingList.appendChild(makeItem(r.title, parts.join(' · '), badges, () => openRecording(r.id)));
		}
	} catch (err) {
		console.error('load recordings failed:', err);
		els.recordingList.innerHTML = '';
		els.recordingListEmpty.hidden = false;
		els.recordingListEmpty.textContent = 'Could not load recordings.';
	}
}

function renderTranscript(segments) {
	els.recordingTranscript.innerHTML = '';
	for (const seg of segments) {
		const wrapper = document.createElement('div');
		wrapper.className = 'transcript-segment';
		const speakerEl = document.createElement('div');
		speakerEl.className = 'speaker';
		const speaker = seg.speaker || 'Speaker';
		const ts = seg.start_time ? formatDuration(seg.start_time) : '';
		speakerEl.innerHTML = `${speaker}${ts ? `<span class="ts">${ts}</span>` : ''}`;
		const contentEl = document.createElement('div');
		contentEl.className = 'content';
		contentEl.textContent = seg.content || '';
		wrapper.appendChild(speakerEl);
		wrapper.appendChild(contentEl);
		els.recordingTranscript.appendChild(wrapper);
	}
}

async function openRecording(id) {
	showScreen('recordingDetail');
	// Reset while loading
	els.recordingDetailMeta.innerHTML = '';
	els.recordingTranscript.innerHTML = '';
	els.recordingTranscriptWrap.hidden = true;
	els.recordingTranscriptEmpty.hidden = true;
	els.recordingSummaryWrap.hidden = true;
	els.recordingAudio.src = '';
	try {
		const r = await api(`/recordings/${encodeURIComponent(id)}`);
		const dateLine = formatRecordingDate(r.start_time_ms);
		const durLine = formatDuration(r.duration_ms);
		els.recordingDetailMeta.innerHTML = `
			<div class="detail-title"></div>
			<div class="detail-sub"></div>
		`;
		els.recordingDetailMeta.querySelector('.detail-title').textContent = r.title;
		els.recordingDetailMeta.querySelector('.detail-sub').textContent =
			[dateLine, durLine].filter(Boolean).join(' · ');

		if (r.has_audio) {
			els.recordingAudio.src = `/api/recordings/${encodeURIComponent(id)}/audio`;
			els.recordingAudio.hidden = false;
		} else {
			els.recordingAudio.hidden = true;
		}

		if (r.summary_markdown) {
			els.recordingSummary.innerHTML = md.render(r.summary_markdown);
			els.recordingSummaryWrap.hidden = false;
		}

		if (r.transcript_segments && r.transcript_segments.length) {
			renderTranscript(r.transcript_segments);
			els.recordingTranscriptWrap.hidden = false;
		} else {
			els.recordingTranscriptEmpty.hidden = false;
		}
	} catch (err) {
		console.error('load recording failed:', err);
		els.recordingDetailMeta.textContent = `Could not load recording: ${err.message}`;
	}
}

async function loadMemoirsList() {
	try {
		const memoirs = await api('/memoirs');
		els.memoirList.innerHTML = '';
		if (!memoirs.length) {
			els.memoirListEmpty.hidden = false;
			return;
		}
		els.memoirListEmpty.hidden = true;
		for (const m of memoirs) {
			const metaParts = [];
			if (m.date_written) { metaParts.push(m.date_written); }
			if (m.era) { metaParts.push(m.era); }
			if (m.summary) { metaParts.push(m.summary); }
			const badges = (m.topics || []).slice(0, 3).map((t) => ({text: t}));
			els.memoirList.appendChild(makeItem(m.title, metaParts.join(' · '), badges, () => openMemoir(m.id)));
		}
	} catch (err) {
		console.error('load memoirs failed:', err);
		els.memoirList.innerHTML = '';
		els.memoirListEmpty.hidden = false;
		els.memoirListEmpty.textContent = 'Could not load memoirs.';
	}
}

let ideasRegenTimer = null;

function splitIdeaSections(markdown) {
	// Mirror the backend's splitter. Section 0 = pre-'## ' content (if
	// meaningful); every '## ' line starts a new section.
	const lines = markdown.split('\n');
	const sections = [];
	let current = [];
	for (const line of lines) {
		if (line.startsWith('## ')) {
			if (current.length) { sections.push(current.join('\n')); current = []; }
		}
		current.push(line);
	}
	if (current.length) { sections.push(current.join('\n')); }
	// Drop a leading section that is empty / comment-only
	if (sections.length && !sections[0].trimStart().startsWith('## ')) {
		const meaningful = sections[0].split('\n').some(
			(l) => l.trim() && !l.trimStart().startsWith('<!--')
		);
		if (!meaningful) { sections.shift(); }
	}
	return sections;
}

function showIdeasJob(job, updatedAt) {
	els.ideasMeta.classList.remove('error');
	els.ideasRegenBtn.disabled = Boolean(job && job.running);
	if (job && job.running) {
		els.ideasMeta.textContent = 'generating…';
		watchIdeasJob();
		return;
	}
	if (job && job.error) {
		// The raw detail is on the Check screen's "Last ideas" row
		els.ideasMeta.textContent = `Couldn't generate new ideas. ${job.help || ''} (Tap the status at the top for details.)`;
		els.ideasMeta.classList.add('error');
		return;
	}
	els.ideasMeta.textContent = updatedAt ? `updated ${formatRelativeTime(updatedAt)}` : '';
}

async function loadIdeas() {
	try {
		const data = await api('/ideas');
		showIdeasJob(data.job, data.updated_at);
		if (!data.exists || !(data.content || '').trim()) {
			els.ideasContent.innerHTML = '';
			els.ideasEmpty.hidden = false;
			return;
		}
		els.ideasEmpty.hidden = true;
		els.ideasContent.innerHTML = '';
		const sections = splitIdeaSections(data.content);
		sections.forEach((sectionText, index) => {
			const card = document.createElement('div');
			card.className = 'idea-section';
			const body = document.createElement('div');
			body.className = 'markdown-content idea-section-body';
			body.innerHTML = md.render(sectionText);
			const trash = document.createElement('button');
			trash.type = 'button';
			trash.className = 'item-trash idea-section-trash';
			trash.textContent = '🗑';
			trash.title = 'Delete this batch';
			trash.addEventListener('click', async () => {
				if (!confirm('Delete this set of questions?')) { return; }
				try {
					await api(`/ideas/sections/${index}`, {method: 'DELETE'});
					loadIdeas();
				} catch (err) {
					alert(`Could not delete: ${err.message}`);
				}
			});
			card.appendChild(body);
			card.appendChild(trash);
			els.ideasContent.appendChild(card);
		});
	} catch (err) {
		console.error('load ideas failed:', err);
		els.ideasEmpty.hidden = false;
		els.ideasEmpty.textContent = 'Could not load ideas.';
	}
}

async function regenerateIdeas() {
	els.ideasRegenBtn.disabled = true;
	els.ideasMeta.classList.remove('error');
	els.ideasMeta.textContent = 'generating…';
	try {
		await api('/ideas/regenerate', {method: 'POST'});
	} catch (err) {
		console.error('generate ideas failed:', err);
		els.ideasMeta.textContent = `Couldn't start generating ideas. Try again; if it keeps happening, ask Emerson. (${err.message})`;
		els.ideasMeta.classList.add('error');
		els.ideasRegenBtn.disabled = false;
		return;
	}
	watchIdeasJob();
}

// The generator takes tens of seconds — poll every 3s until its job stops
// running. The server notices a job that died, so this always ends; the cap
// only guards against a server that stops answering.
function watchIdeasJob() {
	if (ideasRegenTimer) { return; }
	let attempts = 0;
	const maxAttempts = 120;  // 6 min cap
	const stop = () => {
		clearInterval(ideasRegenTimer);
		ideasRegenTimer = null;
	};
	ideasRegenTimer = setInterval(async () => {
		attempts++;
		try {
			const data = await api('/ideas');
			if (!data.job || !data.job.running) {
				stop();
				if (state.currentScreen === 'ideas') { await loadIdeas(); }
				return;
			}
		} catch (e) {}
		if (attempts >= maxAttempts) {
			stop();
			els.ideasMeta.textContent = 'still not finished after 6 minutes. Tap the status at the top for details.';
			els.ideasRegenBtn.disabled = false;
		}
	}, 3000);
}

async function openMemoir(id) {
	showScreen('memoirDetail');
	els.memoirDetailContent.innerHTML = 'Loading...';
	try {
		const m = await api(`/memoirs/${encodeURIComponent(id)}`);
		els.appTitle.textContent = m.title;
		els.memoirDetailContent.innerHTML = md.render(m.content || '');
	} catch (err) {
		els.memoirDetailContent.textContent = `Could not load memoir: ${err.message}`;
	}
}

async function api(path, options = {}) {
	const res = await fetch(API + path, {
		headers: {'Content-Type': 'application/json', ...(options.headers || {})},
		...options,
	});
	if (!res.ok) {
		const body = await res.text().catch(() => '');
		throw new Error(`${res.status}: ${body || res.statusText}`);
	}
	return res.json();
}

function formatRelativeTime(iso) {
	if (!iso) { return ''; }
	const then = new Date(iso);
	const now = new Date();
	const diffSec = (now - then) / 1000;
	if (diffSec < 60) { return 'just now'; }
	if (diffSec < 3600) { return `${Math.floor(diffSec / 60)}m ago`; }
	if (diffSec < 86400) { return `${Math.floor(diffSec / 3600)}h ago`; }
	return then.toLocaleDateString();
}

function renderMessage(role, content, renderMarkdown = false) {
	const div = document.createElement('div');
	div.className = `msg ${role}`;
	if (renderMarkdown && role === 'assistant') {
		div.classList.add('rendered');
		div.innerHTML = md.render(content || '');
	} else {
		div.textContent = content || '';
	}
	els.messages.appendChild(div);
	scrollToBottom();
	return div;
}

// failure: {help, detail} — help in plain words for Grandpa, detail for Emerson
function renderFailure(failure) {
	const div = document.createElement('div');
	div.className = 'msg failure';
	const help = document.createElement('div');
	help.className = 'failure-help';
	help.textContent = `⚠ ${failure.help || 'Something went wrong.'}`;
	div.appendChild(help);
	if (failure.detail) {
		const detail = document.createElement('div');
		detail.className = 'failure-detail';
		detail.textContent = failure.detail;
		div.appendChild(detail);
	}
	els.messages.appendChild(div);
	scrollToBottom();
}

function scrollToBottom() {
	els.messages.scrollTop = els.messages.scrollHeight;
}

async function openConversation(id, preloaded) {
	state.currentConvId = id;
	els.messages.innerHTML = '';
	showScreen('conv');
	try {
		const conv = preloaded || await api(`/conversations/${id}`);
		for (const m of conv.messages) {
			renderMessage(m.role, m.content, m.role === 'assistant');
		}
		scrollToBottom();
	} catch (err) {
		console.error('load conversation failed:', err);
	}
	els.msgInput.focus();
}

async function startNewConversation() {
	const c = await api('/conversations', {method: 'POST', body: JSON.stringify({})});
	await openConversation(c.id, c);
}

async function sendMessage(content) {
	if (!content.trim() || state.streaming || !state.currentConvId) { return; }
	state.streaming = true;
	els.sendBtn.disabled = true;
	els.msgInput.disabled = true;

	renderMessage('user', content);
	const assistantEl = renderMessage('assistant', '');
	assistantEl.classList.add('streaming');
	let failure = null;

	try {
		const res = await fetch(`${API}/conversations/${state.currentConvId}/messages`, {
			method: 'POST',
			headers: {'Content-Type': 'application/json'},
			body: JSON.stringify({content}),
		});
		if (!res.ok) {
			const body = await res.text().catch(() => '');
			throw new Error(`${res.status}: ${body || res.statusText}`);
		}
		await consumeSSE(res, (evt) => {
			if (evt.type === 'text') {
				assistantEl.textContent += evt.content;
				scrollToBottom();
			} else if (evt.type === 'error') {
				failure = evt.content;
			}
		});
	} catch (err) {
		// fetch throws TypeError when the server can't be reached at all
		const unreachable = err instanceof TypeError;
		failure = {
			help: unreachable
				? "The app's background program isn't answering. Close this window and open the app again."
				: 'Something went wrong sending that message. Try again; if it keeps happening, ask Emerson.',
			detail: err.message,
		};
	} finally {
		assistantEl.classList.remove('streaming');
		// Re-render the accumulated text as markdown once streaming is complete.
		const raw = assistantEl.textContent;
		if (raw.trim()) {
			assistantEl.classList.add('rendered');
			assistantEl.innerHTML = md.render(raw);
		} else {
			assistantEl.remove();
		}
		if (failure) { renderFailure(failure); }
		state.streaming = false;
		els.sendBtn.disabled = false;
		els.msgInput.disabled = false;
		els.msgInput.focus();
	}
}

async function consumeSSE(response, onEvent) {
	const reader = response.body.getReader();
	const decoder = new TextDecoder();
	let buffer = '';
	while (true) {
		const {value, done} = await reader.read();
		if (done) { break; }
		buffer += decoder.decode(value, {stream: true});
		let ix;
		while ((ix = buffer.indexOf('\n\n')) !== -1) {
			const block = buffer.slice(0, ix);
			buffer = buffer.slice(ix + 2);
			if (block.startsWith('data: ')) {
				try {
					onEvent(JSON.parse(block.slice(6)));
				} catch (e) {
					console.warn('bad SSE payload:', block, e);
				}
			}
		}
	}
}

let lastPollInterval = null;

// The sync status, as one line for the header and one for the Check screen
function describeSync(s) {
	if (s.running) {
		return {text: `syncing — ${s.phase || 'starting'}…`, kind: '', detail: `Syncing now: ${s.phase || 'starting'}…`};
	}
	if (!s.has_status) {
		return {text: 'never synced', kind: '', detail: 'Never synced.'};
	}
	if (s.error) {
		return {text: '⚠ sync problem — tap here', kind: 'error', detail: `The last sync failed (${formatRelativeTime(s.completed_at)}).`, help: s.help};
	}
	const counts = s.new ? ` ${s.new} new recording${s.new === 1 ? '' : 's'}.` : ' Nothing new.';
	const detail = `Last synced ${formatRelativeTime(s.completed_at)}.${counts}`;
	if (s.warnings && s.warnings.length) {
		return {text: `synced ${formatRelativeTime(s.completed_at)} ⚠`, kind: 'warn', detail, help: s.warnings.join(' ')};
	}
	return {text: `synced ${formatRelativeTime(s.completed_at)}`, kind: 'ok', detail};
}

function showSyncStatus(s) {
	const d = describeSync(s);
	els.statusIndicator.textContent = d.text;
	els.statusIndicator.className = `status ${d.kind}`;
	els.syncBtn.disabled = s.running;
	els.checkSyncBtn.disabled = s.running;
	els.plaudSigninBtn.disabled = s.running;
	els.checkSyncState.textContent = d.detail;
	els.checkSyncHelp.textContent = d.help || '';
	els.checkSyncHelp.hidden = !d.help;
	syncWantsSignin = s.action === 'plaud_signin' && !s.running;
	highlightSignin();
}

// Point at Sign in to Plaud when the last sync or any check says it's the fix
let syncWantsSignin = false;
let checksWantSignin = false;
function highlightSignin() {
	els.plaudSigninBtn.classList.toggle('primary', syncWantsSignin || checksWantSignin);
}

async function refreshStatus() {
	let s;
	try {
		s = await api('/status');
	} catch (err) {
		els.statusIndicator.textContent = 'offline';
		els.statusIndicator.className = 'status error';
		return;
	}
	const wasRunning = lastPollInterval === 2000;
	showSyncStatus(s);
	if (s.running) {
		if (lastPollInterval !== 2000) { schedulePoll(2000); lastPollInterval = 2000; }
		return;
	}
	if (lastPollInterval !== 30000) { schedulePoll(30000); lastPollInterval = 30000; }
	// A sync just finished: the Check screen's rows describe the state before it
	if (wasRunning && state.currentScreen === 'check') { runChecks(); }
}

function schedulePoll(intervalMs) {
	if (statusTimer) { clearInterval(statusTimer); }
	statusTimer = setInterval(refreshStatus, intervalMs);
}

async function triggerSync() {
	els.syncBtn.disabled = true;
	els.checkSyncBtn.disabled = true;
	els.statusIndicator.textContent = 'starting sync…';
	els.statusIndicator.className = 'status';
	try {
		const res = await api('/sync', {method: 'POST'});
		if (res.status === 'already_running') {
			els.statusIndicator.textContent = 'already syncing…';
		}
	} catch (err) {
		console.error('sync trigger failed:', err);
	}
	// The server records the sync as running before it returns, so this shows it
	await refreshStatus();
}

// This tab goes to Plaud's own sign-in page; Plaud sends it back to the
// server, which returns it here on the Check screen
async function signInToPlaud() {
	els.plaudSigninBtn.disabled = true;
	els.plaudSigninResult.hidden = false;
	els.plaudSigninResult.textContent = 'Opening Plaud\'s sign-in page…';
	try {
		const res = await api('/plaud/signin', {method: 'POST'});
		location.href = res.url;
	} catch (err) {
		els.plaudSigninResult.textContent = `Couldn't open Plaud's sign-in page. ${err.message}`;
		els.plaudSigninBtn.disabled = false;
	}
}

async function showLastSignin() {
	try {
		const s = await api('/plaud/last-signin');
		if (s.ok === null) { return; }
		els.plaudSigninResult.hidden = false;
		els.plaudSigninResult.textContent = s.ok
			? `✓ Signed in to Plaud (${formatRelativeTime(s.at)}).`
			: `Signing in to Plaud didn't work: ${s.error}`;
	} catch (err) {}
}

const CHECK_ICONS = {ok: '✓', warn: '⚠', fail: '✗'};
let checksInFlight = false;

async function runChecks() {
	refreshStatus();
	showLastSignin();
	if (checksInFlight) { return; }
	checksInFlight = true;
	els.checkAgainBtn.disabled = true;
	els.checkMeta.textContent = 'Checking… this takes about half a minute.';
	try {
		const result = await api('/check');
		renderChecks(result.rows);
		els.checkMeta.textContent = `Checked ${formatRelativeTime(result.checked_at)}.`;
	} catch (err) {
		els.checkMeta.textContent = `Couldn't run the checks: ${err.message}`;
	} finally {
		checksInFlight = false;
		els.checkAgainBtn.disabled = false;
	}
}

function renderChecks(rows) {
	els.checkList.innerHTML = '';
	checksWantSignin = rows.some((row) => row.action === 'plaud_signin');
	highlightSignin();
	for (const row of rows) {
		const li = document.createElement('li');
		li.className = `check-row ${row.state}`;
		const icon = document.createElement('div');
		icon.className = 'check-icon';
		icon.textContent = CHECK_ICONS[row.state] || '?';
		const body = document.createElement('div');
		body.className = 'check-body';
		const title = document.createElement('div');
		title.className = 'check-title';
		title.textContent = row.title;
		const summary = document.createElement('div');
		summary.className = 'check-summary';
		summary.textContent = row.summary;
		body.append(title, summary);
		if (row.help) {
			const help = document.createElement('div');
			help.className = 'check-help';
			help.textContent = row.help;
			body.appendChild(help);
		}
		if (row.detail) {
			const details = document.createElement('details');
			const label = document.createElement('summary');
			label.textContent = 'Details';
			const pre = document.createElement('pre');
			pre.textContent = row.detail;
			details.append(label, pre);
			body.appendChild(details);
		}
		li.append(icon, body);
		els.checkList.appendChild(li);
	}
}

// Home tile navigation — each tile declares its destination via data-nav
document.querySelectorAll('.tile').forEach((btn) => {
	btn.addEventListener('click', () => showScreen(btn.dataset.nav));
});

els.backBtn.addEventListener('click', () => {
	const back = BACK_TARGETS[state.currentScreen];
	if (back) { showScreen(back); }
});
els.syncBtn.addEventListener('click', triggerSync);
els.statusIndicator.addEventListener('click', () => showScreen('check'));
els.checkSyncBtn.addEventListener('click', triggerSync);
els.plaudSigninBtn.addEventListener('click', signInToPlaud);
els.checkAgainBtn.addEventListener('click', runChecks);
els.newConvBtn.addEventListener('click', startNewConversation);
els.ideasRegenBtn.addEventListener('click', regenerateIdeas);
els.sendForm.addEventListener('submit', (e) => {
	e.preventDefault();
	const content = els.msgInput.value;
	els.msgInput.value = '';
	sendMessage(content);
});
els.msgInput.addEventListener('keydown', (e) => {
	// Enter sends, Shift+Enter inserts a newline
	if (e.key === 'Enter' && !e.shiftKey) {
		e.preventDefault();
		els.sendForm.requestSubmit();
	}
});

// Voice input via Web Speech API. Only wired if the browser supports it.
const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
if (SpeechRecognition) {
	els.micBtn.hidden = false;
	const recognition = new SpeechRecognition();
	recognition.continuous = true;
	recognition.interimResults = true;
	recognition.lang = 'en-US';

	let listening = false;
	// Baseline text the user already had; recognition results append to this
	let baseline = '';

	const updateInput = (interim) => {
		const suffix = interim ? (baseline ? ' ' : '') + interim : '';
		els.msgInput.value = baseline + suffix;
	};

	els.micBtn.addEventListener('click', () => {
		if (listening) {
			recognition.stop();
		} else {
			baseline = els.msgInput.value.trim();
			try { recognition.start(); } catch (e) { console.warn(e); }
		}
	});

	recognition.onstart = () => {
		listening = true;
		els.micBtn.classList.add('listening');
		els.micBtn.textContent = '⏹';
	};
	recognition.onend = () => {
		listening = false;
		els.micBtn.classList.remove('listening');
		els.micBtn.textContent = '🎤';
	};
	recognition.onerror = (e) => { console.warn('speech error:', e.error); };
	recognition.onresult = (e) => {
		let interim = '';
		for (let i = e.resultIndex; i < e.results.length; i++) {
			const r = e.results[i];
			const text = (r[0] && r[0].transcript) || '';
			if (r.isFinal) {
				baseline = (baseline ? baseline + ' ' : '') + text.trim();
			} else {
				interim += text;
			}
		}
		updateInput(interim);
	};
}

// Plaud sign-in comes back to the app at #check, to show how it went
if (location.hash === '#check') {
	history.replaceState(null, '', location.pathname);
	showScreen('check');
} else {
	showScreen('home');
}
refreshStatus();
schedulePoll(30000);
