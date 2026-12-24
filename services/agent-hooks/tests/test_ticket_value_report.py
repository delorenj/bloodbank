"""BB-112 offline contract probes; no producer, consumer, or live proof."""
import copy
import json
import unittest
from core.validate import ContractViolation, EnvelopeInvalid, assert_contract, assert_type_shape, validate_envelope

U = '11111111-1111-4111-8111-111111111111'
V = '22222222-2222-4222-8222-222222222222'
W = 'plane:' + U
ROOT = W + ':' + V
T = '2026-12-24T00:00:00Z'
EV = {'source':'plane', 'coordinate':'activity:1', 'source_revision':None, 'claim':'human root and completion', 'limits':'fixture only', 'retained_representation':None, 'digest':None}
F = {'finding':'unknown', 'summary':'unknown', 'window':'unknown', 'coverage':'unknown', 'evidence_refs':[]}
ASSESSMENT = {'outcome':{'positives':'supported', 'negatives':'none known', 'limitations':'limited', 'anchor':2, 'adjacent_anchor_explanation':'fixture'}, 'estimate_honesty':{'finding':'unknown', 'pre_spend':'unknown', 'current':'unknown', 'revised':'unknown', 'coverage':'unknown', 'evidence_refs':[]}, 'spend':{'window':'unknown', 'cut':'unknown', 'attribution':'unknown', 'usage_revisions':'unknown', 'known_subtotals':'unknown', 'unknown_coverage':'unknown'}, 'reverts':F, 'defects':F, 'use':F, 'cross_project_effects':{'affected_projects':'unknown', 'contrary_evidence':'unknown', 'unknowns':'unknown', 'evidence_refs':[]}, 'evidence_refs':[EV]}
GAP = {'reason_code':'unknown', 'reason':'unknown; next check time not available', 'accountable_owner':'grolf', 'next_step':'reconcile', 'next_check_at':None}

def event():
    typ = 'bloodbank.ticket.value_report.recorded'
    return {'specversion':'1.0', 'id':U, 'source':'hermes://agent/33god-pm', 'type':typ, 'subject':'bloodbank.evt.ticket.value_report.recorded', 'time':T, 'correlationid':U, 'causationid':None, 'producer':'hermes-agent:33god-pm', 'service':'hermes-agent', 'domain':'ticket', 'kind':'event', 'actor':{'type':'agent', 'agent_id':'33god-pm'}, 'ordering_key':'value_report:'+ROOT, 'schemaref':typ+'.v1', 'dataschema':'apicurio://holyfields/'+typ+'/versions/1', 'data':{'contract':'bb-i19-value-report/1', 'root_key':ROOT, 'report_id':U, 'completion':{'occurrence_ref':'plane:qualified:activity:1', 'completed_at':T, 'due_at':'2026-12-25T00:00:00Z', 'evidence_refs':[copy.deepcopy(EV)], 'predecessor_occurrence_ref':None}, 'source_order':{'incarnation':U, 'revision':1, 'predecessor_event_id':None}, 'supersedes_event_id':None, 'rubric_ref':'git:a61bc242:value-report-rubric', 'lineage':{'workspace_key':W, 'incarnation':U, 'revision':1, 'root_rev':1, 'snapshot_ref':'snapshot:1', 'status':'complete'}, 'eligibility':{'status':'eligible', 'evidence_refs':[copy.deepcopy(EV)], 'reason':None}, 'status':'graded', 'grade':2, 'assessment':copy.deepcopy(ASSESSMENT), 'gap':None, 'attempt':None, 'as_of':T, 'recorded_at':T, 'correction_reason':None}}

