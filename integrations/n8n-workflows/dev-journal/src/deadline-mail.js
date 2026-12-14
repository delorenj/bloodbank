const date = nyDate(new Date(Date.now() - 24 * 60 * 60 * 1000));
const dateReports = (await rows('reports')).filter((row) => row.report_date === date && row.generation_id !== 'missing');
const candidates = dateReports.filter((row) => !row.backfill);
candidates.sort((a, b) => String(b.received_at).localeCompare(String(a.received_at)));
let report = candidates[0];
if (!report) {
  const reportKey = `${date}:missing`;
  report = await one('reports', 'report_key', reportKey);
  if (!report) report = await upsert('reports', 'report_key', reportKey, {
    report_key: reportKey, source_event_id: `missing:${date}`, report_date: date,
    run_id: '', generation_id: 'missing', content_sha256: '', payload: '{}',
    backfill: false, status: 'missing', note_id: '', email_id: '', email_hash: '',
    email_sent_at: '', processing_lease_until: '', next_attempt_at: '', attempts: 0,
    errors: '["No eligible live Dev Journal generation was available by 07:00."]',
    processed_at: '', received_at: isoNow(),
  });
}
const pendingMailItem = await pendingMail(report);
if (pendingMailItem) return pendingMailItem;
if (report.pending_email || report.email_id) return [];
const missing = report.generation_id === 'missing';
const content = missing ? { markdown: `# Dev Journal unavailable — ${date}\n\n${dateReports.length ? 'A verified snapshot is stored, but no eligible live generation was available by 07:00 America/New_York.' : 'No verified published Dev Journal was available by 07:00 America/New_York.'}`,
  report: {} } : JSON.parse(report.payload);
const occurrences = (await rows('occurrences')).filter((row) => row.report_date === date);
const pending = JSON.parse(report.errors || '[]');
const incidentLines = occurrences.map((row) =>
  `- ${row.status.toUpperCase()} ${row.summary}${row.ticket_key ? ` — https://plane.delo.sh/33god/browse/${row.ticket_key}/` : ' — ticket pending'}`);
const suffix = missing ? [
  '## Dev Journal pipeline — 07:00 processing status',
  dateReports.length ? 'A verified snapshot is stored as backfill; it is not eligible for live mail. Issue extraction for a live generation has not been attempted; the issue count is unknown.' :
    'A verified snapshot has not reached the journal reader. Issue extraction has not been attempted; the issue count is unknown.',
  'Publication and ingress reconciliation are separate from extraction and mail delivery.',
  'A separately eligible verified live generation can be processed. This notice does not retry snapshot publication.',
  '### Pending or failed steps',
  ...pending.map((error) => `- ${error}`),
].join('\n') : ['## Dev Journal pipeline — 07:00 processing status',
  `Processing is ${report.status}; ${occurrences.length} issue(s) have been recorded so far.`,
  ...incidentLines,
  '### Pending or failed steps',
  ...(pending.length ? pending.map((error) => `- ${error}`) : ['- Issue extraction or delivery has not finished.']),
  '- Incomplete extraction may be retried separately from mail delivery.'].join('\n');
const text = `${content.markdown.trimEnd()}\n\n${suffix}\n`;
let noteId = report.note_id || '';
try {
  const note = unwrap(await helpers.httpRequest({ method: 'PUT', json: true,
    url: `http://127.0.0.1:8775/v1/projects/infra/notes/daily/${date}`,
    headers: { 'Content-Type': 'application/json' },
    body: { title: `Dev Journal — ${date}`, content: text }, timeout: 30000 }));
  noteId = note.note_id || noteId;
} catch (error) { pending.push(`Infra OpenNotebook pending: ${String(error.message || error).slice(0, 200)}`); }
await upsert('reports', 'report_key', report.report_key, { report_key: report.report_key,
  note_id: noteId, errors: JSON.stringify(pending) });
return stageMail(report, 'partial',
  `Dev Journal — ${date} (${missing ? 'report missing' : 'processing pending'})`, text);
