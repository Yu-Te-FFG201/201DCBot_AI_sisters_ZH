"""Public Voice Hub model metadata shared by the launcher and Bot."""
from __future__ import annotations


def valid_model_id(value: object) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= 100 and value == value.strip() and value.isprintable()


def parse_hub_catalog(payload: object) -> list[dict]:
    models = payload.get('data') if isinstance(payload, dict) else None
    if not isinstance(models, list) or len(models) > 500:
        raise ValueError('Invalid Voice Hub model catalog')
    result = []
    seen = set()
    for model in models:
        if not isinstance(model, dict):
            raise ValueError('Invalid Voice Hub model entry')
        model_id, name = model.get('id'), model.get('name')
        if not valid_model_id(model_id) or not isinstance(name, str) or not name.strip():
            raise ValueError('Invalid Voice Hub model entry')
        if model_id in seen:
            raise ValueError('Duplicate Voice Hub model ID')
        seen.add(model_id)
        result.append({'id': model_id, 'name': name.strip()[:100], 'online': model.get('online') is True})
    return result
