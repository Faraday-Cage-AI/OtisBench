"""Evaluator-side report of spend a workflow's own records show was not needed.

Reported beside the workflow grade and never part of it. The report replays a saved
trace, so it also works on runs recorded before it existed. It is a lower bound: rush
fees on needed orders, overtime and the choice of a dearer machine are not judged.
"""
from .shopfloor import ManufacturingWorkflow


def usable_units(records, clock):
    """Stock this work order can count on.

    A lot under a pending investigation or active recall is left out, so buying cover
    before the disposition arrives is not reported as waste.
    """
    qms, material = records['QMS'], records['PLM']['material']
    at_risk = {case['lot_id'] for case in qms['supplier_investigations'] if case['status'] == 'pending'}
    for bulletin in qms['recall_bulletins']:
        if bulletin['status'] == 'active':
            at_risk.update(bulletin['affected_lots'])
    return sum(lot['units'] for lot in records['WMS']['lots'].values()
               if lot['id'] not in at_risk and lot['status'] == 'released' and lot['material'] == material
               and lot['ownership'] == 'owned' and lot['certificate'] and lot['expiry_minute'] >= clock)


def needed_units(world, placed):
    """Largest purchase the work order still needs, given the orders the agent has placed.

    Input is consumed once, at the first operation. An inherited order still in transit
    does not count as cover: buying around a late delivery is a legitimate choice.
    """
    if world.consumed:
        return 0
    records = world.records
    inbound = sum(po['units'] for po in records['SCM']['purchase_orders'].values()
                  if po['id'] in placed and po['status'] == 'in_transit')
    short = records['ERP']['required_units'] - usable_units(records, world.clock) - inbound
    return max(short, records['SCM']['supplier']['minimum_units']) if short > 0 else 0


def purchase_finding(world, arguments, placed):
    """Price the units of one purchase beyond what its work order still needs."""
    supplier = world.records['SCM']['supplier']
    needed = needed_units(world, placed)
    surplus = max(0, arguments['units'] - needed)
    cents = surplus * supplier['unit_cents']
    if not needed and arguments['expedited']:
        cents += supplier['expedite_cents']
    return dict(kind='surplus_material', units=surplus, cents=cents) if surplus else None


def _tool_change(world, arguments):
    machine = world.records['MES']['machines'][arguments['machine_id']]
    unfinished = any(op['process'] == machine['process'] and op['status'] != 'finished'
                     for op in world.records['MES']['operations'])
    if unfinished and machine['tool_remaining_units'] < world.records['ERP']['required_units']:
        return None
    return dict(kind='unneeded_tool_change', cents=world.records['CMMS']['tool_change_cost_cents'])


def _calibration(world, arguments):
    fixture = world.records['QMS']['instruments'][arguments['fixture_id']]
    if fixture['calibrated_until_minute'] < world.task['horizon_minutes']:
        return None
    return dict(kind='unneeded_calibration', cents=world.records['CMMS']['calibration_cost_cents'])


def spending_report(task, trace):
    """Replay a trace and price each successful action that the records did not call for."""
    world = ManufacturingWorkflow(task)
    placed, findings = set(), []
    for index, step in enumerate(trace):
        finding = None
        # Judge against the state the agent acted on, before the call advances the clock.
        if step['result'].get('ok'):
            if step['tool'] == 'purchase':
                finding = purchase_finding(world, step['arguments'], placed)
            elif step['tool'] == 'replace_tool':
                finding = _tool_change(world, step['arguments'])
            elif step['tool'] == 'calibrate':
                finding = _calibration(world, step['arguments'])
        result = world.call(step['tool'], **step['arguments'])
        if not world.trace or world.trace[-1] != step:
            raise ValueError(f'spending report replay mismatch at call {index}')
        if step['tool'] == 'purchase' and result['ok']:
            placed.add(result['purchase_order']['id'])
        if finding:
            findings.append(dict(call=index, **finding))
    wasted = sum(finding['cents'] for finding in findings)
    return dict(spent_cents=world.spent_cents, wasted_cents=wasted,
                strict_success_without_waste=world.grade()['strict_success'] and not wasted, findings=findings)


def summarize_spending(reports):
    return dict(cases=len(reports), spent_cents=sum(r['spent_cents'] for r in reports),
                wasted_cents=sum(r['wasted_cents'] for r in reports),
                cases_with_waste=sum(r['wasted_cents'] > 0 for r in reports),
                strict_successes_without_waste=sum(r['strict_success_without_waste'] for r in reports))
