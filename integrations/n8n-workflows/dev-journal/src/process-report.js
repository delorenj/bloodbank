const selected = ctx.selected;
const reportRow = await one('reports', 'report_key', selected.report_key);
if (!reportRow) throw new Error(`Report row disappeared: ${selected.report_key}`);
const content = JSON.parse(reportRow.payload);
const date = reportRow.report_date;
const sourceCandidates = selected.source_candidates || [];
const errors = [];
const handled = [];
let extracted = { findings: [], non_issues: [] };
const response = $input.first().json || {};
// The extractor streams (select-report); n8n's HTTP node hands a text/event-stream body over
// as the string `data`. A JSON completion, or a JSON error delivered as text, still reads.
function assistantMessage(body) {
  if (body.error) throw new Error(JSON.stringify(body.error));
  if (typeof body.data === 'string') return streamedMessage(body.data);
  const message = body.choices?.[0]?.message?.content;
  return Array.isArray(message) ? message.map((v) => v.text || '').join('') : message;
}
function streamedMessage(text) {
  let message = '';
  let chunks = 0;
  for (const line of text.split(/\r?\n/)) {
    if (!line.startsWith('data:')) continue;
    const data = line.slice(5).trim();
    if (!data || data === '[DONE]') continue;
    let chunk;
    try { chunk = JSON.parse(data); } catch { continue; }
    if (chunk.error) throw new Error(JSON.stringify(chunk.error));
    chunks += 1;
    const delta = chunk.choices?.[0]?.delta?.content;
    if (typeof delta === 'string') message += delta;
  }
  if (chunks) return message;
  let parsed;
  try { parsed = JSON.parse(text); } catch { return undefined; }
  return parsed && typeof parsed === 'object' ? assistantMessage(parsed) : undefined;
}
try {
  let message = assistantMessage(response);
  if (typeof message !== 'string' || !message.trim()) throw new Error('Extractor returned no assistant message');
  message = message.replace(/^```(?:json)?\s*/i, '').replace(/\s*```$/, '');
  extracted = JSON.parse(message);
  if (!Array.isArray(extracted.findings) || !Array.isArray(extracted.non_issues)) {
    throw new Error('Extractor response is missing findings/non_issues arrays');
  }
} catch (error) {
  errors.push(`Issue extraction pending: ${String(error.message || error).slice(0, 240)}`);
  extracted = { findings: [], non_issues: [] };
}

const allSourceIds = new Set(sourceCandidates.map((candidate) => candidate.id));
const covered = new Set();
const normalized = [];
for (const raw of extracted.findings) {
  if (!raw || !['open', 'resolved'].includes(raw.status)) continue;
  const ids = (Array.isArray(raw.source_ids) ? raw.source_ids : []).filter((id) => allSourceIds.has(id));
  for (const id of ids) covered.add(id);
  const evidence = (Array.isArray(raw.evidence) ? raw.evidence : [])
    .map((value) => String(value).trim()).filter(Boolean).slice(0, 20);
  if (!evidence.length) {
    evidence.push(...ids.map((id) => sourceCandidates.find((candidate) => candidate.id === id)?.text).filter(Boolean).slice(0, 20));
  }
  if (!evidence.length) continue;
  normalized.push({
    project_id: String(raw.project_id || 'infra').toLowerCase().replace(/[^a-z0-9-]+/g, '-').slice(0, 80),
    area: String(raw.area || 'unknown').trim().slice(0, 120),
    failure_mode: String(raw.failure_mode || raw.summary || 'requires triage').trim().slice(0, 180),
    status: raw.status,
    severity: ['low', 'medium', 'high', 'critical'].includes(raw.severity) ? raw.severity : 'medium',
    summary: String(raw.summary || raw.failure_mode || 'Dev Journal issue').trim().slice(0, 240),
    evidence,
    source_ids: ids,
    source_observations: ids.map((id) => sourceCandidates.find((candidate) => candidate.id === id))
      .filter(Boolean).map((candidate) => ({ id: candidate.id, source_id: candidate.source_id || null,
        observed_at: candidate.observed_at || null, text: candidate.text || '' })),
    existing_fingerprint: String(raw.existing_fingerprint || '').trim().slice(0, 220),
    existing_ticket_key: String(raw.existing_ticket_key || '').trim().slice(0, 40),
    resolution_evidence: String(raw.resolution_evidence || '').trim().slice(0, 400),
  });
}
for (const raw of extracted.non_issues) {
  if (allSourceIds.has(raw?.source_id) && String(raw.reason || '').trim()) covered.add(raw.source_id);
}
// A valid model response may still overlook a source. Preserve the observation
// for later classification without turning an unclassified caveat into a ticket.
if (!errors.length) for (const candidate of sourceCandidates) {
  if (covered.has(candidate.id)) continue;
  normalized.push({ project_id: 'infra', area: candidate.id.split(':')[1] || 'journal',
    failure_mode: `unclassified-${candidate.id}`, status: 'triage', severity: 'medium',
    summary: `Triage Dev Journal finding: ${candidate.text.slice(0, 130)}`,
    evidence: [candidate.text.slice(0, 1000)], source_ids: [candidate.id],
    existing_fingerprint: '', existing_ticket_key: '', resolution_evidence: '' });
}

