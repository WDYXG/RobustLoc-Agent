"""Compact selection evidence from the sealed development trajectory."""
from v5.researcher.io import ROOT, file_hash, read
from . import open_model_next_history, open_model_next_replay, runner
from .data import STAGE2


LATEST = STAGE2.parent / 'v5-ble-open-model-002'
HEAD = '0b70f941dca4de30aff1fa5a95112d0515cb0f6a58bb2a4920ceb6c087327950'
PRIOR_OPEN = open_model_next_history.OPEN_RUN


def history_paths():
    return (*open_model_next_history.protected_history_paths(), LATEST)


def path_ref(path):
    return dict(path=path.relative_to(ROOT).as_posix(), sha256=file_hash(path))


def evidence_from_archive():
    review = open_model_next_replay.verify(LATEST)
    if review['status'] != 'completed' or review['slots'] != 4 or review['ledger_head'] != HEAD:
        raise ValueError('The prior four-slot exploration ledger has not reproduced')
    original = read(LATEST / 'initial-state.json')['evidence']
    evidence = {
        name: original[name] for name in ('dev-observation-contract', 'development-controls',
            'sparse-identifiability-audit', 'v5-mathematical-process', 'confidence-evidence-boundary')
    }
    compact = ('hypothesis', 'mechanism', 'research_question', 'parent')
    for name, entry in original.items():
        if not isinstance(entry, dict) or 'proposal' not in entry:
            continue
        proposal = entry['proposal'] or {}
        result = {k: entry[k] for k in ('failure_class', 'process_failure', 'category', 'disposition',
                  'verdict', 'metrics', 'event', 'event_sha256', 'source', 'hypothesis_outcome') if k in entry}
        result['proposal'] = {k: proposal[k][:470] for k in compact if isinstance(proposal.get(k), str)} or None
        if name == 'open-001-round-02':
            result['matched_age'] = entry['matched_age']
        if name == 'open-001-round-04':
            result['matched_sparse'] = entry['matched_sparse']
        evidence[name] = result
    events = runner.audit_rounds(LATEST)
    for event in events:
        label = 'open-002-' + event['id']
        evidence[label] = dict(proposal={k: event['proposal'][k][:550] for k in compact},
            actual_parent=event['root_parent'], disposition=event['research_outcome'], endpoint=event['hypothesis'],
            candidates={k: event['verdict']['candidate'][k] for k in ('success5', 'success10', 'planned_coverage',
                        'cep90_m', 'rmse_m')}, source=path_ref(LATEST / event['id'] / 'event.json'))
    evidence['open-002-concentration'] = dict(slots=4, parent_roots={'rssifit-001': 4}, standalone_starts=0,
        source=path_ref(LATEST / 'DEVELOPMENT_REVIEW.md'),
        interpretation='All four admitted hypotheses descended from one RSSI root; choice concentration is '
                       'observed. There was no quota or randomized proposer-policy comparison.')
    evidence['phase3-development-limit'] = dict(source=path_ref(LATEST / 'manifest.json'),
        scope='June 26 only with the July 3 frozen calibration; this is the repeatedly reused development site.',
        missing='Independent site/capture and generalization, high-speed truth, and reliable 1–2 beacon recovery.')
    return evidence
