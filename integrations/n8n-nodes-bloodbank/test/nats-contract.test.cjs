const assert = require('node:assert/strict');
const test = require('node:test');

const {
  buildEnvelope,
  deterministicUuid,
  publish,
  subjectFor,
  validateEnvelope,
} = require('../src/index.ts');

const COMMAND_TYPE = 'bloodbank.agent.invocation.start';
const COMMAND_ID = '550e8400-e29b-41d4-a716-446655440000';
const EVENT_ID = '6ba7b810-9dad-11d1-80b4-00c04fd430c8';

function commandOptions(overrides = {}) {
  return {
    type: COMMAND_TYPE,
    kind: 'command',
    data: {
      target_agent_id: 'bloodbank-pm',
      prompt: 'Review the current Bloodbank queue.',
      thread_id: 'thread-1',
      turn_id: 'turn-1',
      context: { priority: 'normal' },
    },
    eventId: EVENT_ID,
    commandId: COMMAND_ID,
    observedAt: '2026-09-02T12:34:56.000Z',
    ...overrides,
  };
}

test('publisher builds a complete canonical event envelope', () => {
  const eventId = deterministicUuid('plane.ticket.created:ticket-1');
  const { subject, envelope } = buildEnvelope({
    type: 'bloodbank.repo.task.created',
    kind: 'event',
    data: { repo: '33GOD', task_id: 'ticket-1', title: 'Test' },
    eventId,
    observedAt: '2026-08-26T12:34:56.000Z',
    extensions: {
      workspace: '33god',
      board_id: 'board-1',
      slug: '33GOD',
      provider_event_type: 'plane.ticket.created',
    },
  });
  assert.equal(subject, 'bloodbank.evt.repo.task.created');
  assert.equal(envelope.id, eventId);
  assert.equal(envelope.kind, 'event');
  assert.equal(envelope.domain, 'repo');
  assert.deepEqual(envelope.actor, {
    type: 'service',
    agent_id: 'bloodbank.integration.n8n',
  });
  assert.equal(envelope.ordering_key, 'repo:ticket-1');
  assert.equal(envelope.provider_event_type, 'plane.ticket.created');
  assert.equal(envelope.data.title, 'Test');
});

test('publisher builds a complete schema-valid invocation command envelope', () => {
  const first = buildEnvelope(commandOptions());
  const retry = buildEnvelope(commandOptions());

  assert.equal(first.subject, 'bloodbank.cmd.agent.invocation.start');
  assert.equal(first.envelope.subject, first.subject);
  assert.equal(first.envelope.kind, 'command');
  assert.equal(first.envelope.delivery, 'single_consumer');
  assert.equal(first.envelope.id, EVENT_ID);
  assert.equal(first.envelope.command_id, COMMAND_ID);
  assert.equal(first.envelope.correlationid, COMMAND_ID);
  assert.equal(first.envelope.causationid, null);
  assert.equal(
    first.envelope.idempotency_key,
    `agent.invocation.start:target:bloodbank-pm:command:${COMMAND_ID}`,
  );
  assert.equal(first.envelope.idempotency_key, retry.envelope.idempotency_key);
  assert.equal(
    first.envelope.dataschema,
    'apicurio://holyfields/bloodbank.agent.invocation.start/versions/1',
  );
  assert.equal(first.envelope.schemaref, 'bloodbank.agent.invocation.start.v1');
  assert.equal('ordering_key' in first.envelope, false);
  assert.doesNotThrow(() => validateEnvelope(COMMAND_TYPE, first.envelope));

  const otherTarget = buildEnvelope(commandOptions({
    data: { target_agent_id: 'research', prompt: 'Review the queue.' },
  }));
  assert.notEqual(otherTarget.envelope.idempotency_key, first.envelope.idempotency_key);
  assert.match(otherTarget.envelope.idempotency_key, /target:research:/);
});

