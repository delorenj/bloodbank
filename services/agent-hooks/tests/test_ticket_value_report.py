"""BB-112 wire checks and OFFLINE expectation model, not a consumer or publisher."""
import copy
import json
import unittest
from fractions import Fraction
from core.validate import ContractViolation, EnvelopeInvalid, assert_contract, assert_type_shape, validate_envelope

U = '11111111-1111-4111-8111-111111111111'
V = '22222222-2222-4222-8222-222222222222'
X = '33333333-3333-4333-8333-333333333333'
Y = '44444444-4444-4444-8444-444444444444'
W = 'plane:' + U
ROOT = W + ':' + V
T = '2026-12-24T00:00:00Z'
RUBRIC = 'https://github.com/delorenj/33GOD/blob/a61bc242c29fe15c93fa9aa1d1aa902d6413deb0/krebs/_bmad-output/planning-artifacts/i19-lineage-binding/value-report-rubric.md'
EV = {'source':'plane', 'coordinate':'activity:1', 'source_revision':None, 'claim':'human root and completion', 'limits':'fixture only', 'retained_representation':None, 'digest':None}
F = {'finding':'unknown', 'summary':'unknown', 'window':'unknown', 'coverage':'unknown', 'evidence_refs':[]}
UNKNOWN = {'state':'unknown', 'usd':None, 'coverage':'unavailable', 'evidence_refs':[]}
ASSESSMENT = {'outcome':{'positives':'supported', 'negatives':'none known', 'limitations':'limited', 'anchor':2, 'adjacent_anchor_explanation':'fixture'}, 'estimate_honesty':{'finding':'unknown', 'pre_spend':'unknown', 'current':'unknown', 'revised':'unknown', 'coverage':'unknown', 'evidence_refs':[]}, 'spend':{'window':'unknown', 'cut':'unknown', 'attribution':'unknown', 'usage_revisions':[], 'explicit':UNKNOWN, 'inferred':UNKNOWN, 'unknown_coverage':'unavailable'}, 'reverts':F, 'defects':F, 'use':F, 'cross_project_effects':{'affected_projects':'unknown', 'contrary_evidence':'unknown', 'unknowns':'unknown', 'evidence_refs':[]}, 'evidence_refs':[EV]}
ASSESSMENT['spend']['evidence_refs'] = []
GAP = {'reason_code':'unknown', 'reason':'unknown; next check time not available', 'accountable_owner':'grolf', 'next_step':'reconcile', 'next_check_at':None}

def occurrence(activity='activity:1'):
    return {'workspace_key':W, 'root_key':ROOT, 'source':'plane', 'activity_id':activity}

def event():
    typ = 'bloodbank.ticket.value_report.recorded'
    return {'specversion':'1.0', 'id':U, 'source':'hermes://agent/33god-pm', 'type':typ, 'subject':'bloodbank.evt.ticket.value_report.recorded', 'time':T, 'correlationid':U, 'causationid':None, 'producer':'hermes-agent:33god-pm', 'service':'hermes-agent', 'domain':'ticket', 'kind':'event', 'actor':{'type':'agent', 'agent_id':'33god-pm'}, 'ordering_key':'value_report:'+ROOT, 'schemaref':typ+'.v1', 'dataschema':'apicurio://holyfields/'+typ+'/versions/1', 'data':{'contract':'bb-i19-value-report/1', 'root_key':ROOT, 'report_id':U, 'completion':{'occurrence_ref':occurrence(), 'completed_at':T, 'due_at':'2026-12-25T00:00:00Z', 'evidence_refs':[copy.deepcopy(EV)], 'predecessor_occurrence_ref':None}, 'source_order':{'incarnation':U, 'revision':1, 'predecessor_event_id':None}, 'supersedes_event_id':None, 'rubric_ref':RUBRIC, 'lineage':{'workspace_key':W, 'incarnation':U, 'revision':1, 'root_rev':1, 'snapshot_ref':'snapshot:1', 'status':'complete'}, 'eligibility':{'status':'eligible', 'evidence_refs':[copy.deepcopy(EV)], 'reason':None}, 'status':'graded', 'grade':2, 'assessment':copy.deepcopy(ASSESSMENT), 'gap':None, 'attempt':None, 'as_of':T, 'recorded_at':T, 'correction_reason':None}}

