const reports = await rows('reports');
const unfinished = reports.filter((row) => row.backfill === true && row.status !== 'complete');
if (unfinished.length) throw new Error(`${unfinished.length} backfilled daily reports are not fully processed`);
const unresolved = (await rows('findings')).filter((row) => row.status === 'open' &&
  (!row.ticket_id || (row.board_id && row.ticket_key)));
if (!unresolved.length) return [{ json: { created: 0, attached: 0 } }];
const occurrencesByFingerprint = new Map();
for (const occurrence of await rows('occurrences')) {
  const group = occurrencesByFingerprint.get(occurrence.fingerprint) || [];
  group.push(occurrence);
  occurrencesByFingerprint.set(occurrence.fingerprint, group);
}
const registry = unwrap(await helpers.httpRequest({ method: 'GET',
  url: 'http://127.0.0.1:8764/v1/registry', json: true }));
const projects = registry.projects || {};
const infra = projects.infra?.ticket_provider;
if (!infra?.board_id || infra.workspace !== '33god' || infra.state !== 'linked') {
  throw new Error('Infra fallback board is unavailable');
}
async function plane(method, url, body) {
  const options = { method, url, json: true, headers: { 'User-Agent': 'Mozilla/5.0' } };
  if (body !== undefined) { options.body = body; options.headers['Content-Type'] = 'application/json'; }
  return unwrap(await helpers.httpRequestWithAuthentication('httpHeaderAuth', options));
}
async function pages(url) {
  const result = [], seen = new Set();
  for (let i = 0; url && i < 100; i++) {
    if (!url.startsWith('https://plane.delo.sh/api/v1/') || seen.has(url)) throw new Error('Unsafe Plane pagination');
    seen.add(url);
    const body = await plane('GET', url);
    result.push(...(Array.isArray(body) ? body : body.results || []));
    if (body.next) url = new URL(body.next, url).href;
    else if (body.next_page_results && body.next_cursor) {
      const next = new URL(url); next.searchParams.set('cursor', body.next_cursor); url = next.href;
    } else url = null;
  }
  if (url) throw new Error('Plane pagination limit exceeded');
  return result;
}
const boardCache = new Map();
async function boardInfo(id) {
  if (!boardCache.has(id)) {
    const base = `https://plane.delo.sh/api/v1/workspaces/33god/projects/${id}`;
    boardCache.set(id, { states: await pages(`${base}/states/`), issues: await pages(`${base}/issues/`) });
  }
  return boardCache.get(id);
}
let created = 0, attached = 0;
const pending = [];
async function savePending(finding, record) {
  record = { fingerprint: finding.fingerprint, original_tickets: null, ...record };
  pending.push(record);
  const occurrence = await one('occurrences', 'occurrence_id', finding.last_occurrence_id);
  if (!occurrence) {
    const report = reports.find((row) => row.report_date === finding.last_seen);
    if (!report?.report_key) throw new Error(`No durable pending destination for ${finding.fingerprint}`);
    let previous;
    try { previous = JSON.parse(report.errors || '[]'); } catch { previous = [String(report.errors || '')]; }
    const prefix = `[reconciliation-pending:${finding.fingerprint}] `;
    const errors = (Array.isArray(previous) ? previous : []).filter((item) => !String(item).startsWith(prefix));
    errors.push(prefix + JSON.stringify(record));
    await upsert('reports', 'report_key', report.report_key, { report_key: report.report_key, errors: JSON.stringify(errors) });
    return;
  }
  let current;
  try { current = JSON.parse(occurrence.evidence || '[]'); } catch { current = [String(occurrence.evidence || '')]; }
  const lines = Array.isArray(current) ? current.filter((v) => typeof v === 'string' && !v.startsWith('[reconciliation-pending] ')) : [];
  lines.push(`[reconciliation-pending] ${JSON.stringify(record)}`);
  await upsert('occurrences', 'occurrence_id', occurrence.occurrence_id,
    { occurrence_id: occurrence.occurrence_id, evidence: JSON.stringify(lines) });
}
const work = unresolved.flatMap((finding) => {
  const occurrences = (occurrencesByFingerprint.get(finding.fingerprint) || []).filter((occurrence) =>
    reports.some((report) => report.backfill === true && report.report_date === occurrence.report_date));
  return finding.ticket_id && occurrences.length
    ? occurrences.sort((a, b) => String(a.report_date).localeCompare(String(b.report_date)))
      .map((occurrence) => ({ finding: { ...finding, last_occurrence_id: occurrence.occurrence_id }, occurrence }))
    : [{ finding, occurrence: null }];
});
for (const { finding, occurrence: selectedOccurrence, sourceOverride } of work) {
 try {
  const groupOccurrences = occurrencesByFingerprint.get(finding.fingerprint) || [];
  const backfillOccurrences = groupOccurrences.filter((occurrence) => reports.some((report) =>
    report.backfill === true && report.report_date === occurrence.report_date));
  const metadataOccurrence = selectedOccurrence || backfillOccurrences.sort((a, b) => String(b.report_date).localeCompare(String(a.report_date)))[0] ||
    await one('occurrences', 'occurrence_id', finding.last_occurrence_id);
  const metadataLines = metadataOccurrence ? JSON.parse(metadataOccurrence.evidence || '[]') : [];
  const metadataLine = Array.isArray(metadataLines) ? metadataLines.find((v) =>
    typeof v === 'string' && v.startsWith('[reconciliation-source] ')) : null;
  const sourceMeta = metadataLine ? JSON.parse(metadataLine.slice('[reconciliation-source] '.length)) : {};
  if (sourceMeta.existing_fingerprint) {
    const targets = (await rows('findings')).filter((row) => row.fingerprint === sourceMeta.existing_fingerprint);
    if (targets.length !== 1 || targets[0].fingerprint !== finding.fingerprint ||
        !validRecurrenceReference(finding, targets[0])) {
      await savePending(finding, { reason: 'unverified or ambiguous fingerprint reference',
        reference: sourceMeta.existing_fingerprint });
      continue;
    }
  }
  if (sourceMeta.existing_ticket_key && sourceMeta.existing_ticket_key !== finding.ticket_key) {
    await savePending(finding, { reason: 'unverified ticket reference',
      ticket_key: sourceMeta.existing_ticket_key });
    continue;
  }
  const source = projects[finding.project_id]?.ticket_provider;
  const linked = source?.type === 'plane' && source.state === 'linked' &&
    source.workspace === '33god' && source.board_id;
  const boardId = finding.board_id || (linked ? source.board_id : infra.board_id);
  const boardKey = finding.ticket_key?.split('-')[0] || (linked ? source.identifier : infra.identifier || 'INFR');
  const info = await boardInfo(boardId);
  let marker = `[dev-journal:${finding.fingerprint}]`;
  const matches = info.issues.filter((issue) => String(issue.description_html || '').includes(marker) ||
    (finding.ticket_id && issue.id === finding.ticket_id && finding.ticket_key &&
      (issue.identifier || `${boardKey}-${issue.sequence_id}`) === finding.ticket_key));
  if (finding.ticket_id && !matches.length) {
    await savePending(finding, { reason: 'stored ticket identity not found', ticket_key: finding.ticket_key || null });
    continue;
  }
  const candidates = [];
  for (const issue of matches) {
    const comments = await pages(`https://plane.delo.sh/api/v1/workspaces/33god/projects/${boardId}/issues/${issue.id}/comments/`);
    candidates.push({ issue, comments, key: issue.identifier || `${boardKey}-${issue.sequence_id}`,
      match: String(issue.description_html || '').includes(marker) ? 'marker' : 'validated-reference',
      state: info.states.find((state) => state.id === issue.state) });
  }
  const boardLabels = await pages(`https://plane.delo.sh/api/v1/workspaces/33god/projects/${boardId}/labels/`);
  if (!finding.ticket_id && candidates.length) await assertReservedMarker(candidates, boardId, finding.fingerprint, null);
  let decision = reconciliationDecision(finding, candidates, boardLabels, finding);
  let episode = null;
  if (decision.reason === 'terminal ticket requires owner reconciliation' && candidates.length === 1 &&
      candidates[0].issue.id === finding.ticket_id && candidates[0].key === finding.ticket_key) {
    const priorObservations = [];
    for (const old of occurrencesByFingerprint.get(finding.fingerprint) || []) {
      if (old.occurrence_id === metadataOccurrence?.occurrence_id) continue;
      const lines = JSON.parse(old.evidence || '[]');
      for (const line of lines) if (typeof line === 'string' && line.startsWith('[reconciliation-source] ')) {
        const meta = JSON.parse(line.slice('[reconciliation-source] '.length));
        priorObservations.push(...(meta.source_observations || []).map(sourceObservation).filter(Boolean));
      }
    }
    const episodeFinding = { ...finding, evidence: metadataLines.filter((line) => typeof line === 'string' && !line.startsWith('[reconciliation-')) };
    const split = !sourceOverride && splitObservations(episodeFinding, sourceMeta.source_observations);
    if (split) {
      for (const source of split) work.push({ finding: { ...finding }, occurrence: metadataOccurrence, sourceOverride: source });
      continue;
    }
    const sourceReports = reports.filter((report) => report.backfill === true &&
      report.report_date === metadataOccurrence?.report_date && report.source_event_id &&
      report.source_event_id === metadataOccurrence?.source_event_id);
    const upperBound = sourceReports.length === 1 ? snapshotUpperBound(sourceReports[0]) : null;
    episode = laterEpisode(episodeFinding, candidates[0], sourceOverride ? [sourceOverride] : sourceMeta.source_observations || [], priorObservations, upperBound);
    if (episode) {
      marker = `[dev-journal:${episode.fingerprint}]`;
      const episodeCandidates = [];
      for (const item of info.issues.filter((item) => String(item.description_html || '').includes(marker))) {
        const comments = await pages(`https://plane.delo.sh/api/v1/workspaces/33god/projects/${boardId}/issues/${item.id}/comments/`);
        episodeCandidates.push({ issue: item, comments, key: item.identifier || `${boardKey}-${item.sequence_id}`,
          match: 'marker', state: info.states.find((state) => state.id === item.state) });
      }
      const storedEpisode = await one('findings', 'fingerprint', episode.fingerprint);
      if (storedEpisode && !episodeCandidates.some((item) => item.issue.id === storedEpisode.ticket_id && item.key === storedEpisode.ticket_key)) {
        throw new Error('Stored episode ticket identity not found; owner review required');
      }
      if (episodeCandidates.length && !storedEpisode?.ticket_id) {
        await assertReservedMarker(episodeCandidates, boardId, episode.fingerprint, episode);
      }
      decision = reconciliationDecision(finding, episodeCandidates, boardLabels, storedEpisode);
    }
  }
  if (decision.action === 'unresolved' || decision.action === 'hold') {
    await savePending(finding, { action: decision.action, reason: decision.reason,
      ticket_key: decision.key || null, ticket_url: decision.ticket_url || null,
      evidence: decision.evidence || [], claimed_original_tickets: decision.claimed_original_tickets || null,
      existing_claimed_tickets: existingClaimedTickets(decision, info.issues, boardKey),
      original_tickets: null, disposition_references: dispositionReferences(decision, info.issues, boardKey, boardId) });
    continue;
  }
  let issue = decision.issue;
  if (!issue) {
    const backlog = info.states.find((state) => state.name === 'Backlog') ||
      info.states.find((state) => state.group === 'backlog');
    if (!backlog) throw new Error(`No Backlog state on board ${boardId}`);
    const occurrence = await one('occurrences', 'occurrence_id', finding.last_occurrence_id);
    const evidence = occurrence ? JSON.parse(occurrence.evidence || '[]').filter((line) =>
      typeof line === 'string' && !line.startsWith('[reconciliation-')) : [];
    const description = `<p>${escapeHtml(finding.summary)}</p>` +
      `<p>Unresolved in the verified Dev Journal archive. First seen ${finding.first_seen}; last seen ${finding.last_seen}. Source project: ${escapeHtml(finding.project_id)}.</p>` +
      `<ul>${evidence.map((line) => `<li>${escapeHtml(line)}</li>`).join('')}</ul>` +
      `<p>${escapeHtml(marker)}</p>` + (episode ? `<p>Earlier episode: ${escapeHtml(episode.earlier_key)}; prior delivery is not established by its terminal state.</p>` : '');
    const labels = await pages(`https://plane.delo.sh/api/v1/workspaces/33god/projects/${boardId}/labels/`);
    const agentLabels = labels.filter((label) => String(label.name).toLowerCase() === 'agent-filed');
    if (agentLabels.length !== 1) throw new Error('Expected exactly one agent-filed label');
    const reservation = createReservation(boardId, episode?.fingerprint || finding.fingerprint, episode);
    if (episode && await helpers.journalGetCreateReservation(episode.fingerprint)) {
      throw new Error('Legacy episode reservation requires owner review');
    }
    if (!await helpers.journalReserveEpisode(reservation.key, reservation.evidence)) {
      throw new Error('Ticket create reserved; awaiting unique ticket marker or owner review');
    }
    issue = await plane('POST', `https://plane.delo.sh/api/v1/workspaces/33god/projects/${boardId}/issues/`, {
      name: finding.summary, state: backlog.id, labels: [agentLabels[0].id],
      priority: finding.severity === 'critical' ? 'urgent' : finding.severity,
      description_html: description,
    });
    info.issues.push(issue);
    created++;
  } else attached++;
  const ticketKey = issue.identifier || `${boardKey}-${issue.sequence_id}`;
  if (episode) {
    const episodeId = `${metadataOccurrence.report_date}:${episode.fingerprint}`;
    await upsert('occurrences', 'occurrence_id', episodeId, { ...metadataOccurrence,
      occurrence_id: episodeId, fingerprint: episode.fingerprint, ticket_key: ticketKey });
    await upsert('findings', 'fingerprint', episode.fingerprint, { ...finding,
      fingerprint: episode.fingerprint, board_id: boardId, ticket_id: issue.id, ticket_key: ticketKey,
      last_occurrence_id: episodeId, active: true });
    continue;
  }
  await upsert('findings', 'fingerprint', finding.fingerprint, {
    fingerprint: finding.fingerprint, board_id: boardId, ticket_id: issue.id,
    ticket_key: ticketKey, active: true,
  });
  for (const occurrence of occurrencesByFingerprint.get(finding.fingerprint) || []) {
    if (occurrence.ticket_key !== ticketKey) await upsert('occurrences', 'occurrence_id',
      occurrence.occurrence_id, { occurrence_id: occurrence.occurrence_id, ticket_key: ticketKey });
  }
 } catch (error) {
   await savePending(finding, { reason: String(error.message || error).slice(0, 260),
     ticket_key: finding.ticket_key || null });
 }
}
return [{ json: { created, attached, unresolved: unresolved.length, pending } }];
