"""FND-20261212-867: a structured (dict or list) ``detail`` is never the exception message.

The API answers some errors with ``{"detail": {"code": ..., "message": ...}}`` (and FastAPI's 422 with a list of
``{"loc", "msg"}`` items). ``KiteFrostError.message`` (and so ``str(exc)``) is always a readable string: the
detail's ``message``, else the body's ``error``/``message`` text, else the detail as JSON. Before the fix the dict
itself became the message, and a 404 with a dict detail crashed on ``detail.lower()``.

Drives ``_raise_for_response`` with a real ``httpx.Response``, so it needs no HTTP mock plugin.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from kitefrost._transport import _raise_for_response
from kitefrost.exceptions import (
    EntityNotFound,
    KiteFrostError,
    ProjectNotFound,
    ServiceUnavailableError,
    ValidationError,
)


def _raised(status: int, body: Any) -> KiteFrostError:
    response = httpx.Response(status, json=body, request=httpx.Request("POST", "http://test/v1/projects"))
    with pytest.raises(KiteFrostError) as exc:
        _raise_for_response(response, "/v1/projects")
    return exc.value


def test_dict_detail_takes_its_message() -> None:
    err = _raised(409, {"detail": {"code": "duplicate", "message": "Project already exists"}})
    assert type(err) is KiteFrostError
    assert err.message == "Project already exists"
    assert str(err) == "Project already exists"


def test_dict_detail_on_a_404_maps_and_does_not_crash() -> None:
    err = _raised(404, {"detail": {"code": "not_found", "message": "entity 'hero' not found"}})
    assert isinstance(err, EntityNotFound)
    assert err.message == "entity 'hero' not found"


def test_dict_detail_on_a_404_without_entity_is_project_not_found() -> None:
    err = _raised(404, {"detail": {"code": "not_found", "message": "project 'p' not found"}})
    assert type(err) is ProjectNotFound


def test_dict_detail_without_message_falls_back_to_the_error_text() -> None:
    body = {"error": "Bad gateway", "code": "service_unavailable", "detail": {"code": "bad_gateway"}}
    err = _raised(502, body)
    assert isinstance(err, ServiceUnavailableError)
    assert err.message == "Bad gateway"


def test_dict_detail_alone_is_readable_json() -> None:
    err = _raised(400, {"detail": {"code": "bad_input"}})
    assert err.message == '{"code": "bad_input"}'


def test_list_detail_joins_the_messages() -> None:
    body = {"detail": [{"loc": ["body", "name"], "msg": "field required", "type": "missing"}]}
    err = _raised(422, body)
    assert isinstance(err, ValidationError)
    assert err.message == "body.name: field required"


def test_a_string_detail_is_unchanged() -> None:
    err = _raised(500, {"detail": "boom"})
    assert err.message == "boom"


def test_a_non_object_body_uses_the_response_text() -> None:
    err = _raised(500, ["not", "an", "object"])
    assert err.message == '["not","an","object"]'
