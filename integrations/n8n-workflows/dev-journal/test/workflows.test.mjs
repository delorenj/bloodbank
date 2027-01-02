import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { mkdtempSync, rmSync, existsSync } from 'node:fs';
import Module, { createRequire } from 'node:module';
import { tmpdir } from 'node:os';
import { DatabaseSync } from 'node:sqlite';
import { JournalStore } from '../../../n8n-nodes-bloodbank/src/nodes/DevJournal/JournalStore.ts';
import { test } from 'node:test';

const root = dirname(dirname(fileURLToPath(import.meta.url)));
const read = (file) => readFileSync(join(root, file), 'utf8');
const code = (name) => `${read('src/common.js')}\n${read(`src/${name}.js`)}`;
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
function store(names) {
  const data = new Map(names.map((name) => [`dev_journal_${name}`, []]));
  const calls = { http: [] };
  const reservations = new Map();
  const commentReservations = new Map();
  const helpers = {
    async journalGetCommentReservation(identity) {
      return commentReservations.has(identity) ? { identity, evidence: commentReservations.get(identity) } : null;
    },
    async journalReserveComment(identity, evidence) {
      if (commentReservations.has(identity)) {
        if (commentReservations.get(identity) !== evidence) throw new Error('Comment reservation identity conflict');
        return false;
      }
      commentReservations.set(identity, evidence);
      return true;
    },
    async journalGetCreateReservation(key) {
      return reservations.has(key) ? { fingerprint: key, evidence: reservations.get(key) } : null;
    },
    async journalReserveEpisode(key, evidence) {
      if (reservations.has(key)) {
        if (reservations.get(key) !== evidence) throw new Error('Episode reservation identity conflict');
        return false;
      }
      reservations.set(key, evidence);
      return true;
    },
    async journalRows(kind) {
      return data.get(`dev_journal_${kind}`) || [];
    },
    async journalOne(kind, key, value) {
      return data.get(`dev_journal_${kind}`)?.find((row) => row[key] === value) || null;
    },
    async journalUpsert(kind, key, value, update) {
      const rows = data.get(`dev_journal_${kind}`);
      if (!rows) throw new Error(`Unknown table ${kind}`);
      let row = rows.find((item) => item[key] === value);
      if (row) Object.assign(row, update);
      else { row = { ...update }; rows.push(row); }
      return row;
    },
    async journalClaimReport(snapshot, now) {
      const row = await helpers.journalOne('reports', 'report_key', snapshot.report_key);
      if (!row || JSON.stringify(row) !== JSON.stringify(snapshot)) return false;
      Object.assign(row, { status: 'processing', attempts: Number(row.attempts || 0) + 1,
        processing_lease_until: new Date(now + 4 * 60 * 1000).toISOString() });
      return true;
    },
    async journalReserveMail(key, mail) {
      const row = await helpers.journalOne('reports', 'report_key', key);
      if (row.pending_email) return JSON.parse(row.pending_email);
      if (!mail || (row.email_id && (mail.email_phase === 'partial' || row.email_phase === 'complete'))) return null;
      row.pending_email = JSON.stringify(mail);
      return mail;
    },
    async journalSettleMail(mail, id, reason) {
      const row = await helpers.journalOne('reports', 'report_key', mail.report_key);
      if (row.pending_email !== JSON.stringify(mail)) return false;
      if (id) Object.assign(row, { email_id: id, email_hash: mail.email_hash,
        email_phase: mail.email_phase, pending_email: '' });
      else Object.assign(row, { errors: JSON.stringify([reason]), next_attempt_at: new Date().toISOString() });
      return true;
    },
    async httpRequest(options) {
      calls.http.push(options);
      if (options.url.includes('/v1/registry')) return { projects: { infra: { ticket_provider: {
        type: 'plane', state: 'linked', workspace: '33god', board_id: 'infra-board', identifier: 'INFR',
      } } } };
      return { note_id: `note-${calls.http.length}` };
    },
  };
  return { data, calls, helpers };
}
async function execute(name, env, input, ctx = {}) {
  const fn = new AsyncFunction('helpers', '$input', 'ctx', code(name));
  return fn(env.helpers, { all: () => input.map((json) => ({ json })),
    first: () => ({ json: input[0] }) }, ctx);
}

test('gateway requests use the Candybar invocation or the execution id', () => {
  const wf = JSON.parse(read('processor.workflow.json'));
  const node = wf.nodes.find((item) => item.name === 'Extract and classify findings');
  assert.equal(node.parameters.sendHeaders, true);
  const header = node.parameters.headerParameters.parameters.find((item) => item.name === 'X-AutomaticAI-Session-Id');
  const evaluate = new Function('$', '$execution', `return (${header.value.slice(3, -2)});`);
  const run = (isExecuted, id, execution = '123') => evaluate(() => ({
    isExecuted, first: () => ({ json: { body: { candybar: { invocationId: id } } } }),
  }), { id: execution });
  assert.equal(run(true, 'abc-123'), 'abc-123');
  assert.equal(run(true, 'invalid id'), 'n8n-123');
  assert.equal(run(false, ''), 'n8n-123');
  assert.notEqual(run(false, '', '123'), run(false, '', '124'));
  const parent = node.parameters.headerParameters.parameters.find((item) => item.name === 'X-AutomaticAI-Parent-Session-Id');
  const evalParent = new Function('$', `return (${parent.value.slice(3, -2)});`);
  const parentFor = (isExecuted, id) => evalParent(() => ({
    isExecuted, first: () => ({ json: { body: { candybar: { invocationId: id } } } }),
  }));
  const uuid = '12345678-1234-1234-1234-123456789abc';
  assert.equal(parentFor(true, uuid), uuid);
  assert.equal(parentFor(true, 'invalid'), '');
  assert.equal(parentFor(false, uuid), '');
});

test('generated workflows have valid graph, deterministic IDs, and compilable Code nodes', () => {
  const files = readdirSync(root).filter((name) => name.endsWith('.workflow.json'));
  assert.equal(files.length, 7);
  const ids = new Set();
  for (const file of files) {
    const wf = JSON.parse(read(file));
    assert.ok(wf.id && !ids.has(wf.id));
    ids.add(wf.id);
    assert.equal(wf.active, false);
    assert.equal(wf.settings.timezone, 'America/New_York');
    const names = new Set(wf.nodes.map((node) => node.name));
    assert.equal(names.size, wf.nodes.length);
    for (const [from, edges] of Object.entries(wf.connections)) {
      assert.ok(names.has(from));
      const targets = edges.main.flat().map((target) => target.node);
      assert.equal(new Set(targets).size, targets.length, `${file}: duplicate edge from ${from}`);
      for (const target of edges.main.flat()) assert.ok(names.has(target.node));
    }
    for (const node of wf.nodes.filter((node) => node.type === 'n8n-nodes-base.code')) {
      assert.doesNotThrow(() => new AsyncFunction('helpers', '$input', 'ctx', node.parameters.jsCode));
    }
    assert.ok(!read(file).includes('DEV_JOURNAL_BACKFILL_AUTH_CREDENTIAL_ID'));
    assert.ok(!read(file).includes('openrouter.ai/api/v1/chat/completions'));
  }
  const incidents = JSON.parse(read('incidents.workflow.json'));
  assert.ok(incidents.nodes.some((node) => node.type === 'n8n-nodes-base.manualTrigger'));
});

test('ingress stores one immutable generation before returning its Bloodbank receipt', async () => {
  const env = store(['reports']);
  const date = '2026-09-23';
  const content = { generation_id: 'generation-1', content_sha256: 'a'.repeat(64),
    markdown: '# Journal', report: { report_date: date, run_id: 'run-1' }, collector_facts: [] };
  const event = { id: 'evt-1', type: 'bloodbank.reporting.report.completed',
    producer: 'delonet-daily-report', data: { report_date: date, run_id: 'run-1', content } };
  const first = await execute('ingest', env, [event]);
  assert.equal(first[0].json.receipt.source_event_id, 'evt-1');
  assert.equal(env.data.get('dev_journal_reports').length, 1);
  env.data.get('dev_journal_reports')[0].status = 'complete';
  const replay = await execute('ingest', env, [event]);
  assert.equal(replay[0].json.already_received, true);
  assert.equal(env.data.get('dev_journal_reports')[0].status, 'complete');
  const changed = structuredClone(event);
  changed.data.content.content_sha256 = 'b'.repeat(64);
  await assert.rejects(() => execute('ingest', env, [changed]), /Immutable report generation changed/);
});

test('both import routes refuse recovery identities and producer marker lines before any side effects', async () => {
  const date = new Intl.DateTimeFormat('en-CA', { timeZone: 'America/New_York',
    year: 'numeric', month: '2-digit', day: '2-digit' }).format(new Date(Date.now() - 86400000));
  const marker = '<!-- ddr-recovery-v1-fixture deliverable=false -->';
  for (const backfill of [false, true]) {
    for (const indicator of ['run_id', 'markdown', 'section', 'unicode-space']) {
      for (const existing of [false, true]) {
        const env = store(['reports', 'findings', 'occurrences']);
        const runId = indicator === 'run_id' ? 'ddr-recovery-v1-fixture' : 'ordinary-run';
        const content = { generation_id: 'gen', content_sha256: 'a'.repeat(64),
          markdown: indicator === 'markdown' ? `# Journal\n \t> ${marker}\n` :
            indicator === 'unicode-space' ? '<!--\u0085ddr-recovery-v1-fixture' : '# Journal',
          report: { report_date: date, run_id: runId,
            sections: [{ body: indicator === 'section' ? `paragraph\n>${marker}` : 'ordinary text' }] },
          collector_facts: [] };
        const snapshot = { report_date: date, run_id: runId, content };
        const input = backfill
          ? { ...snapshot, backfill: true, source_event_id: 'evt', content_sha256: content.content_sha256 }
          : { id: 'evt', type: 'bloodbank.reporting.report.completed', producer: 'delonet-daily-report', data: snapshot };
        if (existing) env.data.get('dev_journal_reports').push({ report_key: `${date}:gen`,
          run_id: runId, source_event_id: 'evt', content_sha256: content.content_sha256, backfill: true });
        const before = structuredClone([...env.data]);
        const calls = [];
        for (const [name, fn] of Object.entries(env.helpers)) {
          env.helpers[name] = async (...args) => { calls.push(name); return fn(...args); };
        }
        env.helpers.journalPromoteBackfill = async () => { calls.push('journalPromoteBackfill'); };
        await assert.rejects(() => execute('ingest', env, [input]), /Private recovery report/,
          `${backfill ? 'history' : 'live'} ${indicator} existing=${existing}`);
        assert.deepEqual(calls, []);
        assert.deepEqual([...env.data], before);
        assert.deepEqual(env.calls.http, []);
      }
    }
  }
});

test('both import routes accept normal reports and escaped or inline recovery mentions', async () => {
  for (const backfill of [false, true]) for (const text of [
    'Normal report',
    '<!-- quoted ddr-recovery-v1-example deliverable=false -->',
    '&lt;!-- ddr-recovery-v1-example deliverable=false --&gt;',
    'Prose mentions <!-- ddr-recovery-v1-example deliverable=false --> inline',
  ]) {
    const env = store(['reports']);
    const date = '2026-09-23';
    const content = { generation_id: 'gen', content_sha256: 'a'.repeat(64), markdown: text,
      report: { report_date: date, run_id: 'ordinary-run', sections: [{ body: text }] }, collector_facts: [] };
    const snapshot = { report_date: date, run_id: 'ordinary-run', content };
    const input = backfill
      ? { ...snapshot, backfill: true, source_event_id: 'evt', content_sha256: content.content_sha256 }
      : { id: 'evt', type: 'bloodbank.reporting.report.completed', producer: 'delonet-daily-report', data: snapshot };
    const result = await execute('ingest', env, [input]);
    assert.equal(result[0].json.receipt.source_event_id, 'evt');
    assert.equal(env.data.get('dev_journal_reports').length, 1);
  }
});

test('actual Dev Journal node validates full batches before opening or migrating SQLite', async (t) => {
  const packageRoot = join(root, '../../n8n-nodes-bloodbank');
  const require = createRequire(join(packageRoot, 'package.json'));
  const ts = require('typescript');
  const nodeDir = join(packageRoot, 'src/nodes/DevJournal');
  const modules = new Map();
  function load(name) {
    if (modules.has(name)) return modules.get(name).exports;
    const file = join(nodeDir, `${name}.ts`);
    const mod = new Module(file);
    mod.filename = file;
    mod.paths = Module._nodeModulePaths(nodeDir);
    modules.set(name, mod);
    const baseRequire = mod.require.bind(mod);
    mod.require = (id) => id === './JournalStore' ? load('JournalStore') :
      id === './programs.generated' ? load('programs.generated') : baseRequire(id);
    mod._compile(ts.transpileModule(readFileSync(file, 'utf8'), { compilerOptions: {
      module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
    } }).outputText, file);
    return mod.exports;
  }
  const { DevJournal } = load('DevJournal.node');
  const { journalStore } = load('JournalStore');
  const directory = mkdtempSync(join(tmpdir(), 'bb129-node-'));
  const oldPath = process.env.DEV_JOURNAL_DB_PATH;
  t.after(() => {
    if (oldPath === undefined) delete process.env.DEV_JOURNAL_DB_PATH;
    else process.env.DEV_JOURNAL_DB_PATH = oldPath;
    rmSync(directory, { recursive: true, force: true });
  });
  const fixture = (backfill, kind) => {
    const date = '2026-09-23';
    const runId = kind === 'id' ? 'ddr-recovery-v1-fixture' : 'ordinary-run';
    const content = { generation_id: 'gen', content_sha256: 'a'.repeat(64),
      markdown: kind === 'marker' ? '<!-- ddr-recovery-v1-fixture deliverable=false -->' :
        kind === 'escaped' ? '<!-- quoted ddr-recovery-v1-fixture -->' : '# Normal',
      report: { report_date: date, run_id: runId, sections: kind === 'section'
        ? [{ body: 'text\n> <!-- ddr-recovery-v1-fixture -->' }] : [] }, collector_facts: [] };
    if (kind === 'invalid') content.content_sha256 = 'invalid';
    const data = { report_date: date, run_id: runId, content };
    return backfill ? { ...data, backfill: true, source_event_id: 'evt', content_sha256: content.content_sha256 } :
      { id: 'evt', type: 'bloodbank.reporting.report.completed', producer: 'delonet-daily-report', data };
  };
  const executeNode = (input) => new DevJournal().execute.call({
    getNodeParameter: () => 'ingest', getNode: () => ({ name: 'private fixture' }),
    getInputData: () => input.map((json) => ({ json })), helpers: {},
  });
  let counter = 0;
  for (const backfill of [false, true]) for (const kind of ['id', 'marker', 'section', 'invalid']) {
    for (const order of ['alone', 'first', 'last']) for (const seeded of [false, true]) {
      const dbPath = join(directory, `fixture-${counter++}.sqlite`);
      process.env.DEV_JOURNAL_DB_PATH = dbPath;
      if (seeded) {
        const db = new DatabaseSync(dbPath);
        db.exec("CREATE TABLE reports (report_key TEXT PRIMARY KEY, status TEXT, email_id TEXT); INSERT INTO reports VALUES ('sentinel', 'complete', 'keep')");
        db.close();
      }
      const before = seeded ? readFileSync(dbPath) : null;
      const filesBefore = readdirSync(directory).sort();
      const rejected = fixture(backfill, kind), normal = fixture(backfill, 'normal');
      const items = order === 'alone' ? [rejected] : order === 'first' ? [rejected, normal] : [normal, rejected];
      await assert.rejects(executeNode(items), kind === 'invalid' ? /Invalid portable/ : /Private recovery report/);
      assert.equal(existsSync(dbPath), seeded);
      if (seeded) assert.deepEqual(readFileSync(dbPath), before);
      assert.deepEqual(readdirSync(directory).sort(), filesBefore);
    }
  }
  for (const backfill of [false, true]) for (const kind of ['normal', 'escaped']) {
    const dbPath = join(directory, `accepted-${counter++}.sqlite`);
    process.env.DEV_JOURNAL_DB_PATH = dbPath;
    const output = await executeNode([fixture(backfill, kind)]);
    assert.equal(output[0][0].json.receipt.source_event_id, 'evt');
    assert.equal(journalStore().rows('reports').length, 1);
    journalStore().close();
  }
});