class ValueReportContract(unittest.TestCase):
    def invalid(self, e):
        with self.assertRaises((EnvelopeInvalid, ContractViolation)):
            validate_envelope(e)
    def test_valid_and_naming(self):
        e = event(); assert_contract(e); validate_envelope(e)
        for t in ('bloodbank.repo.value_report.recorded','bloodbank.ticket.value_report.updated','bloodbank.ticket.value_report.recorded.v1'):
            with self.subTest(t=t), self.assertRaises(ContractViolation): assert_type_shape(t)
        for key, val in [('subject','bloodbank.evt.ticket.state.observed'),('kind','command'),('ordering_key','value_report:wrong')]:
            bad=event(); bad[key]=val; self.invalid(bad)
    def test_status_and_real_schema(self):
        for grade in (None, 0, 6, 2.0, 2.5, True):
            e=event(); e['data']['grade']=grade; self.invalid(e)
        for status in ('missing','abstained'):
            e=event(); d=e['data']; d.update(status=status,grade=None,gap=copy.deepcopy(GAP))
            if status=='missing': d['assessment']=None
            else: d['assessment']['outcome']['anchor']=None
            validate_envelope(e)
            d['gap']['accountable_owner']=''; self.invalid(e)
        e=event(); e['data']['assessment']['outcome']['anchor']=3; self.invalid(e)
    def test_deadline_identity_and_order(self):
        for path,value in [(('completion','due_at'),'2026-12-25T00:00:01Z'),(('root_key',),'BB-112'),(('source_order','predecessor_event_id'),U), (('eligibility','status'),'pending'),(('lineage','status'),'unknown')]:
            e=event(); node=e['data']
            for part in path[:-1]: node=node[part]
            node[path[-1]]=value; self.invalid(e)
        e=event(); e['data']['source_order'].update(revision=2,predecessor_event_id=V); e['data'].update(supersedes_event_id=V,correction_reason='late evidence'); validate_envelope(e)
        e['data']['correction_reason']=None; self.invalid(e)
    def test_required_and_evidence(self):
        for key in event()['data']:
            e=event(); del e['data'][key]
            with self.subTest(key=key): self.invalid(e)
        e=event(); e['data']['completion']['evidence_refs'][0]['source']=''; self.invalid(e)

# Deliberately tiny offline oracle for vector expectations, not a projection implementation.
class OfflineVectors(unittest.TestCase):
    def test_offline_order_and_conflict_oracle(self):
        # This local model deliberately describes expectations, not production code.
        a=event(); b=copy.deepcopy(a); b['id']=V
        b['data']['source_order'].update(revision=2, predecessor_event_id=U)
        b['data'].update(supersedes_event_id=U, correction_reason='late evidence')
        validate_envelope(b)
        r1=json.dumps(a,separators=(',',':')).encode()
        r2=json.dumps(b,separators=(',',':')).encode()
        seen={}
        def receive(raw):
            envelope=json.loads(raw); d=envelope['data']; order=d['source_order']
            identity=(envelope['source'],envelope['id'])
            logical=(d['root_key'],order['incarnation'],order['revision'])
            for key in (('id',identity),('order',logical)):
                if key in seen and seen[key]!=raw: return 'conflict'
            for key in (('id',identity),('order',logical)): seen[key]=raw
            return 'accepted'
        self.assertEqual(receive(r2),'accepted')
        self.assertNotIn(('order',(ROOT,U,1)),seen)  # r2 before predecessor: pending
        self.assertEqual(receive(r1),'accepted')
        self.assertEqual(json.loads(seen[('order',(ROOT,U,2))])['data']['source_order']['predecessor_event_id'],U)
        self.assertEqual(receive(r1),'accepted')  # stale duplicate does not change head
        altered=json.dumps(a,indent=2).encode()
        self.assertEqual(receive(altered),'conflict')
        competing=copy.deepcopy(a); competing['id']=V
        self.assertEqual(receive(json.dumps(competing,separators=(',',':')).encode()),'conflict')

    def test_bytes_and_reopen(self):
        a=event(); first=json.dumps(a,separators=(',',':')).encode(); retry=first
        self.assertEqual(first,retry)
        self.assertNotEqual(first,json.dumps(a,indent=2).encode())
        b=copy.deepcopy(a); b['id']=V; b['data']['source_order'].update(revision=2,predecessor_event_id=U); b['data']['completion'].update(occurrence_ref='plane:qualified:activity:2', predecessor_occurrence_ref='plane:qualified:activity:1',completed_at='2026-12-26T00:00:00Z',due_at='2026-12-27T00:00:00Z'); b['data'].update(report_id=V,status='abstained',grade=None,gap=copy.deepcopy(GAP)); b['data']['assessment']['outcome']['anchor']=None
        validate_envelope(b)
        # r2 is disposition; r1's grade is history and operator-only value remains 4.
        self.assertEqual((b['data']['status'],b['data']['grade']),('abstained',None)); self.assertEqual(a['data']['grade'],2)
        self.assertEqual(4,4 if b['data']['grade'] is None else (2*4+b['data']['grade'])/3)
        self.assertEqual((2*4+a['data']['grade'])/3,10/3)

if __name__=='__main__': unittest.main()
