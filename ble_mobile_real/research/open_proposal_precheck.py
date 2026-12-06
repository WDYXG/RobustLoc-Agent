"""One controlled format repair before a proposal can consume a research slot."""

from re import search

from v5.researcher.io import canonical, read, write_new

from . import round2, runner, transport_v2
from .data import LOCK


RECEIPT_NAMES = ('proposer', 'proposer-recovery', 'proposer-repair', 'implementation')
REPORT = 'proposal-precheck.json'
INTERRUPT = 'operator-interrupt.json'
TEXT_FIELDS = (*runner.PROPOSAL_FIELDS, *round2.EXTRA)
MAX_FIELD_CHARS = 4000
MAX_DRAFT_CHARS = 24000


def text_issue(value):
    if not isinstance(value, str) or not value.strip():
        return 'missing text'
    if len(value.strip()) > MAX_FIELD_CHARS:
        return f'over {MAX_FIELD_CHARS} characters'
    if search(r'(?mi)(?:```|^\s*(?:import\s+\w|from\s+\w+\s+import\s+|def\s+\w+\s*\(|class\s+\w+\s*[:(]))', value):
        return 'contains source code'
    return None


def first_prompt(state):
    return round2.prompt_for(state) + (
        '\nSubmission precheck: every prose field must have 1–4000 characters. '
        'Use brief mathematical prose, without source code, fenced blocks or implementation output. '
        'The implementation role writes code only after the proposal is admitted. '
        'Select one claim, one compatible input list, and exactly one registered paired endpoint.')


def format_draft(directory, meta):
    """Only trust formatting evidence from a complete, otherwise consistent call."""
    if not round2.incomplete_proposal(meta):
        return None
    output = directory / 'model_output.json'
    if meta['error'] == 'Final output does not satisfy the recorded schema':
        return transport_v2.structured_output(output)
    if not output.is_file():
        return None
    events, _ = transport_v2.event_stream(directory / 'events.jsonl')
    messages = [item.get('text') for event in events if event['type'] == 'item.completed'
                and isinstance(item := event.get('item'), dict) and item.get('type') == 'agent_message']
    raw = output.read_bytes().decode('utf-8', errors='replace').strip()
    if not messages or not isinstance(messages[-1], str) or messages[-1].strip() != raw:
        return None
    return raw


def inspect(directory, proposal, meta, state, interrupted):
    if interrupted or meta.get('pending') or meta['status'] == 'interrupted':
        return 'interrupted', meta.get('error') or 'Operator interrupted the proposal attempt', None
    if proposal is None:
        draft = format_draft(directory, meta)
        return ('format-error' if draft is not None else 'infrastructure-error'), meta['error'], draft
    for field in TEXT_FIELDS:
        issue = text_issue(proposal.get(field))
        if issue:
            return 'format-error', f'{field}: {issue}', proposal
    try:
        round2.check_proposal(proposal, state)
    except ValueError as exc:
        issue = str(exc)
        status = 'duplicate' if issue == 'Exact algorithm mechanism repeats a prior proposal' else 'format-error'
        return status, issue, proposal
    return 'ready', None, proposal


def repair_prompt(draft, issue, schema):
    raw = canonical(draft) if isinstance(draft, dict) else draft
    excerpt = raw[:MAX_DRAFT_CHARS]
    return ('Repair the structured form of this existing proposal before submission. Preserve its research '
            'question, hypothesis, model, parent and paired endpoint. Copy valid claim fields verbatim. '
            'Shorten overlong fields, remove implementation source, and correct missing, malformed or '
            'incompatible fields. If an invalid field has no usable content, supply the closest compatible '
            'version that tests the same hypothesis. Each field must have 1–4000 characters. '
            'Return only the repaired proposal under the schema. No new research idea.\n'
            f'Precheck issue: {issue}\nSchema: {canonical(schema)}\nDraft: {excerpt}')


def preserves_claim(draft, repair, schema):
    if not isinstance(draft, dict):
        return True
    required = schema['properties']
    return all(repair[field] == draft[field] for field in
               ('research_question', 'hypothesis', 'mechanism', 'parent', 'hypothesis_check')
               if field in draft and transport_v2.matches_schema(draft[field], required[field]) and
               (field not in TEXT_FIELDS or not text_issue(draft[field])))