test('extractor receives full report and covers Needs you plus collector caveats', async () => {
  const env = store(['reports', 'findings']);
  const date = '2026-09-23';
  const content = { markdown: 'FULL JOURNAL BODY',
    report: { sections: [{ id: 'summary', body: '## Needs you\n- Broken broker\n- Missing report\n## What happened' }] },
    collector_facts: [{ id: 'delivery', status: 'partial', summary: 'Two missing', caveats: ['Gap on Tuesday'] }] };
  env.data.get('dev_journal_reports').push({ report_key: `${date}:gen`, report_date: date,
    run_id: 'run', status: 'pending', backfill: false, payload: JSON.stringify(content), attempts: 0 });
  env.data.get('dev_journal_findings').push({ fingerprint: 'infra:report-delivery:old-wording',
    project_id: 'infra', area: 'report delivery', failure_mode: 'missing published reports',
    summary: 'Report archive has missing days', status: 'open', last_seen: '2026-09-22' });
  const out = await execute('select-report', env, [{}]);
  assert.deepEqual(out[0].json.source_candidates.map((source) => source.id), [
    'needs-you:1', 'needs-you:2', 'collector:delivery:status', 'collector:delivery:caveat:1',
  ]);
  assert.ok(out[0].json.llm_request.messages[1].content.includes('FULL JOURNAL BODY'));
  assert.equal(JSON.parse(out[0].json.llm_request.messages[1].content).known_findings[0].fingerprint,
    'infra:report-delivery:old-wording');
  assert.match(out[0].json.llm_request.messages[0].content, /existing_fingerprint/);
  assert.equal(out[0].json.llm_request.model, 'automaticai/auto/fast');
  assert.equal(env.data.get('dev_journal_reports')[0].status, 'processing');
});

test('semantic recurrence uses one existing issue across report wording and project aliases', async () => {
  const env = store(['reports', 'findings', 'occurrences', 'rollups']);
  const anchor = 'infra:report-delivery:missing-valid-published-report-for-one-due-day';
  env.data.get('dev_journal_findings').push({ fingerprint: anchor, project_id: 'infra',
    area: 'report delivery', failure_mode: 'Missing published reports due to checksum verification failure',
    summary: 'Checksum verification fails for published reports',
    status: 'open', ticket_id: 'issue-5', ticket_key: 'INFR-5', active: true,
    first_seen: '2026-09-23', last_seen: '2026-09-23' });
  for (const [date, project, area, failure, summary, reference] of [
    ['2026-08-18', 'infra', 'report-delivery', 'Missing published reports from checksum verification failure',
      'Report checksum verification failure persists', anchor],
    ['2026-08-19', 'delonet-daily-report', 'report delivery', 'Checksum verification failure for published report',
      'Nightly report checksum verification failure continues', ''],
  ]) {
    const reportKey = `${date}:gen`;
    env.data.get('dev_journal_reports').push({ report_key: reportKey, report_date: date,
      source_event_id: `evt-${date}`, run_id: `run-${date}`, generation_id: 'gen',
      status: 'processing', backfill: true, payload: JSON.stringify({ markdown: '# Journal',
        report: { report_date: date }, collector_facts: [] }), errors: '[]',
      received_at: `${date}T06:00:00Z` });
    const llm = { choices: [{ message: { content: JSON.stringify({ findings: [{
      project_id: project, area, failure_mode: failure, summary, status: 'open',
      severity: 'high', evidence: [summary], source_ids: ['needs-you:1'],
      ...(reference ? { existing_fingerprint: reference } : {}),
    }], non_issues: [] }) } }] };
    const result = await execute('process-report', env, [llm], { selected: {
      report_key: reportKey, source_candidates: [{ id: 'needs-you:1', text: summary }],
    } });
    assert.equal(result[0].json.status, 'complete');
  }
  const occurrences = env.data.get('dev_journal_occurrences');
  assert.equal(occurrences.length, 2);
  assert.deepEqual(new Set(occurrences.map((row) => row.fingerprint)), new Set([anchor]));
  assert.ok(occurrences.every((row) => row.ticket_key === 'INFR-5'));
  assert.equal(env.data.get('dev_journal_findings').length, 1);
  const RealDate = Date;
  const FixedDate = class extends RealDate {
    constructor(...args) { super(...(args.length ? args : ['2026-09-08T12:00:00Z'])); }
  };
  const fn = new AsyncFunction('helpers', '$input', 'ctx', 'Date', code('rollup'));
  await fn(env.helpers, { all: () => [{ json: {} }], first: () => ({ json: {} }) }, {}, FixedDate);
  const monthly = env.data.get('dev_journal_rollups').find((row) => row.period_key === 'monthly:2026-08');
  assert.match(monthly.content, /report-delivery: 2 occurrence\(s\)/);
});

test('backfill finalizer links every historical occurrence to its one Plane ticket', async () => {
  const env = store(['reports', 'findings', 'occurrences']);
  const fingerprint = 'infra:report-delivery:missing-or-invalid-report';
  env.data.get('dev_journal_reports').push({ backfill: true, status: 'complete' });
  env.data.get('dev_journal_findings').push({ fingerprint, project_id: 'infra',
    area: 'report-delivery', failure_mode: 'missing-or-invalid-report',
    summary: 'Daily reports are missing', severity: 'high', status: 'open',
    first_seen: '2026-08-18', last_seen: '2026-08-19', last_occurrence_id: 'occ-2' });
  env.data.get('dev_journal_occurrences').push(
    { occurrence_id: 'occ-1', fingerprint, evidence: '["A missing report"]', ticket_key: '' },
    { occurrence_id: 'occ-2', fingerprint, evidence: '["An invalid report"]', ticket_key: '' },
    { occurrence_id: 'unrelated', fingerprint: 'other', ticket_key: '' },
  );
  let ticketCreates = 0;
  env.helpers.httpRequestWithAuthentication = async (_type, request) => {
    if (request.url.endsWith('/states/')) return { results: [
      { id: 'backlog', name: 'Backlog', group: 'backlog' },
    ] };
    if (request.url.endsWith('/labels/')) return { results: [{ id: 'agent-label', name: 'agent-filed' }, { id: 'human', name: 'lifecycle:human' }] };
    if (request.url.endsWith('/issues/') && request.method === 'GET') return { results: [] };
    if (request.url.endsWith('/issues/') && request.method === 'POST') {
      assert.deepEqual(request.body.labels, ['agent-label']);
      ticketCreates++;
      return { id: 'issue-7', sequence_id: 7 };
    }
    throw new Error(`Unexpected Plane ${request.method} ${request.url}`);
  };
  const result = await execute('backfill-finalize', env, [{}]);
  assert.equal(result[0].json.created, 1);
  assert.equal(ticketCreates, 1);
  assert.deepEqual(env.data.get('dev_journal_occurrences').map((row) => row.ticket_key),
    ['INFR-7', 'INFR-7', '']);
  assert.equal((await execute('backfill-finalize', env, [{}]))[0].json.created, 0);
  assert.equal(ticketCreates, 1);
});

test('same report category does not validate a mail transport as archive claim recurrence', () => {
  const { validRecurrenceReference } = new Function(`${read('src/common.js')}\nreturn { validRecurrenceReference };`)();
  const archive = { project_id: 'infra', area: 'report-delivery',
    failure_mode: 'Completion events claim delivery without a valid archived report' };
  const transport = { project_id: 'infra', area: 'report-delivery',
    failure_mode: 'Missing published report because mail transport failed' };
  assert.equal(validRecurrenceReference(archive, transport), false);
});

test('terminal matches preserve evidence without claiming resolution or inventing originals', () => {
  const { reconciliationDecision } = new Function(`${read('src/common.js')}\nreturn { reconciliationDecision };`)();
  const labels = [{ id: 'human', name: 'lifecycle:human' }];
  for (const key of ['POOL-343', 'POOL-344', 'POOL-345', 'POOL-346']) {
    const candidate = { key, match: 'marker', state: { group: 'cancelled' },
      issue: { labels: [], description_html: '' },
      comments: [{ id: `comment-${key}`, created_at: '2026-12-06T12:00:00Z',
        comment_html: 'Cancelled stale duplicate. https://example.test/evidence' }] };
    const decision = reconciliationDecision({ status: 'open' }, [candidate], labels);
    assert.equal(decision.action, 'unresolved');
    assert.equal(decision.key, key);
    assert.equal(decision.original_tickets, null);
    assert.deepEqual(decision.evidence[0].links, ['https://example.test/evidence']);
    assert.equal(reconciliationDecision({ status: 'open' }, [{ ...candidate,
      issue: { labels: ['human'] } }], labels).action, 'hold');
    assert.equal(reconciliationDecision({ status: 'open' }, [candidate], []).action, 'unresolved');
    assert.equal(reconciliationDecision({ status: 'open' }, [{ ...candidate, match: 'title' }], labels).action, 'unresolved');
    assert.equal(reconciliationDecision({ status: 'open' }, [candidate, candidate], labels).action, 'unresolved');
  }
});

test('conflicting comments and resolution claims never authorize completion', () => {
  const { reconciliationDecision } = new Function(`${read('src/common.js')}\nreturn { reconciliationDecision };`)();
  const labels = [{ id: 'human', name: 'lifecycle:human' }];
  const candidate = { key: 'TEST-1', match: 'validated-reference', issue: { labels: [] },
    state: { group: 'completed' }, comments: [
      { id: 'a', comment_html: 'Cancelled stale duplicate https://example.test/a' },
      { id: 'b', comment_html: 'Still unresolved https://example.test/b' },
    ] };
  const result = reconciliationDecision({ status: 'resolved' }, [candidate], labels);
  assert.equal(result.action, 'unresolved');
  assert.equal(result.evidence.length, 2);
  assert.equal(result.original_tickets, null);
  candidate.state = { group: 'started' };
  assert.equal(reconciliationDecision({ status: 'resolved' }, [candidate], labels).action, 'unresolved');
  assert.equal(reconciliationDecision({ status: 'open' }, [{ ...candidate,
    issue: { labels: ['missing'] } }], labels).action, 'unresolved');
});

test('both Plane writers suppress terminal and human-held exact matches without ticket mutation', async () => {
  for (const backfill of [false, true]) {
    for (const human of [false, true]) {
      const env = store(['reports', 'findings', 'occurrences']);
      const fingerprint = 'infra:storage:checksum-verification-failure';
      const date = '2026-12-05';
      const reportKey = `${date}:gen`;
      env.data.get('dev_journal_reports').push({ report_key: reportKey, report_date: date,
        backfill, status: backfill ? 'complete' : 'processing', payload: JSON.stringify({ markdown: '# Journal' }), errors: '[]' });
      const finding = { fingerprint, project_id: 'infra', board_id: 'infra-board', ticket_id: 'i-1',
        ticket_key: 'INFR-1', area: 'storage', failure_mode: 'checksum verification failure',
        summary: 'checksum verification failure', severity: 'high', status: 'open',
        first_seen: date, last_seen: date, last_occurrence_id: 'old-occ' };
      env.data.get('dev_journal_findings').push(finding);
      env.data.get('dev_journal_occurrences').push({ occurrence_id: 'old-occ', fingerprint,
        evidence: '["checksum failed"]', report_date: date });
      const writes = [];
      env.helpers.httpRequestWithAuthentication = async (_auth, req) => {
        if (req.method !== 'GET') { writes.push(req); throw new Error('Plane mutation forbidden'); }
        if (req.url.endsWith('/states/')) return { results: [{ id: 'done', group: 'completed' }] };
        if (req.url.endsWith('/labels/')) return { results: [{ id: 'h', name: 'lifecycle:human' }] };
        if (req.url.endsWith('/issues/')) return { results: [{ id: 'i-1', sequence_id: 1, state: 'done',
          labels: human ? ['h'] : [], description_html: `[dev-journal:${fingerprint}]` }] };
        if (req.url.endsWith('/comments/')) return { results: [{ id: 'owner-comment', created_at: '2026-12-06T10:00:00Z',
          comment_html: 'Prior disposition https://example.test/receipt' }] };
        throw new Error(`unexpected ${req.url}`);
      };
      if (backfill) {
        const result = await execute('backfill-finalize', env, [{}]);
        assert.equal(result[0].json.pending[0].action, human ? 'hold' : 'unresolved');
        const saved = JSON.parse(env.data.get('dev_journal_occurrences')[0].evidence).join(' ');
        assert.match(saved, /reconciliation-pending/);
        if (!human) assert.match(saved, /example.test\/receipt/);
      } else {
        const raw = { project_id: 'infra', area: 'storage', failure_mode: finding.failure_mode,
          summary: finding.summary, status: 'open', severity: 'high', evidence: ['checksum failed'],
          source_ids: ['one'], existing_fingerprint: fingerprint };
        const llm = { choices: [{ message: { content: JSON.stringify({ findings: [raw], non_issues: [] }) } }] };
        const result = await execute('process-report', env, [llm], { selected: { report_key: reportKey,
          source_candidates: [{ id: 'one', text: 'checksum failed' }] } });
        if (!human) {
          assert.equal(result[0].json.status, 'partial');
          assert.match(env.data.get('dev_journal_reports')[0].errors, /example.test\/receipt/);
        }
      }
      assert.deepEqual(writes, []);
    }
  }
});