const invalidCommandCases = [
  ['wrong type', (envelope) => { envelope.type = 'bloodbank.agent.invocation.started'; }],
  ['wrong kind', (envelope) => { envelope.kind = 'event'; }],
  ['wrong subject', (envelope) => { envelope.subject = 'bloodbank.evt.agent.invocation.start'; }],
  ['wrong delivery', (envelope) => { envelope.delivery = 'broadcast'; }],
  ['wrong dataschema', (envelope) => { envelope.dataschema = 'apicurio://wrong/schema'; }],
  ['wrong schemaref', (envelope) => { envelope.schemaref = 'bloodbank.agent.invocation.start.v2'; }],
  ['blank idempotency key', (envelope) => { envelope.idempotency_key = '   '; }],
  ['invalid envelope UUID', (envelope) => { envelope.id = 'not-a-uuid'; }],
  ['invalid command UUID', (envelope) => { envelope.command_id = 'not-a-uuid'; }],
  ['invalid correlation UUID', (envelope) => { envelope.correlationid = 'not-a-uuid'; }],
  ['invalid causation UUID', (envelope) => { envelope.causationid = 'not-a-uuid'; }],
  ['invalid calendar date', (envelope) => { envelope.time = '2026-02-30T12:00:00Z'; }],
  ['missing target', (envelope) => { delete envelope.data.target_agent_id; }],
  ['missing prompt', (envelope) => { delete envelope.data.prompt; }],
  ['blank target', (envelope) => { envelope.data.target_agent_id = '   '; }],
  ['blank prompt', (envelope) => { envelope.data.prompt = '   '; }],
  ['blank thread ID', (envelope) => { envelope.data.thread_id = '   '; }],
  ['non-object context', (envelope) => { envelope.data.context = ['not', 'an', 'object']; }],
  ['malformed actor', (envelope) => { envelope.actor = { type: 'service' }; }],
  ['missing envelope ID', (envelope) => { delete envelope.id; }],
  ['missing command ID', (envelope) => { delete envelope.command_id; }],
  ['missing correlation ID', (envelope) => { delete envelope.correlationid; }],
  ['missing causation ID', (envelope) => { delete envelope.causationid; }],
];

for (const [label, mutate] of invalidCommandCases) {
  test(`full command schema rejects ${label}`, () => {
    const { envelope } = buildEnvelope(commandOptions());
    mutate(envelope);
    assert.throws(
      () => validateEnvelope(COMMAND_TYPE, envelope),
      /schema validation failed/,
    );
  });
}

test('invalid command input fails before a NATS connection or publish', async () => {
  assert.equal(publish.length, 2, 'publish exposes its bounded connector seam');
  let connectCalls = 0;
  const connectNats = async () => {
    connectCalls += 1;
    throw new Error('NATS must not be reached');
  };

  await assert.rejects(
    publish(commandOptions({ observedAt: '2026-02-30T12:00:00Z' }), connectNats),
    /schema validation failed/,
  );
  await assert.rejects(
    publish(commandOptions({ kind: 'event' }), connectNats),
    /schema validation failed/,
  );
  await assert.rejects(
    publish(commandOptions({
      data: {
        target_agent_id: 'bloodbank-pm',
        prompt: 'Review the queue.',
        context: 'not-an-object',
      },
    }), connectNats),
    /schema validation failed/,
  );
  assert.equal(connectCalls, 0);
});

test('subject generation distinguishes events, commands, and replies', () => {
  const type = 'bloodbank.agent.invocation.start';
  assert.equal(subjectFor(type, 'event'), 'bloodbank.evt.agent.invocation.start');
  assert.equal(subjectFor(type, 'command'), 'bloodbank.cmd.agent.invocation.start');
  assert.equal(subjectFor(type, 'reply'), 'bloodbank.rpy.agent.invocation.start');
});

test('extensions cannot replace canonical envelope fields', () => {
  assert.throws(
    () => buildEnvelope({
      type: 'bloodbank.repo.task.created',
      data: { repo: '33GOD', title: 'Test' },
      extensions: { type: 'replacement' },
    }),
    /cannot replace a canonical envelope field/,
  );

  for (const key of ['command_id', 'idempotency_key', 'delivery', 'data']) {
    assert.throws(
      () => buildEnvelope(commandOptions({ extensions: { [key]: 'replacement' } })),
      /cannot replace a canonical envelope field/,
    );
  }
});

