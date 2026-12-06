"""Durable v5-BLE CLI transport. Archived v5 and v5-BLE transports stay unchanged."""
import json
from pathlib import Path
import subprocess
from time import perf_counter
from uuid import uuid4

from v5.researcher import codex_client
from v5.researcher.io import canonical, digest, file_hash, read, write_new


STARTUP_WARNING = 'Under-development features enabled: skip_host_skill_discovery.'
ARTIFACTS = ('invocation.json', 'prompt.txt', 'schema.json', 'termination.json',
             'events.jsonl', 'stderr.txt', 'model_output.json')


def json_value(raw):
    value = json.loads(raw)
    canonical(value)  # Reject nonfinite numbers, including inside structured model output.
    return value


def structured_output(path):
    try:
        value = json_value(Path(path).read_bytes())
    except (ValueError, OSError):
        return None
    return value if isinstance(value, dict) else None


def event_stream(path):
    if not Path(path).is_file():
        return [], 0
    events, malformed = [], 0
    for line in Path(path).read_bytes().splitlines():
        if not line.strip():
            continue
        try:
            item = json_value(line)
        except ValueError:
            malformed += 1
            continue
        if isinstance(item, dict) and isinstance(item.get('type'), str):
            events.append(item)
        else:
            malformed += 1
    return events, malformed


def classify(exit_code, termination, events_path, output_path):
    """Use process termination and mutually consistent, complete provider evidence."""
    if termination not in ('exited', 'timeout', 'interrupted'):
        raise ValueError('Unknown CLI termination status')
    events, malformed = event_stream(events_path)
    thread_ids, usage, warnings = [], [], []
    turns, unexpected = 0, 0
    message, thread_index, message_index, completed_index = None, -1, -1, -1
    started = False
    for i, event in enumerate(events):
        kind = event['type']
        item = event.get('item')
        item_kind = item.get('type') if isinstance(item, dict) else None
        diagnostic = item if item_kind in ('error', 'warning') else event
        detail = diagnostic.get('message')
        startup = (not started and isinstance(detail, str) and detail.startswith(STARTUP_WARNING) and
                   (kind in ('error', 'warning') or item_kind in ('error', 'warning')))
        if startup:
            warnings.append(detail)
            continue
        if kind == 'warning' and item is None and isinstance(detail, str):
            warnings.append(detail)
            continue
        if kind == 'thread.started':
            thread_ids.append(event.get('thread_id'))
            thread_index = i
        if kind == 'turn.started' or kind.startswith('item.') or kind.startswith('turn.'):
            started = True
        if kind == 'turn.completed':
            turns += 1
            completed_index = i
        if kind in ('turn.completed', 'turn.failed') and 'usage' in event:
            usage.append(event['usage'])
        if (kind in ('error', 'turn.failed', 'turn.interrupted', 'turn.cancelled') or
                (item is not None and item_kind not in ('reasoning', 'agent_message'))):
            unexpected += 1
        if kind == 'item.completed' and item_kind == 'agent_message':
            message, message_index = item.get('text'), i

    disk = structured_output(output_path)
    try:
        final = json_value(message) if isinstance(message, str) else None
    except ValueError:
        final = None
    valid_usage = (len(usage) == 1 and isinstance(usage[0], dict) and all(
        type(usage[0].get(key)) is int and usage[0][key] >= 0 for key in ('input_tokens', 'output_tokens')))
    if termination != 'exited':
        status, error = termination, f'CLI {termination} before a trusted completion'
    elif type(exit_code) is not int or exit_code != 0:
        status, error = 'failed', f'CLI exited unsuccessfully ({exit_code})'
    elif malformed or unexpected:
        status, error = 'failed', 'Malformed event or unexpected failure/tool in CLI stream'
    elif (turns != 1 or len(thread_ids) != 1 or not isinstance(thread_ids[0], str) or
          not thread_ids[0] or not valid_usage):
        status, error = 'failed', 'Missing or ambiguous thread, completed turn, or token usage'
    elif (disk is None or final is None or canonical(disk) != canonical(final) or
          not thread_index < message_index < completed_index):
        status, error = 'failed', 'Final structured output does not match the last provider message'
    else:
        status, error = 'completed', None
    return dict(status=status, error=error, termination=termination, returncode=exit_code,
                timed_out=termination == 'timeout', thread_ids=thread_ids, usage=usage,
                completed_turns=turns, unexpected_tool_items=unexpected, warnings=warnings,
                malformed_events=malformed)


def matches_schema(value, schema):
    """Validate the object/array/string schema subset used by v5-BLE and its probe."""
    kind = schema['type']
    if kind == 'string':
        return isinstance(value, str) and ('enum' not in schema or value in schema['enum'])
    if kind == 'array':
        return isinstance(value, list) and all(matches_schema(item, schema['items']) for item in value)
    if kind == 'object':
        return (isinstance(value, dict) and all(key in value for key in schema.get('required', [])) and
                all(matches_schema(item, schema['properties'][key]) if key in schema['properties']
                    else schema.get('additionalProperties', True) for key, item in value.items()))
    raise ValueError(f'Unsupported transport schema type: {kind}')


def request_digest(prompt, schema, timeout):
    return digest(dict(prompt=prompt, schema=schema, timeout=timeout))


