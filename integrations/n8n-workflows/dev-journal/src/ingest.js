const recoveryPrefix = 'ddr-recovery-v1-';
// Match the producer's recovery_guard.py: a marker begins a line, optionally
// preceded by spaces, tabs or blockquote characters; escaped mentions are safe.
// Python's Unicode \s differs from JavaScript's (notably U+0085 and U+FEFF).
const recoveryMarker = /(?:^|\n)[ \t>]*<!--[\x09-\x0d\x1c-\x20\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]*ddr-recovery-v1-/;
const isRecoveryText = (value) => typeof value === 'string' && recoveryMarker.test(value);
const candidates = [];
for (const item of $input.all()) {
  const raw = item.json || {};
  const backfill = raw.backfill === true;
  const data = backfill ? raw : raw.data;
  if (!backfill && (raw.type !== 'bloodbank.reporting.report.completed' ||
      raw.producer !== 'delonet-daily-report')) continue;
  const content = data?.content;
  const date = data?.report_date;
  const eventId = backfill ? data.source_event_id : raw.id;
  const runId = data?.run_id;
  if (!/^\d{4}-\d{2}-\d{2}$/.test(date || '') || !eventId || !runId ||
      !content || typeof content.markdown !== 'string' || !Array.isArray(content.collector_facts) ||
      !content.report || content.report.report_date !== date || content.report.run_id !== runId ||
      !/^[a-f0-9]{64}$/.test(content.content_sha256 || '') ||
      !content.generation_id || content.generation_id === 'missing' || (backfill && data.content_sha256 !== content.content_sha256)) {
    throw new Error(`Invalid portable Dev Journal snapshot for ${date || 'unknown date'}`);
  }
  if ((typeof runId === 'string' && runId.startsWith(recoveryPrefix)) ||
      isRecoveryText(content.markdown) ||
      (Array.isArray(content.report.sections) && content.report.sections.some((section) =>
        isRecoveryText(section?.body)))) {
    throw new Error('Private recovery report is not eligible for Dev Journal import');
  }
  candidates.push({ backfill, content, date, eventId, runId });
}
const out = [];
for (const { backfill, content, date, eventId, runId } of candidates) {
  const reportKey = `${date}:${content.generation_id}`;
  const existing = await one('reports', 'report_key', reportKey);
  if (existing && (existing.content_sha256 !== content.content_sha256 ||
      existing.source_event_id !== eventId || existing.run_id !== runId)) {
    throw new Error(`Immutable report generation changed: ${reportKey}`);
  }
  if (existing && !backfill && existing.backfill &&
      date === nyDate(new Date(Date.now() - 24 * 60 * 60 * 1000))) {
    await helpers.journalPromoteBackfill(reportKey, eventId, runId, content.content_sha256);
  }
  if (!existing) await upsert('reports', 'report_key', reportKey, {
    report_key: reportKey,
    source_event_id: eventId,
    report_date: date,
    run_id: runId,
    generation_id: content.generation_id,
    content_sha256: content.content_sha256,
    payload: JSON.stringify(content),
    backfill,
    status: 'pending',
    note_id: '', email_id: '', email_hash: '', email_sent_at: '',
    processing_lease_until: '', next_attempt_at: '', attempts: 0,
    errors: '[]', processed_at: '', received_at: isoNow(),
  });
  out.push({ json: { report_key: reportKey, already_received: Boolean(existing), receipt: {
    source_event_id: eventId, report_date: date, run_id: runId,
    generation_id: content.generation_id, content_sha256: content.content_sha256,
    received_at: isoNow(),
  } } });
}
return out;