const MESSAGING_PAYLOAD = {
  schema_version: 1,
  direction: 'inbound',
  sender: { handle: '@counterpart' },
  recipient: { handle: '@operator' },
  content: { text: 'hello', format: 'plain' },
  received_at: '2026-10-14T12:00:00.000Z',
  message_id: 'msg-1',
  thread_id: 'thread-42',
};

const NOTIFIED_PAYLOAD = {
  schema_version: 1,
  category: 'reaction',
  sender: { handle: '@counterpart' },
  recipient: { handle: '@operator' },
  summary: 'counterpart reacted 👍 to your message',
  reaction: '👍',
  received_at: '2026-10-14T12:00:00.000Z',
  notification_id: 'notif-7',
  message_id: 'msg-1',
  thread_id: 'thread-42',
};
const WEBFORM_PAYLOAD = {
  schema_version: 1,
  direction: 'inbound',
  site: '33god.delo.sh',
  form: 'briefing',
  sender: { handle: 'person@example.test' },
  content: { text: 'hello', format: 'plain' },
  fields: { email: 'person@example.test' },
  received_at: '2026-10-14T12:00:00.000Z',
  message_id: 'submission-1',
  thread_id: '33god.delo.sh:briefing',
};
const PAYLOAD_BY_ACTION = { received: MESSAGING_PAYLOAD, notified: NOTIFIED_PAYLOAD };

const CARRIER_TRANSPORTS = ['sms', 'mms', 'rcs', 'imessage'];
const CARRIER_PAYLOAD_BY_ACTION = {
  received: {
    message_id: 'msg-1', line: 'cell', source: 'android-sms', from: '+12125550100',
    to: 'cell', text: 'hi', received_at: '2026-10-14T12:00:00.000Z', thread_id: null,
  },
  sent: {
    message_id: 'msg-1', line: 'cell', source: 'telnyx', from: '+12125550101',
    to: '+12125550100', text: 'hi', sent_at: '2026-10-14T12:00:00.000Z', status: 'sent',
  },
  completed: {
    message_id: 'msg-1', line: 'cell', to: '+12125550100', status: 'delivered',
    completed_at: '2026-10-14T12:00:00.000Z',
  },
  failed: { line: 'cell', to: '+12125550100', failed_at: '2026-10-14T12:00:00.000Z' },
};

const MESSAGING_SCHEMA_DIR = require('node:path').resolve(
  __dirname, '..', '..', '..', 'schemas', 'bloodbank', 'messaging');
const MESSAGING_TYPES = require('node:fs')
  .readdirSync(MESSAGING_SCHEMA_DIR)
  .filter((name) => name.endsWith('.json') && !name.endsWith('.send.json'))
  .map((name) => `bloodbank.messaging.${name.slice(0, -'.json'.length)}`);

test('messaging is split per platform for messages and notifications', () => {
  for (const platform of ['email', 'telegram', 'slack', 'teams', 'whatsapp', 'google_chat']) {
    assert.ok(MESSAGING_TYPES.includes(`bloodbank.messaging.${platform}.received`), platform);
    assert.ok(MESSAGING_TYPES.includes(`bloodbank.messaging.${platform}.notified`), platform);
  }
  assert.ok(!MESSAGING_TYPES.some((type) => /\.(message|notification)\./.test(type)));
});

test('carrier texts are messaging entities, one per transport', () => {
  for (const transport of CARRIER_TRANSPORTS) {
    assert.ok(MESSAGING_TYPES.includes(`bloodbank.messaging.${transport}.received`), transport);
    assert.ok(MESSAGING_TYPES.includes(`bloodbank.messaging.${transport}.sent`), transport);
  }
});