test('POOL evidence survives repeated actual normal and backfill reconciliation', async () => {
  const fixtures = JSON.parse(read('test/pool-fixtures.json'));
  for (const fixture of fixtures) for (const backfill of [false, true]) for (const held of [false, true]) {
    const env = store(['reports', 'findings', 'occurrences']);
    const fingerprint = `infra:pool:${fixture.title.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '')}`;
    const key = fixture.key;
    const date = '2026-12-05';
    const report = { report_key: `${date}:gen`, report_date: date, backfill,
      status: backfill ? 'complete' : 'processing', payload: JSON.stringify({ markdown: '# Journal' }), errors: '[]' };
    env.data.get('dev_journal_reports').push(report);
    env.data.get('dev_journal_findings').push({ fingerprint, project_id: 'infra', board_id: 'pool-board',
      ticket_id: key, ticket_key: key, area: 'pool', failure_mode: fixture.title, summary: fixture.title,
      severity: 'high', status: 'open', first_seen: date, last_seen: date, last_occurrence_id: 'prior' });
    const originalIssues = (fixture.claims || []).map((original) => ({ id: `id-${original}`, identifier: original,
      state: 'terminal', labels: [], description_html: '' }));
    env.data.get('dev_journal_occurrences').push({ occurrence_id: 'prior', fingerprint, evidence: '["historical observation"]' });
    const writes = [];
    env.helpers.httpRequestWithAuthentication = async (_auth, req) => {
      if (req.method !== 'GET') { writes.push(req); throw new Error('Plane write forbidden'); }
      if (req.url.endsWith('/states/')) return [{ id: 'terminal', group: fixture.key === 'POOL-343' ? 'completed' : 'cancelled' }];
      if (req.url.endsWith('/labels/')) return { results: [{ id: 'human-id', name: 'lifecycle:human' }] };
      if (req.url.endsWith('/issues/')) return { results: [{ id: key, identifier: key, state: 'terminal',
        labels: held ? [{ id: 'human-id' }] : [], description_html: `[dev-journal:${fingerprint}]` },
        ...originalIssues] };
      if (req.url.endsWith('/comments/')) {
        const disposition = fixture.key === 'POOL-343' ? '[pm] Cancelled as superseded by POOL-334: the account-choice question and subsequent rollout record already belong there.' :
          fixture.key === 'POOL-344' ? '[pm] Cancelled as a duplicate tracker of POOL-329 and POOL-330; keep their original evidence and completion dependencies there.' : '[pm] Cancelled as stale; retain evidence.';
        return { results: [{ id: fixture.comment_id, actor: 'native-pm-id',
          created_at: '2026-12-06T11:31:52Z', comment_html: `<p>${disposition} ${fixture.links.join(' ')}</p>` }] };
      }
      throw new Error(`unexpected ${req.url}`);
    };
    const raw = { project_id: 'infra', area: 'pool', failure_mode: fixture.title, summary: fixture.title,
      status: 'open', severity: 'high', evidence: ['historical observation'], source_ids: ['source'], existing_fingerprint: fingerprint };
    const input = { choices: [{ message: { content: JSON.stringify({ findings: [raw], non_issues: [] }) } }] };
    for (let i = 0; i < 2; i++) {
      let record;
      if (backfill) {
        const result = await execute('backfill-finalize', env, [{}]);
        record = result[0].json.pending[0];
        const lines = JSON.parse(env.data.get('dev_journal_occurrences')[0].evidence);
        const saved = lines.filter((line) => line.startsWith('[reconciliation-pending] '));
        assert.equal(saved.length, 1);
        assert.deepEqual(JSON.parse(saved[0].slice('[reconciliation-pending] '.length)), record);
      } else {
        const result = await execute('process-report', env, [input], { selected: { report_key: report.report_key,
          source_candidates: [{ id: 'source', text: 'historical observation' }] } });
        assert.equal(result[0].json.status, 'partial');
        const error = JSON.parse(report.errors)[0];
        record = JSON.parse(error.slice(error.indexOf('{')));
        assert.ok(result[0].json.final_markdown.includes(fixture.comment_id));
      }
      assert.equal(record.action, held ? 'hold' : 'unresolved');
      assert.equal(record.ticket_key, key);
      assert.equal(record.ticket_url, `https://plane.delo.sh/33god/browse/${key}/`);
      assert.equal(record.original_tickets, null);
      assert.deepEqual(record.disposition_references, fixture.claims);
      assert.deepEqual(record.claimed_original_tickets, fixture.claims);
      assert.equal(record.evidence[0].actor_id, 'native-pm-id');
      if (fixture.claims) {
        assert.equal(record.evidence[0].classification, 'asserted_pm_disposition');
        assert.deepEqual(record.evidence[0].original_references, fixture.claims);
        assert.match(record.evidence[0].disposition_clause, /Cancelled as/);
      }
      assert.deepEqual(record.existing_claimed_tickets, originalIssues.map((item) => ({ key: item.identifier, issue_id: item.id })));
      assert.equal(record.evidence[0].id, fixture.comment_id);
      assert.deepEqual(record.evidence[0].links, fixture.links);
    }
    assert.deepEqual(writes, []);
  }
});

test('disposition originals need an attributed explicit clause and complete unique native identities', () => {
  const { dispositionEvidence, dispositionReferences } = new Function(`${read('src/common.js')}\nreturn { dispositionEvidence, dispositionReferences };`)();
  const clause = (text, actor = 'native') => dispositionEvidence({ id: 'comment', actor, comment_html: `<p>${text}</p>` });
  const comments = [clause('[pm] Cancelled as a duplicate tracker of POOL-329 and POOL-330; keep their evidence. Related PX-41.')];
  const decision = { key: 'POOL-344', evidence: comments, claimed_original_tickets: ['POOL-329', 'POOL-330', 'PX-41'] };
  const items = [{ id: 'one', identifier: 'POOL-329', project: 'pool' }, { id: 'two', identifier: 'POOL-330', project: 'pool' }];
  const verify = (d, issues) => dispositionReferences(d, issues, 'POOL', 'pool');
  assert.deepEqual(verify(decision, items), ['POOL-329', 'POOL-330']);
  assert.equal(verify(decision, items.slice(0, 1)), null);
  assert.equal(verify(decision, [...items, { ...items[0] }]), null);
  assert.equal(verify({ ...decision, evidence: [clause('[pm] Cancelled as a duplicate tracker of POOL-329 and POOL-330;', '')] }, items), null);
  assert.equal(verify({ ...decision, evidence: [...comments, clause('[pm] Cancelled as superseded by POOL-329:')] }, items), null);
  assert.equal(verify({ ...decision, evidence: [clause('[pm] Related POOL-329 and POOL-330.')] }, items), null);
});

test('backfill reference failures persist and do not stop independent creation', async () => {
  for (const kind of ['missing', 'unrelated', 'ambiguous', 'lookup-error']) {
    const env = store(['reports', 'findings', 'occurrences']);
    env.data.get('dev_journal_reports').push({ backfill: true, status: 'complete' });
    const bad = { fingerprint: 'infra:worker:worker-overloaded', project_id: 'infra', area: 'worker',
      failure_mode: 'worker overloaded', summary: 'worker overloaded', status: 'open', severity: 'high',
      last_occurrence_id: 'bad-occ' };
    const good = { fingerprint: 'infra:storage:storage-full', project_id: 'infra', area: 'storage',
      failure_mode: 'storage full', summary: 'storage full', status: 'open', severity: 'high',
      last_occurrence_id: 'good-occ' };
    env.data.get('dev_journal_findings').push(bad, good);
    const ref = kind === 'ambiguous' ? bad.fingerprint : 'infra:other:reference';
    if (kind === 'unrelated') env.data.get('dev_journal_findings').push({ fingerprint: ref,
      project_id: 'infra', area: 'other', failure_mode: 'other failure', status: 'resolved' });
    if (kind === 'ambiguous') env.data.get('dev_journal_findings').push({ ...bad, status: 'resolved' });
    const metadata = kind === 'lookup-error' ? '{broken' : JSON.stringify({ existing_fingerprint: ref });
    env.data.get('dev_journal_occurrences').push({ occurrence_id: 'bad-occ', fingerprint: bad.fingerprint,
      evidence: JSON.stringify(['original evidence', `[reconciliation-source] ${metadata}`]) },
    { occurrence_id: 'good-occ', fingerprint: good.fingerprint, evidence: '["independent evidence"]' });
    const posts = [];
    env.helpers.httpRequestWithAuthentication = async (_auth, req) => {
      if (req.url.endsWith('/states/')) return { results: [{ id: 'backlog', group: 'backlog' }] };
      if (req.url.endsWith('/labels/')) return [{ id: 'agent', name: 'agent-filed' }, { id: 'human', name: 'lifecycle:human' }];
      if (req.url.endsWith('/issues/') && req.method === 'GET') return { results: [] };
      if (req.url.endsWith('/issues/') && req.method === 'POST') {
        posts.push(req.body); return { id: 'new', sequence_id: 10, state: 'backlog', labels: ['agent'],
          description_html: req.body.description_html };
      }
      if (req.url.endsWith('/comments/')) return [];
      throw new Error(`unexpected ${req.url}`);
    };
    const result = await execute('backfill-finalize', env, [{}]);
    assert.equal(result[0].json.pending.length, 1, kind);
    assert.equal(posts.length, 1, kind);
    assert.equal(posts[0].name, 'storage full');
    const saved = JSON.parse(env.data.get('dev_journal_occurrences')[0].evidence);
    assert.ok(saved.some((s) => s.startsWith('[reconciliation-pending] ')), kind);
    assert.ok(saved.includes('original evidence'));
  }
});

test('backfill pending without an occurrence falls back to the report errors', async () => {
  const env = store(['reports', 'findings', 'occurrences']);
  const report = { report_key: 'day:gen', report_date: 'day', backfill: true, status: 'complete', errors: '[]' };
  env.data.get('dev_journal_reports').push(report);
  env.data.get('dev_journal_findings').push({ fingerprint: 'infra:test:missing', project_id: 'infra',
    area: 'test', failure_mode: 'missing', status: 'open', last_seen: 'day', last_occurrence_id: 'gone',
    ticket_id: 'gone', ticket_key: 'INFR-1', board_id: 'infra-board' });
  env.helpers.httpRequestWithAuthentication = async (_auth, req) => {
    if (req.url.endsWith('/states/') || req.url.endsWith('/issues/')) return [];
    throw new Error('unexpected request');
  };
  await execute('backfill-finalize', env, [{}]);
  assert.match(report.errors, /stored ticket identity not found/);
});

test('later episode remains pending until per-occurrence replay is safe', async () => {
  for (const backfill of [false, true]) for (const scenario of ['later', 'before', 'missing', 'held', 'ambiguous']) {
    const env = store(['reports', 'findings', 'occurrences']);
    const date = '2026-12-05', fp = 'infra:storage:checksum-verification-failure';
    const report = { report_key: `${date}:g`, source_event_id: 'multi-source', report_date: date, backfill,
      status: backfill ? 'complete' : 'processing', payload: JSON.stringify({ markdown: '# Journal', report: { generated_at: '2026-12-07T12:00:00Z' } }), errors: '[]' };
    env.data.get('dev_journal_reports').push(report);
    const old = { fingerprint: fp, project_id: 'infra', area: 'storage', failure_mode: 'checksum verification failure',
      summary: 'checksum verification failure', status: 'open', severity: 'high', board_id: 'infra-board',
      ticket_id: 'old', ticket_key: 'INFR-1', first_seen: date, last_seen: date, last_occurrence_id: 'current' };
    env.data.get('dev_journal_findings').push(old);
    const observations = [{ id: 'selected-1', text: 'checksum failed', source_id: 'collector-event-2',
      observed_at: scenario === 'missing' ? null : `${scenario === 'before' ? '2026-12-05' : '2026-12-07'}T10:00:00Z` }];
    env.data.get('dev_journal_occurrences').push({ occurrence_id: 'current', fingerprint: fp, report_date: date,
      evidence: JSON.stringify(backfill ? ['checksum failed', `[reconciliation-source] ${JSON.stringify({ source_observations: observations })}`] : ['historical observation']) });
    const issues = [{ id: 'old', identifier: 'INFR-1', state: 'done', completed_at: '2026-12-06T00:00:00Z',
      labels: scenario === 'held' ? ['human'] : [], description_html: `[dev-journal:${fp}]` }];
    if (scenario === 'ambiguous') issues.push({ ...issues[0], id: 'old2', identifier: 'INFR-2' });
    const comments = new Map(); let creates = 0;
    env.helpers.httpRequestWithAuthentication = async (_auth, req) => {
      if (req.url.endsWith('/states/')) return [{ id: 'done', group: 'completed' }, { id: 'backlog', group: 'backlog' }];
      if (req.url.endsWith('/labels/')) return [{ id: 'human', name: 'lifecycle:human' }, { id: 'agent', name: 'agent-filed' }];
      if (req.url.endsWith('/issues/') && req.method === 'GET') return { results: issues };
      if (req.url.endsWith('/issues/') && req.method === 'POST') {
        creates++; assert.deepEqual(req.body.labels, ['agent']); assert.match(req.body.description_html, /Earlier episode: INFR-1/);
        const item = { id: 'new', identifier: 'INFR-9', state: 'backlog', labels: ['agent'], description_html: req.body.description_html };
        issues.push(item); return item;
      }
      if (req.url.endsWith('/comments/') && req.method === 'GET') return comments.get(req.url) || [];
      if (req.url.endsWith('/comments/') && req.method === 'POST') {
        const list = comments.get(req.url) || []; list.push({ comment_html: req.body.comment_html }); comments.set(req.url, list); return {};
      }
      throw new Error('unexpected Plane call');
    };
    const raw = { project_id: 'infra', area: 'storage', failure_mode: old.failure_mode, summary: old.summary,
      status: 'open', severity: 'high', evidence: ['checksum failed'], source_ids: ['selected-1'], existing_fingerprint: fp };
    const input = { choices: [{ message: { content: JSON.stringify({ findings: [raw], non_issues: [] }) } }] };
    for (let i = 0; i < 2; i++) {
      if (backfill) await execute('backfill-finalize', env, [{}]);
      else await execute('process-report', env, [input], { selected: { report_key: report.report_key, source_candidates: observations } });
    }
    if (scenario === 'later') {
      const laterReport = { ...report, report_key: '2026-12-08:g', report_date: '2026-12-08',
        status: backfill ? 'complete' : 'processing', errors: '[]' };
      env.data.get('dev_journal_reports').push(laterReport);
      if (backfill) {
        env.data.get('dev_journal_occurrences').push({ occurrence_id: 'cross-report', fingerprint: fp,
          report_date: laterReport.report_date, evidence: JSON.stringify(['checksum failed',
            `[reconciliation-source] ${JSON.stringify({ source_observations: observations })}`]) });
        await execute('backfill-finalize', env, [{}]);
      } else await execute('process-report', env, [input], { selected: { report_key: laterReport.report_key,
        source_candidates: observations } });
    }
    assert.equal(creates, 0, `${backfill} ${scenario}`);
  }
});

