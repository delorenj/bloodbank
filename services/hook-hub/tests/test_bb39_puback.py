import json
import sys
from pathlib import Path

HUB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HUB))
import hub
from receipts import ReceiptStore, now_iso
from core.validate import validate_envelope


def test_report_survives_reopen_and_projection(tmp_path):
    store = ReceiptStore(tmp_path / 'r.db')
    iid = 'test-invocation'
    store.claim(dict(invocation_id=iid, cli='claude', native='SessionStart', role=None,
                     event_type=None, session_id='s', identity_kind='provided', received_at=now_iso()))
    store.select(iid, 'bloodbank-publisher', 'async')
    report = dict(status='succeeded', publish_status='stored', stream='BLOODBANK_EVENTS', seq=3,
                  event_id='event-3', event_type='bloodbank.agent.session.started')
    parsed = hub.decode_result(json.dumps(report).encode(), b'', 0, publisher=True)
    store.update(iid, 'bloodbank-publisher', parsed.status, **parsed.receipt())
    store.close()
    store = ReceiptStore(tmp_path / 'r.db')
    actual = store.detail(iid)['executions'][0]
    assert tuple(actual[k] for k in ('event_id', 'publish_status', 'stream', 'seq')) == ('event-3', 'stored', 'BLOODBANK_EVENTS', 3)
    event = json.loads(store.pending_observations()[0]['envelope'])
    projected = event['data']['invocation']['executions'][0]
    assert tuple(projected[k] for k in ('event_id', 'publish_status', 'stream', 'seq')) == ('event-3', 'stored', 'BLOODBANK_EVENTS', 3)
    validate_envelope(event)
    store.update(iid, 'bloodbank-publisher', 'failed', publish_status='failed')
    actual = store.detail(iid)['executions'][0]
    assert (actual['publish_status'], actual['stream'], actual['seq']) == ('stored', 'BLOODBANK_EVENTS', 3)


def test_invalid_ack_report_and_legacy():
    for seq in (True, 0, None):
        report = dict(status='succeeded', publish_status='stored', stream='BLOODBANK_EVENTS', seq=seq)
        result = hub.decode_result(json.dumps(report).encode(), b'', 0, publisher=True)
        assert result.publish_status == 'unknown'
        assert result.seq is None
    result = hub.decode_result(b'{"status":"succeeded","publish_status":"sent"}', b'', 0, publisher=True)
    assert (result.publish_status, result.stream, result.seq) == ('sent', None, None)
