import { createHash, randomUUID } from 'node:crypto';

import Ajv2020 from 'ajv/dist/2020';
import addFormats from 'ajv-formats';
import {
  assertCandybarConsumer, candybarHandles, CANDYBAR_CREATED, CANDYBAR_DELETED,
} from './candybar-revisions';
import { headers as natsHeaders } from '@nats-io/nats-core';
import {
  connect,
} from '@nats-io/transport-node';

import {
  canonicalSchemaDocuments,
  commandSchemas,
  eventSchemas,
} from './nodes/Bloodbank/eventSchemas';

type NatsConnection = Awaited<ReturnType<typeof connect>>;
type Subscription = ReturnType<NatsConnection['subscribe']>;

export interface NatsConnectionOptions {
  host?: string;
  port?: number;
  timeoutMs?: number;
}

export interface EmitOptions extends NatsConnectionOptions {
  /** bloodbank.<domain>.<entity>.<action> */
  type: string;
  /** Explicit publisher mode. Omitted only for backward-compatible event callers. */
  kind?: 'event' | 'command';
  data: Record<string, unknown>;
  source?: string;
  producer?: string;
  service?: string;
  eventId?: string;
  observedAt?: string;
  correlationId?: string;
  causationId?: string | null;
  orderingKey?: string;
  commandId?: string;
  idempotencyKey?: string;
  actor?: Record<string, unknown>;
  extensions?: Record<string, string | number | boolean | null>;
  /** Validate the finished envelope against its canonical schema before any
   *  connection is opened. Always on for commands; opt-in for events. */
  validate?: boolean;
  /** JetStream de-duplication id (`Nats-Msg-Id`) for an event whose id is a
   *  pure function of what it records. Commands always carry their command_id
   *  and ignore this. */
  msgId?: string;
}

export interface IncomingNatsMessage {
  subject: string;
  data: Uint8Array;
  replySubject?: string;
  publish(subject: string, envelope: Record<string, unknown>): Promise<void>;
}

export interface SubscribeOptions extends NatsConnectionOptions {
  subjects: string[];
  queue?: string;
  name?: string;
  onMessage(message: IncomingNatsMessage): Promise<void>;
  onError(error: Error): void;
}

export interface BloodbankSubscription {
  close(): Promise<void>;
}