test('backfill processes distinct native episodes and repeated reports idempotently', async () => {
  for (const repeated of [false, true]) {
    const env = store(['reports', 'findings', 'occurrences']);
    const fp = 'infra:storage:checksum-verification-failure';
    env.data.get('dev_journal_findings').push({ fingerprint: fp, project_id: 'infra', area: 'storage',
      failure_mode: 'checksum verification failure', summary: 'checksum verification failure', status: 'open', severity: 'high',
      board_id: 'infra-board', ticket_id: 'old', ticket_key: 'INFR-1', last_occurrence_id: 'old', last_seen: '2026-12-05' });
    const issues = [{ id: 'old', identifier: 'INFR-1', state: 'done', completed_at: '2026-12-06T00:00:00Z', labels: [], description_html: `[dev-journal:${fp}]` }];
    let posts = 0;
    env.helpers.httpRequestWithAuthentication = async (_auth, req) => {
      if (req.url.endsWith('/states/')) return [{ id: 'done', group: 'completed' }, { id: 'backlog', group: 'backlog' }];
      if (req.url.endsWith('/labels/')) return [{ id: 'h', name: 'lifecycle:human' }, { id: 'a', name: 'agent-filed' }];
      if (req.url.endsWith('/issues/') && req.method === 'GET') return issues;
      if (req.url.endsWith('/issues/') && req.method === 'POST') {
        const issue = { id: `new-${++posts}`, identifier: `INFR-${posts + 1}`, state: 'backlog', labels: ['a'], description_html: req.body.description_html };
        issues.push(issue); return issue;
      }
      if (req.url.endsWith('/comments/')) return [];
      throw Error(`unexpected ${req.method} ${req.url}`);
    };
    for (const [i, date] of ['2026-12-07', '2026-12-08'].entries()) {
      const n = repeated ? 1 : i + 1;
      const text = `checksum verification failure event_id=evt-00${n} occurred at 2026-12-0${n + 6}T10:00:00Z`;
      env.data.get('dev_journal_reports').push({ report_key: `${date}:gen`, source_event_id: `source-${date}`, report_date: date, backfill: true, status: 'complete',
        payload: JSON.stringify({ report: { generated_at: `${date}T12:00:00Z` } }) });
      env.data.get('dev_journal_occurrences').push({ occurrence_id: date, fingerprint: fp, report_date: date, source_event_id: `source-${date}`,
        evidence: JSON.stringify([text, `[reconciliation-source] ${JSON.stringify({ source_observations: [{ id: 'collector:storage:caveat:1', text }] })}`]) });
    }
    await execute('backfill-finalize', env, [{}]);
    await execute('backfill-finalize', env, [{}]);
    assert.equal(posts, repeated ? 1 : 2);
  }
});

test('mixed incident and unrelated event tuple never create in either writer', async () => {
  for (const backfill of [false, true]) {
    const env = store(['reports', 'findings', 'occurrences']);
    const date = '2026-12-07', fp = 'infra:storage:checksum-verification-failure';
    const text = 'checksum verification failure still ongoing; database vacuum event_id=vacuum-123 completed at 2026-12-07T10:00:00Z';
    const report = { report_key: `${date}:g`, report_date: date, backfill, status: 'pending',
      payload: JSON.stringify({ markdown: '# Journal', report: { sections: [] }, collector_facts: [{ id: 'storage', status: 'complete', summary: 'status', metrics: {}, caveats: [text] }] }), errors: '[]' };
    env.data.get('dev_journal_reports').push(report);
    env.data.get('dev_journal_findings').push({ fingerprint: fp, project_id: 'infra', area: 'storage', failure_mode: 'checksum verification failure', summary: 'checksum verification failure', status: 'open', severity: 'high', board_id: 'infra-board', ticket_id: 'old', ticket_key: 'INFR-1', first_seen: '2026-12-05', last_seen: '2026-12-05', last_occurrence_id: 'old' });
    env.data.get('dev_journal_occurrences').push({ occurrence_id: 'old', fingerprint: fp, report_date: '2026-12-05', evidence: '["old"]' });
    const writes = [];
    env.helpers.httpRequestWithAuthentication = async (_auth, req) => {
      if (req.method !== 'GET') { writes.push(req); throw Error('unexpected ticket write'); }
      if (req.url.endsWith('/states/')) return [{ id: 'done', group: 'completed' }];
      if (req.url.endsWith('/labels/')) return [{ id: 'h', name: 'lifecycle:human' }];
      if (req.url.endsWith('/issues/')) return [{ id: 'old', identifier: 'INFR-1', state: 'done', completed_at: '2026-12-06T00:00:00Z', labels: [], description_html: `[dev-journal:${fp}]` }];
      if (req.url.endsWith('/comments/')) return [];
      throw Error('unexpected fake request');
    };
    const selected = (await execute('select-report', env, [{}]))[0].json;
    const raw = { project_id: 'infra', area: 'storage', failure_mode: 'checksum verification failure', summary: 'checksum verification failure', status: 'open', severity: 'high', evidence: [text], source_ids: [selected.source_candidates[0].id], existing_fingerprint: fp };
    const input = { choices: [{ message: { content: JSON.stringify({ findings: [raw], non_issues: [] }) } }] };
    const result = await execute('process-report', env, [input], { selected });
    if (backfill) {
      const finalized = await execute('backfill-finalize', env, [{}]);
      assert.ok(finalized[0].json.pending.length);
    } else assert.equal(result[0].json.status, 'partial');
    assert.deepEqual(writes, []);
  }
});

test('initial create is single-flight after timeout for both writers', async () => {
  for (const backfill of [false, true]) {
    const env = store(['reports', 'findings', 'occurrences']);
    const date = '2026-12-07', fp = 'infra:worker:worker-unhealthy';
    const report = { report_key: `${date}:gen`, report_date: date, backfill,
      status: backfill ? 'complete' : 'processing', payload: JSON.stringify({ markdown: '# Journal' }), errors: '[]' };
    env.data.get('dev_journal_reports').push(report);
    if (backfill) {
      env.data.get('dev_journal_findings').push({ fingerprint: fp, project_id: 'infra', area: 'worker', failure_mode: 'worker unhealthy', summary: 'worker unhealthy', status: 'open', severity: 'high', last_occurrence_id: 'one' });
      env.data.get('dev_journal_occurrences').push({ occurrence_id: 'one', fingerprint: fp, report_date: date, evidence: '["worker unhealthy"]' });
    }
    let creates = 0, visible = false, created;
    env.helpers.httpRequestWithAuthentication = async (_auth, req) => {
      if (req.url.endsWith('/states/')) return [{ id: 'b', group: 'backlog' }];
      if (req.url.endsWith('/labels/')) return [{ id: 'h', name: 'lifecycle:human' }, { id: 'a', name: 'agent-filed' }];
      if (req.url.endsWith('/issues/') && req.method === 'GET') return visible ? [created] : [];
      if (req.url.endsWith('/issues/') && req.method === 'POST') {
        creates++; created = { id: 'new', identifier: 'INFR-9', state: 'b', labels: ['a'], description_html: req.body.description_html };
        throw Error('fake accepted then timeout');
      }
      if (req.url.endsWith('/comments/')) return [];
      throw Error('unexpected fake request');
    };
    const raw = { project_id: 'infra', area: 'worker', failure_mode: 'worker unhealthy', summary: 'worker unhealthy', status: 'open', severity: 'high', evidence: ['worker unhealthy'], source_ids: ['s'] };
    const input = { choices: [{ message: { content: JSON.stringify({ findings: [raw], non_issues: [] }) } }] };
    const run = () => backfill ? execute('backfill-finalize', env, [{}]) : execute('process-report', env, [input], { selected: { report_key: report.report_key, source_candidates: [{ id: 's', text: 'worker unhealthy' }] } });
    await Promise.all([run(), run()]);
    await run();
    assert.equal(creates, 1);
    visible = true;
    await run();
    assert.equal(creates, 1);
    assert.equal(env.data.get('dev_journal_findings').find((f) => f.fingerprint === fp)?.ticket_id, 'new');
  }
});

test('untrusted and conflicting create markers never reserve or attach on repeated attempts', async () => {
  for (const backfill of [false, true]) for (const episode of [false, true]) for (const conflict of [false, true]) {
    const env = store(['reports', 'findings', 'occurrences']);
    const date = '2026-12-07', fp = episode ? 'infra:storage:checksum-verification-failure' : 'infra:worker:worker-unhealthy';
    const text = episode ? 'checksum verification failure event_id=evt-123 occurred at 2026-12-07T10:00:00Z' : 'worker unhealthy';
    const source = { id: episode ? 'collector:storage:caveat:1' : 'source', text };
    const finding = { fingerprint: fp, project_id: 'infra', area: episode ? 'storage' : 'worker',
      failure_mode: episode ? 'checksum verification failure' : text, summary: episode ? 'checksum verification failure' : text,
      status: 'open', severity: 'high', last_occurrence_id: 'prior', last_seen: date };
    const report = { report_key: `${date}:g`, source_event_id: 'source-g', report_date: date, backfill, status: backfill ? 'complete' : 'processing',
      payload: JSON.stringify({ markdown: '# Journal', report: { generated_at: '2026-12-07T12:00:00Z' } }), errors: '[]' };
    env.data.get('dev_journal_reports').push(report);
    if (backfill || episode) env.data.get('dev_journal_findings').push(finding);
    env.data.get('dev_journal_occurrences').push({ occurrence_id: 'prior', fingerprint: fp, report_date: date, source_event_id: 'source-g',
      evidence: JSON.stringify([text, `[reconciliation-source] ${JSON.stringify({ source_observations: [source] })}`]) });
    const epFp = `${fp}:episode:evt-123:2026-12-07T10:00:00.000Z`;
    const key = episode ? `episode:infra-board:${epFp}` : `initial:infra-board:${fp}`;
    if (episode) Object.assign(finding, { board_id: 'infra-board', ticket_id: 'old', ticket_key: 'INFR-1' });
    if (conflict) await env.helpers.journalReserveEpisode(key, 'different identity');
    const marker = episode ? epFp : fp;
    const issues = [{ id: 'fake', identifier: 'INFR-9', project: 'infra-board', state: 'backlog', labels: ['a'], description_html: `[dev-journal:${marker}]` }];
    if (episode) issues.push({ id: 'old', identifier: 'INFR-1', state: 'done', labels: [],
      completed_at: '2026-12-06T00:00:00Z', description_html: `[dev-journal:${fp}]` });
    const writes = [];
    env.helpers.httpRequestWithAuthentication = async (_auth, req) => {
      if (req.method !== 'GET') { writes.push(req); throw Error('unexpected write'); }
      if (req.url.endsWith('/states/')) return [{ id: 'done', group: 'completed' }, { id: 'backlog', group: 'backlog' }];
      if (req.url.endsWith('/labels/')) return [{ id: 'h', name: 'lifecycle:human' }, { id: 'a', name: 'agent-filed' }];
      if (req.url.endsWith('/issues/')) return issues;
      if (req.url.endsWith('/comments/')) return [];
      throw Error('unexpected request');
    };
    const raw = { ...finding, evidence: [text], source_ids: [source.id], existing_fingerprint: episode ? fp : '' };
    const input = { choices: [{ message: { content: JSON.stringify({ findings: [raw], non_issues: [] }) } }] };
    for (let i = 0; i < 2; i++) {
      const result = backfill ? await execute('backfill-finalize', env, [{}]) : await execute('process-report', env, [input], { selected: { report_key: report.report_key, source_candidates: [source] } });
      if (backfill) assert.match(result[0].json.pending[0].reason, /no matching unique create reservation/);
      else assert.match(report.errors, /no matching unique create reservation/);
      assert.equal((await env.helpers.journalGetCreateReservation(key))?.evidence || null, conflict ? 'different identity' : null);
      assert.deepEqual(writes, []);
    }
  }
});

test('episode excerpt and chronology fail closed on ambiguous or historical evidence', () => {
  const { sourceObservation, laterEpisode } = new Function(`${read('src/common.js')}\nreturn { sourceObservation, laterEpisode };`)();
  const text = 'storage checksum failure event_id=evt-123 occurred at 2026-12-07T10:00:00Z';
  const candidate = { id: 'collector:storage:caveat:1', text };
  const issue = { key: 'INFR-1', state: { group: 'completed' }, issue: { completed_at: '2026-12-06T00:00:00Z' } };
  const finding = { fingerprint: 'infra:storage:checksum', status: 'open', failure_mode: 'storage checksum failure', evidence: [text] };
  const upper = Date.parse('2026-12-07T12:00:00Z');
  const checkedEpisode = (...args) => laterEpisode(...args, upper);
  assert.ok(checkedEpisode(finding, issue, [candidate], []));
  for (const bad of [
    text.replace('event_id=evt-123 ', ''), text.replace('2026-12-07T10:00:00Z', ''),
    'checksum verification failure still ongoing; database vacuum event_id=vacuum-123 completed at 2026-12-07T10:00:00Z',
    `${text} event_id=evt-456`, `${text} 2026-12-08T10:00:00Z`,
    `Historical ${text}`, `"${text}"`, `no ${text}`, `coverage ${text}`,
  ]) assert.equal(sourceObservation({ ...candidate, text: bad }), null, bad);
  assert.equal(sourceObservation({ ...candidate, id: 'needs-you:1' }), null);
  assert.equal(checkedEpisode({ ...finding, evidence: ['model paraphrase'] }, issue, [candidate], []), null);
  assert.equal(checkedEpisode(finding, { ...issue, issue: { updated_at: '2026-12-06T00:00:00Z' } }, [candidate], []), null);
  assert.equal(checkedEpisode(finding, { ...issue, issue: { completed_at: '2026-12-08T00:00:00Z' } }, [candidate], []), null);
  assert.equal(checkedEpisode(finding, issue, [candidate, candidate], []), null);
  assert.deepEqual(checkedEpisode(finding, issue, [candidate], [sourceObservation(candidate)]), checkedEpisode(finding, issue, [candidate], []));
  assert.equal(laterEpisode(finding, issue, [candidate], [], null), null);
  assert.equal(laterEpisode(finding, issue, [candidate], [], Date.parse('2026-12-07T09:59:59Z')), null);
  assert.ok(laterEpisode(finding, issue, [candidate], [], Date.parse('2026-12-07T10:00:00Z')));
  for (const bad of ['2026-02-30T10:00:00Z', '2026-12-07T10:00:00', '2026-12-07T10:00:00+99:00']) {
    assert.equal(sourceObservation({ ...candidate, text: text.replace('2026-12-07T10:00:00Z', bad) }), null);
  }
});

