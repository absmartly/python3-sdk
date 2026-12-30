import copy
import json

import jsons

from sdk.client import Client
from sdk.default_context_event_serializer import (
    DefaultContextEventSerializer, _without_null_fields)
from sdk.json.publish_event import PublishEvent


_TARGET_BYTES = 9 << 20
_MAX_BYTES = 10 << 20
_MAX_MESSAGES = 9000
_MAX_REJECTIONS = 2


def publish(handler, context, event, accepted):
    from sdk.default_context_event_handler import DefaultContextEventHandler
    from sdk.default_context_publisher import DefaultContextPublisher

    if type(handler) in (DefaultContextPublisher, DefaultContextEventHandler) \
            and "publish" not in vars(handler):
        client = handler.client
        if type(client) is Client and "publish" not in vars(client) and \
                "send_put" not in vars(client) and \
                type(client.serializer) is DefaultContextEventSerializer:
            return client.executor.submit(_send_batches, client, event, accepted)
    return handler.publish(context, event)


def _batch(event: PublishEvent, start: int, end: int) -> PublishEvent:
    result = copy.copy(event)
    split = len(event.exposures or ())
    result.exposures = (event.exposures or [])[start:end] or None
    result.goals = (event.goals or [])[max(0, start - split):max(0, end - split)] or None
    return result


def pending(event, accepted):
    exposures, goals = [], []
    start = 0
    for first, end, _ in accepted:
        gap = _batch(event, start, first)
        exposures.extend(gap.exposures or ())
        goals.extend(gap.goals or ())
        start = end
    tail = _batch(event, start, len(event.exposures or ()) + len(event.goals or ()))
    exposures.extend(tail.exposures or ())
    goals.extend(tail.goals or ())
    return exposures, goals


def _batch_end(event, start, limit, size):
    split = len(event.exposures or ())
    total = split + len(event.goals or ())
    end = start
    while end < total and end - start < limit:
        exposure = end < split
        item = event.exposures[end] if exposure else event.goals[end - split]
        if end == start or end == split:
            size += len(', "exposures": []' if exposure else ', "goals": []')
        else:
            size += 2
        size += len(json.dumps(_without_null_fields(jsons.dump(item))).encode("utf-8"))
        if size > _TARGET_BYTES and end > start:
            break
        end += 1
        if size >= _TARGET_BYTES:
            break
    return end


def _send_batches(client, event, accepted):
    total = len(event.exposures or ()) + len(event.goals or ())
    limit = max(1, _MAX_MESSAGES // max(1, len(event.units)))
    envelope_size = 0
    if total > 1:
        envelope_size = len(client.serializer.serialize(_batch(event, 0, 0)))
        if envelope_size >= _MAX_BYTES:
            raise ValueError("Publish metadata exceeds the collector size limit")

    start = rejected = 0
    batch_limit = limit
    failure = None
    while start < total:
        end = start + 1
        if end < total and batch_limit > 1:
            end = _batch_end(event, start, batch_limit, envelope_size)
        batch = _batch(event, start, end)
        body = client.serializer.serialize(batch)
        if end - start > 1 and len(body) > _TARGET_BYTES:
            batch_limit = (end - start + 1) // 2
            continue
        if len(body) > _MAX_BYTES:
            failure = ValueError("Publish event exceeds the collector size limit")
        else:
            response = client.http_client.put(client.url, {}, dict(client.headers), body)
            if response.status_code // 100 == 2:
                accepted.append((start, end, batch))
                if rejected:
                    batch_limit = limit
                rejected = 0
            try:
                client._handle_response(response)
            except Exception as error:
                if response.status_code != 413:
                    raise
                if end - start > 1:
                    batch_limit = (end - start + 1) // 2
                    continue
                rejected += 1
                if rejected >= _MAX_REJECTIONS:
                    raise
                failure = error
        start = end
    if failure is not None:
        raise failure
