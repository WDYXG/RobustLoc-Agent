"""Four V5 slots for matched, causal hierarchical RSSI development experiments."""

import argparse
from pathlib import Path

from v5.researcher.io import canonical, read, write_new
from . import round2, runner, transport_v2


SLOTS = ('B', 'C', 'D', 'temporal')
TASKS = {
    'B': 'Fixed position within each fresh packet batch, continuous-time CV between outputs. '
         'Single Gaussian posterior. Compare B with the archived independent constant-position joint solver.',
    'C': 'Profile position directions, then enable the shared velocity term only with sufficient motion information. '
         'Compare C with B, holding the remaining settings fixed.',
    'D': 'Keep and reweight distinct dynamic Gaussian hypotheses. Choose B or C as single-mode parent. '
         'Use identical measurements and transition/noise settings.',
    'temporal': 'Choose B, C or D for a matched pair. Compare OU to white Gaussian process error at the same marginal '
                'variance and identical short-time Student-t noise. Also run both with a Gaussian nugget as sensitivity.'
}
CHOICES = {
    'B': ('B',), 'C': ('gain-0.25', 'gain-0.50', 'gain-0.75'),
    'D': ('B-2modes', 'B-3modes', 'B-4modes', 'C-2modes', 'C-3modes', 'C-4modes'),
    'temporal': ('B', 'C', 'D')
}
METRICS = {
    'success5': 'higher', 'cep90_m': 'lower', 'rmse_m': 'lower',
    'stationary_speed_median_m_s': 'lower', 'credible95_coverage_error': 'lower',
    'median_region_area_sum_m2': 'lower', 'mean_packet_log_density': 'higher'
}
ENDPOINTS = {
    'B': ('success5', 'cep90_m', 'rmse_m', 'credible95_coverage_error', 'median_region_area_sum_m2'),
    'C': tuple(METRICS), 'D': tuple(METRICS), 'temporal': tuple(METRICS),
}
TEXTS = ('question', 'hypothesis', 'objective', 'derivation', 'paired_design', 'failure_condition', 'reason_for_choice')
FOUNDATION = {
    'observation': '3D log-RSSI for every packet, full July 3 fixed-mean calibration prior. OU by beacon, Student-t nugget.',
    'filter': 'Disjoint fresh packet batches on the same 5 s output grid. The 10 s causal window limits availability but '
              'already assimilated packets are not used again. At the start of each complete task reset the posterior.',
    'scoring': 'Seven June 26 whole-task leave-one-out noise fits, frozen grid and scoring population. '
               'Prior results are development observations only. Prospective positive improvement in the selected '
               'metric supports the directional hypothesis descriptively. No independent generalization claim.',
    'history': {'Explore03_S5': .9221864670, 'A_S5': .6755279, 'window_constant_S5': .818902,
                'A_stationary_speed_median_m_s': .60542, 'residual_OU_gain_nats_packet': .0114856,
                'prior_OU_position_region_comparison': 'tie', 'prior_two_beacon_mirror': 'known exact ambiguity'}
}


def schema(slot):
    return runner.object_schema(dict(configuration=round2.enum(CHOICES[slot]), primary_metric=round2.enum(ENDPOINTS[slot]),
                                     **{field: runner.TEXT for field in TEXTS}))


def valid(slot, proposal):
    return proposal is not None and transport_v2.matches_schema(proposal, schema(slot)) and all(
        0 < len(proposal[key].strip()) <= 1800 for key in TEXTS)


def request(run, slot):
    i = SLOTS.index(slot)
    folder = run / f'slot-{i + 1:02d}'
    folder.mkdir(parents=True, exist_ok=False)
    prior = [read(run / f'slot-{j + 1:02d}' / 'verdict.json') for j in range(i)]
    available = {'B': 'B', 'C': 'C', 'D': 'D'}
    candidates = [name for name in CHOICES[slot] if (slot in ('B', 'C') or
                  name.split('-')[0] in {p['slot'] for p in prior if p['executed']})]
    state = dict(foundation=FOUNDATION, slot=slot, mechanism=TASKS[slot], prior_verifier_results=prior,
                 allowed_configurations=candidates, available_model_names=available,
                 metrics={metric: METRICS[metric] for metric in ENDPOINTS[slot]})
    write_new(folder / 'research-state.json', state)
    if not candidates or (slot == 'C' and not prior[0]['executed']):
        print(canonical(dict(slot=slot, status='missing-required-parent')))
        return
    prompt = ('You are the V5 mathematical Proposer. Choose a configuration and one falsifiable directional '
              'hypothesis. Use the frozen mechanism and select only an available configuration. Your text must '
              'define a mathematical objective, derive the expected distinction, specify the matched comparison, '
              'and state a concrete null or contrary condition. Use earlier verifier results when available. '
              'Return only structured output. Do not execute experiments or access files. Limit each text field to '
              '1800 characters. Use English or Chinese.\n' + canonical(state))
    out_schema = schema(slot)
    out_schema['properties']['configuration'] = round2.enum(candidates)
    result, meta = round2.run_call(folder / 'codex', prompt, out_schema, 240)
    print(canonical(dict(slot=slot, status=meta['status'], valid=valid(slot, result))))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--slot', choices=SLOTS, required=True)
    args = parser.parse_args()
    request(args.output, args.slot)
