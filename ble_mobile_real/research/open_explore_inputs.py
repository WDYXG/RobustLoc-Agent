"""Project declared causal parent and companion positions through the existing whitelist."""
from re import fullmatch

from . import open_explore_history, open_explore_space, open_model_inputs
from .verifier import paired_positions
from v5.researcher.io import read


BASE = 'standalone'
BRANCHES = open_explore_space.BRANCHES
FROZEN = (BASE, 'adaptive', 'slot03', 'confidence03')
ARCHIVE = {'rssifit-001': open_explore_history.PRIOR_OPEN / 'round-02',
           'open002-median': open_explore_history.LATEST / 'round-04'}
INPUTS = open_model_inputs.INPUTS
API = open_model_inputs.API.replace('executed candidate in this campaign',
    'authorized historical or executed current candidate').replace('Historical estimator outputs are scoring controls.',
    'Declared non-standalone parent provides the same-tick XY or null through candidate_parent. '
    'Each explicitly named companion provides the same-tick XY or null through frame.companion_positions, '
    'a dictionary keyed by the requested companion names. No other method positions are passed.')


def observation_proposal(proposal):
    name = proposal['parent']
    if name in BRANCHES:
        return proposal | {'parent': 'round-99'}
    if name != BASE and not fullmatch(r'round-0[1-4]', name):
        raise ValueError('Invalid named prediction branch')
    return proposal


def check_inputs(proposal, state):
    open_model_inputs.check_inputs(observation_proposal(proposal))
    names = proposal['companions']
    if (len(set(names)) != len(names) or proposal['parent'] in names or
            any(name == BASE or name not in state['parents'] for name in names)):
        raise ValueError('A companion must be a distinct authorized executed model')


def frames_for(setup, frames, proposal, parent):
    if parent != proposal['parent']:
        raise ValueError('The delivered prediction parent differs from its declaration')
    ordinary = observation_proposal(proposal)
    if parent in BRANCHES:
        frames_for_primary = [frame | {'candidate_control': {'round-99': frame['candidate_control'][parent]}}
                              for frame in frames]
    else:
        frames_for_primary = frames
    supplied, visible = open_model_inputs.frame_set(setup, frames_for_primary, ordinary, ordinary['parent'])
    if proposal['companions']:
        for frame, projected in zip(frames, visible, strict=True):
            outputs = frame['candidate_control']
            projected['companion_positions'] = {name: (None if outputs[name] is None else
                open_model_inputs._vector(outputs[name], 2)) for name in proposal['companions']}
    return supplied, visible


def attach_archive(dataset):
    positions = {name: dataset.control_positions[name] for name in FROZEN if name != BASE}
    positions.update({name: paired_positions(dataset.grid, read(folder / 'predictions.json'))
                      for name, folder in ARCHIVE.items()})
    by_time = {(row['task'], row['t_s']): i for i, row in enumerate(dataset.grid)}
    for task, frames in dataset.tasks:
        for frame in frames:
            index = by_time[task, frame['t_s']]
            frame['candidate_control'] = {name: point[index] for name, point in positions.items()}
