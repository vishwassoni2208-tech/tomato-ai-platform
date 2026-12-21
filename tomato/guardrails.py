import json
import re

PHONE = re.compile(r"(?<!\w)(?:\+?91[\s-]?)?[6-9]\d{9}(?!\w)")
EMAIL = re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b")
AADHAAR = re.compile(r"(?<!\d)\d{4}[ -]?\d{4}[ -]?\d{4}(?!\d)")
PAN = re.compile(r"(?i)\b[A-Z]{5}\d{4}[A-Z]\b")


def has_pii(text: str) -> bool:
    return any(pattern.search(text) for pattern in (PHONE, EMAIL, AADHAAR, PAN))


def redact(text: str) -> str:
    text = AADHAAR.sub("[REDACTED_AADHAAR]", text)
    text = PAN.sub("[REDACTED_PAN]", text)
    text = EMAIL.sub("[REDACTED_EMAIL]", text)
    return PHONE.sub("[REDACTED_PHONE]", text)


def redact_messages(messages):
    detected = False
    clean = []
    for message in messages:
        item = dict(message)
        content = item.get("content")
        if isinstance(content, str):
            detected = detected or has_pii(content)
            item["content"] = redact(content)
        elif isinstance(content, list):
            blocks = []
            for block in content:
                block = dict(block) if isinstance(block, dict) else block
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    detected = detected or has_pii(block["text"])
                    block["text"] = redact(block["text"])
                blocks.append(block)
            item["content"] = blocks
        clean.append(item)
    return clean, detected


def validate_schema(value, schema, path="$", errors=None):
    errors = errors if errors is not None else []
    if not isinstance(schema, dict):
        return errors
    kind = schema.get("type")
    valid = {
        "object": lambda v: isinstance(v, dict),
        "array": lambda v: isinstance(v, list),
        "string": lambda v: isinstance(v, str),
        "number": lambda v: isinstance(v, (float, int)) and not isinstance(v, bool),
        "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
        "boolean": lambda v: isinstance(v, bool),
        "null": lambda v: v is None,
    }
    if kind in valid and not valid[kind](value):
        errors.append(f"{path} must be {kind}")
        return errors
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path} must be one of the allowed values")
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{path}.{key} is required")
        props = schema.get("properties", {})
        for key, child in props.items():
            if key in value:
                validate_schema(value[key], child, f"{path}.{key}", errors)
        if schema.get("additionalProperties") is False:
            for key in value.keys() - props.keys():
                errors.append(f"{path}.{key} is not allowed")
    if isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            validate_schema(item, schema["items"], f"{path}[{index}]", errors)
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{path} is too short")
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            errors.append(f"{path} does not match required pattern")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path} is below minimum")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path} is above maximum")
    return errors


def parse_schema_output(text, schema):
    try:
        value = json.loads(text)
    except (ValueError, TypeError):
        return None, ["response must be valid JSON"]
    errors = validate_schema(value, schema)
    return value, errors
