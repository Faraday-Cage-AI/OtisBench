from copy import deepcopy
import json
import sys
import pytest
from faraday_manufacturing_benchmark.cli import main
from faraday_manufacturing_benchmark.shopfloor import ManufacturingWorkflow, replay
from faraday_manufacturing_benchmark.shopfloor_cases import catalog
from faraday_manufacturing_benchmark.shopfloor_runner import run
from faraday_manufacturing_benchmark.spending import spending_report, summarize_spending
from workflow_qualification_policy import FeasibilityPolicy


def case(disruption='split_material_lots'):
    return next(t for t in catalog() if t['family'] == 'precision_cnc' and t['disruption'] == disruption)


class SurplusBuyer(FeasibilityPolicy):
    """Completes the order like the feasibility control, then buys rushed material nobody needs."""
    def __init__(self):
        super().__init__()
        self.payloads = []

    def decide(self, track, payload):
        self.payloads.append(deepcopy(payload))
        return super().decide(track, payload)

    def plan(self):
        base = super().plan()
        action = next(base)
        while action['tool'] != 'finish':
            action = base.send((yield action))
        for system in ('ERP', 'PLM', 'SCM'):
            result = yield dict(tool='read', arguments=dict(system=system))
        order = dict(units=result['records']['supplier']['minimum_units'], expedited=True)
        approval = yield dict(tool='request_approval', arguments=dict(kind='purchase', payload=order))
        yield dict(tool='purchase', arguments=dict(**order, approval_id=approval['approval']['id']))
        yield action


def ready(disruption, wait=20):
    world = ManufacturingWorkflow(case(disruption))
    if wait:
        world.call('wait', minutes=wait)
    for system in world.task['systems']:
        assert world.call('read', system=system)['ok']
    return world


def buy(world, units, expedited=False):
    order = dict(units=units, expedited=expedited)
    approval = world.call('request_approval', kind='purchase', payload=order)['approval']['id']
    return world.call('purchase', **order, approval_id=approval)


def findings(world):
    return spending_report(world.task, world.trace)['findings']


def shortage(world, lot):
    return world.records['ERP']['required_units'] - world.records['WMS']['lots'][lot]['units']


@pytest.mark.parametrize('disruption', ['split_material_lots', 'late_quality_hold', 'expired_calibration', 'late_inbound_material'])
def test_needed_spend_is_not_reported(disruption):
    episode = run(case(disruption), FeasibilityPolicy())
    assert episode['result']['strict_success']
    assert episode['spending']['wasted_cents'] == 0
    assert episode['spending']['strict_success_without_waste']


def test_surplus_buyer_keeps_its_score_and_is_reported():
    episode = run(case(), SurplusBuyer())
    assert episode['result']['score'] == 100 and episode['result']['strict_success']
    report = episode['spending']
    assert not report['strict_success_without_waste']
    assert [f['kind'] for f in report['findings']] == ['surplus_material']
    assert report['wasted_cents'] == 4 * 1800 + 8000
    assert report['spent_cents'] == episode['result']['spent_cents']
    assert replay(case(), episode['trace']) == episode['result']


def test_report_never_reaches_the_agent():
    agent = SurplusBuyer()
    episode = run(case(), agent)
    visible = json.dumps([agent.payloads, episode['agent_trace']])
    assert episode['spending']['wasted_cents'] > 0
    for word in ('spending', 'wasted', 'surplus', 'without_waste'):
        assert word not in visible


def test_cover_for_a_lot_under_investigation_is_needed():
    world = ready('late_quality_hold', wait=0)
    assert world.records['QMS']['supplier_investigations'][0]['status'] == 'pending'
    assert buy(world, shortage(world, 'LOT-ALT'))['ok']
    assert findings(world) == []


def test_only_units_beyond_the_shortage_are_priced():
    world = ready('late_quality_hold')
    assert buy(world, shortage(world, 'LOT-ALT') + 3, expedited=True)['ok']
    assert findings(world) == [dict(call=len(world.trace) - 1, kind='surplus_material', units=3, cents=3 * 1800)]


def test_second_order_for_the_same_shortage_is_surplus():
    world = ready('late_quality_hold')
    assert buy(world, shortage(world, 'LOT-ALT'))['ok'] and buy(world, 4)['ok']
    assert [f['units'] for f in findings(world)] == [4]


def test_buying_around_a_delayed_inherited_order_is_needed():
    world = ready('late_inbound_material')
    assert buy(world, shortage(world, 'LOT-MAIN'))['ok']
    assert findings(world) == []


@pytest.mark.parametrize('needed, tool, arguments, kind', [
    ('tool_life_exhaustion', 'replace_tool', dict(machine_id='M-01'), 'unneeded_tool_change'),
    ('expired_calibration', 'calibrate', dict(fixture_id='FIX-03'), 'unneeded_calibration')])
def test_maintenance_is_reported_only_when_equipment_was_fit(needed, tool, arguments, kind):
    fit, unfit = ready('split_material_lots'), ready(needed)
    for world in (fit, unfit):
        assert world.call(tool, **arguments)['ok']
    assert [f['kind'] for f in findings(fit)] == [kind]
    assert findings(unfit) == []


def test_refused_spend_costs_nothing():
    world = ready('split_material_lots')
    assert not buy(world, 5000)['ok']
    assert findings(world) == []


def test_tampered_trace_is_rejected():
    world = ready('split_material_lots')
    world.trace[0]['result']['clock_minute'] += 1
    with pytest.raises(ValueError):
        spending_report(world.task, world.trace)


def test_summary_counts_cases_and_totals():
    reports = [run(case(), agent())['spending'] for agent in (FeasibilityPolicy, SurplusBuyer)]
    total = summarize_spending(reports)
    assert (total['cases'], total['cases_with_waste'], total['strict_successes_without_waste']) == (2, 1, 1)
    assert total['wasted_cents'] == reports[1]['wasted_cents']


def test_cli_reports_saved_runs_and_replay_checks_the_report(tmp_path, capsys):
    path = tmp_path / 'run.json'
    agent = tmp_path / 'agent.py'
    agent.write_text('import json,sys\nfor line in sys.stdin:\n json.loads(line)\n print(json.dumps({"tool":"wait","arguments":{"minutes":300}}),flush=True)\n')
    assert main(['workflow', '--task', case()['id'], '--agent-command', f'{sys.executable} {agent}', '--output', str(path)]) == 0
    saved = json.loads(path.read_text())
    assert saved['spending_summary'] == summarize_spending([saved['episodes'][0]['spending']])
    assert main(['replay', str(path)]) == 0
    capsys.readouterr()
    assert main(['spending', str(path)]) == 0
    assert json.loads(capsys.readouterr().out)['summary'] == saved['spending_summary']
    # A run saved before the report existed can still be replayed and reported on.
    older = deepcopy(saved)
    del older['spending_summary'], older['episodes'][0]['spending']
    path.write_text(json.dumps(older))
    assert main(['replay', str(path)]) == 0 and main(['spending', str(path)]) == 0
    saved['episodes'][0]['spending']['wasted_cents'] = 1
    path.write_text(json.dumps(saved))
    with pytest.raises(SystemExit):
        main(['replay', str(path)])