async function plane(method, url, body) {
  const opts = { method, url, json: true, headers: { 'User-Agent': 'Mozilla/5.0' } };
  if (body !== undefined) { opts.body = body; opts.headers['Content-Type'] = 'application/json'; }
  return unwrap(await helpers.httpRequestWithAuthentication('httpHeaderAuth', opts));
}
async function pages(url) {
  const out = [], seen = new Set();
  for (let i = 0; i < 100 && url; i++) {
    if (!url.startsWith('https://plane.delo.sh/api/v1/')) throw new Error('Unsafe Plane pagination URL');
    if (seen.has(url)) throw new Error('Repeated Plane pagination URL');
    seen.add(url);
    const response = await plane('GET', url);
    out.push(...(Array.isArray(response) ? response : response.results || []));
    if (response.next) url = new URL(response.next, url).href;
    else if (response.next_page_results && response.next_cursor) {
      const next = new URL(url); next.searchParams.set('cursor', response.next_cursor); url = next.href;
    } else url = null;
  }
  if (url) throw new Error('Plane pagination limit exceeded');
  return out;
}
const registry = unwrap(await helpers.httpRequest({ method: 'GET',
  url: 'http://127.0.0.1:8764/v1/registry', json: true }));
const projects = registry.projects || {};
const infra = projects.infra?.ticket_provider;
if (infra?.state !== 'linked' || infra.workspace !== '33god' || !infra.board_id) {
  throw new Error('Infra fallback board is not linked in 33god');
}
function route(projectId) {
  const p = projects[slug(projectId)]?.ticket_provider;
  return p?.type === 'plane' && p.state === 'linked' && p.workspace === '33god' && p.board_id
    ? { board_id: p.board_id, key: p.identifier || '', project_id: slug(projectId) }
    : { board_id: infra.board_id, key: infra.identifier || 'INFR', project_id: 'infra' };
}
const stateCache = new Map();
async function states(board) {
  if (!stateCache.has(board)) stateCache.set(board,
    await pages(`https://plane.delo.sh/api/v1/workspaces/33god/projects/${board}/states/`));
  return stateCache.get(board);
}
function keyOf(issue, boardKey) {
  return issue?.identifier || (issue?.sequence_id ? `${boardKey}-${issue.sequence_id}` : '');
}
async function matchTicket(board, marker, referencedKey, previousKey, previousId = '') {
  const all = await pages(`https://plane.delo.sh/api/v1/workspaces/33god/projects/${board.board_id}/issues/`);
  const boardStates = await states(board.board_id);
  const matches = all.filter((issue) => String(issue.description_html || '').includes(marker) ||
    (previousId && issue.id === previousId && [referencedKey, previousKey].filter(Boolean).includes(keyOf(issue, board.key))));
  const candidates = [];
  for (const issue of matches) {
    const comments = await pages(`https://plane.delo.sh/api/v1/workspaces/33god/projects/${board.board_id}/issues/${issue.id}/comments/`);
    candidates.push({ issue, comments, key: keyOf(issue, board.key),
      match: String(issue.description_html || '').includes(marker) ? 'marker' : 'validated-reference',
      state: boardStates.find((s) => s.id === issue.state) });
  }
  return candidates;
}
async function commentOnce(board, issue, occurrenceId, html) {
  const url = `https://plane.delo.sh/api/v1/workspaces/33god/projects/${board.board_id}/issues/${issue.id}/comments/`;
  const marker = `[dev-journal-occurrence:${occurrenceId}]`;
  const body = `${html}<p>${escapeHtml(marker)}</p>`;
  const identity = JSON.stringify([board.board_id, issue.id, occurrenceId]);
  const evidence = JSON.stringify({ board_id: board.board_id, issue_id: issue.id, occurrence_id: occurrenceId, body });
  const comments = await pages(url);
  const matching = comments.filter((c) => String(c.comment_html || '').includes(marker));
  const reserved = await helpers.journalGetCommentReservation(identity);
  if (reserved && reserved.evidence !== evidence) throw new Error('Comment reservation identity conflict');
  if (matching.length) {
    if (matching.length !== 1 || String(matching[0].comment_html || '') !== body) {
      throw new Error('Comment marker conflict; owner review required');
    }
    return;
  }
  async function assertWritable() {
    const current = await matchTicket(board, `[dev-journal:${issue.description_html?.match(/\[dev-journal:([^\]]+)\]/)?.[1] || ''}]`, '', keyOf(issue, board.key), issue.id);
    const labels = await pages(`https://plane.delo.sh/api/v1/workspaces/33god/projects/${board.board_id}/labels/`);
    const decision = reconciliationDecision({ status: 'open' }, current, labels,
      { ticket_id: issue.id, ticket_key: keyOf(issue, board.key) });
    if (decision.action !== 'attach') throw new Error('Ticket changed or held before comment; owner review required');
  }
  await assertWritable();
  if (!await helpers.journalReserveComment(identity, evidence)) {
    throw new Error('Comment reserved; awaiting marker or owner review');
  }
  await assertWritable();
  await plane('POST', url, { comment_html: body });
}
const known = await rows('findings');
const knownByFingerprint = new Map(known.map((row) => [row.fingerprint, row]));
const groups = new Map();
for (const finding of normalized) {
  let id = [canonicalProject(finding.project_id), canonicalArea(finding.area),
    slug(finding.failure_mode || finding.summary)].join(':');
  if (id.length > 220) id = `${id.slice(0, 195)}:${digest(id)}`;
  if (finding.existing_fingerprint) {
    const reference = knownByFingerprint.get(finding.existing_fingerprint);
    if (!validRecurrenceReference(finding, reference)) {
      errors.push(`Unverified recurrence reference ${finding.existing_fingerprint} for ${finding.summary}; pending ${JSON.stringify({
        evidence: finding.evidence, existing_ticket_key: finding.existing_ticket_key || null, original_tickets: null })}`);
      continue;
    }
    id = reference.fingerprint;
  } else {
    const matches = known.filter((prior) => !String(prior.fingerprint).includes(':episode:') && validRecurrenceReference(finding, prior));
    if (matches.length > 1) {
      errors.push(`Ambiguous recurrence for ${finding.summary}; owning PM review required`);
      continue;
    }
    if (matches.length === 1) id = matches[0].fingerprint;
  }
  const previous = groups.get(id);
  if (previous) {
    previous.evidence = [...new Set([...previous.evidence, ...finding.evidence])].slice(0, 20);
    previous.source_ids = [...new Set([...previous.source_ids, ...finding.source_ids])];
    previous.source_observations ||= [];
    const seen = new Set(previous.source_observations.map((item) => JSON.stringify(item)));
    for (const observation of finding.source_observations || []) {
      const key = JSON.stringify(observation);
      if (!seen.has(key)) { previous.source_observations.push(observation); seen.add(key); }
    }
    for (const field of ['existing_fingerprint', 'existing_ticket_key', 'resolution_evidence']) {
      if (finding[field] && previous[field] && finding[field] !== previous[field]) previous.metadata_conflict = true;
      else if (finding[field]) previous[field] = finding[field];
    }
    if (finding.status === 'open') previous.status = 'open';
  } else groups.set(id, { ...finding, fingerprint: id });
}

