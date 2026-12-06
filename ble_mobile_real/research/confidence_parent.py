"""Bind the selected Slot 03 baseline from its sealed development predictions."""

from dataclasses import replace

from v5.researcher.io import ROOT, canonical, check_hashes, digest, file_hash, read

from .data import STAGE2
from .verifier import aggregate, paired_positions


ALIAS = 'slot03'
SLOT = 'round-03'
DEVELOPMENT = STAGE2.parent / 'v5-ble-dev-002'
FINAL_LOCK = STAGE2.parent / 'v5-ble-validation-001/FINAL_LOCK.json'
SOURCE = DEVELOPMENT / SLOT / 'candidate/candidate.py'
SPEC = SOURCE.with_name('spec.json')
EVENT = DEVELOPMENT / SLOT / 'event.json'
TRACE = EVENT.with_name('predictions.json')
SOURCE_AUDIT = DEVELOPMENT / 'SOURCE_AUDIT.json'
DEV_MANIFEST = DEVELOPMENT / 'manifest.json'
SCORING = DEVELOPMENT / 'scoring-input.json'
ANCESTOR_METADATA = 'age_s, reason and position_sd are inherited from frozen Adaptive; Slot 03 has no independent uncertainty estimate'

PINNED = {
    FINAL_LOCK: 'e9524f588d7a121b9e2580296723873a6e9e0f69ff2c283b5ff1e18f2d9a1de9',
    SOURCE: '4dd25236f266ea63e2a34852403d2bc1aa87f40dae76eaf6471d0dd826c24438',
    SPEC: 'e43f5bc85af9e66979250f167c4b34bbac504f648a95bc0236363e93f003faf5',
    EVENT: '4749b927c866c2a304f25c2245eb4ea41c319391edd1c4eef2eb761905a95767',
    TRACE: 'ce51b6edcc16e68ab05ad409cd73954ff158feb0445cfadbc1cade671c2be58f',
    SOURCE_AUDIT: 'b95452375280b48be7d9047b87259f00fc88cc2d0589da68ea1484edb857f69f',
    DEV_MANIFEST: 'ca0bf0033e8710776efd79bacf5447aa4cc004cb98e907ffca822bfaeea53eee',
}


def locked_parent():
    """Check the historical selection lock without reading any held-out scores or traces."""
    protected = {path.relative_to(ROOT).as_posix(): sha for path, sha in PINNED.items()}
    check_hashes(protected)
    selection = read(FINAL_LOCK)
    spec, event = read(SPEC), read(EVENT)
    identity = selection['candidate']
    audit = read(SOURCE_AUDIT)['rounds'][SLOT]
    if (selection['candidate_name'] != SLOT or identity['parent'] != 'adaptive' or
            spec['parent'] != 'adaptive' or event['root_parent'] != 'adaptive' or
            identity['source_path'] != SOURCE.relative_to(ROOT).as_posix() or
            identity['source_sha256'] != PINNED[SOURCE] or identity['spec_sha256'] != PINNED[SPEC] or
            spec['source_sha256'] != PINNED[SOURCE] or identity['parameters'] != spec['parameters'] or
            identity['proposal'] != event['proposal'] or spec['proposal_sha256'] != digest(event['proposal']) or
            identity['development_event_sha256'] != event['event_sha256'] or
            audit['source_sha256'] != PINNED[SOURCE] or audit['event_sha256'] != event['event_sha256'] or
            audit['status'] != 'consistent' or not audit['eligible'] or not event['executed'] or
            event['verdict']['status'] != 'accepted-development' or
            event['artifacts']['predictions.json'] != PINNED[TRACE]):
        raise ValueError('Slot 03 selection, source specification, and development evidence disagree')
    manifest = read(DEV_MANIFEST)
    scoring_sha = file_hash(SCORING)
    if scoring_sha != manifest['scoring_sha256']:
        raise ValueError('Slot 03 development scoring inputs changed')
    protected[SCORING.relative_to(ROOT).as_posix()] = scoring_sha
    return dict(alias=ALIAS, slot=SLOT, parent='adaptive', parameters=spec['parameters'],
                source_path=identity['source_path'], source_sha256=PINNED[SOURCE],
                spec_sha256=PINNED[SPEC], event_sha256=event['event_sha256'],
                predictions_sha256=PINNED[TRACE], protected=protected, metadata=ANCESTOR_METADATA)


def bind_parent(data):
    """Attach Slot 03 reference metrics and its actual causal pose to the new trial."""
    receipt = locked_parent()
    scoring = read(SCORING)
    if (data.grid != scoring['grid'] or data.control_positions != scoring['positions'] or
            data.historical_metrics != scoring['historical']):
        raise ValueError('Confidence development grid or frozen controls differ from the Slot 03 replay')
    positions = paired_positions(data.grid, read(TRACE))
    adaptive = data.control_positions['adaptive']
    for row, parent, corrected in zip(data.grid, adaptive, positions, strict=True):
        if ((parent is None) != (corrected is None) or
                (not 3 <= row['beacon_count'] <= 5 and parent != corrected)):
            raise ValueError('Slot 03 archive violates its frozen Adaptive fallback')
    metrics = aggregate(data.grid, positions)
    if canonical(metrics) != canonical(read(EVENT)['verdict']['candidate']):
        raise ValueError('Slot 03 baseline metrics no longer reproduce')

    frames = [(task, frame) for task, group in data.tasks for frame in group]
    if [(task, frame['t_s']) for task, frame in frames] != [(row['task'], row['t_s']) for row in data.grid]:
        raise ValueError('Slot 03 parent and candidate task grids differ')
    tasks = []
    offset = 0
    for task, group in data.tasks:
        updated = []
        for frame in group:
            control = frame['control']
            ancestor = control['adaptive']
            if ancestor['position'] != adaptive[offset]:
                raise ValueError('Slot 03 parent metadata is paired to the wrong Adaptive estimate')
            baseline = {key: ancestor[key] for key in ('age_s', 'reason', 'position_sd')}
            baseline['position'] = positions[offset]
            updated.append(frame | {'control': control | {ALIAS: baseline}})
            offset += 1
        tasks.append((task, updated))
    controls = data.controls | {ALIAS: metrics}
    new_data = replace(data, tasks=tuple(tasks), controls=controls,
                       control_positions=data.control_positions | {ALIAS: positions},
                       evidence=data.evidence | {'controls': controls})
    return new_data, receipt | {'development_grid_sha256': digest(data.grid)}