def read_request(workspace):
    ref = read(workspace / 'invocation.json')
    if ref['transport_version'] != 2 or not isinstance(ref['call_id'], str) or not ref['call_id']:
        raise ValueError('Invalid v5-BLE call reservation')
    schema = read(workspace / 'schema.json')
    prompt = (workspace / 'prompt.txt').read_bytes().decode('utf-8')
    if ref['request_sha256'] != request_digest(prompt, schema, ref['timeout_seconds']):
        raise ValueError('Saved CLI request no longer matches the call ID')
    return ref, schema


def replay_receipt(workspace, ref, schema):
    terminal = read(workspace / 'termination.json')
    if terminal['call_id'] != ref['call_id']:
        raise ValueError('Termination belongs to a different call ID')
    output = workspace / 'model_output.json'
    meta = classify(terminal['returncode'], terminal['termination'], workspace / 'events.jsonl', output)
    proposal = structured_output(output) if meta['status'] == 'completed' else None
    if proposal is not None and not matches_schema(proposal, schema):
        proposal = None
        meta.update(status='failed', error='Final output does not satisfy the recorded schema')
    if terminal['launch_error']:
        meta.update(status='failed', error=terminal['launch_error'])
    artifacts = {name: file_hash(workspace / name) for name in ARTIFACTS if (workspace / name).is_file()}
    meta.update(provider='codex-cli', transport_version=2, call_id=ref['call_id'], artifact_sha256=artifacts,
                wall_seconds=terminal['wall_seconds'], dollar_cost=None,
                dollar_cost_reason='no authenticated billing receipt or validated price')
    return proposal, meta


def recover(workspace):
    """Read an existing call; seal a missing receipt only with durable process termination."""
    workspace = Path(workspace).resolve()
    if not (workspace / 'termination.json').is_file():
        ref = read(workspace / 'invocation.json')
        if (workspace / 'runtime.json').exists():
            raise ValueError('Stored receipt has no process termination record')
        partial = classify(None, 'interrupted', workspace / 'events.jsonl', workspace / 'model_output.json')
        partial.update(call_id=ref['call_id'], transport_version=2, pending=True, dollar_cost=None,
                       error='No durable process termination; call may still be active or interrupted')
        return None, partial
    ref, schema = read_request(workspace)
    result, meta = replay_receipt(workspace, ref, schema)
    path = workspace / 'runtime.json'
    try:
        write_new(path, meta)
    except FileExistsError:
        if canonical(read(path)) != canonical(meta):
            raise ValueError('Stored CLI receipt or raw evidence changed') from None
    return result, meta


def verify_receipt(workspace, proposal, meta):
    """Independently bind the saved JSON, raw events, status, and usage to the invocation."""
    workspace = Path(workspace).resolve()
    ref, schema = read_request(workspace)
    result, actual = replay_receipt(workspace, ref, schema)
    if canonical(actual) != canonical(meta) or canonical(result) != canonical(proposal):
        raise ValueError('Stored CLI receipt, proposal, or raw evidence changed')
    return True


def call(prompt, workspace, schema, timeout, *, command_builder=None):
    """Execute one CLI invocation per workspace, with exclusive raw files and no retries."""
    workspace = Path(workspace).resolve()
    workspace.mkdir(exist_ok=True)
    inv = workspace / 'invocation.json'
    request_hash = request_digest(prompt, schema, timeout)
    if not inv.exists():
        if any((workspace / name).exists() for name in (*ARTIFACTS[1:], 'runtime.json')):
            raise ValueError('Call artifacts exist without a reservation')
        builder = command_builder or codex_client.command
        args = builder(workspace, workspace / 'schema.json', workspace / 'model_output.json')
        ref = dict(transport_version=2, call_id=uuid4().hex, request_sha256=request_hash,
                   timeout_seconds=timeout, argv=list(args))
        try:
            write_new(inv, ref)
        except FileExistsError:
            pass  # A concurrent controller owns the launch; only recover its result.
        else:
            return launch(workspace, ref, prompt, schema)
    ref = read(inv)
    if ref.get('transport_version') != 2 or ref.get('request_sha256') != request_hash:
        raise ValueError('Workspace already reserved for a different CLI request')
    return recover(workspace)


def launch(workspace, ref, prompt, schema):
    with (workspace / 'prompt.txt').open('xb') as stream:
        stream.write(prompt.encode('utf-8'))
    write_new(workspace / 'schema.json', schema)
    start = perf_counter()
    code, termination, error = None, 'exited', None
    interrupt = None
    with ((workspace / 'prompt.txt').open('rb') as stdin,
          (workspace / 'events.jsonl').open('xb') as stdout,
          (workspace / 'stderr.txt').open('xb') as stderr):
        try:
            child = subprocess.Popen(ref['argv'], cwd=workspace, stdin=stdin, stdout=stdout, stderr=stderr)
        except OSError as exc:
            error = f'Could not launch CLI: {exc}'
        else:
            try:
                code = child.wait(timeout=ref['timeout_seconds'])
            except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
                if isinstance(exc, KeyboardInterrupt):
                    interrupt = exc
                    termination = 'interrupted'
                else:
                    termination = 'timeout'
                if child.poll() is None:
                    child.kill()
                code = child.wait()
    write_new(workspace / 'termination.json', dict(call_id=ref['call_id'], returncode=code,
              termination=termination, launch_error=error, wall_seconds=perf_counter() - start))
    result = recover(workspace)
    if interrupt is not None:
        raise interrupt
    return result
