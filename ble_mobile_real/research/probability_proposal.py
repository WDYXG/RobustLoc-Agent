"""V5 proposes one prospective contrast within the locked probability model."""

import argparse
from pathlib import Path

from v5.researcher.io import canonical, read, write_new
from . import round2, runner, transport_v2


CONTRASTS = {'common-effect': ('shared', 'base'), 'temporal-effect': ('shared-ou', 'shared'),
             'robust-nugget': ('robust', 'shared-ou'), 'motion-prior': ('robust', 'independent-position')}
ENDPOINTS = {'success5': 1, 'cep90_m': -1, 'rssi_log_density_per_packet': 1,
             'region95_coverage_gap': -1, 'rmse_m': -1}
TEXT = ('claim', 'model_and_assumptions', 'observable_prediction', 'derivation', 'verification', 'failure_condition')
SCHEMA = runner.object_schema(dict(contrast=round2.enum(CONTRASTS), endpoint=round2.enum(ENDPOINTS),
                                   **{key: runner.TEXT for key in TEXT}))
STATE = dict(
    previous=dict(development_only=True, prior_joint_s5=.675528, static_window_s5=.818902,
                  hierarchical_s5=.772934, Explore03_s5=.922186,
                  within_batch_motion_information='zero: all 950 nonempty fresh batches have a single recording second',
                  earlier_OU_residual_log_density_gain=.01149,
                  earlier_OU_filter_log_density_gain=.00611,
                  earlier_OU_improved_position=False, within_epoch_cross_beacon_centered_correlation=.104,
                  hierarchical_95_region_coverage=.76597),
    experiment={
        'data': 'June 26 seven whole-task folds, July 3 frozen calibration only. No older holdout data. No current-study results are visible.',
        'inference': 'Causal spatial grid position posterior, no separately estimated velocity. Evaluate raw packets once at first causal availability. '
                     'Epoch common zero-mean Gaussian term, beacon-specific OU, known variance-matched ablations and marginalized calibration error. '
                     'No propagation truth labels. Matched robust contrast uses a frozen scale contamination law.',
        'contrasts': CONTRASTS, 'endpoint_directions': ENDPOINTS,
        'criterion': 'Select exactly one whole-grid contrast and endpoint. The verifier declares directional support '
                     'when positive improvement in the declared direction exceeds numerical tolerance. Claim only descriptive development evidence. '
                     'Area and coverage are reported separately. For RSSI use pre-update predictive log density, not posterior residuals.'})


def call(output, attempt):
    output.mkdir(parents=True, exist_ok=True)
    state_path = output / 'research-state.json'
    if not state_path.exists():
        write_new(state_path, STATE)
    if read(state_path) != canonicalized(STATE):
        raise ValueError('Prospective research state changed')
    if attempt == 2:
        first = read(output / 'call-01/runtime.json')
        if first['status'] != 'timeout' or (output / 'call-01/verified_output.json').exists():
            raise ValueError('A second call is available only for provider timeout before a proposal')
    if (output.parent / 'metrics.json').exists():
        raise ValueError('Proposal must precede evaluation')
    request = ('Act as V5 Proposer. Select the most meaningful falsifiable mathematical hypothesis within the fixed framework. '
               'Choose one contrast and endpoint based only on the research state. State the conditional assumptions, derivation, '
               'observable prediction and the verification/failure criterion. Submit the structured proposal and no code. '
               'Keep each field below 1400 characters. No tools or access to files.\n' + canonical(STATE))
    value, receipt = round2.run_call(output / f'call-{attempt:02d}', request, SCHEMA, 100)
    print(canonical(dict(status=receipt['status'], proposal=validate(value))))


def canonicalized(value):
    import json
    return json.loads(canonical(value))


def validate(value):
    return bool(value and transport_v2.matches_schema(value, SCHEMA) and
                all(0 < len(value[key].strip()) <= 1400 for key in TEXT))


def verified_proposal(output):
    for call_path in sorted(output.glob('call-*')):
        result = call_path / 'verified_output.json'
        if result.is_file():
            value = read(result)
            transport_v2.verify_receipt(call_path, value, read(call_path / 'runtime.json'))
            if validate(value):
                return value
    return None


def verdict(output, metrics):
    proposal = verified_proposal(output)
    if proposal is None:
        return dict(status='unresolved-no-validated-proposal')
    name, control = CONTRASTS[proposal['contrast']]
    endpoint = proposal['endpoint']
    a, b = metrics[name][endpoint], metrics[control][endpoint]
    delta = None if a is None or b is None else ENDPOINTS[endpoint] * (a - b)
    status = ('unresolved-insufficient-support' if delta is None else 'numerically-supported-development'
              if delta > 1e-12 else 'contrary-development' if delta < -1e-12 else 'no-directional-difference')
    return dict(status=status, proposal=proposal, candidate=name, reference=control, candidate_value=a,
                reference_value=b, positive_is_benefit=delta, evidence='development directional contrast only')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--attempt', type=int, choices=(1, 2), default=1)
    args = parser.parse_args()
    call(args.output, args.attempt)