const pendingFindings = [...groups.values()];
for (const finding of pendingFindings) {
  if (finding.metadata_conflict) {
    errors.push(`Conflicting source metadata for ${finding.fingerprint}; owning PM review required`);
    handled.push({ ...finding, error: 'Conflicting source metadata; owning PM review required' });
    continue;
  }
  const previous = knownByFingerprint.get(finding.fingerprint) || null;
  if (previous && !await one('occurrences', 'occurrence_id', `${date}:${finding.fingerprint}`) &&
      !validRecurrenceReference(finding, previous)) {
    errors.push(`Fingerprint collision for ${finding.summary}; owning PM review required`);
    continue;
  }
  let occurrenceId = `${date}:${finding.fingerprint}`;
  const board = previous?.board_id ? { board_id: previous.board_id,
    key: previous.ticket_key?.split('-')[0] || route(finding.project_id).key } : route(finding.project_id);
  let ticketId = previous?.ticket_id || '';
  let ticketKey = previous?.ticket_key || '';
  let active = previous?.active === true;
  let issueError = '';
  const marker = `[dev-journal:${finding.fingerprint}]`;
  try {
    if (finding.status === 'triage') {
      // No Plane request is justified until an extractor confirms an issue.
    } else if (!reportRow.backfill) {
      const safeReference = finding.existing_ticket_key && finding.existing_ticket_key === previous?.ticket_key
        ? finding.existing_ticket_key : '';
      if (finding.existing_ticket_key && !safeReference) throw new Error('Unverified ticket reference; owning PM review required');
      const candidates = await matchTicket(board, marker, safeReference, ticketKey, ticketId);
      if ((finding.existing_ticket_key || ticketKey) && !candidates.length) throw new Error('Referenced ticket not found; owning PM review required');
      const boardLabels = await pages(`https://plane.delo.sh/api/v1/workspaces/33god/projects/${board.board_id}/labels/`);
      if (!previous?.ticket_id && candidates.length) await assertReservedMarker(candidates, board.board_id, finding.fingerprint, null);
      let decision = reconciliationDecision(finding, candidates, boardLabels, previous);
      let newEpisode = null;
      if (decision.reason === 'terminal ticket requires owner reconciliation' && candidates.length === 1 && previous?.ticket_id &&
          candidates[0].issue.id === previous.ticket_id && candidates[0].key === previous.ticket_key) {
        const priorObservations = [];
        for (const occurrence of await rows('occurrences')) {
          if (occurrence.fingerprint !== finding.fingerprint || occurrence.occurrence_id === occurrenceId) continue;
          const lines = JSON.parse(occurrence.evidence || '[]');
          for (const line of lines) if (typeof line === 'string' && line.startsWith('[reconciliation-source] ')) {
            const meta = JSON.parse(line.slice('[reconciliation-source] '.length));
            priorObservations.push(...(meta.source_observations || []).map(sourceObservation).filter(Boolean));
          }
        }
        const split = splitObservations(finding, finding.source_observations);
        if (split) {
          for (const source of split) pendingFindings.push({ ...finding,
            evidence: [source.text], source_ids: [source.id], source_observations: [source] });
          continue;
        }
        const episode = laterEpisode(finding, candidates[0], finding.source_observations, priorObservations, snapshotUpperBound(reportRow));
        if (episode) {
          newEpisode = episode;
          finding.fingerprint = episode.fingerprint;
          occurrenceId = `${date}:${finding.fingerprint}`;
          finding.earlier_key = episode.earlier_key;
          const episodeCandidates = await matchTicket(board, `[dev-journal:${episode.fingerprint}]`, '', '');
          const storedEpisode = knownByFingerprint.get(episode.fingerprint);
          if (storedEpisode && !episodeCandidates.some((candidate) => candidate.issue.id === storedEpisode.ticket_id && candidate.key === storedEpisode.ticket_key)) {
            throw new Error('Stored episode ticket identity not found; owner review required');
          }
          if (episodeCandidates.length && !storedEpisode?.ticket_id) {
            await assertReservedMarker(episodeCandidates, board.board_id, episode.fingerprint, episode);
          }
          decision = reconciliationDecision(finding, episodeCandidates, boardLabels, storedEpisode);
          ticketId = ''; ticketKey = ''; active = false;
        }
      }
      if (decision.action === 'unresolved' || decision.action === 'hold') {
        const boardIssues = await pages(`https://plane.delo.sh/api/v1/workspaces/33god/projects/${board.board_id}/issues/`);
        const references = dispositionReferences(decision, boardIssues, board.key, board.board_id);
        const audit = JSON.stringify({ reason: decision.reason, action: decision.action, ticket_key: decision.key || null,
          ticket_url: decision.ticket_url || null, evidence: decision.evidence || [], original_tickets: null,
          disposition_references: references,
          claimed_original_tickets: decision.claimed_original_tickets || null,
          existing_claimed_tickets: existingClaimedTickets(decision, boardIssues, board.key) });
        errors.push(`Plane ${finding.fingerprint}: reconciliation pending ${audit}`);
        handled.push({ ...finding, ticket_key: decision.key || '', error: `reconciliation pending ${audit}` });
        continue;
      }
      const issue = decision.issue || null;
      const ticketUrl = `https://plane.delo.sh/api/v1/workspaces/33god/projects/${board.board_id}/issues/`;
      if (finding.status === 'open') {
        let target = issue;
        if (!target) {
          const boardStates = await states(board.board_id);
          const backlog = boardStates.find((s) => s.name === 'Backlog') ||
            boardStates.find((s) => s.group === 'backlog');
          if (!backlog) throw new Error(`No Backlog state on board ${board.board_id}`);
          const linked = finding.earlier_key ? `<p>Earlier episode: ${escapeHtml(finding.earlier_key)}; prior delivery is not established by its terminal state.</p>` : '';
          const description = `<p>${escapeHtml(finding.summary)}</p><p>First observed ${date} in the Dev Journal.</p>` +
            `<ul>${finding.evidence.map((e) => `<li>${escapeHtml(e)}</li>`).join('')}</ul>` +
            `<p>${escapeHtml(`[dev-journal:${finding.fingerprint}]`)}</p>${linked}`;
          const labels = await pages(`https://plane.delo.sh/api/v1/workspaces/33god/projects/${board.board_id}/labels/`);
          const agentLabels = labels.filter((label) => String(label.name).toLowerCase() === 'agent-filed');
          if (agentLabels.length !== 1) throw new Error('Expected exactly one agent-filed label');
          const reservation = createReservation(board.board_id, finding.fingerprint, newEpisode);
          if (newEpisode && await helpers.journalGetCreateReservation(newEpisode.fingerprint)) {
            throw new Error('Legacy episode reservation requires owner review');
          }
          if (!await helpers.journalReserveEpisode(reservation.key, reservation.evidence)) {
            throw new Error('Ticket create reserved; awaiting unique ticket marker or owner review');
          }
          target = await plane('POST', ticketUrl, { name: finding.summary, state: backlog.id,
            labels: [agentLabels[0].id], priority: finding.severity === 'critical' ? 'urgent' : finding.severity,
            description_html: description });
        }
        ticketId = target.id;
        ticketKey = keyOf(target, board.key) || ticketKey;
        await commentOnce(board, target, occurrenceId,
          `<p>Observed again ${date} in the Dev Journal.</p><ul>${finding.evidence.map((e) =>
            `<li>${escapeHtml(e)}</li>`).join('')}</ul>`);
        active = true;
      } else {
        throw new Error('Resolution claim requires owner review');
      }
    } else if (finding.status === 'resolved') {
      throw new Error('Resolution claim requires owner review');
    }
  } catch (error) {
    issueError = `Plane ${finding.fingerprint}: ${String(error.message || error).slice(0, 260)}`;
    errors.push(issueError);
  }
  if (issueError) {
    handled.push({ ...finding, ticket_key: ticketKey, ticket_id: ticketId, error: issueError });
    continue;
  }
  const observedAt = isoNow();
  if (!await one('occurrences', 'occurrence_id', occurrenceId)) {
    await upsert('occurrences', 'occurrence_id', occurrenceId, {
      occurrence_id: occurrenceId, fingerprint: finding.fingerprint, report_date: date,
      project_id: finding.project_id, area: finding.area, failure_mode: finding.failure_mode,
      status: finding.status, severity: finding.severity, summary: finding.summary,
      evidence: JSON.stringify([...finding.evidence,
        `[reconciliation-source] ${JSON.stringify({ existing_fingerprint: finding.existing_fingerprint || null,
          existing_ticket_key: finding.existing_ticket_key || null, source_observations: finding.source_observations || [],
          resolution_evidence: finding.resolution_evidence || null })}`]), source_event_id: reportRow.source_event_id,
      ticket_key: ticketKey, observed_at: observedAt, event_sent: false,
    });
  }
  if ((!previous || date >= previous.last_seen) &&
      !(reportRow.backfill && previous?.ticket_id && previous?.ticket_key) &&
      !(finding.status === 'triage' && previous && previous.status !== 'triage')) {
    await upsert('findings', 'fingerprint', finding.fingerprint, {
      fingerprint: finding.fingerprint, project_id: finding.project_id, board_id: board.board_id,
      ticket_id: ticketId, ticket_key: ticketKey, active, first_seen: previous?.first_seen || date,
      last_seen: date, last_occurrence_id: occurrenceId, summary: finding.summary, area: finding.area,
      failure_mode: finding.failure_mode, severity: finding.severity, status: finding.status,
    });
  }
  handled.push({ ...finding, ticket_key: ticketKey, ticket_id: ticketId, error: issueError });
}

