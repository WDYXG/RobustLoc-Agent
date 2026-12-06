"""Authenticate archived predictors and project declared, same-tick causal inputs."""
from v5.researcher.io import ROOT, file_hash, read

from . import open_explore_inputs as previous, open_model_inputs, runner
from .data import STAGE2
from .verifier import paired_positions


BASE = previous.BASE
EXPLORE = STAGE2.parent / 'v5-ble-open-explore-001'
ARCHIVE = previous.ARCHIVE | {'explore03': EXPLORE / 'round-03'}
BRANCHES = (*previous.BRANCHES, 'explore03')
FROZEN = previous.FROZEN
INPUTS = previous.INPUTS
ROOTS = dict(adaptive='adaptive-lineage', slot03='adaptive-lineage', confidence03='adaptive-lineage',
             explore03='adaptive-lineage') | {'rssifit-001': 'rssifit-lineage', 'open002-median': 'rssifit-lineage'}
API = previous.API + (
    '\nOptional historical prediction branches: ' + ', '.join(BRANCHES) + '. '
    'explore03 is the last development-only candidate. An executed current-round model may also be requested. '
    'The selected primary and each companion expose only their same-tick XY or null.\n')

_HEADS = {
    'rssifit-001': 'cc20db13e708d7e71af73d54525cd46612822a52705d5a0e9771bcbd3dbd8bfe',
    'open002-median': '0b70f941dca4de30aff1fa5a95112d0515cb0f6a58bb2a4920ceb6c087327950',
    'explore03': '4c366cbda9a492befe2ab0cb585e49be84c7b29a449595aa9aec52547233106e',
}
_EXPLORE_LOCK_SHA256 = '8f4674d3a972c1138f4e935ceaed20d9781a09d019d5b520503ecda7437dbf3e'


def observation_proposal(proposal):
    if proposal['parent'] == 'explore03':
        return proposal | {'parent': 'round-99'}
    return previous.observation_proposal(proposal)


def check_inputs(proposal, state):
    parent = proposal['parent']
    names = proposal['companions']
    if parent not in state['parents']:
        raise ValueError('Primary prediction must be an authorized model')
    if (len(set(names)) != len(names) or parent in names or
            any(name == BASE or name not in state['parents'] for name in names)):
        raise ValueError('A companion must be a distinct authorized executed model')
    open_model_inputs.check_inputs(observation_proposal(proposal))


def frames_for(setup, frames, proposal, parent):
    if parent != 'explore03':
        return previous.frames_for(setup, frames, proposal, parent)
    if parent != proposal['parent']:
        raise ValueError('The delivered prediction parent differs from its declaration')
    ordinary = observation_proposal(proposal)
    primary = [frame | {'candidate_control': {'round-99': frame['candidate_control'][parent]}}
               for frame in frames]
    public_setup, visible = open_model_inputs.frame_set(setup, primary, ordinary, 'round-99')
    for frame, public in zip(frames, visible, strict=True):
        if proposal['companions']:
            estimates = frame['candidate_control']
            public['companion_positions'] = {name: (None if estimates[name] is None else
                open_model_inputs._vector(estimates[name], 2)) for name in proposal['companions']}
    return public_setup, visible


def _verify_explore_lock(event):
    path = EXPLORE / 'DEVELOPMENT_LOCK.json'
    if file_hash(path) != _EXPLORE_LOCK_SHA256:
        raise ValueError('The exploration development lock differs from the frozen version')
    lock = read(path)
    selection = lock['selection']
    if (not lock['development_only'] or lock['ledger_head'] != _HEADS['explore03'] or
            selection['candidate'] != event['id'] or selection['candidate_event_sha256'] != event['event_sha256'] or
            file_hash(EXPLORE / 'manifest.json') != lock['dataset_manifest_sha256'] or
            file_hash(EXPLORE / 'scoring-input.json') != lock['score_replay_sha256']):
        raise ValueError('The frozen development selection does not match the archived predictor')
    for component in lock['components'].values():
        source = ROOT / component['source']
        if (file_hash(source) != component['source_sha256'] or
                file_hash(source.with_name('spec.json')) != component['spec_sha256']):
            raise ValueError('The frozen exploration prediction graph changed')


def archive_positions(name, grid):
    """Check a named archived prediction against its pinned write-once event chain."""
    folder = ARCHIVE[name]
    events = runner.audit_rounds(folder.parent)
    if not events or events[-1]['event_sha256'] != _HEADS[name]:
        raise ValueError(f'Archived prediction ledger changed for {name}')
    event = next(e for e in events if e['id'] == folder.name)
    if not event['executed']:
        raise ValueError(f'Archived prediction was not executed for {name}')
    if name == 'explore03':
        _verify_explore_lock(event)
    return paired_positions(grid, read(folder / 'predictions.json'))


def attach_archive(dataset):
    """Bind all optional historical inputs without changing the frozen scoring positions."""
    scoring = read(EXPLORE / 'scoring-input.json')
    if scoring['grid'] != dataset.grid:
        raise ValueError('Historical predictors require the same frozen development grid')
    estimates = {name: archive_positions(name, dataset.grid) for name in ARCHIVE}
    for name in FROZEN:
        if name != BASE:
            estimates[name] = dataset.control_positions[name]
            if estimates[name] != scoring['positions'][name]:
                raise ValueError(f'The copied historical comparison changed for {name}')
    by_time = {(row['task'], row['t_s']): i for i, row in enumerate(dataset.grid)}
    for task, frames in dataset.tasks:
        for frame in frames:
            index = by_time[task, frame['t_s']]
            frame['candidate_control'] = {name: positions[index] for name, positions in estimates.items()}
    return estimates