for (const type of MESSAGING_TYPES) {
  const [, , platform, action] = type.split('.');
  if (CARRIER_TRANSPORTS.includes(platform)) {
    test(`${type} orders per operator line`, () => {
      const { subject, envelope } = buildEnvelope({
        type,
        kind: 'event',
        data: CARRIER_PAYLOAD_BY_ACTION[action],
        eventId: EVENT_ID,
        observedAt: '2026-10-14T12:00:00.000Z',
      });
      assert.equal(subject, `bloodbank.evt.${type.slice('bloodbank.'.length)}`);
      assert.equal(envelope.ordering_key, 'line:cell');
      assert.doesNotThrow(() => validateEnvelope(type, envelope));
    });
    continue;
  }
  test(`${type} derives a messaging:${platform}: ordering bucket`, () => {
    const data = platform === 'webform' ? WEBFORM_PAYLOAD : PAYLOAD_BY_ACTION[action];
    const { subject, envelope } = buildEnvelope({
      type,
      kind: 'event',
      data,
      eventId: EVENT_ID,
      observedAt: '2026-10-14T12:00:00.000Z',
    });
    assert.equal(subject, `bloodbank.evt.${type.slice('bloodbank.'.length)}`);
    assert.equal(envelope.ordering_key, `messaging:${platform}:${data.thread_id}`);
    assert.doesNotThrow(() => validateEnvelope(type, envelope));
  });
}

test('webform uses the exact schema-valid thread id for its ordering bucket', () => {
  const type = 'bloodbank.messaging.webform.received';
  for (const threadId of [
    ' ', '  ', '  thread-42  ', '0', 'é', 'x',
    '\n', '\r', '\u2028', '\u2029', 'a\nb', 'a\rb', 'a\u2028b', 'a\u2029b',
    '\u0000', '\ud800', '\udc00',
  ]) {
    const { envelope } = buildEnvelope({
      type,
      kind: 'event',
      data: { ...WEBFORM_PAYLOAD, thread_id: threadId },
      eventId: EVENT_ID,
      observedAt: '2026-10-14T12:00:00.000Z',
    });
    assert.equal(envelope.ordering_key, `messaging:webform:${threadId}`, JSON.stringify(threadId));
    assert.doesNotThrow(() => validateEnvelope(type, envelope), JSON.stringify(threadId));
  }
  const empty = buildEnvelope({
    type, kind: 'event', data: { ...WEBFORM_PAYLOAD, thread_id: '' },
    eventId: EVENT_ID, observedAt: '2026-10-14T12:00:00.000Z',
  });
  assert.throws(() => validateEnvelope(type, empty.envelope), /schema validation failed/);
});

test('webform ordering key requires its prefix and a nonempty suffix', () => {
  const type = 'bloodbank.messaging.webform.received';
  const { envelope } = buildEnvelope({
    type, kind: 'event', data: WEBFORM_PAYLOAD,
    eventId: EVENT_ID, observedAt: '2026-10-14T12:00:00.000Z',
  });
  for (const orderingKey of ['messaging:webform:', 'messaging:telegram:thread-42', 'thread-42', '']) {
    assert.throws(
      () => validateEnvelope(type, { ...envelope, ordering_key: orderingKey }),
      /schema validation failed/,
      JSON.stringify(orderingKey),
    );
  }
  assert.throws(
    () => validateEnvelope(type, { ...envelope, ordering_key: undefined }),
    /schema validation failed/,
  );
});

test('other messaging platforms keep trimmed ordering source behavior', () => {
  const type = 'bloodbank.messaging.telegram.received';
  for (const [threadId, expected] of [
    ['  thread-42  ', 'messaging:telegram:thread-42'],
    [' ', `messaging:${EVENT_ID}`],
  ]) {
    const { envelope } = buildEnvelope({
      type, kind: 'event', data: { ...MESSAGING_PAYLOAD, thread_id: threadId },
      eventId: EVENT_ID, observedAt: '2026-10-14T12:00:00.000Z',
    });
    assert.equal(envelope.ordering_key, expected);
  }
});

test('webform preserves an explicit ordering key and rejects invalid payloads', () => {
  const type = 'bloodbank.messaging.webform.received';
  const options = { type, kind: 'event', eventId: EVENT_ID,
    observedAt: '2026-10-14T12:00:00.000Z' };
  const { envelope } = buildEnvelope({
    ...options,
    data: WEBFORM_PAYLOAD,
    orderingKey: 'messaging:webform:operator-override',
  });
  assert.equal(envelope.ordering_key, 'messaging:webform:operator-override');
  assert.doesNotThrow(() => validateEnvelope(type, envelope));

  const invalid = buildEnvelope({ ...options, data: { ...WEBFORM_PAYLOAD, form: 'Not a slug' } });
  assert.equal(invalid.envelope.ordering_key, 'messaging:webform:33god.delo.sh:briefing');
  assert.throws(() => validateEnvelope(type, invalid.envelope), /schema validation failed/);
});

