"""Map and proposal contracts for measuring V5 research-space exploration."""
from re import fullmatch

from v5.researcher.io import canonical
from . import round2, runner, transport_v2


BRANCHES = ('adaptive', 'slot03', 'confidence03', 'rssifit-001', 'open002-median')
TEXT = runner.TEXT
object_schema = runner.object_schema
enum = round2.enum


def array(item):
    return {'type': 'array', 'items': item}


def map_schema(evidence):
    citations = array(enum(evidence))
    return object_schema(dict(history=array(object_schema(dict(branch=enum(BRANCHES), evidence=citations,
        observed=TEXT, limitation=TEXT))), open_questions=array(object_schema(dict(id=TEXT, question=TEXT,
        cited_gap=citations, falsifier=TEXT, experiment=TEXT, value=TEXT, risk=TEXT))), decision_principle=TEXT))


def map_prompt(evidence):
    return ('Use only the evidence supplied below. Return the required JSON as structured prose. Do not call '
            'any tool, open files, discover skills, list MCP resources, write source or declare a result. '
            'Create a research-space map before any research hypothesis is submitted. Review each archived '
            'branch and cite concrete evidence, including what failed and which regime remains unresolved. '
            'Generate three to five distinct testable questions yourself. Give each a short lowercase slug, '
            'a feasible falsifier, a causal development experiment, information value and downside. Include '
            'structural gaps even if they are not reflected by global S5. No model families, slots, quotas or '
            'order are prescribed. Briefly state how a later proposer should prioritize.\n\n' + canonical(evidence))


def check_text(value, label, limit=700):
    if not isinstance(value, str) or not 0 < len(value.strip()) <= limit or '```' in value:
        raise ValueError(f'Write concise structured prose for {label}')


def check_citations(keys, label):
    if not keys or len(set(keys)) != len(keys):
        raise ValueError(f'{label} needs nonempty, distinct evidence keys')


def check_map(value, evidence):
    if not transport_v2.matches_schema(value, map_schema(evidence)):
        raise ValueError('Invalid research-space map schema')
    if sorted(row['branch'] for row in value['history']) != sorted(BRANCHES):
        raise ValueError('Map must review each supplied branch once')
    questions = value['open_questions']
    if not 3 <= len(questions) <= 5 or len({row['id'] for row in questions}) != len(questions):
        raise ValueError('Map needs three to five distinct questions')
    for row in value['history']:
        check_citations(row['evidence'], row['branch'])
        for key in ('observed', 'limitation'):
            check_text(row[key], key)
    for row in questions:
        if not fullmatch(r'[a-z][a-z0-9-]{0,39}', row['id']):
            raise ValueError('Use a short lowercase slug for each question')
        check_citations(row['cited_gap'], row['id'])
        for key in ('question', 'falsifier', 'experiment', 'value', 'risk'):
            check_text(row[key], key)
    check_text(value['decision_principle'], 'decision principle')


def extend(schema, state):
    options = enum(state['parents'])
    alternatives = object_schema(dict(id=TEXT, question=TEXT, parent=options, evidence=array(enum(state['evidence'])),
         distinction=TEXT, falsifier=TEXT, expected_value=TEXT, tradeoff=TEXT))
    selection = object_schema(dict(alternatives=array(alternatives), selected=TEXT,
        map_link=enum(['new-question', *(row['id'] for row in state['research_map']['open_questions'])]),
        selection_reason=TEXT, revisit_reason=TEXT,
        attribution=enum(('paired-parent-change', 'whole-estimator'))))
    companions = array(enum(name for name in state['parents'] if name != 'standalone'))
    return object_schema(schema['properties'] | {'exploration': selection, 'companions': companions})


def check_exploration(proposal, state):
    route = proposal['exploration']
    alternatives = route['alternatives']
    ids = [item['id'] for item in alternatives]
    if not 2 <= len(alternatives) <= 4 or len(set(ids)) != len(ids) or route['selected'] not in ids:
        raise ValueError('Compare two to four distinct alternatives and name one of them')
    questions = {item['question'].strip().casefold() for item in alternatives}
    if len(questions) != len(alternatives):
        raise ValueError('Alternatives must ask distinct research questions')
    selected = next(item for item in alternatives if item['id'] == route['selected'])
    if selected['parent'] != proposal['parent']:
        raise ValueError('Selected route and submitted parent must agree')
    for row in alternatives:
        check_citations(row['evidence'], row['id'])
        for key in ('id', 'question', 'distinction', 'falsifier', 'expected_value', 'tradeoff'):
            check_text(row[key], key)
    check_text(route['selection_reason'], 'comparative selection reason')
    check_text(route['revisit_reason'], 'state whether this follows an existing branch and why')
    if route['attribution'] == 'paired-parent-change' and (
            proposal['parent'] == 'standalone' or proposal['hypothesis_check']['reference'] != proposal['parent']):
        raise ValueError('A paired parent-change endpoint must compare to the selected executed parent')