def revision(previous, event_id, status='graded', reopen=False):
    e=copy.deepcopy(previous); d=e['data']; p=previous['data']; e['id']=event_id
    d['source_order'].update(revision=p['source_order']['revision']+1, predecessor_event_id=previous['id'])
    if reopen:
        d['report_id']=event_id; c=d['completion']; c['predecessor_occurrence_ref']=copy.deepcopy(c['occurrence_ref']); c['occurrence_ref']=occurrence('activity:2'); c['completed_at']='2026-12-26T00:00:00Z'; c['due_at']='2026-12-27T00:00:00Z'
        d.update(supersedes_event_id=None, correction_reason=None)
    else:
        d.update(supersedes_event_id=previous['id'], correction_reason='late evidence')
    d['status']=status
    if status != 'graded':
        d.update(grade=None,gap=copy.deepcopy(GAP))
        if status == 'missing': d['assessment']=None
        else: d['assessment']=copy.deepcopy(ASSESSMENT); d['assessment']['outcome']['anchor']=None
    else:
        d.update(grade=2,gap=None,assessment=copy.deepcopy(ASSESSMENT))
    validate_envelope(e)
    return e

def wire(e):
    return json.dumps(e,separators=(',',':'),ensure_ascii=False).encode('utf-8')

class ValueReportContract(unittest.TestCase):
    def invalid(self,e):
        with self.assertRaises((EnvelopeInvalid,ContractViolation)): validate_envelope(e)
    def test_vr01_naming_and_real_schema(self):
        e=event(); assert_contract(e); validate_envelope(e)
        for typ in ('bloodbank.repo.value_report.recorded','bloodbank.ticket.value_report.updated','bloodbank.ticket.value_report.recorded.v1'):
            with self.subTest(typ=typ), self.assertRaises(ContractViolation): assert_type_shape(typ)
        for key,val in [('subject','bloodbank.evt.ticket.state.observed'),('kind','command'),('ordering_key','value_report:wrong')]:
            e=event(); e[key]=val; self.invalid(e)
        for value in ('garbage', {'workspace_key':W,'root_key':W+':'+X,'source':'plane','activity_id':'opaque'}):
            e=event(); e['data']['completion']['occurrence_ref']=value; self.invalid(e)
        e=event(); e['data']['completion']['occurrence_ref']['activity_id']='opaque:provider/id'; validate_envelope(e)
    def test_vr02_status(self):
        for grade in (None,0,6,2.0,2.5,True):
            e=event(); e['data']['grade']=grade; self.invalid(e)
        for status in ('missing','abstained'):
            e=event(); d=e['data']; d.update(status=status,grade=None,gap=copy.deepcopy(GAP))
            if status=='missing': d['assessment']=None
            else: d['assessment']['outcome']['anchor']=None
            validate_envelope(e); d['gap']['accountable_owner']=''; self.invalid(e)
        e=event(); e['data']['assessment']['outcome']['anchor']=3; self.invalid(e)
    def test_vr03_exact_deadline(self):
        for completed,due,valid in [(T,'2026-12-25T00:00:00Z',True),('2026-12-24T00:00:00.000001Z','2026-12-25T00:00:00.000001Z',True),('2026-12-24T00:00:00.000001Z','2026-12-25T00:00:00.000002Z',False),('2026-12-24T00:00:00.0000001Z','2026-12-25T00:00:00.0000009Z',False),('9999-12-31T23:59:59Z','9999-12-31T23:59:59Z',False)]:
            e=event(); e['data']['completion'].update(completed_at=completed,due_at=due)
            with self.subTest(completed=completed,due=due):
                if valid: validate_envelope(e)
                else: self.invalid(e)
    def test_local_cycles_and_required(self):
        for key in event()['data']:
            e=event(); del e['data'][key]
            with self.subTest(key=key): self.invalid(e)
        e=event(); e['data'].update(supersedes_event_id=V,correction_reason='bad'); self.invalid(e)
        e=event(); e['data']['completion']['predecessor_occurrence_ref']=occurrence(); self.invalid(e)
        e=event(); e['data']['source_order'].update(revision=2,predecessor_event_id=U); self.invalid(e)
        e=event(); e['data']['source_order'].update(revision=2,predecessor_event_id=V); e['data'].update(supersedes_event_id=U,correction_reason='bad'); self.invalid(e)
    def test_citations_rubric_and_spend(self):
        e=event(); a=e['data']['assessment']; a['reverts'].update(finding='observed', evidence_refs=[copy.deepcopy(EV)]); a['estimate_honesty'].update(finding='supported',evidence_refs=[copy.deepcopy(EV)])
        a['spend']['explicit']={'state':'known','usd':'1.25','coverage':'partial','evidence_refs':[copy.deepcopy(EV)]}; a['spend']['usage_revisions']=[copy.deepcopy(EV)]; validate_envelope(e)
        for mutate in [lambda d:d.update(rubric_ref='unknown'), lambda d:d['assessment']['reverts'].update(evidence_refs=[]), lambda d:d['assessment']['estimate_honesty'].update(evidence_refs=[]), lambda d:d['assessment']['spend']['inferred'].update(usd='0'), lambda d:d['assessment']['spend']['explicit'].update(evidence_refs=[]), lambda d:d['assessment'].update(evidence_refs=[])]:
            bad=copy.deepcopy(e); mutate(bad['data']); self.invalid(bad)