test('native collector excerpt creates a later episode once, including uncertain create', async () => {
  for (const backfill of [false, true]) for (const uncertain of [false, true, 'concurrent']) for (const sourceKind of ['summary', 'caveat']) for (const terminal of ['completed', 'cancelled']) {
    const env = store(['reports', 'findings', 'occurrences']);
    const fp = 'infra:storage:checksum-verification-failure', date = '2026-12-07';
    const text = 'checksum verification failure event_id=evt-123 occurred at 2026-12-07T10:00:00Z';
    const report = { report_key: `${date}:gen`, source_event_id: 'report-source', report_date: date, backfill, generation_id: 'gen', status: 'pending',
      payload: JSON.stringify({ markdown: '# Journal', report: { sections: [], generated_at: '2026-12-07T12:00:00Z' }, collector_facts: [
        { id: 'storage', status: sourceKind === 'summary' ? 'partial' : 'complete', summary: sourceKind === 'summary' ? text : 'status', metrics: {}, caveats: sourceKind === 'caveat' ? [text] : [] }] }), errors: '[]' };
    env.data.get('dev_journal_reports').push(report);
    env.data.get('dev_journal_findings').push({ fingerprint: fp, project_id: 'infra', area: 'storage',
      failure_mode: 'checksum verification failure', summary: 'checksum verification failure', status: 'open', severity: 'high',
      board_id: 'infra-board', ticket_id: 'old', ticket_key: 'INFR-1', last_seen: '2026-12-05', first_seen: '2026-12-05', last_occurrence_id: 'old-occ' });
    env.data.get('dev_journal_occurrences').push({ occurrence_id: 'old-occ', fingerprint: fp, report_date: '2026-12-05', evidence: '["old"]' });
    let visible = !uncertain, creates = 0;
    const old = { id: 'old', identifier: 'INFR-1', state: 'done', [terminal === 'completed' ? 'completed_at' : 'cancelled_at']: '2026-12-06T00:00:00Z', labels: [], description_html: `[dev-journal:${fp}]` };
    let created;
    env.helpers.httpRequestWithAuthentication = async (_auth, req) => {
      if (req.url.endsWith('/states/')) return [{ id: 'done', group: terminal }, { id: 'backlog', group: 'backlog' }];
      if (req.url.endsWith('/labels/')) return [{ id: 'h', name: 'lifecycle:human' }, { id: 'a', name: 'agent-filed' }];
      if (req.url.endsWith('/issues/') && req.method === 'GET') return [old, ...(visible && created ? [created] : [])];
      if (req.url.endsWith('/issues/') && req.method === 'POST') {
        creates++; assert.deepEqual(req.body.labels, ['a']);
        created = { id: 'new', identifier: 'INFR-9', state: 'backlog', labels: ['a'], description_html: req.body.description_html };
        if (uncertain === true) throw new Error('fake timeout after accepted create');
        return created;
      }
      if (req.url.endsWith('/comments/') && req.method === 'GET') return [];
      if (req.url.endsWith('/comments/') && req.method === 'POST') return {};
      throw new Error('unexpected Plane call');
    };
    const selected = (await execute('select-report', env, [{}]))[0].json;
    assert.equal(selected.source_candidates[0].text, text);
    const raw = { project_id: 'infra', area: 'storage', failure_mode: 'checksum verification failure',
      summary: 'checksum verification failure', status: 'open', severity: 'high', evidence: [text],
      source_ids: [selected.source_candidates[0].id], existing_fingerprint: fp };
    const input = { choices: [{ message: { content: JSON.stringify({ findings: [raw], non_issues: [] }) } }] };
    if (backfill) {
      await execute('process-report', env, [input], { selected });
      if (uncertain === 'concurrent') { await Promise.all([execute('backfill-finalize', env, [{}]), execute('backfill-finalize', env, [{}])]); visible = true; await execute('backfill-finalize', env, [{}]); }
      else { await execute('backfill-finalize', env, [{}]); if (uncertain) { await execute('backfill-finalize', env, [{}]); assert.equal(creates, 1); visible = true; await execute('backfill-finalize', env, [{}]); } }
    } else {
      if (uncertain === 'concurrent') { await Promise.all([execute('process-report', env, [input], { selected }), execute('process-report', env, [input], { selected })]); visible = true; await execute('process-report', env, [input], { selected }); }
      else { await execute('process-report', env, [input], { selected }); if (uncertain) { await execute('process-report', env, [input], { selected }); assert.equal(creates, 1); visible = true; await execute('process-report', env, [input], { selected }); } }
    }
    assert.equal(creates, 1);
    assert.ok(env.data.get('dev_journal_findings').some((f) => f.fingerprint.includes(':episode:') && f.ticket_key === 'INFR-9'));
    assert.equal(env.data.get('dev_journal_findings').find((f) => f.fingerprint === fp).ticket_key, 'INFR-1');
  }
});

test('normal Plane failure retains error while independent issue succeeds', async () => {
  const env = store(['reports', 'findings', 'occurrences']);
  const report = { report_key: '2026-12-10:g', report_date: '2026-12-10', backfill: false,
    payload: JSON.stringify({ markdown: '# Journal' }), errors: '[]' };
  env.data.get('dev_journal_reports').push(report);
  let posts = 0; const issues = [], comments = [];
  env.helpers.httpRequestWithAuthentication = async (_auth, req) => {
    if (req.url.endsWith('/states/')) return [{ id: 'backlog', group: 'backlog' }];
    if (req.url.endsWith('/labels/')) return [{ id: 'h', name: 'lifecycle:human' }, { id: 'a', name: 'agent-filed' }];
    if (req.url.endsWith('/issues/') && req.method === 'GET') return issues;
    if (req.url.endsWith('/issues/') && req.method === 'POST') {
      posts++; if (posts === 1) throw new Error('isolated fake Plane failure');
      const issue = { id: 'i2', identifier: 'INFR-2', state: 'backlog', labels: ['a'], description_html: req.body.description_html };
      issues.push(issue); return issue;
    }
    if (req.url.endsWith('/comments/') && req.method === 'GET') return comments;
    if (req.url.endsWith('/comments/') && req.method === 'POST') { comments.push(req.body); return {}; }
    throw new Error('unexpected request');
  };
  const findings = ['worker unhealthy', 'storage full'].map((summary, index) => ({ project_id: 'infra',
    area: index ? 'storage' : 'worker', failure_mode: summary, summary, status: 'open',
    evidence: [summary], source_ids: [`s${index}`] }));
  const input = { choices: [{ message: { content: JSON.stringify({ findings, non_issues: [] }) } }] };
  const result = await execute('process-report', env, [input], { selected: { report_key: report.report_key,
    source_candidates: findings.map((f, i) => ({ id: `s${i}`, text: f.summary })) } });
  assert.equal(result[0].json.status, 'partial');
  assert.match(report.errors, /isolated fake Plane failure/);
  assert.equal(posts, 2);
  assert.deepEqual(env.data.get('dev_journal_occurrences').map((v) => v.summary), ['storage full']);
});

test('INFR archive validity reference reconciles existing ticket in both writer paths', async () => {
  for (const backfill of [false, true]) {
    const env = store(['reports', 'findings', 'occurrences']);
    const date = '2026-12-10', fp = 'infra:report-delivery:completioneventsclaimdeliverywithoutvalidarchive';
    const report = { report_key: `${date}:g`, source_event_id: 'source-g', report_date: date, backfill, status: backfill ? 'complete' : 'processing',
      payload: JSON.stringify({ markdown: '# Journal', report: { generated_at: '2026-12-07T12:00:00Z' } }), errors: '[]' };
    env.data.get('dev_journal_reports').push(report);
    const prior = { fingerprint: fp, project_id: 'infra', area: 'report delivery',
      failure_mode: 'Completion claims delivery without a valid archived report',
      summary: 'Completion claims disagree with the archive', status: 'open', severity: 'high',
      board_id: 'infra-board', ticket_id: 'i82', ticket_key: 'INFR-82', first_seen: date, last_seen: date,
      last_occurrence_id: 'old' };
    env.data.get('dev_journal_findings').push(prior);
    env.data.get('dev_journal_occurrences').push({ occurrence_id: 'old', fingerprint: fp, report_date: date,
      evidence: '["archive validity"]' });
    const writes = [];
    env.helpers.httpRequestWithAuthentication = async (_auth, req) => {
      if (req.method !== 'GET') { writes.push(req); throw new Error('no ticket writes'); }
      if (req.url.endsWith('/states/')) return [{ id: 'done', group: 'completed' }];
      if (req.url.endsWith('/labels/')) return [{ id: 'h', name: 'lifecycle:human' }];
      if (req.url.endsWith('/issues/')) return [{ id: 'i82', identifier: 'INFR-82', state: 'done', labels: [],
        description_html: `[dev-journal:${fp}]` }];
      if (req.url.endsWith('/comments/')) return [{ id: 'evidence', comment_html: 'https://example.test/archive-receipt' }];
      throw new Error('unexpected');
    };
    const raw = { ...prior, summary: 'Reconcile invalid archived reports against completion claims',
      existing_fingerprint: fp, evidence: ['archive validity'], source_ids: ['s'] };
    const input = { choices: [{ message: { content: JSON.stringify({ findings: [raw], non_issues: [] }) } }] };
    if (backfill) {
      await execute('process-report', env, [input], { selected: { report_key: report.report_key,
        source_candidates: [{ id: 's', text: 'archive validity' }] } });
      const result = await execute('backfill-finalize', env, [{}]);
      assert.equal(result[0].json.pending[0].ticket_key, 'INFR-82');
    } else {
      await execute('process-report', env, [input], { selected: { report_key: report.report_key,
        source_candidates: [{ id: 's', text: 'archive validity' }] } });
      assert.match(report.errors, /INFR-82/);
    }
    assert.deepEqual(writes, []);
  }
});

test('incidental ticket references are not promoted to originals', () => {
  const { dispositionReferences } = new Function(`${read('src/common.js')}\nreturn { dispositionReferences };`)();
  const issues = [{ id: 'id334', identifier: 'POOL-334' }, { id: 'id329', identifier: 'POOL-329' },
    { id: 'id330', identifier: 'POOL-330' }];
  // Related journal rows and incidental comment mentions are not original clauses.
  assert.equal(dispositionReferences({ claimed_original_tickets: ['POOL-334'] }, issues, 'POOL', 'pool-board'), null);
  assert.equal(dispositionReferences({ claimed_original_tickets: ['POOL-329', 'POOL-330'] }, issues, 'POOL', 'pool-board'), null);
});

test('claimed ticket existence requires one native identity without promoting the claim', () => {
  const { existingClaimedTickets } = new Function(`${read('src/common.js')}\nreturn { existingClaimedTickets };`)();
  const decision = { claimed_original_tickets: ['POOL-334', 'POOL-329', 'POOL-330', 'POOL-999'] };
  const issues = [{ identifier: 'POOL-334', id: 'one' },
    { identifier: 'POOL-329', id: 'two' }, { identifier: 'POOL-329', id: 'ambiguous' },
    { identifier: 'POOL-330' }];
  assert.deepEqual(existingClaimedTickets(decision, issues, 'POOL'), [{ key: 'POOL-334', issue_id: 'one' }]);
  assert.deepEqual(existingClaimedTickets({ claimed_original_tickets: null }, issues, 'POOL'), []);
});

test('recurrence references require a known, related fingerprint', () => {
  const helpers = new Function(`${read('src/common.js')}\nreturn { semanticCategory, validRecurrenceReference };`)();
  const report = { project_id: 'delonet-daily-report', area: 'report delivery',
    failure_mode: 'Archive missing a published report', summary: 'Report delivery degraded' };
  const prior = { project_id: 'infra', area: 'report-delivery',
    failure_mode: 'Missing valid daily report', summary: 'Report archive has missing days' };
  assert.equal(helpers.semanticCategory(report), 'infra:report-delivery:missing-or-invalid-report');
  assert.equal(helpers.validRecurrenceReference(report, prior), false); // Generic missing-report wording is not identity evidence.
  assert.equal(helpers.validRecurrenceReference(report, { project_id: 'infra', area: 'cron-jobs',
    failure_mode: 'duplicate registration', summary: 'Cron job registered twice' }), false);
  assert.equal(helpers.validRecurrenceReference(report, null), false);
  assert.equal(helpers.semanticCategory({ project_id: 'infra', area: 'hermes fleet health',
    failure_mode: 'Nine gateway units unknown to systemd or inactive',
    summary: 'Hermes gateways are not running' }), 'infra:hermes-gateway:units-not-running');
});

test('archive-validity recurrence handles asymmetric wording without declaring archives absent', () => {
  const { validRecurrenceReference } = new Function(`${read('src/common.js')}\nreturn { validRecurrenceReference };`)();
  const prior = { project_id: 'infra', area: 'report delivery',
    failure_mode: 'Completion claims delivery without a valid archived report',
    summary: 'Completion claims disagree with the archive' };
  const current = { project_id: 'infra', area: 'report delivery',
    failure_mode: 'Completion claims delivery without a valid archived report',
    summary: 'Reconcile invalid archived reports against completion claims' };
  assert.equal(validRecurrenceReference(current, prior), true);
  const checksum = { ...current, summary: 'Completion claims delivery without a valid archived report because checksum validation fails' };
  const timezone = { ...prior, summary: 'Completion claims delivery without a valid archived report because timezone selection fails' };
  assert.equal(validRecurrenceReference(checksum, timezone), false);
  assert.equal(validRecurrenceReference(checksum, prior), false);
  assert.equal(validRecurrenceReference({ ...current, summary: `${current.failure_mode} with digest verification failure` },
    { ...prior, summary: `${prior.failure_mode} with encryption key failure` }), false);
  assert.equal(validRecurrenceReference({ ...current, failure_mode: 'Completion claims delivery without a valid archived report due to checksum mismatch' },
    { ...prior, failure_mode: 'Completion claims delivery without a valid archived report due to wrong timezone' }), false);
  assert.equal(validRecurrenceReference(current, null), false);
  assert.equal(validRecurrenceReference(current, { project_id: 'infra', area: 'cron-jobs',
    failure_mode: 'duplicate cron registration' }), false);
});

