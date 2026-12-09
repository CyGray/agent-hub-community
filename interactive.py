"""Hosted agent prompts: questions and confirmations surfaced in the conversation.

Native records stay the only source of truth. A question is hosted while its call
has no matching result, and the recorded answer is what closes it. Nothing here
talks to a terminal; delivery lives in conversations.py behind verified identity.
"""

import re

QUESTION_TOOLS = frozenset({'askuserquestion', 'askuser', 'requestuserinput', 'askquestion'})
QUESTION_MAX = 4
OPTION_MAX = 9  # the TUI answers by digit, and only 1-9 are offered
LABEL_MAX = 80
DESCRIPTION_MAX = 240
TEXT_MAX = 500
ARROW = ' → '


def key(name):
    return re.sub(r'[\s_.\-:]+', '', str(name or '')).lower()


def is_question(name):
    return key(name) in QUESTION_TOOLS


def compact(value, limit):
    return ' '.join(str(value if value is not None else '').split())[:limit]


def _options(value):
    options = []
    for option in (value if isinstance(value, list) else []):
        if isinstance(option, str):
            label, description = compact(option, LABEL_MAX), ''
        elif isinstance(option, dict):
            label = compact(option.get('label') or option.get('value') or option.get('title'), LABEL_MAX)
            description = compact(option.get('description') or option.get('detail'), DESCRIPTION_MAX)
        else:
            continue
        if label:
            options.append({'label': label, 'description': description})
    return options


def question_prompt(name, arguments, call_id):
    """Return a pending-prompt dict for a question tool call, or None.

    Only complete questions are hosted: a choice must carry a question and at
    least one option, so the Hub never renders an empty chooser.
    """
    if not is_question(name):
        return None
    return prompt_from_questions(arguments, call_id)


def prompt_from_questions(arguments, call_id):
    """Build the prompt for a question payload, whatever tool produced it.

    The Hub's own question tool is not a native tool name, so it builds its prompt
    through here rather than through question_prompt's name check.
    """
    if not isinstance(arguments, dict):
        return None
    questions = []
    for item in (arguments.get('questions') if isinstance(arguments.get('questions'), list) else [])[:QUESTION_MAX]:
        if not isinstance(item, dict):
            continue
        question = compact(item.get('question') or item.get('prompt') or item.get('text'), TEXT_MAX)
        options = _options(item.get('options') or item.get('choices'))
        if not question or not options:
            continue
        questions.append({
            'question': question,
            'header': compact(item.get('header') or item.get('title'), LABEL_MAX),
            'multiSelect': bool(item.get('multiSelect')),
            'options': options,
        })
    if not questions:
        return None
    return {'id': str(call_id or ''), 'kind': 'question', 'questions': questions}


def answerable(prompt):
    """True when one digit (or one free-text line) fully answers every question."""
    if not prompt or prompt.get('kind') != 'question':
        return False
    questions = prompt.get('questions') or []
    return (len(questions) == 1 and not questions[0].get('multiSelect')
            and not questions[0].get('multiQuestion')
            and 0 < len(questions[0].get('options') or []) <= OPTION_MAX)


def blocked_reason(prompt):
    if not prompt:
        return 'No question is waiting.'
    if prompt.get('kind') != 'question':
        return 'Answer this confirmation in the terminal.'
    questions = prompt.get('questions') or []
    if len(questions) > 1:
        return f'{len(questions)} questions were asked together; answer them in the terminal.'
    if questions and questions[0].get('multiQuestion'):
        return 'This question is one of several asked together; answer them in the terminal.'
    if questions and questions[0].get('multiSelect'):
        return 'This question allows multiple answers; answer it in the terminal.'
    if questions and len(questions[0].get('options') or []) > OPTION_MAX:
        return 'This question offers more choices than the Hub can send safely; answer it in the terminal.'
    return 'Answer this question in the terminal.'


def result_answers(payload, output):
    """Read 'question → answer' pairs out of a tool result."""
    text = result_text(payload, output)
    answers = []
    for line in text.splitlines():
        if ARROW not in line:
            continue
        question, _, answer = line.partition(ARROW)
        question, answer = compact(question, TEXT_MAX), compact(answer, TEXT_MAX)
        if question and answer:
            answers.append({'question': question, 'answer': answer})
    return answers


def result_text(payload, output):
    """Flatten the text a tool result carries across agent record shapes."""
    value = output
    if isinstance(value, dict):
        value = value.get('content') or value.get('text') or ''
    if isinstance(value, list):
        parts = [item.get('text') if isinstance(item, dict) else item for item in value]
        value = '\n'.join(str(part) for part in parts if isinstance(part, str))
    if isinstance(value, str) and value.strip():
        return value
    content = payload.get('content') if isinstance(payload, dict) else None
    if isinstance(content, list):
        parts = [item.get('text') for item in content if isinstance(item, dict) and isinstance(item.get('text'), str)]
        return '\n'.join(parts)
    if isinstance(content, str):
        return content
    return ''


def resolved_message(prompt, answers, record, fallback_question='', assumed=False):
    """Build the conversation record for an answered question.

    An answer is 'assumed' when no interactive user could have given it, which is
    how a Hub-run agent's own first-option answer must read in the thread.
    """
    questions = list((prompt or {}).get('questions') or [])
    if not questions and fallback_question:
        questions = [{'question': fallback_question, 'header': '', 'multiSelect': False, 'options': []}]
    header = questions[0].get('header') if questions else ''
    question = questions[0].get('question') if questions else fallback_question
    summary = header or question or 'question answered'
    outcome = ' · '.join(answer['answer'] for answer in answers) or 'not answered'
    assumed = bool(assumed and answers)
    return {
        'role': 'prompt',
        'text': ' · '.join(part for part in ('Question', summary, outcome) if part)
                + (' (answered automatically)' if assumed else ''),
        'prompt': {
            'id': str((prompt or {}).get('id') or ''),
            'kind': 'question',
            'phase': 'result',
            'header': header or '',
            'question': question or '',
            'multiSelect': False,
            'assumed': assumed,
            'questions': questions,
            'answers': answers,
            'answer': outcome,
        },
        'raw': record,
    }


def notice_prompt(kind, summary, detail='', reference=''):
    """A non-answerable prompt: the Hub can show it, only the terminal can clear it."""
    return {'id': reference, 'kind': kind, 'summary': compact(summary, TEXT_MAX),
            'detail': compact(detail, TEXT_MAX), 'questions': []}