class OfflineHistory:
    """Synthetic oracle only: events and simulated receipts, never real services."""
    def __init__(self):
        self.by_id={}; self.by_order={}; self.conflict=False; self.events=[]; self.uncertain_occurrence=False
    def accept(self, raw):
        e=json.loads(raw); validate_envelope(e); d=e['data']; o=d['source_order']; identity=(e['source'],e['id']); logical=(d['root_key'],o['incarnation'],o['revision'])
        if identity in self.by_id or logical in self.by_order:
            if self.by_id.get(identity)==raw and self.by_order.get(logical)==raw: return 'duplicate'
            self.conflict=True; return 'conflict'
        self.by_id[identity]=raw; self.by_order[logical]=raw; self.events.append(e); return 'accepted'
    def current(self):
        if self.conflict or self.uncertain_occurrence: return ('unknown',None)
        if not self.events: return ('pending',None)
        epochs={e['data']['source_order']['incarnation'] for e in self.events}
        if len(epochs)!=1: return ('unknown',None)
        ordered=sorted(self.events,key=lambda e:e['data']['source_order']['revision'])
        reports={}; occurrences={}; last_disposition={}; latest=None
        for n,e in enumerate(ordered,1):
            d=e['data']; o=d['source_order']; c=d['completion']
            if o['revision']!=n: return ('pending',None)
            if n>1 and o['predecessor_event_id']!=ordered[n-2]['id']: return ('unknown',None)
            coordinate=lambda ref: None if ref is None else (ref['source'],ref['workspace_key'],ref['root_key'],ref['activity_id'])
            occurrence=coordinate(c['occurrence_ref']); prior=coordinate(c['predecessor_occurrence_ref'])
            identity=(occurrence,c['completed_at'],c['due_at'],prior)
            report=d['report_id']
            if report in reports and reports[report]!=identity: return ('unknown',None)
            if occurrence in occurrences and occurrences[occurrence]!=report: return ('unknown',None)
            if d['supersedes_event_id'] != last_disposition.get(report): return ('unknown',None)
            if occurrence != latest:
                if occurrence in occurrences or prior != latest: return ('unknown',None)
                latest=occurrence
            reports[report]=identity; occurrences[occurrence]=report; last_disposition[report]=e['id']
        return ('verified',ordered[-1])

def value(head_state, head, operator):
    if head_state != 'verified': return (None,False)
    grade=head['data']['grade']
    if operator is None: return (None,False)
    if grade is None: return (Fraction(operator),False)
    return (Fraction(2*operator+grade,3),abs(operator-grade)>=2)

def apply_report_to_view(view, state, head):
    # No authority to write operator grade, dismiss, or advance lifecycle.
    result=copy.deepcopy(view)
    result['current_value'],result['discrepancy']=value(state,head,view['operator_grade'])
    result['report_status']=head['data']['status'] if state=='verified' else 'unknown'
    return result

