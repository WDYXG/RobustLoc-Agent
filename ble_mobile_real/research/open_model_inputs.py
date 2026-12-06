"""Whitelist for models developed independently of the historical BLE estimators."""
from math import isfinite
from re import fullmatch


BASE = 'standalone'
INPUTS = ('packet_updates', 'window_ranges', 'calibration', 'candidate_parent')
STREAMS = ('packet_updates', 'window_ranges')
PACKET_FIELDS = ('recorded_s', 'available_s', 'rssi_dbm')
RANGE_FIELDS = ('packets', 'median_rssi_dbm', 'latest_age_s', 'median_age_s', 'slant_range_m', 'scale_m')
API = """Implement Python source defining create(setup), returning a fresh object with step(frame).
step returns a finite [x,y] in meters or None, one response per tick. Only the Python standard library is available.
setup contains anchors_xyz_m, target_z_m, step_s and window_s; request calibration for intercepts_dbm,
slope_db_per_decade and sigma_r_db. The tracker can choose its own causal window and motion model.
frame always includes elapsed_s relative to the task's first scoring tick. Optional fields:
- packet_updates: newly available observations with recorded_s, available_s, beacon_id and rssi_dbm.
  Both clocks are relative to the task start and equal in this archive. The first tick can contain
  earlier packets in the common warm-up window. No separate packet-delivery timestamp is available.
- window_ranges: common 10 s per-beacon summaries with beacon_id, packets, median_rssi_dbm,
  latest_age_s, median_age_s, slant_range_m and scale_m.
- candidate_parent: same-tick [x,y] or null from the named, executed candidate in this campaign.
  Standalone models select at least one observation stream and have no parent estimate.
Historical estimator outputs are scoring controls. Each task runs in a fresh offline container.
No truth, task label, absolute clock, future packet, host input file or code writes are available.
"""


def check_inputs(proposal):
    """Validate the declared inputs after the campaign has authorized the parent ID."""
    parent = proposal['parent']
    selected = proposal['allowed_inputs']
    if len(set(selected)) != len(selected) or not set(selected) <= set(INPUTS):
        raise ValueError('Undeclared or duplicate open-model input')
    if parent == BASE:
        if 'candidate_parent' in selected or not any(name in selected for name in STREAMS):
            raise ValueError('Standalone models require observations and cannot consume a parent estimate')
    elif not fullmatch(r'round-(?:0[1-9]|[1-9][0-9])', parent) or 'candidate_parent' not in selected:
        raise ValueError('A derived model must declare the output of a named campaign candidate')


def _number(value):
    if type(value) not in (int, float) or not isfinite(value):
        raise ValueError('Expected a finite numeric observation')
    return value


def _vector(values, length):
    if not isinstance(values, (list, tuple)) or len(values) != length:
        raise ValueError(f'Expected a vector of length {length}')
    return [_number(value) for value in values]


def _observation(row, fields, anchors):
    beacon = row['beacon_id']
    if not isinstance(beacon, str) or beacon not in anchors:
        raise ValueError('Observation has no registered beacon geometry')
    return {'beacon_id': beacon, **{name: _number(row[name]) for name in fields}}


def frame_set(setup, frames, proposal, root_parent):
    """Project only specified observation data to the historical executor interface."""
    check_inputs(proposal)
    if root_parent != proposal['parent']:
        raise ValueError('Executed parent differs from the declared parent')
    selected = proposal['allowed_inputs']
    anchors = {name: _vector(xyz, 3) for name, xyz in setup['anchors_xyz_m'].items()}
    public_setup = {'anchors_xyz_m': anchors, **{name: _number(setup[name])
                    for name in ('target_z_m', 'step_s', 'window_s')}}
    if 'calibration' in selected:
        calibration = setup['calibration']
        public_setup['calibration'] = {
            'intercepts_dbm': {name: _number(calibration['intercepts_dbm'][name]) for name in anchors},
            'slope_db_per_decade': _number(calibration['slope_db_per_decade']),
            'sigma_r_db': _number(calibration['sigma_r_db']),
        }
    visible = []
    for frame in frames:
        elapsed = _number(frame['elapsed_s'])
        row = {'elapsed_s': elapsed}
        if 'packet_updates' in selected:
            packets = [_observation(packet, PACKET_FIELDS, anchors) for packet in frame['packet_updates']]
            if any(not packet['recorded_s'] <= packet['available_s'] <= elapsed for packet in packets):
                raise ValueError('Packet lies outside its causal availability boundary')
            row['packet_updates'] = packets
        if 'window_ranges' in selected:
            ranges = [_observation(obs, RANGE_FIELDS, anchors) for obs in frame['window_ranges']]
            if any(not 0 <= obs['latest_age_s'] <= obs['median_age_s'] < setup['window_s'] for obs in ranges):
                raise ValueError('Window observation lies outside its causal age boundary')
            row['window_ranges'] = ranges
        if 'candidate_parent' in selected:
            estimates = frame.get('candidate_control', {})
            if root_parent not in estimates:
                raise ValueError('Declared candidate parent lacks an archived estimate for this tick')
            xy = estimates[root_parent]
            row['candidate_parent'] = None if xy is None else _vector(xy, 2)
        visible.append(row)
    return public_setup, visible
