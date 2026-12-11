// Shared by the custom Dev Journal node operations at build time.
async function rows(kind) { return helpers.journalRows(kind); }
async function one(kind, key, value) { return helpers.journalOne(kind, key, value); }
async function upsert(kind, key, value, data) {
  return helpers.journalUpsert(kind, key, value, data);
}
function slug(value) {
  return String(value || '').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');
}
function canonicalProject(value) {
  const name = slug(value);
  if (['infrastructure', 'delonet', 'delonet-infra', 'delonet-daily-report',
    'daily-report', 'reportctl', 'dev-journal'].includes(name)) return 'infra';
  if (['33god-pm-bak', '33god-pm-backup'].includes(name)) return '33god-pm';
  if (name === 'delodocs') return 'delodocs-pm';
  return name || 'infra';
}
function canonicalArea(value) {
  const name = slug(value);
  if (/^(report-delivery|daily-report-delivery|daily-reports|journal-delivery)$/.test(name))
    return 'report-delivery';
  if (/^(cron|cron-job|cron-jobs|cron-job-configuration|cron-scheduler)$/.test(name))
    return 'cron-jobs';
  if (/^(gateway|gateway-units|gateway-health|hermes-gateway-units)$/.test(name))
    return 'gateway-units';
  return name || 'unknown';
}
// These rules name repeatedly observed root problems, never the changing count,
// date, source-project guess, or phrasing used by an individual report.
function semanticCategory(issue) {
  const area = canonicalArea(issue.area);
  const description = `${issue.failure_mode || ''} ${issue.summary || ''}`.toLowerCase();
  const duplicateCron = /(?:33god-pm\.bak|shared cron dir|cron director(?:y|ies).*shar|duplicate.*(?:cron|job registration)|(?:cron|job).*duplicat|registered twice)/i.test(description);
  const missingSkills = /(?:delodocs-triage-second-pass|obsidian|llm-wiki)/i.test(description) &&
    /(?:missing|absent|not installed|uninstalled|lacks|required skills)/i.test(description);
  const gatewayDown = /\bgateway(?:s| units| services)?\b/i.test(description) &&
    /(?:not running|not active|inactive|unknown to systemd|down|unavailable|missing systemd|service not found)/i.test(description);
  const reportSubject = area === 'report-delivery' ||
    /(?:report delivery|(?:daily|nightly|published|verified|staged) reports?|report archive|archived report|delivered streak)/i.test(description);
  const reportFailure = /(?:missing|invalid|no valid|without (?:a )?valid (?:archived |published |staged |daily )?report|degraded|no published|no staged|skipped|delivery gap)/i.test(description);
  if (area === 'report-delivery' && reportFailure) return 'infra:report-delivery:missing-or-invalid-report';
  if (duplicateCron && missingSkills) return '';
  if (gatewayDown && (missingSkills || duplicateCron) && area !== 'gateway-units') return '';
  if (area === 'gateway-units' && gatewayDown) return 'infra:hermes-gateway:units-not-running';
  if (missingSkills) return 'delodocs-pm:cron-jobs:required-skills-missing';
  if (duplicateCron) return 'infra:cron-jobs:duplicate-profile-registration';
  if (gatewayDown) return 'infra:hermes-gateway:units-not-running';
  if (reportSubject && reportFailure) return 'infra:report-delivery:missing-or-invalid-report';
  return '';
}
function semanticFingerprint(issue) {
  const category = semanticCategory(issue);
  if (category) return category;
  const key = [canonicalProject(issue.project_id), canonicalArea(issue.area),
    slug(issue.failure_mode || issue.summary || 'requires-triage')].join(':');
  return key.length <= 220 ? key : `${key.slice(0, 195)}:${digest(key)}`;
}
function issueTokens(issue) {
  const words = slug(`${issue.failure_mode || ''} ${issue.summary || ''}`).split('-');
  const ignored = new Set(['with', 'from', 'that', 'this', 'were', 'have', 'been', 'report',
    'issue', 'daily', 'cron', 'jobs', 'status', 'error', 'missing', 'invalid']);
  return new Set(words.filter((word) => word.length >= 4 && !ignored.has(word) && !/^\d+$/.test(word)));
}
function referenceFacets(issue) {
  const text = `${issue.failure_mode || ''} ${issue.summary || ''} ${(issue.evidence || []).join?.(' ') || ''}`.toLowerCase();
  return {
    completion: /\b(?:completion|completed|success|successful)\b/.test(text),
    archive: /\b(?:archive|archived|validity)\b/.test(text),
    transport: /\b(?:transport|smtp|resend|recipient|inbox)\b/.test(text),
  };
}
function validRecurrenceReference(issue, known) {
  if (!known) return false;
  const category = semanticCategory(issue), prior = semanticCategory(known);
  if ((category || prior) && (!category || category !== prior)) return false;
  const a = referenceFacets(issue), b = referenceFacets(known);
  if ((a.transport || b.transport) && a.transport !== b.transport) return false;
  if ((a.completion || b.completion) && a.completion !== b.completion) return false;
  const tokens = issueTokens(issue), earlier = issueTokens(known);
  const shared = [...tokens].filter((token) => earlier.has(token)).length;
  const sameProject = canonicalProject(issue.project_id) === canonicalProject(known.project_id);
  const sameArea = canonicalArea(issue.area) === canonicalArea(known.area);
  if (category && category === prior) return sameProject && sameArea && shared >= 1;
  return (sameProject && sameArea && shared >= 1) ||
    ((sameProject || sameArea) && shared >= 2) || shared >= 3;
}
function reconciliationDecision(finding, candidates, reportDate) {
  if (candidates.length > 1) return { action: 'unresolved', reason: 'ambiguous ticket identity' };
  if (!candidates.length) return { action: 'create' };
  const { issue, state, comments, key } = candidates[0];
  const text = [issue.description_html || '', ...comments.map((c) => c.comment_html || '')].join(' ');
  if (/\b(?:human[ -]held|do not (?:modify|change|close|comment)|on hold|owner hold|hold for (?:human|owner))\b/i.test(text)) {
    return { action: 'hold', issue, key, reason: 'held for owner' };
  }
  const disposition = comments.filter((c) => /\b(?:stale|superseded|duplicate intake)\b/i.test(c.comment_html || '') &&
    /\b(?:cancel(?:led|ed)?|superseded|duplicate)\b/i.test(c.comment_html || '') &&
    String(c.created_at || '').slice(0, 10) > reportDate);
  if (disposition.length > 1) return { action: 'unresolved', issue, key, reason: 'conflicting or ambiguous dispositions' };
  if (disposition.length === 1 && ['completed', 'cancelled'].includes(state?.group)) return { action: 'stale', issue, key,
    evidence: disposition[0].comment_html, evidence_id: disposition[0].id || '',
    original_tickets: [...new Set(String(disposition[0].comment_html).match(/\b[A-Z][A-Z0-9]+-\d+\b/g) || [])].filter((value) => value !== key) };
  if (['completed', 'cancelled'].includes(state?.group)) {
    return { action: 'unresolved', issue, key, reason: 'terminal ticket without later disposition' };
  }
  if (finding.status === 'resolved') return { action: 'unresolved', issue, key, reason: 'owner completion contract requires review' };
  return { action: 'attach', issue, key };
}
function nyDate(date = new Date()) {
  return new Intl.DateTimeFormat('en-CA', { timeZone: 'America/New_York',
    year: 'numeric', month: '2-digit', day: '2-digit' }).format(date);
}
function isoNow() { return new Date().toISOString(); }
function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  })[c]);
}
function digest(value) {
  // Source signatures are change detectors, not cryptographic trust anchors.
  let h = 2166136261;
  for (const c of String(value)) { h ^= c.codePointAt(0); h = Math.imul(h, 16777619); }
  return (h >>> 0).toString(16).padStart(8, '0');
}
function unwrap(response) {
  if (typeof response === 'string') return JSON.parse(response);
  return response;
}
function mailIdentity(report, phase) {
  return `dev-journal-v2:${report.report_key}:${report.content_sha256 || ''}:${phase}`;
}
async function pendingMail(report) {
  const mail = await helpers.journalReserveMail(report.report_key, null);
  return mail ? [{ json: mail }] : null;
}
async function stageMail(report, phase, subject, text) {
  const identity = mailIdentity(report, phase);
  const mail = { report_key: report.report_key, report_date: report.report_date,
    email_hash: identity, email_phase: phase, mail_key: identity,
    email: { from: 'Dev Journal <dev-journal@delo.sh>', to: ['jaradd@gmail.com'],
      subject, text,
      html: `<pre style="font:14px/1.5 system-ui;white-space:pre-wrap">${escapeHtml(text)}</pre>` } };
  // Freeze both bytes and key before HTTP. A timeout may mean Resend accepted it.
  const reserved = await helpers.journalReserveMail(report.report_key, mail);
  return reserved ? [{ json: reserved }] : [];
}
