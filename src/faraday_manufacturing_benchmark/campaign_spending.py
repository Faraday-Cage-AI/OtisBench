"""Evaluator-side report of campaign spend that no order needed.

Orders share machines, instruments and people, so maintenance done during one order can
protect a later one. It is reported only when it could not have helped any remaining
work, or when the rest of the run shows that the previous state would have lasted until
the agent paid for the same thing again. Like the workflow report, this is a lower bound
kept apart from the grade. It lives outside `campaign.py` and its fingerprinted sources,
so saved campaigns still replay and resume.
"""
from collections import defaultdict

from .campaign import ProductionCampaign
from .shopfloor_views import AgentView
from .spending import needed_units, purchase_finding


def _unfinished(plant, process=None):
    """Operations still to be finished on any order, released or in the public backlog."""
    return [(world, op) for world in plant.orders.values() for op in world.records['MES']['operations']
            if op['status'] != 'finished' and process in (None, op['process'])]


def _fixture_in_demand(plant, fixture_id):
    for world in plant.orders.values():
        route = world.records['MES']['operations']
        if any(op['fixture'] == fixture_id and op['status'] != 'finished' for op in route):
            return True
        if route[-1]['fixture'] == fixture_id and not world.records['QMS']['release']:
            return True
    return False


def _tool_findings(changes, capacity):
    """A change is waste if the old tool could have done the work the new one did, and either
    covered all remaining work, was still at rated life, or was followed by another change."""
    findings, life = [], None
    for position, change in enumerate(changes):
        life = change['life'] if life is None else life
        repeated = position + 1 < len(changes)
        if change['used'] <= life and (change['demand'] <= life or life >= capacity or repeated):
            findings.append(change['finding'])
            life -= change['used']  # judge the next change as if this one had not happened
        else:
            life = None
    return findings


def _validity_findings(renewals, horizon):
    """A renewal is waste if nothing used the extra validity, and either no work remained, the
    old validity reached the horizon, or another renewal began before the old one lapsed."""
    findings, valid = [], None
    for position, renewal in enumerate(renewals):
        valid = renewal['valid'] if valid is None else valid
        repeated = position + 1 < len(renewals) and renewals[position + 1]['minute'] <= valid
        if renewal['used_until'] <= valid and (not renewal['demand'] or valid >= horizon or repeated):
            findings.append(renewal['finding'])
        else:
            valid = None
    return findings