const links = handled.map((finding) => {
  const suffix = finding.error ? ` — pending: ${finding.error}` :
    finding.status === 'triage' ? ' — needs classification' :
    finding.ticket_key ? ` — https://plane.delo.sh/33god/browse/${finding.ticket_key}/` :
    finding.status === 'resolved' ? ' — recorded as resolved' : ' — ticket pending';
  return `- ${finding.status.toUpperCase()} ${finding.summary}${suffix}`;
});
const appendix = ['## Dev Journal pipeline',
  `Report date: ${date}. Confirmed incident occurrences: ${handled.filter((f) => f.status !== 'triage').length}. ` +
    `Triage observations: ${handled.filter((f) => f.status === 'triage').length}.`,
  ...links,
  errors.length ? '### Pending or failed steps' : '### Processing status',
  ...(errors.length ? errors.map((e) => `- ${e}`) : ['- All issue and notebook steps completed.'])].join('\n');
let finalMarkdown = `${content.markdown.trimEnd()}\n\n${appendix}\n`;
let noteId = reportRow.note_id || '';
try {
  const note = unwrap(await helpers.httpRequest({ method: 'PUT', json: true,
    url: `http://127.0.0.1:8775/v1/projects/infra/notes/daily/${date}`,
    headers: { 'Content-Type': 'application/json' },
    body: { title: `Dev Journal — ${date}`, content: finalMarkdown }, timeout: 30000 }));
  noteId = note.note_id || noteId;
  if (!noteId) throw new Error('Notebook adapter returned no note_id');
} catch (error) {
  errors.push(`Infra OpenNotebook pending: ${String(error.message || error).slice(0, 220)}`);
  finalMarkdown = `${finalMarkdown}\n- Infra OpenNotebook write pending.\n`;
}
const status = errors.length ? 'partial' : 'complete';
await upsert('reports', 'report_key', reportRow.report_key, {
  report_key: reportRow.report_key, status, note_id: noteId,
  errors: JSON.stringify(errors), processed_at: isoNow(), processing_lease_until: '',
  next_attempt_at: errors.length ? new Date(Date.now() + 10 * 60 * 1000).toISOString() : '',
});
return [{ json: { report_key: reportRow.report_key, report_date: date, backfill: reportRow.backfill,
  status, final_markdown: finalMarkdown, email_hash: digest(finalMarkdown),
  previous_email_hash: reportRow.email_hash || '', previous_email_id: reportRow.email_id || '',
  note_id: noteId, errors } }];
