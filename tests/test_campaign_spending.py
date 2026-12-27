"""Which shared-plant spend is reported, and which is left alone because it can help later orders."""
from copy import deepcopy
import json
import sys

import pytest

from test_campaign import TwoOrderControl, act, micro_task, plant
from test_campaign_logistics import approve_purchase, book
from faraday_manufacturing_benchmark.campaign import ProductionCampaign, replay, run
from faraday_manufacturing_benchmark.campaign_spending import _tool_findings, _validity_findings, campaign_spending_report
from faraday_manufacturing_benchmark.cli import main
from faraday_manufacturing_benchmark.shopfloor_views import AgentView


def report(world, view):
    return campaign_spending_report(world.task, dict(trace=world.trace, alias_nonce=view.nonce, result=world.grade()))


def kinds(world, view):
    return [finding['kind'] for finding in report(world, view)['findings']]


def change_tool(world, view, machine='M-01'):
    for system in ('CMMS', 'MES'):
        act(world, view, 'WO-0001', 'read', system=system)
    act(world, view, 'WO-0001', 'replace_tool', machine_id=machine)


def calibrate(world, view, fixture='FIX-01'):
    for system in ('CMMS', 'QMS'):
        act(world, view, 'WO-0001', 'read', system=system)
    act(world, view, 'WO-0001', 'calibrate', fixture_id=fixture)


def root(world, view, tool, **arguments):
    result = world.call(tool, arguments, view)
    assert result['ok'], result
    return result


class LateToolChange(TwoOrderControl):
    """Completes every order like the control, but changes a tool after the last shipment."""
    queue = None

    def decide(self, track, payload):
        if self.queue is None:
            decision = super().decide(track, payload)
            if self.index < len(self.orders or [0]) - 1 or decision['arguments'].get('action') != 'finish':
                return decision
            order = decision['arguments']['work_order_id']
            step = lambda action, **parameters: dict(tool='act', arguments=dict(work_order_id=order, action=action, parameters=parameters))
            self.queue = [step('read', system='CMMS'), step('read', system='MES'), step('replace_tool'), decision]
        elif not self.queue:
            return super().decide(track, payload)
        if self.queue[0]['arguments']['action'] == 'replace_tool':
            self.queue[0]['arguments']['parameters'] = dict(machine_id=sorted(payload['last_result']['records']['machines'])[0])
        return self.queue.pop(0)


def test_clean_campaign_reports_nothing_and_a_late_tool_change_is_priced_without_changing_the_score():
    task = micro_task()
    clean, wasteful = run(task, TwoOrderControl()), run(task, LateToolChange())
    for artifact in (clean, wasteful):
        assert artifact['result']['strict_success'] and artifact['result']['score'] == 100
        assert replay(task, artifact) == artifact['result']
    assert campaign_spending_report(task, clean) == dict(spent_cents=clean['result']['spent_cents'], wasted_cents=0,
                                                         strict_success_without_waste=True, findings=[])
    value = campaign_spending_report(task, wasteful)
    assert [f['kind'] for f in value['findings']] == ['unneeded_tool_change']
    assert value['wasted_cents'] == 4000 and not value['strict_success_without_waste']


def longer_plant():
    # Four orders need more work from the first machine than its opening tool can do.
    world, view = ProductionCampaign(micro_task(count=4)), AgentView('component-test')
    assert sum(o.records['ERP']['required_units'] for o in world.orders.values()) > world.machines['M-01']['tool_remaining_units']
    return world, view


def test_early_maintenance_that_can_help_later_orders_is_not_reported():
    world, view = longer_plant()
    root(world, view, 'service_machine', machine_id='M-01')
    root(world, view, 'renew_qualification', operator_id='EMP-01')
    calibrate(world, view)
    change_tool(world, view)
    assert kinds(world, view) == []


def test_repeating_maintenance_before_the_first_was_used_is_reported_once():
    world, view = longer_plant()
    for _ in range(2):
        change_tool(world, view)
        calibrate(world, view)
        root(world, view, 'renew_qualification', operator_id='EMP-01')
    assert sorted(kinds(world, view)) == ['unneeded_calibration', 'unneeded_qualification', 'unneeded_tool_change']


def test_a_tool_that_could_finish_every_remaining_order_did_not_need_changing():
    world, view = plant()
    change_tool(world, view)
    assert kinds(world, view) == ['unneeded_tool_change']


@pytest.mark.parametrize('changes, wasted', [
    ([(10, 200, 100)], []),                 # worn out: needed
    ([(60, 200, 40)], []),                  # early, while more work than the old tool could do remained
    ([(60, 50, 50)], [0]),                  # the old tool covered all remaining work
    ([(120, 200, 40)], [0]),                # already at rated life
    ([(30, 200, 20), (100, 180, 90)], [0]),  # changed again before the first change was needed
    ([(30, 200, 90), (30, 110, 90)], []),   # both used
])
def test_tool_change_rule(changes, wasted):
    rows = [dict(life=life, demand=demand, used=used, finding=index) for index, (life, demand, used) in enumerate(changes)]
    assert _tool_findings(rows, 120) == wasted