const URL_NS = '6ba7b811-9dad-11d1-80b4-00c04fd430c8';
const TYPE_PATTERN =
  /^bloodbank\.[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$/;
const RESERVED_ENVELOPE_KEYS = new Set([
  'specversion',
  'id',
  'source',
  'type',
  'subject',
  'time',
  'datacontenttype',
  'dataschema',
  'correlationid',
  'causationid',
  'producer',
  'service',
  'domain',
  'schemaref',
  'traceparent',
  'kind',
  'actor',
  'ordering_key',
  'command_id',
  'idempotency_key',
  'delivery',
  'data',
]);

let canonicalValidator: Ajv2020 | undefined;

function validator(): Ajv2020 {
  if (canonicalValidator) return canonicalValidator;
  const next = new Ajv2020({ allErrors: true, strict: false });
  addFormats(next);
  for (const schema of canonicalSchemaDocuments) next.addSchema(schema as never);
  canonicalValidator = next;
  return next;
}

/** Validate a finished envelope against its generated canonical JSON Schema. */
export function validateEnvelope(type: string, envelope: Record<string, unknown>): void {
  const schema = [...eventSchemas, ...commandSchemas].find((candidate) => candidate.type === type);
  if (!schema) throw new Error(`no generated canonical schema for ${type}`);
  const ajv = validator();
  const validate = ajv.getSchema(schema.schemaId);
  if (!validate) throw new Error(`generated canonical schema is unavailable for ${type}`);
  if (validate(envelope)) {
    assertCandybarConsumer(envelope);
    return;
  }
  throw new Error(
    `Bloodbank schema validation failed for ${type}: ${ajv.errorsText(validate.errors, {
      dataVar: 'envelope',
      separator: '; ',
    })}`,
  );
}

/** Deterministic RFC 4122 v5 UUID for retry-stable provider observations. */
export function deterministicUuid(name: string): string {
  const ns = Buffer.from(URL_NS.replace(/-/g, ''), 'hex');
  const hash = createHash('sha1').update(ns).update(Buffer.from(name, 'utf8')).digest();
  const bytes = Buffer.from(hash.subarray(0, 16));
  bytes[6] = (bytes[6] & 0x0f) | 0x50;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = bytes.toString('hex');
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

function typeParts(type: string): [string, string, string, string] {
  if (!TYPE_PATTERN.test(type)) {
    throw new Error(
      `invalid Bloodbank type "${type}" — need bloodbank.<domain>.<entity>.<action>`,
    );
  }
  return type.split('.') as [string, string, string, string];
}

function serverUrl(host = 'localhost', port = 4222): string {
  if (host.includes('://')) return host;
  return `nats://${host}:${port}`;
}

function entityIdentity(data: Record<string, unknown>): string {
  for (const key of ['transcription_id', 'task_id', 'ticket_id', 'board_id', 'id']) {
    const value = data[key];
    if (typeof value === 'string' && value.trim()) return value.trim();
    if (typeof value === 'number' && Number.isFinite(value)) return String(value);
  }
  return '';
}

/** messaging is one entity per chat platform (`messaging.<platform>.<action>`);
 *  every one of those schemas pins ordering_key to `messaging:<platform>:<id>`,
 *  never `thread:` (that bucket belongs to agent conversations). The contract
 *  test fails if a messaging schema lands without a rule here. */
const MESSAGING_PLATFORMS = ['email', 'telegram', 'slack', 'teams', 'whatsapp', 'google_chat'];
const MESSAGING_BUCKET_SOURCES: Record<string, string[]> = {
  received: ['thread_id'],
  notified: ['thread_id', 'notification_id'],
};
/** Carrier texts are messaging entities too, one per transport, but they order
 *  per operator line (`line:<line>`) so a conversation that switches SMS/MMS or
 *  falls back from RCS stays in one bucket. */
const CARRIER_TRANSPORTS: Record<string, string[]> = {
  sms: ['received', 'sent', 'completed', 'failed'],
  mms: ['received', 'sent', 'completed', 'failed'],
  rcs: ['received', 'sent'],
  imessage: ['received', 'sent'],
};

/** §11.1 ordering buckets some payloads/schema patterns require the derivation
 *  to produce by name, overriding the generic `<domain>:<identity>` fallback.
 *  Keyed on the full type so one domain can carry different rules per entity
 *  (messaging chat platforms and carrier texts bucket differently; do not widen
 *  an entry to a bare domain without checking every schema under that domain).
 *  A rule fires on the first bucket source the payload actually names. */
const ENTITY_BUCKET_RULES: Record<
  string,
  { sources: string[]; bucket: (value: string) => string }
> = Object.fromEntries(
  MESSAGING_PLATFORMS.flatMap((platform) =>
    Object.entries(MESSAGING_BUCKET_SOURCES).map(([action, sources]) => [
      `bloodbank.messaging.${platform}.${action}`,
      { sources, bucket: (id: string) => `messaging:${platform}:${id}` },
    ]),
  ).concat(
    [[
      'bloodbank.messaging.webform.received',
      { sources: ['thread_id'], bucket: (id: string) => `messaging:webform:${id}` },
    ]],
  ).concat(
    Object.entries(CARRIER_TRANSPORTS).flatMap(([transport, actions]) =>
      actions.map((action) => [
        `bloodbank.messaging.${transport}.${action}`,
        { sources: ['line'], bucket: (line: string) => `line:${line}` },
      ]),
    ),
  ).concat(
    // watch.target.*: every fact about one watched target orders together (watch:<watch_id>)
    ['detected', 'routed'].map((action) => [
      `bloodbank.watch.target.${action}`,
      { sources: ['watch_id'], bucket: (id: string) => `watch:${id}` },
    ]),
  ),
);

/** §11.1 ordering bucket for an event envelope. An explicit opts.orderingKey
 *  always wins; the generic fallback is `<domain>:<identity>` (or the event id
 *  when the payload names no identity). */
function deriveOrderingKey(
  type: string,
  domain: string,
  data: Record<string, unknown>,
  identity: string,
  eventId: string,
): string {
  if ((type === CANDYBAR_CREATED || type === CANDYBAR_DELETED)
    && typeof data.candybar_id === 'string') return `candybar:${data.candybar_id}`;
  const rule = ENTITY_BUCKET_RULES[type];
  for (const source of rule?.sources ?? []) {
    const value = data[source];
    if (type === 'bloodbank.messaging.webform.received' &&
      typeof value === 'string' && value.length > 0) {
      return rule!.bucket(value);
    }
    const trimmed = typeof value === 'string' ? value.trim() : '';
    if (trimmed) return rule!.bucket(trimmed);
  }
  return identity ? `${domain}:${identity}` : `${domain}:${eventId}`;
}

export function subjectFor(type: string, kind: 'event' | 'command' | 'reply'): string {
  const marker = kind === 'event' ? 'evt' : kind === 'command' ? 'cmd' : 'rpy';
  return `bloodbank.${marker}.${type.slice('bloodbank.'.length)}`;
}

export function buildEnvelope(opts: EmitOptions): {
  subject: string;
  envelope: Record<string, unknown>;
} {
  const [, domain] = typeParts(opts.type);
  const kind = opts.kind ?? 'event';
  const subject = subjectFor(opts.type, kind);
  const identity = entityIdentity(opts.data);
  const eventId = opts.eventId || (kind === 'command' ? opts.commandId : undefined) || randomUUID();
  const commandId = kind === 'command' ? opts.commandId || eventId : undefined;
  const correlationid = opts.correlationId || (kind === 'command'
    ? commandId
    : deterministicUuid(`${opts.type}:${identity || eventId}`));
  const causationid = opts.causationId === undefined
    ? kind === 'command' ? null : eventId
    : opts.causationId;
  const observedAt = opts.observedAt || new Date().toISOString();
  const actor = opts.actor || { type: 'service', agent_id: 'bloodbank.integration.n8n' };
  const handles = candybarHandles(opts.type, opts.data);
  const envelope: Record<string, unknown> = {
    specversion: '1.0',
    id: eventId,
    source: opts.source || 'urn:33god:service:n8n-bloodbank-node',
    type: opts.type,
    subject,
    time: observedAt,
    datacontenttype: 'application/json',
    dataschema: handles?.dataschema ?? `apicurio://holyfields/${opts.type}/versions/1`,
    correlationid,
    causationid,
    producer: opts.producer || 'n8n',
    service: opts.service || 'n8n',
    domain,
    schemaref: handles?.schemaref ?? `${opts.type}.v1`,
    traceparent: '00-00000000000000000000000000000000-0000000000000000-00',
    kind,
    actor,
  };
  if (kind === 'event') {
    envelope.ordering_key =
      opts.orderingKey || deriveOrderingKey(opts.type, domain, opts.data, identity, eventId);
  } else {
    const target = typeof opts.data.target_agent_id === 'string'
      ? opts.data.target_agent_id.trim()
      : '';
    envelope.command_id = commandId;
    envelope.idempotency_key = opts.idempotencyKey ||
      `${opts.type.slice('bloodbank.'.length)}:target:${target}:command:${commandId}`;
    envelope.delivery = 'single_consumer';
  }
  for (const [key, value] of Object.entries(opts.extensions || {})) {
    if (RESERVED_ENVELOPE_KEYS.has(key)) {
      throw new Error(`extension "${key}" cannot replace a canonical envelope field`);
    }
    envelope[key] = value;
  }
  // Every agent event says what it belongs to (BB-116). A caller that resolved
  // it passes the pair as extensions; anything else counts under n8n itself.
  if (kind === 'event' && domain === 'agent' && !('project' in envelope) && !('project_kind' in envelope)) {
    envelope.project = 'n8n';
    envelope.project_kind = 'service';
  }
  envelope.data = opts.data;
  return { subject, envelope };
}

function replyEnvelope(
  command: Record<string, unknown>,
  status: 'SUCCESS' | 'ERROR',
  data: Record<string, unknown>,
): { subject: string; envelope: Record<string, unknown> } {
  const type = String(command.type || '');
  const [, domain] = typeParts(type);
  const subject = subjectFor(type, 'reply');
  const replyId = randomUUID();
  const commandId = String(command.command_id || command.id || '');
  if (!commandId) throw new Error('cannot reply to a command without command_id or id');
  const correlationid =
    typeof command.correlationid === 'string' && command.correlationid
      ? command.correlationid
      : deterministicUuid(`command:${commandId}`);
  return {
    subject,
    envelope: {
      specversion: '1.0',
      id: replyId,
      source: 'urn:33god:service:n8n-bloodbank-trigger',
      type,
      subject,
      time: new Date().toISOString(),
      datacontenttype: 'application/json',
      dataschema: `apicurio://holyfields/${type}/versions/1`,
      correlationid,
      causationid: commandId,
      producer: 'n8n',
      service: 'n8n',
      domain,
      schemaref: `${type}.v1`,
      traceparent: '00-00000000000000000000000000000000-0000000000000000-00',
      kind: 'reply',
      actor: { type: 'service', agent_id: 'bloodbank.integration.n8n-trigger' },
      reply_id: replyId,
      in_reply_to: commandId,
      status,
      data,
    },
  };
}

/** JetStream's de-duplication id for a message, when it has a stable one.
 *
 * A command's command_id is a pure function of what caused it (see
 * `fleetCommandId`), so stamping it as `Nats-Msg-Id` lets BLOODBANK_COMMANDS
 * drop a republished duplicate inside its duplicate window before any consumer
 * sees it. An event carries one only when its producer vouches for a stable id
 * (`explicit`): Plane ingress facts are keyed on what they record, so a webhook
 * and the reconcile sweep publishing the same ticket creation collapse into
 * one message in BLOODBANK_EVENTS. Replies never carry one.
 */
export function messageDedupId(
  envelope: Record<string, unknown>,
  explicit?: string,
): string | undefined {
  if (envelope.kind === 'command') {
    const id = envelope.command_id;
    return typeof id === 'string' && id.trim() ? id.trim() : undefined;
  }
  if (envelope.kind !== 'event') return undefined;
  return typeof explicit === 'string' && explicit.trim() ? explicit.trim() : undefined;
}

async function publishOnConnection(
  connection: NatsConnection,
  subject: string,
  envelope: Record<string, unknown>,
  msgId?: string,
): Promise<void> {
  const payload = Buffer.from(JSON.stringify(envelope), 'utf8');
  const dedupId = messageDedupId(envelope, msgId);
  if (dedupId) {
    const headers = natsHeaders();
    headers.set('Nats-Msg-Id', dedupId);
    connection.publish(subject, payload, { headers });
  } else {
    connection.publish(subject, payload);
  }
  await connection.flush();
}

export async function publishReply(
  publishMessage: IncomingNatsMessage['publish'],
  command: Record<string, unknown>,
  status: 'SUCCESS' | 'ERROR',
  data: Record<string, unknown>,
  transportReplySubject?: string,
): Promise<{ subject: string; replyId: string }> {
  const reply = replyEnvelope(command, status, data);
  const declaredReply =
    typeof command.reply_to === 'string' && command.reply_to.trim()
      ? command.reply_to.trim()
      : undefined;
  const destination = transportReplySubject || declaredReply || reply.subject;
  await publishMessage(destination, reply.envelope);
  return { subject: destination, replyId: String(reply.envelope.reply_id) };
}

/** Publish a canonical event or command through the official NATS client. */
export async function publish(
  opts: EmitOptions,
  connectNats?: typeof connect,
): Promise<{ subject: string; correlationid: string; eventId: string; commandId?: string }> {
  const { subject, envelope } = buildEnvelope(opts);
  const commandType = commandSchemas.some((schema) => schema.type === opts.type);
  const candybarType = opts.type === CANDYBAR_CREATED || opts.type === CANDYBAR_DELETED;
  if (opts.kind === 'command' || commandType || opts.validate || candybarType) {
    validateEnvelope(opts.type, envelope);
  }
  const connection = await (connectNats ?? connect)({
    servers: serverUrl(opts.host, opts.port),
    name: 'n8n-bloodbank-publisher',
    timeout: opts.timeoutMs ?? 3000,
  });
  try {
    await publishOnConnection(connection, subject, envelope, opts.msgId);
  } finally {
    await connection.drain();
  }
  return {
    subject,
    correlationid: String(envelope.correlationid),
    eventId: String(envelope.id),
    commandId: typeof envelope.command_id === 'string' ? envelope.command_id : undefined,
  };
}

/** Open reconnecting Core NATS subscriptions for an n8n trigger workflow. */
export async function subscribe(opts: SubscribeOptions): Promise<BloodbankSubscription> {
  const subjects = [...new Set(opts.subjects.filter(Boolean))];
  if (!subjects.length) throw new Error('at least one NATS subject is required');
  const connection = await connect({
    servers: serverUrl(opts.host, opts.port),
    name: opts.name || 'n8n-bloodbank-trigger',
    timeout: opts.timeoutMs ?? 5000,
    reconnect: true,
    maxReconnectAttempts: -1,
  });
  let closing = false;
  const subscriptions: Subscription[] = [];

  const consume = async (subscription: Subscription): Promise<void> => {
    try {
      for await (const message of subscription) {
        await opts.onMessage({
          subject: message.subject,
          data: message.data,
          replySubject: message.reply || undefined,
          publish: (subject, envelope) => publishOnConnection(connection, subject, envelope),
        });
      }
    } catch (error) {
      if (!closing) opts.onError(error instanceof Error ? error : new Error(String(error)));
    }
  };

  for (const subject of subjects) {
    const subscription = connection.subscribe(
      subject,
      opts.queue ? { queue: opts.queue } : undefined,
    );
    subscriptions.push(subscription);
    void consume(subscription);
  }
  await connection.flush();

  void connection.closed().then((error?: Error) => {
    if (!closing && error) opts.onError(error);
  });

  return {
    async close(): Promise<void> {
      if (closing) return;
      closing = true;
      for (const subscription of subscriptions) subscription.unsubscribe();
      await connection.drain();
    },
  };
}