test('a rejected reference is not filed while other findings still proceed', async () => {
  const env = store(['reports', 'findings', 'occurrences']);
  env.data.get('dev_journal_reports').push({ report_key: '2026-12-10:gen', report_date: '2026-12-10',
    backfill: true, payload: JSON.stringify({ markdown: '# Journal' }) });
  const invalid = { project_id: 'infra', area: 'worker', failure_mode: 'worker unhealthy',
    status: 'open', summary: 'Worker unhealthy', evidence: ['Worker unhealthy'],
    existing_fingerprint: 'infra:unknown:missing', source_ids: ['one'] };
  const independent = { project_id: 'infra', area: 'storage', failure_mode: 'storage full',
    status: 'open', summary: 'Storage full', evidence: ['Storage full'], source_ids: ['two'] };
  const input = { choices: [{ message: { content: JSON.stringify({ findings: [invalid, independent], non_issues: [] }) } }] };
  const out = await execute('process-report', env, [input], { selected: {
    report_key: '2026-12-10:gen', source_candidates: [{ id: 'one', text: 'Worker unhealthy' },
      { id: 'two', text: 'Storage full' }],
  } });
  assert.equal(out[0].json.status, 'partial');
  assert.match(out[0].json.errors.join('\n'), /Unverified recurrence reference infra:unknown:missing/);
  assert.deepEqual(env.data.get('dev_journal_occurrences').map((row) => row.summary), ['Storage full']);
});

test('closed monthly rollup uses weekly day slices and includes missing archive days', async () => {
  const env = store(['reports', 'occurrences', 'rollups']);
  const report = { sections: [{ id: 'summary', body: 'A daily summary' }] };
  for (const date of ['2026-08-30', '2026-08-31', '2026-09-01']) {
    env.data.get('dev_journal_reports').push({ report_key: `${date}:gen`, report_date: date,
      received_at: `${date}T06:00:00Z`, content_sha256: date, payload: JSON.stringify({ report }) });
  }
  env.data.get('dev_journal_occurrences').push({ occurrence_id: 'triage:1',
    fingerprint: 'infra:dev-activity:unclassified', report_date: '2026-08-31',
    project_id: 'infra', area: 'dev-activity', failure_mode: 'unclassified',
    summary: 'Triage Dev Journal finding: git scope is all-refs', status: 'triage' });
  const RealDate = Date;
  const FixedDate = class extends RealDate {
    constructor(...args) { super(...(args.length ? args : ['2026-09-08T12:00:00Z'])); }
  };
  const fn = new AsyncFunction('helpers', '$input', 'ctx', 'Date', code('rollup'));
  const out = await fn(env.helpers, { all: () => [{ json: {} }], first: () => ({ json: {} }) }, {}, FixedDate);
  assert.ok(out[0].json.weekly_updated >= 1);
  const month = env.data.get('dev_journal_rollups').find((r) => r.period_key === 'monthly:2026-08');
  assert.ok(month);
  const days = JSON.parse(month.day_slices);
  assert.equal(days.length, 31);
  assert.ok(days.every((slice) => slice.date.startsWith('2026-08')));
  assert.equal(days.find((slice) => slice.date === '2026-08-29').present, false);
  assert.match(month.content, /Triage observations: 1/);
  assert.match(month.content, /Unclassified observations:/);
  assert.doesNotMatch(month.content, /infra:dev-activity:unclassified: 1 day/);
});

test('unmatched source routes to Infra and a replay does not create a second ticket or comment', async () => {
  const env = store(['reports', 'findings', 'occurrences']);
  const date = '2026-09-23';
  const reportKey = `${date}:gen`;
  env.data.get('dev_journal_reports').push({ report_key: reportKey, report_date: date,
    source_event_id: 'evt-1', run_id: 'run-1', generation_id: 'gen', status: 'processing',
    backfill: false, payload: JSON.stringify({ markdown: '# Full journal',
      report: { report_date: date }, collector_facts: [] }), errors: '[]' });
  const issues = [], comments = [];
  env.helpers.httpRequestWithAuthentication = async (_credentialType, request) => {
    env.calls.plane ??= [];
    env.calls.plane.push(request);
    const { url, method } = request;
    if (url.endsWith('/states/')) return { results: [
      { id: 'backlog', name: 'Backlog', group: 'backlog' },
      { id: 'done', name: 'Done', group: 'completed' },
    ] };
    if (url.endsWith('/labels/')) return { results: [{ id: 'agent-label', name: 'agent-filed' }, { id: 'human', name: 'lifecycle:human' }] };
    if (url.endsWith('/issues/') && method === 'GET') return { results: issues };
    if (url.endsWith('/issues/') && method === 'POST') {
      assert.deepEqual(request.body.labels, ['agent-label']);
      const created = { id: 'issue-1', sequence_id: 42, state: 'backlog', labels: ['agent-label'],
        description_html: request.body.description_html };
      issues.push(created);
      return created;
    }
    if (url.endsWith('/comments/') && method === 'GET') return { results: comments };
    if (url.endsWith('/comments/') && method === 'POST') {
      comments.push({ comment_html: request.body.comment_html });
      return { id: `comment-${comments.length}` };
    }
    throw new Error(`Unexpected Plane ${method} ${url}`);
  };
  const llm = { choices: [{ message: { content: JSON.stringify({ findings: [{
    project_id: 'james-brennan', area: 'credential-broker', failure_mode: 'rejects-github-token',
    status: 'open', severity: 'high', summary: 'Credential broker rejects GitHub token',
    evidence: ['Broker rejected the token'], source_ids: ['needs-you:1'],
  }], non_issues: [] }) } }] };
  const ctx = { selected: { report_key: reportKey,
    source_candidates: [{ id: 'needs-you:1', text: 'Broker rejected the token' }] } };
  const first = await execute('process-report', env, [llm], ctx);
  assert.equal(first[0].json.status, 'complete');
  assert.equal(issues.length, 1);
  assert.equal(comments.length, 1);
  assert.ok(env.calls.plane.find((request) => request.method === 'POST' &&
    request.url.endsWith('/issues/')).url.includes('/projects/infra-board/'));
  assert.equal(env.data.get('dev_journal_occurrences')[0].project_id, 'james-brennan');
  await execute('process-report', env, [llm], ctx);
  assert.equal(issues.length, 1);
  assert.equal(comments.length, 1);
  assert.equal(env.data.get('dev_journal_occurrences').length, 1);
});

test('uncovered collector caveat stays in triage without Plane ticket or incident event', async () => {
  const env = store(['reports', 'findings', 'occurrences']);
  const date = '2026-09-23';
  env.data.get('dev_journal_reports').push({ report_key: `${date}:gen`, report_date: date,
    source_event_id: 'evt-1', status: 'processing', backfill: false,
    payload: JSON.stringify({ markdown: '# Journal', report: {}, collector_facts: [] }), errors: '[]' });
  env.helpers.httpRequestWithAuthentication = async () => {
    throw new Error('Plane must not be called for unclassified observations');
  };
  const llm = { choices: [{ message: { content: JSON.stringify({ findings: [], non_issues: [] }) } }] };
  const result = await execute('process-report', env, [llm], { selected: {
    report_key: `${date}:gen`, source_candidates: [{ id: 'collector:dev-activity:caveat:1',
      text: 'git scope is all-refs' }],
  } });
  assert.equal(result[0].json.status, 'complete');
  assert.match(result[0].json.final_markdown, /Triage observations: 1/);
  assert.equal(env.data.get('dev_journal_findings')[0].status, 'triage');
  assert.equal(env.data.get('dev_journal_occurrences')[0].status, 'triage');
  assert.deepEqual(await execute('incident-outbox', env, [{}]), []);
});

test('streamed extractor answer is read from the SSE text n8n hands over', async () => {
  const date = '2026-09-23';
  const run = async (llm) => {
    const env = store(['reports', 'findings', 'occurrences']);
    env.data.get('dev_journal_reports').push({ report_key: `${date}:gen`, report_date: date,
      source_event_id: 'evt-1', status: 'processing', backfill: false,
      payload: JSON.stringify({ markdown: '# Journal', report: {}, collector_facts: [] }), errors: '[]' });
    const result = await execute('process-report', env, [llm], { selected: {
      report_key: `${date}:gen`, source_candidates: [{ id: 'needs-you:1', text: 'nothing to do' }],
    } });
    return result[0].json;
  };
  const answer = JSON.stringify({ findings: [], non_issues: [{ source_id: 'needs-you:1', reason: 'informational' }] });
  const chunk = (delta) => `data: ${JSON.stringify({ object: 'chat.completion.chunk', choices: [{ index: 0, delta }] })}`;
  const sse = [': heartbeat', chunk({ role: 'assistant', reasoning_content: 'thinking' }),
    chunk({ content: answer.slice(0, 20) }), '', chunk({ content: answer.slice(20) }), 'data: [DONE]', ''].join('\n');
  const streamed = await run({ data: sse });
  assert.equal(streamed.status, 'complete');
  assert.doesNotMatch(streamed.final_markdown, /extraction pending/i);
  const errored = await run({ data: `data: ${JSON.stringify({ error: { message: 'upstream gone' } })}\n\n` });
  assert.match(errored.final_markdown, /Issue extraction pending: .*upstream gone/);
  const jsonText = await run({ data: JSON.stringify({ choices: [{ message: { content: answer } }] }) });
  assert.equal(jsonText.status, 'complete');
});

test('07:00 deadline targets yesterday and sends one missing-report alert', async () => {
  const env = store(['reports', 'occurrences']);
  const fixed = new Date('2026-09-24T11:00:00Z').getTime();
  const RealDate = Date;
  const FixedDate = class extends RealDate {
    constructor(...args) { super(...(args.length ? args : [fixed])); }
    static now() { return fixed; }
  };
  const fn = new AsyncFunction('helpers', '$input', 'ctx', 'Date', code('deadline-mail'));
  const input = { all: () => [{ json: {} }], first: () => ({ json: {} }) };
  const first = await fn(env.helpers, input, {}, FixedDate);
  assert.equal(first[0].json.report_date, '2026-09-23');
  assert.match(first[0].json.email.subject, /report missing/);
  assert.equal(env.data.get('dev_journal_reports')[0].report_key, '2026-09-23:missing');
  assert.ok(env.calls.http.some((request) => request.url.endsWith('/daily/2026-09-23')));
  await execute('record-email', env, [{ id: 'resend-id' }], { mail: first[0].json });
  assert.deepEqual(await fn(env.helpers, input, {}, FixedDate), []);
});

test('partial mail slot ignores diagnostic churn (observed executions 583338/583558)', async () => {
  const env = store(['reports']);
  const row = { report_key: '2026-10-24:c3fe75fa68ad44fba61754384e9d8320',
    report_date: '2026-10-24', content_sha256: '7029aa34259045adf31e7cda992d3768924001620ba65a45d8bb17fca005b38a',
    email_id: '01a1a3cb-c2d3-7039-857e-58a25efcfe96', email_hash: 'bff04773', errors: '[]' };
  env.data.get('dev_journal_reports').push(row);
  assert.deepEqual(await execute('prepare-email', env, [{ ...row, status: 'partial',
    final_markdown: 'Changed rate-limit errors/order', email_hash: 'c9f370b2' }]), []);
});

test('one initial partial, one completion; different generation remains deliverable', async () => {
  const env = store(['reports']);
  const row = { report_key: '2026-10-24:gen1', report_date: '2026-10-24',
    content_sha256: 'abc', errors: '[]', status: 'partial' };
  env.data.get('dev_journal_reports').push(row);
  const prepare = (status, text = status) => execute('prepare-email', env,
    [{ report_key: row.report_key, report_date: row.report_date, status, final_markdown: text }]);
  const first = (await prepare('partial'))[0].json;
  await execute('record-email', env, [{ id: 'partial-id' }], { mail: first });
  assert.deepEqual(await prepare('partial', 'different'), []);
  const completion = (await prepare('complete'))[0].json;
  assert.notEqual(first.mail_key, completion.mail_key);
  assert.match(completion.email.subject, /^Updated:/);
  await execute('record-email', env, [{ id: 'complete-id' }], { mail: completion });
  assert.deepEqual(await prepare('complete', 'model reordered same outcome'), []);
  assert.deepEqual(await prepare('partial', 'later transient failure'), []);
  const correction = { ...row, report_key: '2026-10-24:gen2', content_sha256: 'def',
    email_id: '', email_hash: '', email_phase: '', pending_email: '' };
  env.data.get('dev_journal_reports').push(correction);
  const newMail = await execute('prepare-email', env, [{ ...correction, status: 'complete', final_markdown: 'Correction' }]);
  assert.equal(newMail.length, 1);
  assert.notEqual(newMail[0].json.mail_key, completion.mail_key);
});

test('provider failure/restart replays frozen payload and key, not changing markdown', async () => {
  let env = store(['reports']);
  const row = { report_key: '2026-10-24:gen1', report_date: '2026-10-24', errors: '[]' };
  env.data.get('dev_journal_reports').push(row);
  const processed = { ...row, status: 'partial', final_markdown: 'original' };
  const first = (await execute('prepare-email', env, [processed]))[0].json;
  assert.ok(row.pending_email);
  await execute('record-email', env, [{ error: 'timeout' }], { mail: first });
  assert.equal(row.email_id, undefined);
  const saved = structuredClone(env.data.get('dev_journal_reports'));
  env = store(['reports']); env.data.set('dev_journal_reports', saved);
  const retry = (await execute('prepare-email', env, [{ ...processed, status: 'complete', final_markdown: 'changed' }]))[0].json;
  assert.deepEqual(retry, first);
  await execute('record-email', env, [{ id: 'accepted' }], { mail: retry });
  assert.equal(env.data.get('dev_journal_reports')[0].pending_email, '');
});

test('legacy completion and backfill remain quiet; completed partial receipt gets selected', async () => {
  const env = store(['reports', 'findings']);
  const row = { report_key: '2026-10-24:gen1', report_date: '2026-10-24',
    generation_id: 'gen1', email_id: 'old', email_phase: 'complete', status: 'complete',
    payload: JSON.stringify({ markdown: '# Journal', report: {}, collector_facts: [] }) };
  env.data.get('dev_journal_reports').push(row);
  assert.deepEqual(await execute('select-report', env, [{}]), []);
  assert.deepEqual(await execute('prepare-email', env, [{ ...row, final_markdown: 'same' }]), []);
  row.email_phase = 'partial';
  assert.equal((await execute('select-report', env, [{}])).length, 1);
  assert.deepEqual(await execute('prepare-email', env, [{ ...row, backfill: true }]), []);
});

