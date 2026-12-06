"""One V5 proposal for a falsifiable contrast in the locked joint RSSI experiment."""

import argparse
from pathlib import Path

from v5.researcher.io import canonical, read, write_new

from . import round2, runner, transport_v2


ABLATIONS = ('fixed-calibration', 'independent-noise', 'constant-position', 'gaussian-nugget')
METRICS = {'success5': 'higher', 'cep90_m': 'lower', 'rmse_m': 'lower',
           'credible95_coverage_error': 'lower'}
SCOPES = ('all', 'lt3', '3-5', '6+')
SCHEMA = runner.object_schema(dict(
    selected_ablation=round2.enum(ABLATIONS), metric=round2.enum(METRICS),
    scope=round2.enum(SCOPES), research_question=runner.TEXT, mechanism=runner.TEXT,
    hypothesis=runner.TEXT, motivation=runner.TEXT, rejected_alternative=runner.TEXT,
    failure_interpretation=runner.TEXT))

STATE = {
    'prior_evidence': [
        'In earlier development windows, freeing all beacon intercepts erased single-position local information.',
        'After within-beacon/task centering, adjacent residual correlation was 0.145 at 6–10 s and 0.022 at 21–60 s.',
        'The exact two-beacon reflection can defeat a globally unique answer despite full local information rank.',
        'The archive contains integer recording times, no separate receive timestamp and no radio-channel field.',
        'Prior derivations and residual diagnostics are visible here; no joint locator output has been seen.'
    ],
    'experiment': {
        'full': 'Causal raw packet 10 s MAP using 3D log-RSSI, full July 3 calibration covariance, OU latent process, '
                'Student-t nugget and continuous-time CV, with multistart mode retention.',
        'comparisons': list(ABLATIONS), 'data': 'June 26 development only; seven complete task folds',
        'score': 'The deterministic verifier measures benefit from full versus the selected one-factor ablation. '
                 'Positive improvement has the direction specified by the metric. '
                 'credible-region error (credible95_coverage_error) is |empirical union coverage - 0.95| '
                 'on outputs with an available region; report region availability as well. The union can over-cover.'}
}


def propose(output):
    output.mkdir(parents=True, exist_ok=False)
    write_new(output / 'research-state.json', STATE)
    prompt = ('Act as the V5 Proposer. Choose one meaningful and falsifiable statistical mechanism contrast. '
              'Describe the directional prediction, why it is scientifically useful, a distinct alternative considered, '
              'and how a null or contrary result would update the research state. Select one named ablation, '
              'one existing metric and one scope, including all if useful. The full experiment is already fixed. '
              'You may not change code, data, scoring or configurations. Keep each text field under 800 characters. '
              'Return only the structured proposal.\n' + canonical(STATE))
    result, meta = round2.run_call(output / 'codex', prompt, SCHEMA, 240)
    print(canonical(dict(status=meta['status'], proposal_exists=result is not None)))


def judge(output, metrics):
    proposal_path = output / 'codex' / 'verified_output.json'
    if not proposal_path.is_file():
        return {'status': 'no-completed-model-proposal'}
    proposal = read(proposal_path)
    if (not transport_v2.matches_schema(proposal, SCHEMA) or
            any(not 0 < len(x.strip()) <= 800 for x in proposal.values())):
        return {'status': 'invalid-model-proposal'}
    scope, metric, control = (proposal[k] for k in ('scope', 'metric', 'selected_ablation'))
    comparison = metrics[scope]
    a, b = (comparison[name][metric] for name in ('joint', control))
    if a is None or b is None:
        return dict(status='unresolved-missing-support', scope=scope, metric=metric, ablation=control)
    gain = a - b if METRICS[metric] == 'higher' else b - a
    verdict = ('numerically-supported-development' if gain > 1e-12 else
               'contrary-development' if gain < -1e-12 else 'no-directional-difference')
    return dict(status=verdict, scope=scope, metric=metric, ablation=control,
                joint=a, ablated=b, positive_is_benefit=gain,
                joint_region_count=comparison['joint'].get('credible95_count'),
                ablated_region_count=comparison[control].get('credible95_count'))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    propose(parser.parse_args().output)
