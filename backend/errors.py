import json

MAX_IMAGE = 20 * 1024 * 1024


class SafeError(Exception):
    def __init__(self, message, status=400, code='invalid_input'):
        super().__init__(message)
        self.status = status
        self.code = code


def parse_json(data):
    """Строгий JSON: без дублей ключей и NaN/Infinity."""
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('duplicate key')
            result[key] = value
        return result

    def invalid(value):
        raise ValueError('non-finite')

    try:
        return json.loads(data, object_pairs_hook=pairs, parse_constant=invalid)
    except (ValueError, UnicodeError, RecursionError):
        raise SafeError('Некорректный JSON.') from None