@pytest.mark.parametrize('renewals, wasted', [
    ([(800, 900, True, 0)], []),                             # early, with work remaining
    ([(800, 900, False, 0)], [0]),                           # nothing left to protect
    ([(800, 3000, True, 0)], [0]),                           # already valid to the horizon
    ([(100, 900, True, 0), (850, 1600, True, 0)], [0]),      # the old validity lasted until the next renewal
    ([(100, 900, True, 950), (850, 1600, True, 0)], []),     # a job relied on the extension
    ([(100, 900, True, 0), (950, 1600, True, 0)], []),       # the extension bridged a gap
])
def test_renewal_rule(renewals, wasted):
    rows = [dict(minute=minute, valid=valid, demand=demand, used_until=used, finding=index)
            for index, (minute, valid, demand, used) in enumerate(renewals)]
    assert _validity_findings(rows, 2880) == wasted


def test_renewing_a_qualification_that_covers_the_horizon_is_reported():
    world, view = plant()
    root(world, view, 'renew_qualification', operator_id='EMP-01-Q')
    assert kinds(world, view) == ['unneeded_qualification']


def test_surplus_material_is_priced_against_its_own_order():
    world, view = plant()
    allocation = book(world, view, units=4)
    approval = approve_purchase(world, view, 'WO-0001', allocation, 4)
    act(world, view, 'WO-0001', 'purchase', units=4, expedited=False, approval_id=approval, allocation_id=allocation)
    (finding,) = report(world, view)['findings']
    assert (finding['kind'], finding['work_order'], finding['units'], finding['cents']) == ('surplus_material', 'WO-0001', 4, 7200)


def test_cancelled_bookings_are_waste_only_when_the_order_had_stock():
    world, view = plant()
    booked = [book(world, view), book(world, view, owner='WO-0002')]
    for allocation in booked:  # the second order is unreleased, so its shortage was still unknown
        root(world, view, 'cancel_supply', allocation_id=allocation)
    findings = report(world, view)['findings']
    assert [(f['kind'], f['work_order'], f['cents']) for f in findings] == [('unneeded_booking', 'WO-0001', 500)]


def test_a_lapsed_booking_costs_more_than_cancelling_it():
    world, view = plant()
    book(world, view, owner='WO-0002')
    root(world, view, 'wait', minutes=300)
    root(world, view, 'wait', minutes=300)
    (finding,) = report(world, view)['findings']
    assert (finding['kind'], finding['cents']) == ('lapsed_booking', 1440 - 500)


def test_spares_are_reported_only_beyond_one_kit_per_remaining_operation():
    world, view = plant()
    root(world, view, 'order_spares', kind='tooling_kit', quantity=4, expedited=False)
    assert kinds(world, view) == []
    root(world, view, 'order_spares', kind='tooling_kit', quantity=8, expedited=False)
    # Two on hand, twelve ordered, six operations left: eight more than could be used.
    (finding,) = report(world, view)['findings']
    assert (finding['kind'], finding['units'], finding['cents']) == ('surplus_spares', 8, 8 * 1200)


def test_refused_actions_and_partial_campaigns_are_handled():
    world, view = plant()
    assert not world.call('repair_machine', dict(machine_id='M-01'), view)['ok']
    assert not world.call('order_spares', dict(kind='tooling_kit', quantity=3, expedited=False), view)['ok']
    assert not world.call('act', dict(work_order_id='WO-0001', action='replace_tool', parameters={}), view)['ok']
    value = report(world, view)
    assert value['findings'] == [] and not value['strict_success_without_waste']


def test_tampered_campaign_is_rejected():
    world, view = plant()
    root(world, view, 'read_campaign')
    artifact = dict(trace=deepcopy(world.trace), alias_nonce=view.nonce, result=world.grade())
    artifact['trace'][0]['state_hash'] = 'bad'
    with pytest.raises(ValueError):
        campaign_spending_report(world.task, artifact)


def test_cli_reports_a_saved_campaign(tmp_path, capsys):
    from faraday_manufacturing_benchmark.campaign import catalog
    path, agent = tmp_path / 'campaign.json', tmp_path / 'agent.py'
    agent.write_text('import json,sys\nfor line in sys.stdin:\n json.loads(line)\n print(json.dumps({"tool":"order_spares","arguments":{"kind":"repair_kit","quantity":2,"expedited":False}}),flush=True)\n')
    main(['campaign', '--task', catalog()[0]['id'], '--agent-command', f'{sys.executable} {agent}', '--stop-after', '2', '--output', str(path)])
    capsys.readouterr()
    assert main(['spending', str(path)]) == 0
    value = json.loads(capsys.readouterr().out)
    assert value['summary']['cases'] == 1 and value['summary']['spent_cents'] == 10000
    assert value['summary']['wasted_cents'] == 0
