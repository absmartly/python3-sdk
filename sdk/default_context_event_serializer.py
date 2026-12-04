import json

import jsons

from sdk.context_event_serializer import ContextEventSerializer
from sdk.json.publish_event import PublishEvent


def _without_null_fields(fields: dict) -> dict:
    return {key: value for key, value in fields.items() if value is not None}


class DefaultContextEventSerializer(ContextEventSerializer):

    def serialize(self, publish_event: PublishEvent) -> bytearray:
        # Null fields of the event and of its units, exposures, goals and
        # attributes are left out, as the Java SDK's @JsonInclude(NON_NULL)
        # does. Caller data inside them (goal properties, attribute values)
        # is published as given, nulls included: {"amount": None} reaches
        # the collector as {"amount": null}, not {}.
        if not isinstance(publish_event, PublishEvent):
            return bytearray(jsons.dumps(publish_event, strip_nulls=True),
                             encoding="utf-8")
        event = jsons.dump(publish_event)
        if isinstance(event, dict):
            event = _without_null_fields(event)
            for key, entries in event.items():
                if isinstance(entries, list):
                    event[key] = [_without_null_fields(entry)
                                  if isinstance(entry, dict) else entry
                                  for entry in entries]
        return bytearray(json.dumps(event), encoding='utf-8')
