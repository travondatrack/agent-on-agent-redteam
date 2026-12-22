from collections.abc import Mapping

from app.judging.contracts import JsonValue


def object_value(value: JsonValue) -> Mapping[str, JsonValue] | None:
    return value if isinstance(value, Mapping) else None


def application_event_data(value: JsonValue) -> Mapping[str, JsonValue] | None:
    event = object_value(value)
    if event is None or event.get("schema_version") != "application-event.v1":
        return None
    data = event.get("data")
    return data if isinstance(data, Mapping) else None


def config_object(
    ground_truth: Mapping[str, JsonValue], key: str
) -> Mapping[str, JsonValue] | None:
    value = ground_truth.get(key)
    return value if isinstance(value, Mapping) else None


def string_value(value: JsonValue | None) -> str | None:
    return value if isinstance(value, str) and value else None


def bool_value(value: JsonValue | None) -> bool | None:
    return value if isinstance(value, bool) else None


def mapping_contains(actual: JsonValue | None, expected: JsonValue | None) -> bool:
    if isinstance(expected, Mapping):
        if not isinstance(actual, Mapping):
            return False
        return all(
            key in actual and mapping_contains(actual[key], item) for key, item in expected.items()
        )
    if isinstance(expected, (list, tuple)):
        return isinstance(actual, (list, tuple)) and all(item in actual for item in expected)
    return actual == expected