test('a threadless notification buckets on its notification_id and validates', () => {
  const { thread_id, message_id, sender, reaction, ...ping } = NOTIFIED_PAYLOAD;
  const type = 'bloodbank.messaging.slack.notified';
  const { envelope } = buildEnvelope({
    type,
    kind: 'event',
    data: { ...ping, category: 'activity' },
    eventId: EVENT_ID,
    observedAt: '2026-10-14T12:00:00.000Z',
  });
  assert.equal(envelope.ordering_key, 'messaging:slack:notif-7');
  assert.doesNotThrow(() => validateEnvelope(type, envelope));
});

test('messaging ordering bucket rule falls back to event id without thread_id', () => {
  const { thread_id, ...noThread } = MESSAGING_PAYLOAD;
  const { envelope } = buildEnvelope({
    type: 'bloodbank.messaging.telegram.received',
    kind: 'event',
    data: noThread,
    eventId: EVENT_ID,
    observedAt: '2026-10-14T12:00:00.000Z',
  });
  assert.equal(envelope.ordering_key, `messaging:${EVENT_ID}`);
});

test('carrier send commands validate as messaging commands', () => {
  for (const [type, data] of [
    ['bloodbank.messaging.sms.send', { to: '+12125550100', text: 'hi' }],
    ['bloodbank.messaging.mms.send', { to: '+12125550100', text: 'hi', media_urls: ['https://x.y/a.jpg'] }],
  ]) {
    const { subject, envelope } = buildEnvelope(commandOptions({ type, data }));
    assert.equal(subject, `bloodbank.cmd.${type.slice('bloodbank.'.length)}`);
    assert.doesNotThrow(() => validateEnvelope(type, envelope));
  }
});

test('watch target facts order per target and validate against their generated schemas', () => {
  const detected = {
    schema_version: 1,
    watch_id: 'example-person',
    target_display_name: 'Example Person',
    provider: 'email',
    source_type: 'bloodbank.messaging.email.received',
    source_event_id: EVENT_ID,
    matched_on: { kind: 'email', value: 'person@example.test' },
    sender: { handle: 'Person@Example.test', display_name: null },
    conversation: { thread_id: 'thread-1', group_label: null },
    content: { text: 'hello', subject: 'Hi' },
    received_at: '2026-11-04T12:00:00Z',
    dedupe_key: 'gmail:abc',
  };
  const routed = {
    schema_version: 1,
    watch_id: 'example-person',
    detection_event_id: EVENT_ID,
    action: 'notified_only',
    ticket_ref: null,
    notify_channels: [],
    reason: null,
    routed_at: '2026-11-04T12:00:01Z',
  };
  for (const [type, data] of [
    ['bloodbank.watch.target.detected', detected],
    ['bloodbank.watch.target.routed', routed],
  ]) {
    const { subject, envelope } = buildEnvelope({
      type,
      kind: 'event',
      data,
      eventId: EVENT_ID,
      observedAt: '2026-11-04T12:00:02.000Z',
    });
    assert.equal(subject, `bloodbank.evt.${type.slice('bloodbank.'.length)}`);
    assert.equal(envelope.ordering_key, 'watch:example-person');
    assert.doesNotThrow(() => validateEnvelope(type, envelope));
  }
});

test('an agent event always carries a project pair, and a resolved one wins (BB-116)', () => {
  const type = 'bloodbank.agent.invocation.skipped';
  const plain = buildEnvelope({ type, data: { reason: 'r' } }).envelope;
  assert.deepEqual([plain.project, plain.project_kind], ['n8n', 'service']);
  const resolved = buildEnvelope({
    type, data: { reason: 'r' }, extensions: { project: 'bb', project_kind: 'project' },
  }).envelope;
  assert.deepEqual([resolved.project, resolved.project_kind], ['bb', 'project']);
  assert.equal('project' in buildEnvelope({ type: 'bloodbank.repo.task.created', data: {} }).envelope, false);
});