def _flow(folder, state, load):
    schema = round2.schema_for(state)
    timeout = LOCK['budgets']['proposal_s']
    inherited = state['infrastructure_recovery_used']
    attempts = []

    def attempt(role, prompt, original=None):
        proposal, meta, interrupted = load(folder / role, prompt, schema, timeout)
        status, issue, draft = inspect(folder / role, proposal, meta, state, interrupted)
        if status == 'ready' and role == 'proposer-repair' and not preserves_claim(original, proposal, schema):
            status, issue = 'format-error', 'Repair changed an already compatible claim or endpoint field'
        attempts.append(dict(role=role, status=status, issue=issue, call_id=meta.get('call_id'),
                             transport_status=meta['status']))
        return status, issue, draft

    prompt = first_prompt(state)
    role = 'proposer'
    status, issue, draft = attempt(role, prompt)
    if status == 'infrastructure-error' and not inherited:
        role = 'proposer-recovery'
        inherited = True
        status, issue, draft = attempt(role, prompt)
    if status == 'format-error':
        role = 'proposer-repair'
        status, issue, draft = attempt(role, repair_prompt(draft, issue, schema), original=draft)
    selected = role if status == 'ready' else None
    record = dict(status=status, selected_role=selected, attempts=attempts)
    if selected:
        return (draft, selected, inherited, None), record
    category = {'format-error': 'proposal-format-failure', 'duplicate': 'proposal-duplicate',
                'infrastructure-error': 'cli-infrastructure-failure', 'interrupted': 'experiment-interrupted'}[status]
    return (None, None, inherited, dict(category=category, reason=issue)), record


def _invoke(directory, prompt, schema, timeout):
    try:
        result, meta = round2.run_call(directory, prompt, schema, timeout)
        return result, meta, False
    except KeyboardInterrupt:
        directory.mkdir(exist_ok=True)
        write_new(directory / INTERRUPT, {'operator_interrupt': True})
        return _load(directory, prompt, schema, timeout)


def _load(directory, prompt, schema, timeout):
    marker = directory / INTERRUPT
    interrupted = marker.exists()
    if interrupted and read(marker) != {'operator_interrupt': True}:
        raise ValueError('Invalid operator interrupt marker')
    if interrupted and not (directory / 'invocation.json').is_file():
        return None, {'status': 'interrupted'}, True
    ref, stored_schema = transport_v2.read_request(directory)
    if stored_schema != schema or ref['request_sha256'] != transport_v2.request_digest(prompt, schema, timeout):
        raise ValueError('Proposal precheck request does not reproduce')
    runtime = directory / 'runtime.json'
    if not runtime.is_file():
        if (directory / 'termination.json').exists():
            raise ValueError('Durable proposal termination is missing its authenticated receipt')
        return None, {'status': 'interrupted', 'pending': True, 'call_id': ref['call_id']}, interrupted
    meta = read(runtime)
    result = transport_v2.structured_output(directory / 'model_output.json') if meta['status'] == 'completed' else None
    transport_v2.verify_receipt(directory, result, meta)
    verified = directory / 'verified_output.json'
    if (verified.is_file() and read(verified) != result) or (not interrupted and result is not None and not verified.is_file()):
        raise ValueError('Proposal did not retain its verified structured output')
    return result, meta, interrupted


def prepare(folder, state):
    """Return only a valid submission, with the frozen round controller's result shape."""
    result, record = _flow(folder, state, _invoke)
    write_new(folder / REPORT, record)
    return result


def replay(folder, state, event):
    """Recompute the selected proposal and rejection class without opening new calls."""
    (proposal, role, inherited, failure), record = _flow(folder, state, _load)
    expected_dirs = {attempt['role'] for attempt in record['attempts']}
    actual_dirs = {name for name in RECEIPT_NAMES if name != 'implementation' and (folder / name).is_dir()}
    if (expected_dirs != actual_dirs or read(folder / REPORT) != record or event['proposal'] != proposal
            or event['counted'] != bool(role) or event['proposer_role'] != role
            or event['infrastructure_recovery_used'] != inherited):
        raise ValueError('Proposal precheck does not reproduce the archived slot decision')
    if failure is not None and (event['category'] != failure['category'] or
                                event['verdict'].get('reason') != failure['reason'] or event['executed']):
        raise ValueError('Unsubmitted proposal disagrees with the archived failure classification')
    return record
