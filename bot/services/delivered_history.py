"""Build a chat snapshot that contains only the answer actually delivered."""
from copy import deepcopy

from bot.services.chat_config import MAX_HISTORY_MESSAGES


def delivered_history(history: list[dict], text: str) -> list[dict]:
    """Replace the newest model turn's text, preserving all turn metadata.

    A generated second bubble may be cancelled after a newer human message.
    Persisting only the delivered first bubble keeps the next model invocation
    from assuming the cancelled words were said. The input is never mutated.
    An input with no model turn is copied without inventing a model answer.
    """
    if not isinstance(history,list):
        raise TypeError('history must be a list')
    if not isinstance(text,str):
        raise TypeError('delivered text must be a string')
    result = deepcopy(history[-MAX_HISTORY_MESSAGES:])
    for turn in reversed(result):
        if isinstance(turn,dict) and turn.get('role') == 'model':
            turn['parts'] = [{'text':text}]
            break
    return result