class _Ledger:
    def __init__(self, plant):
        self.plant = plant
        self.findings = []
        self.placed = defaultdict(set)     # work order -> purchase orders the agent placed
        self.hedged = {}                   # allocation -> whether it was reasonable when booked
        self.tools = defaultdict(list)
        self.validity = defaultdict(list)

    def inspect(self, index, tool, arguments):
        """Describe a successful call against the state the agent acted on."""
        plant = self.plant
        if tool == 'act':
            world = plant.orders[arguments['work_order_id']]
            action, given = arguments['action'], arguments['parameters']
            if action == 'purchase':
                finding = purchase_finding(world, given, self.placed[world.key])
                return dict(finding, call=index, work_order=world.key) if finding else None
            if action == 'replace_tool':
                machine = plant.machines[given['machine_id']]
                demand = sum(owner.records['ERP']['required_units'] for owner, _ in _unfinished(plant, machine['process']))
                self.tools[machine['id']].append(dict(life=machine['tool_remaining_units'], demand=demand, used=0,
                    finding=dict(call=index, kind='unneeded_tool_change', resource=machine['id'],
                                 cents=world.records['CMMS']['tool_change_cost_cents'])))
            elif action == 'calibrate':
                fixture = given['fixture_id']
                self._renew(index, fixture, 'unneeded_calibration', plant.fixtures[fixture]['calibrated_until_minute'],
                            _fixture_in_demand(plant, fixture), world.records['CMMS']['calibration_cost_cents'])
            elif action == 'measure':
                self._use(given['fixture_id'], plant.clock + 1)
        elif tool == 'reserve_supply':
            world = plant.orders[arguments['work_order_id']]
            # Before release only the order quantity is visible, so an early booking is a hedge.
            self.hedged[f'RES-SUP-{len(plant.allocations) + 1:04}'] = (
                plant.clock < world.release_minute or needed_units(world, self.placed[world.key]) > 0)
        elif tool == 'service_machine':
            machine = plant.machines[arguments['machine_id']]
            covered = max((row['covered_until_minute'] for row in plant.services if row['machine_id'] == machine['id']), default=0)
            self._renew(index, machine['id'], 'unneeded_service', covered,
                        bool(_unfinished(plant, machine['process'])), plant.service_cost_cents)
        elif tool == 'repair_machine':
            machine = plant.machines[arguments['machine_id']]
            if not _unfinished(plant, machine['process']):
                return dict(call=index, kind='unneeded_repair', resource=machine['id'], cents=plant.repair_cost_cents)
        elif tool == 'renew_qualification':
            person = plant.operators[arguments['operator_id']]
            self._renew(index, person['id'], 'unneeded_qualification', person['certified_until_minute'],
                        bool(_unfinished(plant, person['process'])), plant.renewal_cost_cents)
        elif tool == 'order_spares':
            return self._spares(index, **arguments)
        return None

    def _spares(self, index, kind, quantity, expedited):
        """Whole packs beyond one kit for every operation left to finish."""
        plant, quote = self.plant, self.plant.spare_catalog[kind]
        inbound = sum(row['quantity'] for row in plant.spare_orders.values() if row['kind'] == kind and row['status'] == 'in_transit')
        extra = plant.spares[kind] + inbound + quantity - len(_unfinished(plant))
        extra = min(quantity, max(0, extra)) // quote['pack_units'] * quote['pack_units']
        if not extra:
            return None
        cents = extra * quote['unit_cents'] + (3500 if expedited and extra == quantity else 0)
        return dict(call=index, kind='surplus_spares', resource=kind, units=extra, cents=cents)

    def _renew(self, index, resource, kind, valid, demand, cents):
        self.validity[resource].append(dict(minute=self.plant.clock + 1, valid=valid, demand=demand, used_until=0,
            finding=dict(call=index, kind=kind, resource=resource, cents=cents)))

    def _use(self, resource, minute):
        if self.validity[resource]:
            latest = self.validity[resource][-1]
            latest['used_until'] = max(latest['used_until'], minute)

    def settle(self, index, tool, arguments, result):
        """Record what the call changed, including bookings that lapsed as the clock moved."""
        plant = self.plant
        if tool == 'act' and result['ok']:
            world, given = plant.orders[arguments['work_order_id']], arguments['parameters']
            if arguments['action'] == 'purchase':
                self.placed[world.key].add(next(reversed(world.records['SCM']['purchase_orders'])))
            elif arguments['action'] == 'start_operation':
                op = next(o for o in world.records['MES']['operations'] if o['id'] == given['operation_id'])
                if self.tools[op['machine']]:
                    self.tools[op['machine']][-1]['used'] += op['units']
                for resource in (op['operator'], op['fixture']):
                    self._use(resource, op['finish'])
        for key, row in plant.allocations.items():
            if key not in self.hedged or row['status'] not in ('cancelled', 'expired', 'used'):
                continue
            hedged = self.hedged.pop(key)
            if row['status'] == 'cancelled' and not hedged:
                self.findings.append(dict(call=index, kind='unneeded_booking', work_order=row['work_order'], cents=row['cancellation_fee_cents']))
            elif row['status'] == 'expired':
                # Cancelling was always open and cheaper, so only its fee can be justified.
                cents = row['deposit_cents'] - (min(plant.cancellation_fee_cents, row['deposit_cents']) if hedged else 0)
                if cents:
                    self.findings.append(dict(call=index, kind='lapsed_booking', work_order=row['work_order'], cents=cents))

    def close(self):
        findings = list(self.findings)
        for changes in self.tools.values():
            findings += _tool_findings(changes, self.plant.tool_capacity)
        for renewals in self.validity.values():
            findings += _validity_findings(renewals, self.plant.task['horizon_minutes'])
        return sorted(findings, key=lambda finding: finding['call'])


def campaign_spending_report(task, artifact):
    """Replay a saved campaign and price what no order needed."""
    plant, view = ProductionCampaign(task), AgentView(artifact['alias_nonce'])
    ledger = _Ledger(plant)
    for index, step in enumerate(artifact['trace']):
        finding = ledger.inspect(index, step['tool'], step['arguments']) if step['result'].get('ok') else None
        result = plant.call(step['tool'], step['arguments'], view)
        if plant.trace[-1] != step:
            raise ValueError(f'spending report replay mismatch at call {index}')
        if finding:
            ledger.findings.append(finding)
        ledger.settle(index, step['tool'], step['arguments'], result)
    grade, findings = plant.grade(), ledger.close()
    if grade != artifact['result']:
        raise ValueError('spending report terminal mismatch')
    wasted = sum(finding['cents'] for finding in findings)
    return dict(spent_cents=plant.spent_cents, wasted_cents=wasted,
                strict_success_without_waste=grade['strict_success'] and not wasted, findings=findings)
