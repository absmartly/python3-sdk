import copy
import json
from dataclasses import dataclass

import jsons

from sdk.client import Client
from sdk.default_context_event_serializer import (
    DefaultContextEventSerializer, _without_null_fields)
from sdk.json.publish_event import PublishEvent


_TARGET_BYTES = 9 << 20
_MAX_BYTES = 10 << 20
_MAX_MESSAGES = 9000
_MAX_REJECTIONS = 2
_MAX_RECOVERY_ATTEMPTS = 32


@dataclass
class Deferred:
    exposures: int = 0
    goals: int = 0
    retried_exposures: int = 0
    retried_goals: int = 0
    retry_goals_first: bool = False
    goals_first: bool = False

    def ranges(self, split, total):
        exposures, goals = self.exposures, self.goals
        count = exposures + goals
        if not count:
            if self.goals_first:
                yield split, total, False
                yield 0, split, False
            else:
                yield 0, total, False
            return
        previous = [(0, exposures), (split, split + goals)]
        if not exposures or (self.retry_goals_first and goals):
            previous.reverse()
        self.retry_goals_first = previous[0][0] < split
        if count < total:
            first, end = previous[0]
            yield first, first + 1, True
            previous[0] = first + 1, end
            if self.goals_first:
                yield split + goals, total, False
                yield exposures, split, False
            elif goals:
                yield exposures, split, False
                yield split + goals, total, False
            else:
                yield exposures, total, False
        for start, end in previous:
            yield start, end, True

    def rotate(self, exposures, goals):
        if self.retried_exposures:
            exposures[:self.exposures] = (
                exposures[self.retried_exposures:self.exposures] + exposures[:self.retried_exposures])
            self.retried_exposures = 0
        if self.retried_goals:
            goals[:self.goals] = (
                goals[self.retried_goals:self.goals] + goals[:self.retried_goals])
            self.retried_goals = 0


def publish(handler, context, event, accepted, deferred):
    from sdk.default_context_event_handler import DefaultContextEventHandler
    from sdk.default_context_publisher import DefaultContextPublisher

    if type(handler) in (DefaultContextPublisher, DefaultContextEventHandler) \
            and "publish" not in vars(handler):
        client = handler.client
        if type(client) is Client and "publish" not in vars(client) and \
                "send_put" not in vars(client) and \
                type(client.serializer) is DefaultContextEventSerializer and \
                "serialize" not in vars(client.serializer):
            return client.executor.submit(_send_batches, client, event, accepted, deferred)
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
    for first, end, _ in sorted(accepted):
        gap = _batch(event, start, first)
        exposures.extend(gap.exposures or ())
        goals.extend(gap.goals or ())
        start = end
    tail = _batch(event, start, len(event.exposures or ()) + len(event.goals or ()))
    exposures.extend(tail.exposures or ())
    goals.extend(tail.goals or ())
    return exposures, goals


def _batch_end(event, start, stop, limit, size):
    split = len(event.exposures or ())
    end = start
    while end < stop and end - start < limit:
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


def _send_batches(client, event, accepted, deferred):
    split = len(event.exposures or ())
    total = split + len(event.goals or ())
    limit = max(1, _MAX_MESSAGES // max(1, len(event.units)))
    envelope_size = 0
    if total > 1:
        envelope_size = len(client.serializer.serialize(_batch(event, 0, 0)))
        if envelope_size >= _MAX_BYTES:
            raise ValueError("Publish metadata exceeds the collector size limit")

    goals_first = deferred.goals_first
    rejected = successes = 0
    batch_limit = limit
    failure = remote_failure = None
    attempts = _MAX_RECOVERY_ATTEMPTS
    for start, stop, is_deferred in deferred.ranges(split, total):
        while start < stop:
            end = start + 1
            if end < stop and batch_limit > 1:
                end = _batch_end(event, start, stop, batch_limit, envelope_size)
            batch = _batch(event, start, end)
            body = client.serializer.serialize(batch)
            if end - start > 1 and len(body) > _TARGET_BYTES:
                batch_limit = (end - start + 1) // 2
                continue
            if len(body) > _MAX_BYTES:
                failure = ValueError("Publish event exceeds the collector size limit")
            else:
                if remote_failure is not None:
                    if not attempts:
                        if not is_deferred:
                            deferred.goals_first = not goals_first
                        raise remote_failure
                    attempts -= 1
                response = client.http_client.put(client.url, {}, dict(client.headers), body)
                if response.status_code // 100 == 2:
                    accepted.append((start, end, batch))
                    if is_deferred:
                        deferred.exposures -= len(batch.exposures or ())
                        deferred.goals -= len(batch.goals or ())
                    client._handle_response(response)
                    successes += 1
                    if rejected:
                        batch_limit = limit
                    elif successes >= 2 and stop - end > 2 * batch_limit:
                        batch_limit = min(limit, batch_limit * 2)
                    rejected = 0
                    start = end
                    continue
                try:
                    client._handle_response(response)
                except Exception as error:
                    if response.status_code != 413:
                        raise
                    remote_failure = error
                    successes = 0
                    if end - start > 1:
                        batch_limit = (end - start + 1) // 2
                        continue
                    rejected += 1
                    failure = error
            if is_deferred:
                if start < split:
                    deferred.retried_exposures += 1
                else:
                    deferred.retried_goals += 1
            elif start < split:
                deferred.exposures += 1
                deferred.goals_first = True
            else:
                deferred.goals += 1
                deferred.goals_first = False
            if rejected >= _MAX_REJECTIONS:
                raise failure
            start = end
    if failure is not None:
        raise failure