test('all four journal clocks are inactive POST webhooks paired with disabled Candybar manifests', () => {
  for (const lane of ['processor', 'deadline', 'incidents', 'rollups']) {
    const wf = JSON.parse(read(`${lane}.workflow.json`));
    assert.equal(wf.active, false);
    assert.ok(!wf.nodes.some(n => /scheduleTrigger|\.cron$/.test(n.type)));
    const webhook = wf.nodes.find(n => n.type === 'n8n-nodes-base.webhook');
    assert.equal(webhook.parameters.httpMethod, 'POST');
    assert.equal(webhook.parameters.path, `candybar/dev-journal-${lane}`);
    assert.equal(webhook.parameters.responseMode, 'lastNode');
    assert.match(read(`candybar/${lane}/candybar.toml`), /enabled = false/);
    assert.match(read(`candybar/${lane}/candybar.toml`), /kind = "n8n"/);
  }
  const processor = JSON.parse(read('processor.workflow.json'));
  assert.equal(processor.nodes.find(n => n.name === 'Claim one report and prepare extraction').parameters.operation, 'selectReport');
});

test('deadline and processor share a frozen partial slot, then allow completion', async () => {
  const env = store(['reports', 'occurrences']);
  const row = { report_key: '2026-09-23:gen', report_date: '2026-09-23', generation_id: 'gen',
    content_sha256: 'a', status: 'partial', errors: '["old error"]',
    payload: JSON.stringify({ markdown: '# Journal', report: {} }) };
  env.data.get('dev_journal_reports').push(row);
  const RealDate = Date;
  const FixedDate = class extends RealDate {
    constructor(...args) { super(...(args.length ? args : ['2026-09-24T11:00:00Z'])); }
    static now() { return new RealDate('2026-09-24T11:00:00Z').getTime(); }
  };
  const fn = new AsyncFunction('helpers', '$input', 'ctx', 'Date', code('deadline-mail'));
  const deadline = await fn(env.helpers, { first: () => ({ json: {} }) }, {}, FixedDate);
  const processed = { ...row, status: 'partial', final_markdown: '# Changed diagnostics' };
  const processor = await execute('prepare-email', env, [processed]);
  assert.deepEqual(processor, deadline);
  await execute('record-email', env, [{ id: 'deadline-id' }], { mail: deadline[0].json });
  assert.deepEqual(await execute('prepare-email', env, [processed]), []);
  assert.equal((await execute('prepare-email', env, [{ ...processed, status: 'complete' }])).length, 1);
});

test('both writers refuse marker matches that conflict with stored ticket identity', async () => {
  for (const backfill of [false, true]) {
    const env = store(['reports', 'findings', 'occurrences']);
    const date = '2026-12-05', fp = 'infra:storage:checksum-verification-failure';
    const finding = { fingerprint: fp, project_id: 'infra', area: 'storage',
      failure_mode: 'checksum verification failure', summary: 'checksum verification failure',
      status: 'open', severity: 'high', board_id: 'infra-board', ticket_id: 'one',
      ticket_key: 'INFR-1', first_seen: date, last_seen: date, last_occurrence_id: 'prior' };
    const report = { report_key: `${date}:g`, report_date: date, backfill,
      status: backfill ? 'complete' : 'processing', payload: JSON.stringify({ markdown: '# Journal' }), errors: '[]' };
    env.data.get('dev_journal_reports').push(report);
    env.data.get('dev_journal_findings').push(finding);
    env.data.get('dev_journal_occurrences').push({ occurrence_id: 'prior', fingerprint: fp,
      report_date: date, ticket_key: 'INFR-1', evidence: '["checksum failed"]' });
    const writes = [];
    env.helpers.httpRequestWithAuthentication = async (_auth, req) => {
      if (req.method !== 'GET') { writes.push(req); throw new Error('Plane write forbidden'); }
      if (req.url.endsWith('/states/')) return [{ id: 'open', group: 'started' }];
      if (req.url.endsWith('/labels/')) return [{ id: 'human', name: 'lifecycle:human' }];
      if (req.url.endsWith('/issues/')) return [{ id: 'two', identifier: 'INFR-2', state: 'open',
        labels: [], description_html: `[dev-journal:${fp}]` }];
      if (req.url.endsWith('/comments/')) return [];
      throw new Error('Unexpected Plane request');
    };
    if (backfill) {
      const result = await execute('backfill-finalize', env, [{}]);
      assert.match(result[0].json.pending[0].reason, /stored ticket identity/);
    } else {
      const raw = { ...finding, evidence: ['checksum failed'], source_ids: ['source'], existing_fingerprint: fp };
      const input = { choices: [{ message: { content: JSON.stringify({ findings: [raw], non_issues: [] }) } }] };
      const result = await execute('process-report', env, [input], { selected: {
        report_key: report.report_key, source_candidates: [{ id: 'source', text: 'checksum failed' }] } });
      assert.equal(result[0].json.status, 'partial');
      assert.match(report.errors, /stored ticket identity/);
    }
    assert.equal(finding.ticket_id, 'one');
    assert.equal(finding.ticket_key, 'INFR-1');
    assert.equal(env.data.get('dev_journal_occurrences')[0].ticket_key, 'INFR-1');
    assert.deepEqual(writes, []);
  }
});

test('conflicting open-ticket disposition is unresolved in both writers', async () => {
  for (const backfill of [false, true]) {
    const env = store(['reports', 'findings', 'occurrences']);
    const date = '2026-12-05', fp = 'infra:storage:checksum-verification-failure';
    const finding = { fingerprint: fp, project_id: 'infra', area: 'storage',
      failure_mode: 'checksum verification failure', summary: 'checksum verification failure',
      status: 'open', severity: 'high', board_id: 'infra-board', ticket_id: 'one',
      ticket_key: 'INFR-1', first_seen: date, last_seen: date, last_occurrence_id: 'prior' };
    const report = { report_key: `${date}:g`, report_date: date, backfill,
      status: backfill ? 'complete' : 'processing', payload: JSON.stringify({ markdown: '# Journal' }), errors: '[]' };
    env.data.get('dev_journal_reports').push(report);
    env.data.get('dev_journal_findings').push(finding);
    env.data.get('dev_journal_occurrences').push({ occurrence_id: 'prior', fingerprint: fp,
      report_date: date, ticket_key: 'INFR-1', evidence: '["checksum failed"]' });
    const writes = [];
    env.helpers.httpRequestWithAuthentication = async (_auth, req) => {
      if (req.method !== 'GET') { writes.push(req); throw new Error('Plane write forbidden'); }
      if (req.url.endsWith('/states/')) return [{ id: 'open', group: 'started' }];
      if (req.url.endsWith('/labels/')) return [{ id: 'human', name: 'lifecycle:human' }];
      if (req.url.endsWith('/issues/')) return [{ id: 'one', identifier: 'INFR-1', state: 'open',
        labels: [], description_html: `[dev-journal:${fp}]` }];
      if (req.url.endsWith('/comments/')) return [{ id: 'a', comment_html: 'Owner confirmed: fixed in production.' },
        { id: 'b', comment_html: 'Owner reports the issue continues to fail.' }];
      throw new Error('Unexpected Plane request');
    };
    if (backfill) {
      const result = await execute('backfill-finalize', env, [{}]);
      assert.match(result[0].json.pending[0].reason, /disposition evidence/);
    } else {
      const raw = { ...finding, evidence: ['checksum failed'], source_ids: ['source'], existing_fingerprint: fp };
      const input = { choices: [{ message: { content: JSON.stringify({ findings: [raw], non_issues: [] }) } }] };
      const result = await execute('process-report', env, [input], { selected: {
        report_key: report.report_key, source_candidates: [{ id: 'source', text: 'checksum failed' }] } });
      assert.equal(result[0].json.status, 'partial');
      assert.match(report.errors, /disposition evidence/);
    }
    assert.equal(finding.ticket_key, 'INFR-1');
    assert.deepEqual(writes, []);
  }
});

test('both writers attach an open issue with an ordinary repair-log comment', async () => {
  for (const backfill of [false, true]) {
    const env = store(['reports', 'findings', 'occurrences']);
    const date = '2026-12-05', fp = 'infra:storage:checksum-verification-failure';
    const finding = { fingerprint: fp, project_id: 'infra', area: 'storage',
      failure_mode: 'checksum verification failure', summary: 'checksum verification failure',
      status: 'open', severity: 'high', board_id: 'infra-board', ticket_id: 'one',
      ticket_key: 'INFR-1', first_seen: date, last_seen: date, last_occurrence_id: 'prior' };
    const report = { report_key: `${date}:g`, report_date: date, backfill,
      status: backfill ? 'complete' : 'processing', payload: JSON.stringify({ markdown: '# Journal' }), errors: '[]' };
    env.data.get('dev_journal_reports').push(report);
    env.data.get('dev_journal_findings').push(finding);
    env.data.get('dev_journal_occurrences').push({ occurrence_id: 'prior', fingerprint: fp,
      report_date: date, ticket_key: 'INFR-1', evidence: '["checksum failed"]' });
    const writes = [];
    env.helpers.httpRequestWithAuthentication = async (_auth, req) => {
      if (req.method === 'POST' && req.url.endsWith('/comments/')) { writes.push(req); return {}; }
      if (req.method !== 'GET') throw new Error('unexpected fake write');
      if (req.url.endsWith('/states/')) return [{ id: 'open', group: 'started' }];
      if (req.url.endsWith('/labels/')) return [{ id: 'human', name: 'lifecycle:human' }];
      if (req.url.endsWith('/issues/')) return [{ id: 'one', identifier: 'INFR-1', state: 'open',
        labels: [], description_html: `[dev-journal:${fp}]` }];
      if (req.url.endsWith('/comments/')) return [{ id: 'a', comment_html: 'Repair logs attached for investigation.' }];
      throw new Error('Unexpected Plane request');
    };
    if (backfill) {
      const result = await execute('backfill-finalize', env, [{}]);
      assert.equal(result[0].json.attached, 1);
      assert.deepEqual(result[0].json.pending, []);
      assert.equal(writes.length, 0);
    } else {
      const raw = { ...finding, evidence: ['checksum failed'], source_ids: ['source'], existing_fingerprint: fp };
      const input = { choices: [{ message: { content: JSON.stringify({ findings: [raw], non_issues: [] }) } }] };
      const result = await execute('process-report', env, [input], { selected: {
        report_key: report.report_key, source_candidates: [{ id: 'source', text: 'checksum failed' }] } });
      assert.equal(result[0].json.status, 'complete');
      assert.equal(writes.length, 1);
    }
    assert.equal(finding.ticket_key, 'INFR-1');
  }
});

test('conflicting source references in merged findings fail closed', async () => {
  const env = store(['reports', 'findings', 'occurrences']);
  const date = '2026-12-05', reportKey = `${date}:g`;
  env.data.get('dev_journal_reports').push({ report_key: reportKey, report_date: date, backfill: true,
    status: 'processing', payload: JSON.stringify({ markdown: '# Journal' }), errors: '[]' });
  const raw = (id, key) => ({ project_id: 'infra', area: 'storage', failure_mode: 'checksum verification failure',
    summary: 'checksum verification failure', status: 'open', severity: 'high', evidence: [`failure ${id}`],
    source_ids: [id], existing_ticket_key: key });
  const input = { choices: [{ message: { content: JSON.stringify({ findings: [raw('a', 'INFR-1'), raw('b', 'INFR-2')], non_issues: [] }) } }] };
  const result = await execute('process-report', env, [input], { selected: { report_key: reportKey,
    source_candidates: [{ id: 'a', text: 'failure a' }, { id: 'b', text: 'failure b' }] } });
  assert.equal(result[0].json.status, 'partial');
  assert.match(env.data.get('dev_journal_reports')[0].errors, /Conflicting source metadata/);
  assert.deepEqual(env.data.get('dev_journal_occurrences'), []);
});

test('merged source observations survive normal backfill extraction and finalizer', async () => {
  const env = store(['reports', 'findings', 'occurrences']);
  const date = '2026-12-05', reportKey = `${date}:g`;
  env.data.get('dev_journal_reports').push({ report_key: reportKey, report_date: date, backfill: true,
    status: 'processing', payload: JSON.stringify({ markdown: '# Journal' }), errors: '[]' });
  const raw = (id) => ({ project_id: 'infra', area: 'storage', failure_mode: 'checksum verification failure',
    summary: 'checksum verification failure', status: 'open', severity: 'high', evidence: [`failure ${id}`], source_ids: [id] });
  const candidates = ['a', 'b'].map((id) => ({ id, source_id: `collector-${id}`,
    observed_at: `2026-12-05T12:0${id === 'a' ? 1 : 2}:00Z`, text: `failure ${id}` }));
  const input = { choices: [{ message: { content: JSON.stringify({ findings: [raw('a'), raw('b')], non_issues: [] }) } }] };
  await execute('process-report', env, [input], { selected: { report_key: reportKey, source_candidates: candidates } });
  const occurrence = env.data.get('dev_journal_occurrences')[0];
  const readSource = () => JSON.parse(JSON.parse(occurrence.evidence).find((v) => v.startsWith('[reconciliation-source] ')).slice('[reconciliation-source] '.length));
  assert.deepEqual(readSource().source_observations, candidates);
  env.helpers.httpRequestWithAuthentication = async (_auth, req) => {
    if (req.url.endsWith('/states/')) return [{ id: 'backlog', group: 'backlog' }];
    if (req.url.endsWith('/labels/')) return [{ id: 'agent', name: 'agent-filed' }, { id: 'human', name: 'lifecycle:human' }];
    if (req.url.endsWith('/issues/') && req.method === 'GET') return [];
    if (req.url.endsWith('/issues/') && req.method === 'POST') return { id: 'created', sequence_id: 1 };
    throw new Error('unexpected request');
  };
  const out = await execute('backfill-finalize', env, [{}]);
  assert.equal(out[0].json.created, 1);
  assert.deepEqual(readSource().source_observations, candidates);
});

