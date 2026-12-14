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
  const text = `${issue.failure_mode || ''} ${issue.summary || ''}`.toLowerCase();
  return {
    completion: /\b(?:completion|completed|success(?:ful)?)\b/.test(text),
    claim: /\b(?:claim(?:s|ed)?|assert(?:s|ed)?|report(?:s|ed)?)\b/.test(text) && /\bdeliver(?:y|ed)\b/.test(text),
    archive: /\b(?:archive|archived|published|staged)\b/.test(text),
    validity: /\b(?:invalid|valid|missing|without|absent)\b/.test(text),
    transport: /\b(?:transport|smtp|resend|recipient|inbox|email|mail)\b/.test(text),
  };
}
function validRecurrenceReference(issue, known) {
  if (!known || !issue.project_id || !known.project_id || !issue.area || !known.area ||
      canonicalProject(issue.project_id) !== canonicalProject(known.project_id) ||
      canonicalArea(issue.area) !== canonicalArea(known.area)) return false;
  const a = referenceFacets(issue), b = referenceFacets(known);
  if (a.transport !== b.transport || a.completion !== b.completion) return false;
  const shared = [...issueTokens(issue)].filter((token) => issueTokens(known).has(token));
  // Generic terms alone are not evidence of a shared root cause.
  const generic = new Set(['delivery', 'delivered', 'degraded', 'published', 'archive', 'archived',
    'reports', 'completion', 'claims', 'claim', 'valid', 'false', 'success']);
  const substantive = shared.filter((token) => !generic.has(token));
  if (a.completion && b.completion && a.claim && b.claim && a.archive && b.archive && a.validity && b.validity) {
    // Generic archive/claim facets alone cannot join separate root problems.
    // An explicit differing cause is not reconciled merely because the
    // consequence is described identically.
    const mode = slug(issue.failure_mode);
    if (!mode || mode !== slug(known.failure_mode)) return false;
    const cause = (row) => {
      const text = `${row.failure_mode || ''} ${row.summary || ''}`.toLowerCase();
      const match = text.match(/\b(?:because|due to|caused by|resulting from|root cause(?: is|:)?)\s+([^.;]+)/) ||
        text.match(/\bwith\s+([^.;]*\b(?:failure|failed|mismatch|error)\b[^.;]*)/);
      return match ? slug(match[1]) : '';
    };
    const specificCause = (row) => {
      const text = `${row.failure_mode || ''} ${row.summary || ''}`.toLowerCase();
      return ['checksum', 'timezone', 'permission', 'schema', 'signature', 'truncation']
        .filter((word) => new RegExp(`\\b${word}\\b`).test(text)).join(':');
    };
    const leftCause = cause(issue), rightCause = cause(known);
    const leftSpecific = specificCause(issue), rightSpecific = specificCause(known);
    return leftSpecific === rightSpecific &&
      ((!leftCause && !rightCause) || Boolean(leftCause && leftCause === rightCause));
  }
  return substantive.length >= 2;
}
function strictTimestamp(value) {
  if (typeof value !== 'string') return null;
  const m = value.match(/^(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.\d+)?(Z|[+-]\d\d:\d\d)$/);
  if (!m) return null;
  const [, y, mo, d, h, mi, s, zone] = m;
  const date = new Date(Date.UTC(Number(y), Number(mo) - 1, Number(d)));
  if (zone === '-00:00' || Number(mo) < 1 || Number(mo) > 12 || Number(d) < 1 ||
      date.getUTCFullYear() !== Number(y) || date.getUTCMonth() + 1 !== Number(mo) ||
      date.getUTCDate() !== Number(d) || Number(h) > 23 || Number(mi) > 59 || Number(s) > 59 ||
      (zone !== 'Z' && (Number(zone.slice(1, 3)) > 23 || Number(zone.slice(4, 6)) > 59))) return null;
  const time = Date.parse(value);
  return Number.isFinite(time) ? time : null;
}
function snapshotUpperBound(report) {
  if (!report?.payload) return null;
  let content;
  try { content = JSON.parse(report.payload); } catch { return null; }
  const generated = strictTimestamp(content?.report?.generated_at);
  if (generated === null || generated > Date.now()) return null;
  return generated;
}
// A new observation must carry source-owned identity and time, never report time or model timing.
function sourceObservation(candidate) {
  if (!/^collector:[^:]+:(?:status|caveat:\d+)$/.test(String(candidate?.id || ''))) return null;
  const text = String(candidate?.text || '');
  if (!text || /[;!?"'“”‘’`\n]|\b(?:historical|history|previous|previously|earlier|prior|quoted|example|archive|archived|report generated|coverage|resolved|fixed|not|no|never)\b/i.test(text)) return null;
  const match = text.match(/^([a-z][a-z0-9 -]{2,160}\b(?:failed|failure|failing|error|broken|unhealthy|unavailable))\s+(?:event|execution|incident)[ _-]?id\s*[:=]\s*([a-zA-Z0-9][a-zA-Z0-9_.-]{2,100})\s+occurred at\s+(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d))\.?$/i);
  if (!match || strictTimestamp(match[3]) === null || /\b(?:and|or|but|while|whereas|then|after|before)\b/i.test(match[1])) return null;
  return { id: match[2], timestamp: new Date(match[3]).toISOString(), text, failure: match[1] };
}
// Split one collector batch only when every selected source is a distinct,
// explicitly attributed observation. Conflicting identities must never race.
function splitObservations(finding, observations) {
  if (!Array.isArray(observations) || observations.length < 2) return null;
  const parsed = observations.map(sourceObservation);
  if (parsed.some((item) => !item || !(finding.evidence || []).includes(item.text) ||
      slug(item.failure) !== slug(finding.failure_mode))) return null;
  const byId = new Map();
  for (let i = 0; i < parsed.length; i++) {
    const item = parsed[i], previous = byId.get(item.id);
    if (previous && (previous.parsed.timestamp !== item.timestamp || previous.parsed.text !== item.text)) return null;
    if (!previous) byId.set(item.id, { parsed: item, source: observations[i] });
  }
  return [...byId.values()].map(({ source }) => source);
}
function laterEpisode(finding, candidate, observations, priorObservations, upperBound) {
  if (finding.status !== 'open' || !candidate?.issue || !Array.isArray(observations) ||
      !Number.isFinite(upperBound) || upperBound > Date.now()) return null;
  const boundary = candidate.state?.group === 'completed' ? candidate.issue.completed_at :
    candidate.state?.group === 'cancelled' ? candidate.issue.cancelled_at : null;
  const boundaryTime = strictTimestamp(boundary);
  if (boundaryTime === null) return null;
  const parsed = observations.map(sourceObservation).filter(Boolean).filter((item) =>
    (finding.evidence || []).includes(item.text) && slug(item.failure) === slug(finding.failure_mode) &&
    Date.parse(item.timestamp) > boundaryTime && Date.parse(item.timestamp) <= upperBound && Date.parse(item.timestamp) <= Date.now());
  if (parsed.length !== 1 || priorObservations.some((item) => item.id === parsed[0].id &&
    item.timestamp !== parsed[0].timestamp)) return null;
  const fingerprint = `${finding.fingerprint}:episode:${encodeURIComponent(parsed[0].id)}:${parsed[0].timestamp}`;
  if (fingerprint.length > 220) return null;
  return { fingerprint, earlier_key: candidate.key, observation: parsed[0] };
}
function createReservation(boardId, fingerprint, episode) {
  const key = `${episode ? 'episode' : 'initial'}:${boardId}:${fingerprint}`;
  return { key, evidence: JSON.stringify({ board_id: boardId, fingerprint,
    marker: `[dev-journal:${fingerprint}]`, observation: episode?.observation || null }) };
}
async function assertReservedMarker(candidates, boardId, fingerprint, episode) {
  if (!candidates.length) return;
  const { key, evidence } = createReservation(boardId, fingerprint, episode);
  const reservation = await helpers.journalGetCreateReservation(key);
  const candidate = candidates[0];
  if (candidates.length !== 1 || !candidate.issue?.id || !candidate.key || candidate.match !== 'marker' ||
      (candidate.issue.project && candidate.issue.project !== boardId) ||
      !String(candidate.issue.description_html || '').includes(`[dev-journal:${fingerprint}]`) ||
      !reservation || reservation.fingerprint !== key || reservation.evidence !== evidence) {
    throw new Error('Ticket marker has no matching unique create reservation; owner review required');
  }
}
function existingClaimedTickets(decision, issues, boardKey) {
  // A ticket key in a disposition is a claim, not proof of an original or delivery.
  // Record the separately corroborated native identity without promoting the claim.
  return (decision.claimed_original_tickets || []).flatMap((key) => {
    const matches = issues.filter((issue) => (issue.identifier || `${boardKey}-${issue.sequence_id}`) === key);
    return matches.length === 1 && matches[0].id ? [{ key, issue_id: matches[0].id }] : [];
  });
}
function dispositionEvidence(comment) {
  const text = String(comment.comment_html || '').replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim();
  const actor = comment.actor_id || comment.actor || comment.created_by || null;
  // A PM stamp classifies the statement; neither it nor the native actor id
  // confers write authority or proves delivery.
  const match = text.match(/^\[pm\]\s*((?:cancelled|canceled)\s+as\s+(?:superseded\s+by|a\s+duplicate\s+tracker\s+of)\s+((?:[A-Z][A-Z0-9]+-\d+)(?:\s*(?:,|and)\s*[A-Z][A-Z0-9]+-\d+)*))(?=[:;.]|\s*$)/i);
  const refs = match ? [...new Set(match[2].match(/\b[A-Z][A-Z0-9]+-\d+\b/g) || [])] : [];
  return { id: comment.id || null, created_at: comment.created_at || null,
    actor_id: typeof actor === 'string' ? actor : null, actor_kind: comment.actor_kind || null,
    classification: match ? 'asserted_pm_disposition' : null, disposition_clause: match ? match[1] : null,
    original_references: refs,
    links: [...new Set(String(comment.comment_html || '').match(/https?:\/\/[^\s<>"']+/g) || [])],
    referenced_tickets: [...new Set(String(comment.comment_html || '').match(/\b[A-Z][A-Z0-9]+-\d+\b/g) || [])] };
}
function dispositionReferences(decision, issues, boardKey, boardId) {
  const dispositions = (decision.evidence || []).filter((e) => e.classification === 'asserted_pm_disposition');
  const clauses = dispositions.filter((e) => e.id && e.actor_id && e.original_references?.length);
  const sets = [...new Set(clauses.map((e) => [...e.original_references].sort().join('|')))];
  if (clauses.length !== dispositions.length || sets.length > 1) return null;
  if (sets.length === 1) {
    const claimed = clauses[0].original_references;
    if (!claimed.every((ref) => ref.startsWith(`${boardKey}-`) && ref !== decision.key &&
        issues.filter((issue) => (issue.identifier || `${boardKey}-${issue.sequence_id}`) === ref && issue.id &&
          (!issue.project || issue.project === boardId)).length === 1 &&
        issues.filter((issue) => (issue.identifier || `${boardKey}-${issue.sequence_id}`) === ref).length === 1)) return null;
    return claimed;
  }
  return null;
}
// The caller supplies only resolved board labels and candidates joined by a
// complete marker or independently validated exact key. Text is not authority.
function reconciliationDecision(finding, candidates, boardLabels, stored = null) {
  // A marker is a lookup hint, never authority to replace a durable ticket join.
  if (!Array.isArray(candidates)) return { action: 'unresolved', reason: 'candidate lookup unavailable' };
  if (stored && (stored.ticket_id || stored.ticket_key)) {
    if (!stored.ticket_id || !stored.ticket_key || candidates.length !== 1 ||
        candidates[0].issue?.id !== stored.ticket_id || candidates[0].key !== stored.ticket_key) {
      return { action: 'unresolved', reason: 'stored ticket identity conflicts or is missing' };
    }
  }
  if (!Array.isArray(boardLabels) || !boardLabels.some((label) => label?.name === 'lifecycle:human')) {
    return { action: 'unresolved', reason: 'board lifecycle labels unavailable' };
  }
  if (candidates.length > 1) return { action: 'unresolved', reason: 'ambiguous ticket identity' };
  if (!candidates.length) return finding.status === 'resolved'
    ? { action: 'unresolved', reason: 'resolution claim needs owner review' } : { action: 'create' };
  const { issue, state, comments, key, match } = candidates[0];
  if (!issue || !key || !['marker', 'validated-reference'].includes(match) ||
      !Array.isArray(issue.labels) || !Array.isArray(comments) || !state?.group) {
    return { action: 'unresolved', reason: 'incomplete ticket identity, state, labels or comments' };
  }
  const knownLabels = new Map(boardLabels.map((label) => [label.id, label.name]));
  const labelNames = issue.labels.map((label) => {
    const id = typeof label === 'string' ? label : label?.id;
    return knownLabels.get(id);
  });
  if (labelNames.some((name) => !name)) return { action: 'unresolved', issue, key, reason: 'unresolved issue label' };
  const text = [issue.description_html || '', ...comments.map((c) => c.comment_html || '')].join(' ');
  const evidence = comments.map((c) => {
    const item = dispositionEvidence(c);
    item.referenced_tickets = item.referenced_tickets.filter((ref) => ref !== key);
    return item;
  });
  const claimed_original_tickets = [...new Set(evidence.flatMap((item) => item.referenced_tickets))];
  const audit = { ticket_url: `https://plane.delo.sh/33god/browse/${key}/`, evidence,
    original_tickets: null, claimed_original_tickets: claimed_original_tickets.length ? claimed_original_tickets : null };
  if (labelNames.includes('lifecycle:human') ||
      /\b(?:human[ -]held|do not (?:modify|change|close|comment)|on hold|owner hold|hold for (?:human|owner))\b/i.test(text)) {
    return { action: 'hold', issue, key, reason: 'held for human', ...audit };
  }
  if (['completed', 'cancelled'].includes(state.group)) {
    return { action: 'unresolved', issue, key, reason: 'terminal ticket requires owner reconciliation', ...audit };
  }
  // Explicit disposition claims require an owner join; incidental words such
  // as "repair logs" are not a claim that the issue is resolved.
  if (comments.some((comment) => /\b(?:owner|pm|maintainer)\b[^.!?]{0,120}\b(?:fixed|resolved|unresolved|fail(?:s|ed|ing)?|continues?|broken|not\s+fixed)\b|\b(?:this|it|the issue)\s+(?:is|was|remains)\s+(?:fixed|resolved|unresolved|still\s+(?:open|broken|failing))\b/i.test(String(comment.comment_html || '').replace(/<[^>]*>/g, ' ')))) {
    return { action: 'unresolved', issue, key, reason: 'disposition evidence requires owner review', ...audit };
  }
  if (finding.status === 'resolved') return { action: 'unresolved', issue, key,
    reason: 'resolution claim requires owner review', evidence, original_tickets: null };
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
