import unittest

from sdk.default_context_event_serializer import DefaultContextEventSerializer
from sdk.json.attribute import Attribute
from sdk.json.exposure import Exposure
from sdk.json.goal_achievement import GoalAchievement
from sdk.json.publish_event import PublishEvent
from sdk.json.unit import Unit


class ContextDataDeserializerTest(unittest.TestCase):

    def test_serialize(self):
        event = PublishEvent()
        event.publishedAt = 123456789
        event.hashed = True
        goal1 = GoalAchievement()
        goal1.name = "goal1"
        goal1.achievedAt = 123456000
        goal1.properties = {
            "amount": 6,
            "value": 5.0,
            "tries": 1,
            "nested": {"value": 5},
            "nested_arr": {"nested": [1, 2, "test"]}
        }

        goal2 = GoalAchievement()
        goal2.name = "goal2"
        goal2.achievedAt = 123456789
        goal2.properties = None
        event.goals = [goal1, goal2]

        unit = Unit()
        unit.type = "session_id"
        unit.uid = "pAE3a1i5Drs5mKRNq56adA"

        unit2 = Unit()
        unit2.type = "user_id"
        unit2.uid = "JfnnlDI7RTiF9RgfG2JNCw"

        event.units = [unit, unit2]

        exposure = Exposure()
        exposure.id = 1
        exposure.name = "exp_test_ab"
        exposure.unit = "session_id"
        exposure.variant = 1
        exposure.exposedAt = 123470000
        exposure.assigned = True
        exposure.eligible = True
        exposure.overridden = False
        exposure.fullOn = False
        exposure.custom = False
        exposure.audienceMismatch = True

        attribute = Attribute()
        attribute.name = "attr1"
        attribute.value = "value1"
        attribute.setAt = 123456000

        attribute1 = Attribute()
        attribute1.name = "attr2"
        attribute1.value = "value2"
        attribute1.setAt = 123456789

        attribute2 = Attribute()
        attribute2.name = "attr2"
        attribute2.value = None
        attribute2.setAt = 123450000

        attribute3 = Attribute()
        attribute3.name = "attr3"
        attribute3.value = {"nested": {"value": 5}}
        attribute3.setAt = 123470000

        attribute4 = Attribute()
        attribute4.name = "attr4"
        attribute4.value = {"nested": {"nested": [1, 2, "test"]}}
        attribute4.setAt = 123480000

        event.attributes = [attribute,
                            attribute1,
                            attribute2,
                            attribute3,
                            attribute4]

        serializer = DefaultContextEventSerializer()
        result = serializer.serialize(event)
        self.assertTrue("pAE3a1i5Drs5mKRNq56adA" in str(result, "utf-8"))


class NullValueSerializationTest(unittest.TestCase):
    """Nulls: the event's own null fields are left out, as the Java SDK's
    @JsonInclude(NON_NULL) does; caller data keeps its nulls."""

    def serialize(self, event):
        import json
        return json.loads(bytes(
            DefaultContextEventSerializer().serialize(event)).decode("utf-8"))

    def test_nulls_inside_goal_properties_and_attribute_values_are_kept(self):
        event = PublishEvent()
        event.publishedAt = 1
        goal = GoalAchievement()
        goal.name = "purchase"
        goal.achievedAt = 2
        goal.properties = {"amount": None, "order": {"coupon": None},
                           "items": [None, 1]}
        event.goals = [goal]
        attribute = Attribute()
        attribute.name = "profile"
        attribute.value = {"city": None, "tags": [None]}
        attribute.setAt = 3
        event.attributes = [attribute]
        body = self.serialize(event)
        self.assertEqual({"amount": None, "order": {"coupon": None},
                          "items": [None, 1]}, body["goals"][0]["properties"])
        self.assertEqual({"city": None, "tags": [None]},
                         body["attributes"][0]["value"])

    def test_an_event_subclass_keeps_caller_nulls(self):
        class CustomEvent(PublishEvent):
            pass

        event = CustomEvent()
        event.publishedAt = 1
        goal = GoalAchievement()
        goal.name = "purchase"
        goal.achievedAt = 2
        goal.properties = {"amount": None}
        event.goals = [goal]
        self.assertEqual({"amount": None},
                         self.serialize(event)["goals"][0]["properties"])

    def test_null_fields_of_the_event_and_its_entries_are_left_out(self):
        event = PublishEvent()
        event.publishedAt = 1
        event.units = None
        event.exposures = None
        goal = GoalAchievement()
        goal.name = "purchase"
        goal.achievedAt = 2
        goal.properties = None
        event.goals = [goal]
        attribute = Attribute()
        attribute.name = "cleared"
        attribute.value = None
        attribute.setAt = 3
        event.attributes = [attribute]
        unit = Unit()
        unit.type = "session_id"
        unit.uid = None
        event.units = [unit]
        body = self.serialize(event)
        self.assertNotIn("exposures", body)
        self.assertEqual({"name": "purchase", "achievedAt": 2},
                         body["goals"][0])
        self.assertEqual({"name": "cleared", "setAt": 3},
                         body["attributes"][0])
        self.assertEqual({"type": "session_id"}, body["units"][0])

    def test_caller_data_bytes_keep_their_order_and_ascii_escapes(self):
        # Exactly the bytes 0.4.0 sent: caller key order, \\u escapes.
        event = PublishEvent()
        event.publishedAt = 1
        goal = GoalAchievement()
        goal.name = "g"
        goal.achievedAt = 2
        goal.properties = {"z": 1, "a": "é😀"}
        event.goals = [goal]
        self.assertEqual(
            b'{"goals": [{"achievedAt": 2, "name": "g", "properties": '
            b'{"z": 1, "a": "\\u00e9\\ud83d\\ude00"}}], "hashed": false, '
            b'"historic": false, "publishedAt": 1}',
            bytes(DefaultContextEventSerializer().serialize(event)))

    def test_non_event_input_serializes_as_before(self):
        serializer = DefaultContextEventSerializer()
        self.assertEqual(b"null", bytes(serializer.serialize(None)))
        self.assertEqual(b'"x"', bytes(serializer.serialize("x")))
        self.assertEqual(b"[1, null]", bytes(serializer.serialize([1, None])))
        self.assertEqual(b'{"nested": {}}', bytes(serializer.serialize(
            {"nested": {"value": None}})))
        self.assertEqual(b'[{}]', bytes(serializer.serialize([
            {"value": None}])))