def recover_publication(saved, readback, puback, source_qualified=True):
    """Expected evidence states only; raw readback does not prove current projection."""
    broker = 'accepted' if puback else 'unknown'
    if readback in (None,b'') or not source_qualified:
        return {'broker':broker, 'readback':'unknown', 'current':'unknown', 'retry':saved}
    if readback == saved:
        return {'broker':broker, 'readback':'committed', 'current':'unknown', 'retry':None}
    return {'broker':broker, 'readback':'conflict', 'current':'unknown', 'retry':None}

class OfflineVectors(unittest.TestCase):
    def test_vr04_vr05_lost_ack_and_conflict(self):
        e=event(); saved=wire(e); model_calls=1; event_id=e['id']; history=OfflineHistory()
        self.assertEqual(history.accept(saved),'accepted')
        for readback in (None,b''):
            for ack in (False,True):
                receipt=recover_publication(saved,readback,ack)
                self.assertEqual(receipt['broker'],'accepted' if ack else 'unknown')
                self.assertEqual((receipt['readback'],receipt['current']),('unknown','unknown'))
                replay=receipt['retry']; self.assertEqual(replay,saved)
                self.assertEqual(history.accept(replay),'duplicate')
                self.assertEqual(json.loads(replay)['id'],event_id); self.assertEqual(model_calls,1)
        self.assertEqual(recover_publication(saved,saved,False),{'broker':'unknown','readback':'committed','current':'unknown','retry':None})
        self.assertEqual(recover_publication(saved,saved,False,source_qualified=False),{'broker':'unknown','readback':'unknown','current':'unknown','retry':saved})
        self.assertEqual(recover_publication(saved,b'different',True),{'broker':'accepted','readback':'conflict','current':'unknown','retry':None})
        self.assertEqual(history.accept(json.dumps(e,indent=2).encode()),'conflict')
        self.assertEqual(history.current(),('unknown',None))
        other=OfflineHistory(); other.accept(saved); altered=copy.deepcopy(e); altered['data']['assessment']['outcome']['positives']='changed content'
        self.assertEqual(other.accept(wire(altered)),'conflict')
        other=OfflineHistory(); other.accept(saved); altered=copy.deepcopy(e); altered['id']=V
        self.assertEqual(other.accept(wire(altered)),'conflict')
    def test_vr06_order_stale_fork_and_epoch(self):
        a=event(); b=revision(a,V); h=OfflineHistory()
        h.accept(wire(b)); self.assertEqual(h.current(),('pending',None))
        h.accept(wire(a)); self.assertEqual(h.current()[1]['id'],V)
        self.assertEqual(a['time'],b['time']); h.accept(wire(a)); self.assertEqual(h.current()[1]['id'],V)
        fork=copy.deepcopy(b); fork['id']=X; self.assertEqual(h.accept(wire(fork)),'conflict'); self.assertEqual(h.current(),('unknown',None))
        broken=OfflineHistory(); broken.accept(wire(a)); wrong=copy.deepcopy(b); wrong['data']['source_order']['predecessor_event_id']=X
        broken.accept(wire(wrong)); self.assertEqual(broken.current(),('unknown',None))
        epoch=OfflineHistory(); epoch.accept(wire(a)); changed=copy.deepcopy(a); changed['id']=X; changed['data']['source_order']['incarnation']=Y; epoch.accept(wire(changed)); self.assertEqual(epoch.current(),('unknown',None))
    def test_vr07_vr08_reopen_and_late_history(self):
        a=event(); a['data'].update(status='missing',grade=None,assessment=None,gap=copy.deepcopy(GAP)); validate_envelope(a)
        b=revision(a,V); self.assertEqual(b['data']['completion'],a['data']['completion'])
        c=revision(b,X,'abstained',reopen=True); h=OfflineHistory()
        for e in (a,b,c): h.accept(wire(e))
        self.assertEqual(h.current()[1]['id'],X); self.assertEqual(len(h.events),3)
        self.assertEqual(h.events[0]['data']['status'],'missing'); self.assertEqual(c['data']['completion']['predecessor_occurrence_ref'],a['data']['completion']['occurrence_ref'])
        self.assertEqual(h.accept(wire(a)),'duplicate'); self.assertEqual(h.current()[1]['id'],X)
        h.uncertain_occurrence=True; self.assertEqual(h.current(),('unknown',None)); self.assertEqual(len(h.events),3)
    def test_occurrence_history_contradictions_and_recovery(self):
        first=event(); correction=revision(first,V); reopened=revision(correction,X,reopen=True)
        recovered=revision(reopened,Y)
        valid=OfflineHistory()
        for e in (reopened,recovered,first,correction): valid.accept(wire(e))
        self.assertEqual(valid.current()[0], 'verified')
        self.assertEqual(valid.current()[1]['id'],Y)
        self.assertEqual(len(valid.events),4)

        shifted=revision(first,V)
        shifted['data']['completion'].update(completed_at='2026-12-25T00:00:00Z',due_at='2026-12-26T00:00:00Z')
        changed_report=revision(first,V); changed_report['data']['report_id']=X
        missing_link=revision(first,V,reopen=True); missing_link['data']['completion']['predecessor_occurrence_ref']=None
        reused_report=revision(first,V,reopen=True); reused_report['data']['report_id']=first['data']['report_id']
        for bad in (shifted,changed_report,missing_link,reused_report):
            with self.subTest(bad=bad['data']):
                validate_envelope(bad)  # Individually valid; the contradiction is historical.
                history=OfflineHistory(); history.accept(wire(first)); history.accept(wire(bad))
                self.assertEqual(history.current(),('unknown',None)); self.assertEqual(len(history.events),2)

        second=revision(first,V,reopen=True); late=revision(second,X)
        late['data']['report_id']=first['data']['report_id']
        late['data']['completion']=copy.deepcopy(first['data']['completion'])
        validate_envelope(late)
        history=OfflineHistory()
        for e in (first,second,late): history.accept(wire(e))
        self.assertEqual(history.current(),('unknown',None))
        self.assertEqual([e['id'] for e in history.events],[U,V,X])

    def test_per_occurrence_supersession_history(self):
        first=event(); correction=revision(first,V); reopened=revision(correction,X,reopen=True)
        history=OfflineHistory()
        for e in (first,correction,reopened): history.accept(wire(e))
        self.assertEqual(history.current(),('verified',reopened))
        self.assertEqual([e['data']['supersedes_event_id'] for e in history.events],[None,U,None])

        unrelated=revision(first,V); unrelated['data']['supersedes_event_id']=X
        second_first=revision(first,V); second_first['data'].update(supersedes_event_id=None,correction_reason=None)
        reopen_supersedes=revision(first,V,reopen=True)
        reopen_supersedes['data'].update(supersedes_event_id=U,correction_reason='incorrect cross-occurrence')
        for bad in (unrelated,second_first,reopen_supersedes):
            with self.subTest(supersedes=bad['data']['supersedes_event_id'], report=bad['data']['report_id']):
                validate_envelope(bad)
                history=OfflineHistory(); history.accept(wire(first)); history.accept(wire(bad))
                self.assertEqual(history.current(),('unknown',None))
                self.assertEqual(history.events,[first,bad])

        third=revision(correction,X); third['data']['supersedes_event_id']=U
        validate_envelope(third)
        history=OfflineHistory()
        for e in (first,correction,third): history.accept(wire(e))
        self.assertEqual(history.current(),('unknown',None))
        self.assertEqual(history.events,[first,correction,third])

    def test_vr09_vr10_value_and_noninterference(self):
        a=event(); h=OfflineHistory(); h.accept(wire(a)); state,head=h.current()
        self.assertEqual(value(state,head,None),(None,False)); self.assertEqual(value(state,head,4),(Fraction(10,3),True))
        for status in ('missing','abstained'):
            h2=OfflineHistory(); h2.accept(wire(a)); b=revision(a,V,status,reopen=True); h2.accept(wire(b)); state,head=h2.current()
            self.assertEqual(value(state,head,4),(Fraction(4),False)); self.assertEqual(h2.events[0]['data']['grade'],2)
            queue={'open':True,'operator_grade':4,'lifecycle':'completed'}
            shown=apply_report_to_view(queue,state,head)
            self.assertEqual((shown['open'],shown['operator_grade'],shown['lifecycle']),(True,4,'completed'))
            self.assertEqual(shown['current_value'],Fraction(4)); self.assertEqual(shown['report_status'],status)
            h2.accept(wire(a)); self.assertEqual(h2.current()[1]['id'],V)
            h2.uncertain_occurrence=True; self.assertEqual(value(*h2.current(),4),(None,False))

if __name__=='__main__': unittest.main()
