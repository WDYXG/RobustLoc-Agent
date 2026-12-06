"""Read-only request-order rehydration for the archived open-model v2 verifier."""

import argparse
from pathlib import Path

from v5.researcher.io import canonical, write_new

from . import open_model_next, open_proposal_precheck, transport_v2


def proposal_state_for_replay(folder, state):
    """Restore enum order lost when the saved state object was key-sorted."""
    primary = folder / 'proposer'
    if not (primary / 'schema.json').is_file():
        return state
    _, schema = transport_v2.read_request(primary)
    properties = schema['properties']
    ordered = dict(state)
    enums = (('parents', properties['parent']['enum']),
             ('evidence', properties['failure_evidence']['items']['enum']))
    for field, archived in enums:
        values = state[field]
        if (not isinstance(archived, list) or any(not isinstance(key, str) for key in archived) or
                len(archived) != len(values) or set(archived) != set(values)):
            raise ValueError(f'Archived proposal enum does not match the saved {field} keys exactly')
        ordered[field] = {key: values[key] for key in archived}
    return ordered


def verify(output):
    """Use the complete frozen verifier with only proposal-setting order restored."""
    replay = open_proposal_precheck.replay

    def replay_in_request_order(folder, state, event):
        return replay(folder, proposal_state_for_replay(folder, state), event)

    open_proposal_precheck.replay = replay_in_request_order
    try:
        return open_model_next.verify(output)
    finally:
        open_proposal_precheck.replay = replay


def seal(output):
    """Record a fully verified decision if the write-once record is still absent."""
    summary = verify(output)
    decision = summary['development_selection']
    if summary['status'] == 'paused' and decision['candidate']:
        raise ValueError('A paused campaign cannot lock a development candidate')
    for name in ('DEVELOPMENT_SELECTION.json', 'DEVELOPMENT_LOCK.json'):
        if name == 'DEVELOPMENT_LOCK.json' and not decision['candidate']:
            continue
        path = output / name
        if not path.exists():
            write_new(path, decision)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest='command', required=True)
    for command in ('review', 'seal'):
        subcommands.add_parser(command).add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    action = seal if args.command == 'seal' else verify
    print(canonical(action(args.output)))


if __name__ == '__main__':
    main()