test('one report can create separate stable episodes from two distinct source observations', async () => {
  for (const backfill of [false, true]) {
    const env = store(['reports', 'findings', 'occurrences']);
    const date = '2026-12-07', fp = 'infra:storage:checksum-verification-failure';
    const report = { report_key: `${date}:g`, source_event_id: 'multi-source', report_date: date, backfill,
      status: backfill ? 'complete' : 'processing', payload: JSON.stringify({ markdown: '# Journal', report: { generated_at: '2026-12-07T12:00:00Z' } }), errors: '[]' };
    env.data.get('dev_journal_reports').push(report);
    const old = { fingerprint: fp, project_id: 'infra', area: 'storage', failure_mode: 'checksum verification failure',
      summary: 'checksum verification failure', status: 'open', severity: 'high', board_id: 'infra-board',
      ticket_id: 'old', ticket_key: 'INFR-1', first_seen: '2026-12-05', last_seen: date, last_occurrence_id: 'prior' };
    env.data.get('dev_journal_findings').push(old);
    const candidates = ['111', '222'].map((id, i) => ({ id: `collector:storage:caveat:${i}`,
      text: `checksum verification failure event_id=evt-${id} occurred at 2026-12-07T10:0${i}:00Z` }));
    env.data.get('dev_journal_occurrences').push({ occurrence_id: 'prior', fingerprint: fp, report_date: date, source_event_id: 'multi-source',
      evidence: JSON.stringify([...candidates.map((c) => c.text), `[reconciliation-source] ${JSON.stringify({ source_observations: candidates })}`]) });
    const issues = [{ id: 'old', identifier: 'INFR-1', state: 'done', completed_at: '2026-12-06T00:00:00Z',
      labels: [], description_html: `[dev-journal:${fp}]` }];
    const posts = [], comments = new Map();
    env.helpers.httpRequestWithAuthentication = async (_auth, req) => {
      if (req.url.endsWith('/states/')) return [{ id: 'done', group: 'completed' }, { id: 'backlog', group: 'backlog' }];
      if (req.url.endsWith('/labels/')) return [{ id: 'human', name: 'lifecycle:human' }, { id: 'agent', name: 'agent-filed' }];
      if (req.url.endsWith('/issues/') && req.method === 'GET') return issues;
      if (req.url.endsWith('/issues/') && req.method === 'POST') {
        posts.push(req.body); const item = { id: `new-${posts.length}`, identifier: `INFR-${posts.length + 1}`,
          state: 'backlog', labels: ['agent'], description_html: req.body.description_html }; issues.push(item); return item;
      }
      if (req.url.endsWith('/comments/') && req.method === 'GET') return comments.get(req.url) || [];
      if (req.url.endsWith('/comments/') && req.method === 'POST') {
        const all = comments.get(req.url) || []; all.push({ comment_html: req.body.comment_html }); comments.set(req.url, all); return {};
      }
      throw new Error('Unexpected Plane request');
    };
    const raw = { ...old, evidence: candidates.map((c) => c.text), source_ids: candidates.map((c) => c.id), existing_fingerprint: fp };
    const input = { choices: [{ message: { content: JSON.stringify({ findings: [raw], non_issues: [] }) } }] };
    for (let i = 0; i < 2; i++) {
      if (backfill) await execute('backfill-finalize', env, [{}]);
      else await execute('process-report', env, [input], { selected: { report_key: report.report_key, source_candidates: candidates } });
    }
    assert.equal(posts.length, 2, `backfill=${backfill}`);
    assert.ok(posts.some((body) => body.description_html.includes('evt-111')));
    assert.ok(posts.some((body) => body.description_html.includes('evt-222')));
    assert.equal(env.data.get('dev_journal_findings').filter((row) => row.fingerprint.includes(':episode:')).length, 2);
  }
});

test('both actual writers enforce immutable report time and retain untrusted disposition as a claim', async () => {
  for (const backfill of [false, true]) for (const scenario of ['good', 'future', 'after-snapshot', 'bad-date', 'no-bound', 'future-bound', 'equal-terminal', 'forged']) {
    const env = store(['reports', 'findings', 'occurrences']);
    const date = '2026-12-07', fp = 'infra:storage:checksum-verification-failure';
    const stamp = ({ future: '2099-12-07T10:00:00Z', 'after-snapshot': '2026-12-07T13:00:00Z',
      'bad-date': '2026-02-30T10:00:00Z', 'equal-terminal': '2026-12-06T00:00:00Z', forged: '2026-12-06T00:00:00Z' })[scenario] || '2026-12-07T10:00:00Z';
    const text = `checksum verification failure event_id=evt-123 occurred at ${stamp}`;
    const generated_at = scenario === 'no-bound' ? undefined : scenario === 'future-bound' ? '2099-12-07T12:00:00Z' : '2026-12-07T12:00:00Z';
    const report = { report_key: `${date}:g`, source_event_id: 'source-g', report_date: date, backfill, status: 'pending',
      payload: JSON.stringify({ markdown: '# Journal', report: { generated_at, sections: [] }, collector_facts: [
        { id: 'storage', status: 'complete', summary: 'status', metrics: {}, caveats: [text] }] }), errors: '[]' };
    env.data.get('dev_journal_reports').push(report);
    env.data.get('dev_journal_findings').push({ fingerprint: fp, project_id: 'infra', area: 'storage',
      failure_mode: 'checksum verification failure', summary: 'checksum verification failure', status: 'open', severity: 'high',
      board_id: 'infra-board', ticket_id: 'old', ticket_key: 'INFR-1', last_seen: '2026-12-05', first_seen: '2026-12-05', last_occurrence_id: 'old-occ' });
    env.data.get('dev_journal_occurrences').push({ occurrence_id: 'old-occ', fingerprint: fp, report_date: '2026-12-05', evidence: '["old"]' });
    const issues = [{ id: 'old', identifier: 'INFR-1', state: 'done', completed_at: '2026-12-06T00:00:00Z', labels: [], description_html: `[dev-journal:${fp}]` },
      { id: 'other', identifier: 'INFR-3', state: 'done', labels: [], description_html: '' }];
    const comments = new Map(); let posts = 0;
    env.helpers.httpRequestWithAuthentication = async (_auth, req) => {
      if (req.url.endsWith('/states/')) return [{ id: 'done', group: 'completed' }, { id: 'backlog', group: 'backlog' }];
      if (req.url.endsWith('/labels/')) return [{ id: 'h', name: 'lifecycle:human' }, { id: 'a', name: 'agent-filed' }];
      if (req.url.endsWith('/issues/') && req.method === 'GET') return issues;
      if (req.url.endsWith('/issues/') && req.method === 'POST') { posts++; const issue = { id: 'new', identifier: 'INFR-9', state: 'backlog', labels: ['a'], description_html: req.body.description_html }; issues.push(issue); return issue; }
      if (req.url.endsWith('/comments/') && req.method === 'GET') return req.url.includes('/old/') && scenario === 'forged' ? [{ id: 'c', actor: 'unrelated-user', comment_html: '<p>[pm] Cancelled as superseded by INFR-3: context.</p>' }] : comments.get(req.url) || [];
      if (req.url.endsWith('/comments/') && req.method === 'POST') { comments.set(req.url, [{ comment_html: req.body.comment_html }]); return {}; }
      throw new Error('unexpected fake request');
    };
    const selected = (await execute('select-report', env, [{}]))[0].json;
    const raw = { project_id: 'infra', area: 'storage', failure_mode: 'checksum verification failure', summary: 'checksum verification failure',
      status: 'open', severity: 'high', evidence: [text], source_ids: [selected.source_candidates[0].id], existing_fingerprint: fp };
    const result = await execute('process-report', env, [{ choices: [{ message: { content: JSON.stringify({ findings: [raw], non_issues: [] }) } }] }], { selected });
    const final = backfill ? await execute('backfill-finalize', env, [{}]) : result;
    assert.equal(posts, scenario === 'good' ? 1 : 0, `${scenario} backfill=${backfill}`);
    if (scenario === 'forged') {
      const record = backfill ? final[0].json.pending[0] : JSON.parse(JSON.parse(report.errors)[0].split('reconciliation pending ')[1]);
      assert.equal(record.original_tickets, null);
      assert.deepEqual(record.disposition_references, ['INFR-3']);
      assert.equal(record.evidence[0].actor_id, 'unrelated-user');
    }
    if (scenario !== 'good') assert.ok(backfill ? final[0].json.pending.length : JSON.parse(report.errors).length);
  }
});

test('comments are single flight with independent SQLite handles, delayed visibility and timeout', async () => {
  for (const isNew of [false, true]) for (const timeout of [false, true]) {
    const dir = mkdtempSync(join(process.env.TMPDIR, 'bb80-comments-'));
    const stores = [new JournalStore(join(dir, 'db.sqlite')), new JournalStore(join(dir, 'db.sqlite'))];
    try {
      const env = store(['reports', 'findings', 'occurrences']);
      const date = '2026-12-07', fp = 'infra:storage:checksum-verification-failure', text = 'checksum verification failure';
      const report = { report_key: `${date}:g`, report_date: date, backfill: false, status: 'processing', payload: JSON.stringify({ markdown: '# Journal' }), errors: '[]' };
      env.data.get('dev_journal_reports').push(report);
      const issues = isNew ? [] : [{ id: 'old', identifier: 'INFR-1', state: 'backlog', labels: ['a'], description_html: `[dev-journal:${fp}]` }];
      if (!isNew) env.data.get('dev_journal_findings').push({ fingerprint: fp, project_id: 'infra', area: 'storage', failure_mode: text, summary: text, status: 'open', board_id: 'infra-board', ticket_id: 'old', ticket_key: 'INFR-1', last_seen: '2026-12-05' });
      let commentPosts = 0, issuePosts = 0, visible = false, saved, firstReads = 0, release;
      const gate = new Promise((resolve) => { release = resolve; });
      env.helpers.httpRequestWithAuthentication = async (_auth, req) => {
        if (req.url.endsWith('/states/')) return [{ id: 'backlog', group: 'backlog' }];
        if (req.url.endsWith('/labels/')) return [{ id: 'h', name: 'lifecycle:human' }, { id: 'a', name: 'agent-filed' }];
        if (req.url.endsWith('/issues/') && req.method === 'GET') return issues;
        if (req.url.endsWith('/issues/') && req.method === 'POST') { issuePosts++; const item = { id: 'new', identifier: 'INFR-9', state: 'backlog', labels: ['a'], description_html: req.body.description_html }; issues.push(item); return item; }
        if (req.url.endsWith('/comments/') && req.method === 'GET') {
          if (!isNew && firstReads < 2) { firstReads++; if (firstReads === 2) release(); await gate; }
          return visible && saved ? [saved] : [];
        }
        if (req.url.endsWith('/comments/') && req.method === 'POST') { commentPosts++; saved = { comment_html: req.body.comment_html }; if (timeout) throw new Error('accepted then timeout'); return {}; }
        throw new Error('unexpected fake request');
      };
      const raw = { project_id: 'infra', area: 'storage', failure_mode: text, summary: text, status: 'open', severity: 'high', evidence: [text], source_ids: ['s'], ...(isNew ? {} : { existing_fingerprint: fp }) };
      const input = [{ choices: [{ message: { content: JSON.stringify({ findings: [raw], non_issues: [] }) } }] }];
      const ctx = { selected: { report_key: report.report_key, source_candidates: [{ id: 's', text }] } };
      const writers = stores.map((s) => ({ ...env, helpers: { ...env.helpers, journalGetCommentReservation: (id) => s.getCommentReservation(id), journalReserveComment: (id, e) => s.reserveComment(id, e) } }));
      await Promise.all(writers.map((writer) => execute('process-report', writer, input, ctx)));
      await execute('process-report', writers[0], input, ctx);
      assert.equal(commentPosts, 1); assert.equal(issuePosts, isNew ? 1 : 0);
      visible = true;
      await execute('process-report', writers[1], input, ctx);
      assert.equal(commentPosts, 1);
      const occurrence = `${date}:${fp}`;
      const identity = JSON.stringify(['infra-board', isNew ? 'new' : 'old', occurrence]);
      assert.ok(stores[1].getCommentReservation(identity));
      assert.throws(() => stores[1].reserveComment(identity, 'conflict'), /identity conflict/);
    } finally { stores.forEach((s) => s.close()); rmSync(dir, { recursive: true, force: true }); }
  }
});

test('comment identity conflicts and newly human-held tickets never POST', async () => {
  for (const scenario of ['marker', 'reservation', 'held']) {
    const env = store(['reports', 'findings', 'occurrences']);
    const date = '2026-12-07', text = 'checksum verification failure', fp = 'infra:storage:checksum-verification-failure';
    env.data.get('dev_journal_reports').push({ report_key: `${date}:g`, report_date: date, backfill: false, status: 'processing', payload: JSON.stringify({ markdown: '# Journal' }), errors: '[]' });
    env.data.get('dev_journal_findings').push({ fingerprint: fp, project_id: 'infra', area: 'storage', failure_mode: text, summary: text, status: 'open', board_id: 'infra-board', ticket_id: 'old', ticket_key: 'INFR-1', last_seen: date });
    const issue = { id: 'old', identifier: 'INFR-1', state: 'backlog', labels: ['a'], description_html: `[dev-journal:${fp}]` };
    const identity = JSON.stringify(['infra-board', 'old', `${date}:${fp}`]);
    if (scenario === 'reservation') await env.helpers.journalReserveComment(identity, 'conflicting evidence');
    let reads = 0, posts = 0;
    env.helpers.httpRequestWithAuthentication = async (_auth, req) => {
      if (req.url.endsWith('/states/')) return [{ id: 'backlog', group: 'backlog' }];
      if (req.url.endsWith('/labels/')) return [{ id: 'h', name: 'lifecycle:human' }, { id: 'a', name: 'agent-filed' }];
      if (req.url.endsWith('/issues/') && req.method === 'GET') { reads++; return [{ ...issue, labels: scenario === 'held' && reads >= 3 ? ['h'] : ['a'] }]; }
      if (req.url.endsWith('/comments/') && req.method === 'GET') return scenario === 'marker' ? [{ comment_html: `<p>wrong</p><p>[dev-journal-occurrence:${date}:${fp}]</p>` }] : [];
      if (req.method === 'POST') { posts++; return {}; }
      throw new Error('unexpected fake request');
    };
    const raw = { project_id: 'infra', area: 'storage', failure_mode: text, summary: text, status: 'open', evidence: [text], source_ids: ['s'], existing_fingerprint: fp };
    const result = await execute('process-report', env, [{ choices: [{ message: { content: JSON.stringify({ findings: [raw], non_issues: [] }) } }] }], { selected: { report_key: `${date}:g`, source_candidates: [{ id: 's', text }] } });
    assert.equal(posts, 0, scenario);
    assert.equal(result[0].json.status, 'partial');
    assert.match(result[0].json.errors.join(' '), scenario === 'marker' ? /marker conflict/ : scenario === 'reservation' ? /identity conflict/ : /held/);
  }
});

test('direct complete delivery needs no partial and retries neither complete nor partial', async () => {
  const env = store(['reports']);
  const row = { report_key: '2026-10-24:gen', report_date: '2026-10-24', errors: '[]' };
  env.data.get('dev_journal_reports').push(row);
  const result = { ...row, status: 'complete', final_markdown: 'Done' };
  const first = (await execute('prepare-email', env, [result]))[0].json;
  assert.doesNotMatch(first.email.subject, /pending|Updated:/);
  await execute('record-email', env, [{ id: 'done-id' }], { mail: first });
  assert.deepEqual(await execute('prepare-email', env, [result]), []);
  assert.deepEqual(await execute('prepare-email', env, [{ ...result, status: 'partial' }]), []);
});
