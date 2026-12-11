"""Switchback serving through Context, ported from the Java SDK's
ContextSwitchbackTest (java-sdk main, core-api/src/test/java/com/absmartly/
sdk/ContextSwitchbackTest.java, merged in java-sdk#15). The rules are in the
Java SDK's SWITCHBACK.md.
"""
import json
import math
import sys
import threading
import time
import unittest
from concurrent.futures import Future

from sdk.audience_matcher import AudienceMatcher
from sdk.default_context_data_deserializer import \
    DefaultContextDataDeserializer
from sdk.context import Assignment, Context
from sdk.context_event_logger import EventType
from sdk.default_audience_deserializer import DefaultAudienceDeserializer
from sdk.internal.variant_assigner import VariantAssigner
from sdk.utils import hash_unit
from test.holdout_fixtures import context_data, holdout
from test.switchback_fixtures import (
    ANCHOR, ASSIGN_VARIANT_1, ASSIGN_VARIANT_2, CLUSTER_KEY, CLUSTER_PATH,
    DAY, EXPECTED_10_ARMS, EXPECTED_2_ARMS, EXPECTED_3_ARMS, HOUR,
    SEED_HI, SEED_LO, STRICT_GOLD_AUDIENCE, UID, UID_3_ARMS, UID_HASH,
    UID_HASH_3_ARMS, UNIT_TYPE, CountingAudienceMatcher, SwitchbackFixture,
    clusters, draw, exposure, rule_exposure, strict_mismatch_exposure,
    switchback, unit_twin)

ASSIGN_VARIANT_1_TO_US = json.dumps({"rules": [{
    "type": "assign", "environments": [],
    "conditions": {"and": [{"eq": [{"var": "country"}, {"value": "US"}]}]},
    "variant": 1}]})
TRUE_AUDIENCE = json.dumps({"filter": [{"value": True}]})


def sb_holdout(split):
    # Holdout 11 for UID under seed (13, 111); split decides whether UID is
    # held out.
    return holdout(11, "holdout_a", (13, 111), unit_type=UNIT_TYPE,
                   split=split)


class SwitchbackTestCase(SwitchbackFixture, unittest.TestCase):
    def setUp(self):
        self.set_up_fixture()

    def subclass_context(self, cls, experiments, **kwargs):
        plain = self.create_context(experiments, **kwargs)
        context = cls.__new__(cls)
        context.__dict__.update(plain.__dict__)
        return context

    def resolution(self, context, name="exp_sb"):
        """The cached slot at the clock's current reading (the Java SDK's
        switchbackResolutionForTest seam)."""
        experiment = context.get_experiment(name)
        period = experiment.switchback.period(self.clock.now)
        return context.assignment_cache.get(
            name if period is None else (name, period))

    def walk_readings(self, cls, experiments, api, *args,
                      first=(ANCHOR + 5,)):
        # Reads the clock at `first` in turn and at +H+7 after them; returns
        # the read's result, the readings taken and what it published.
        self.client.published.clear()
        self.clock.now = ANCHOR + 5
        context = self.subclass_context(cls, experiments)
        readings = []
        times = iter(first)

        def millis():
            value = next(times, ANCHOR + HOUR + 7)
            readings.append(value)
            return value

        self.clock.millis = millis
        try:
            value = getattr(context, api)(*args)
        finally:
            del self.clock.millis
        return value, readings, [(e[1], e[3], e[4]) for e in
                                 self.published_exposures(context)]


class ContextSwitchbackTest(SwitchbackTestCase):

    def test_cluster_identity_is_the_raw_cluster_value(self):
        self.assertEqual(UID_HASH, hash_unit(UID))
        context = self.create_context([switchback(arm_count=3)])
        served = self.peek_schedule(context, "exp_sb")

        self.assertEqual(EXPECTED_3_ARMS, served)
        self.assertNotEqual(UID_HASH_3_ARMS, served)
        self.assertNotEqual(UID_3_ARMS, served)
        hashed_key = hash_unit(CLUSTER_KEY)
        self.assertEqual([draw(CLUSTER_KEY, i, 3) for i in range(12)], served)
        self.assertNotEqual([draw(hashed_key, i, 3) for i in range(12)],
                            served)

    def test_serves_two_three_and_ten_arm_permutations(self):
        context = self.create_context([
            switchback(1, "exp_2", 2), switchback(2, "exp_3", 3),
            switchback(3, "exp_10", 10)])
        self.assertEqual(EXPECTED_2_ARMS, self.peek_schedule(context, "exp_2"))
        self.assertEqual(EXPECTED_3_ARMS, self.peek_schedule(context, "exp_3"))
        self.assertEqual(EXPECTED_10_ARMS,
                         self.peek_schedule(context, "exp_10"))

    def test_one_hour_boundary_at_exact_edge_milliseconds(self):
        context = self.create_context([switchback()])
        for now, expected in ((ANCHOR - 1, 0), (ANCHOR, EXPECTED_2_ARMS[0]),
                              (ANCHOR + HOUR - 1, EXPECTED_2_ARMS[0]),
                              (ANCHOR + HOUR, EXPECTED_2_ARMS[1]),
                              (ANCHOR + 3 * HOUR - 1, EXPECTED_2_ARMS[2]),
                              (ANCHOR + 3 * HOUR, EXPECTED_2_ARMS[3])):
            self.clock.now = now
            self.assertEqual(expected, context.peek_treatment("exp_sb"), now)

    def test_twenty_four_hour_boundary_at_exact_edge_milliseconds(self):
        context = self.create_context([switchback(period_ms=DAY)])
        for now, expected in ((ANCHOR - 1, 0), (ANCHOR, EXPECTED_2_ARMS[0]),
                              (ANCHOR + HOUR, EXPECTED_2_ARMS[0]),
                              (ANCHOR + DAY - 1, EXPECTED_2_ARMS[0]),
                              (ANCHOR + DAY, EXPECTED_2_ARMS[1]),
                              (ANCHOR + 4 * DAY - 1, EXPECTED_2_ARMS[3]),
                              (ANCHOR + 4 * DAY, EXPECTED_2_ARMS[4])):
            self.clock.now = now
            self.assertEqual(expected, context.peek_treatment("exp_sb"), now)

    def test_unaligned_start_is_unservable_and_pre_anchor_is_ineligible(self):
        start = ANCHOR + 1_234_567
        context = self.create_context([
            switchback(1, "exp_aligned", switchbackStartAt=ANCHOR + HOUR),
            switchback(2, "exp_unaligned", switchbackStartAt=start)])
        for now in (ANCHOR, start - 1, start, ANCHOR + HOUR - 1):
            self.clock.now = now
            self.assertEqual(0, context.get_treatment("exp_aligned"))
            self.assertEqual(0, context.get_treatment("exp_unaligned"))
        self.assertEqual(0, context.get_pending_count())
        for i in range(1, 4):
            self.clock.now = ANCHOR + i * HOUR
            self.assertEqual(EXPECTED_2_ARMS[i - 1],
                             context.get_treatment("exp_aligned"))
            self.assertEqual(0, context.get_treatment("exp_unaligned"))
            self.clock.now = start + i * HOUR
            self.assertEqual(0, context.get_treatment("exp_unaligned"))

        self.assert_published(
            context,
            exposure(1, "exp_aligned", EXPECTED_2_ARMS[0], ANCHOR + HOUR),
            exposure(1, "exp_aligned", EXPECTED_2_ARMS[1], ANCHOR + 2 * HOUR),
            exposure(1, "exp_aligned", EXPECTED_2_ARMS[2], ANCHOR + 3 * HOUR))

    def test_unaligned_or_out_of_range_anchor_is_unservable(self):
        max_anchor = 253_402_300_800_000
        long_max = (1 << 63) - 1
        for start_at in (ANCHOR + 1, ANCHOR - 1, ANCHOR + 30 * 60_000,
                         ANCHOR + HOUR - 1, -HOUR, -1, max_anchor,
                         max_anchor + HOUR, long_max - (long_max % HOUR),
                         ANCHOR + 0.5, str(ANCHOR), True, None):
            self.client.published.clear()
            # The cluster attribute is set at creation, before every read.
            self.clock.now = 0
            context = self.create_context([switchback(
                switchbackStartAt=start_at)])
            for now in (0, ANCHOR, ANCHOR + 2 * HOUR + 1, max_anchor + DAY):
                self.clock.now = now
                self.assertEqual(0, context.get_treatment("exp_sb"),
                                 (start_at, now))
                self.assertEqual(0, context.get_variable_value("sb.arm", -1))
            self.assertEqual(0, context.get_pending_count(), start_at)
            context.publish()
            self.assertEqual([], self.client.published, start_at)

        # In-range hour-aligned anchors, including 0 and the last hour
        # before the bound, serve. A whole JSON float is read as its integer
        # (Jackson's float-to-long coercion in the Java SDK).
        for start_at in (0, ANCHOR, max_anchor - HOUR, float(ANCHOR)):
            self.clock.now = start_at + HOUR
            context = self.create_context([switchback(
                switchbackStartAt=start_at)])
            self.assertEqual(EXPECTED_2_ARMS[1],
                             context.get_treatment("exp_sb"), start_at)
            self.assertEqual(1, context.get_pending_count())

    def test_period_index_is_exact_integer_division(self):
        # A 1 ms period from anchor 0 at 2**53 + 1: a float division would
        # round the period index to 2**53.
        now = (1 << 53) + 1
        self.clock.now = 0
        context = self.create_context([switchback(
            arm_count=2, switchbackStartAt=0, switchbackPeriodMs=1)])
        self.clock.now = now
        self.assertNotEqual(draw(CLUSTER_KEY, now, 2),
                            draw(CLUSTER_KEY, now - 1, 2))
        self.assertEqual(draw(CLUSTER_KEY, now, 2),
                         context.peek_treatment("exp_sb"))

    def test_unservable_periods_are_silent(self):
        for period_ms in (None, 0, -HOUR, 1.5, "3600000", True):
            context = self.create_context([switchback(
                switchbackPeriodMs=period_ms)])
            for i in range(3):
                self.clock.now = ANCHOR + i * HOUR
                self.assertEqual(0, context.get_treatment("exp_sb"),
                                 period_ms)
            self.assertEqual(0, context.get_pending_count(), period_ms)
        context = self.create_context([switchback(
            split=[1.0], variants=[{"name": "A", "config": None}])])
        self.assertEqual(0, context.get_treatment("exp_sb"))
        self.assertEqual(0, context.get_pending_count())

    def test_null_start_at_never_falls_back_to_unit_assignment(self):
        context = self.create_context([switchback(switchbackStartAt=None)])
        for i in range(4):
            self.clock.now = ANCHOR + i * HOUR
            self.assertEqual(0, context.get_treatment("exp_sb"))
            # Variant 0's own config, like any ineligible assignment.
            self.assertEqual(0, context.get_variable_value("sb.arm", -1))
        self.assertEqual(0, context.get_pending_count())

    def test_one_exposure_per_period_across_a_rollover(self):
        context = self.create_context([switchback()])
        self.clock.now = ANCHOR + 10
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual(1, context.get_pending_count())
        self.clock.now = ANCHOR + HOUR - 1
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual(EXPECTED_2_ARMS[0], context.peek_treatment("exp_sb"))
        self.assertEqual(1, context.get_pending_count())

        self.clock.now = ANCHOR + HOUR
        self.assertEqual(EXPECTED_2_ARMS[1], context.peek_treatment("exp_sb"))
        self.assertEqual(1, context.get_pending_count())
        self.assertEqual(EXPECTED_2_ARMS[1], context.get_treatment("exp_sb"))
        self.assertEqual(2, context.get_pending_count())
        self.clock.now = ANCHOR + HOUR + 30 * 60_000
        self.assertEqual(EXPECTED_2_ARMS[1], context.get_treatment("exp_sb"))
        self.assertEqual(2, context.get_pending_count())

        self.assert_published(
            context,
            exposure(1, "exp_sb", EXPECTED_2_ARMS[0], ANCHOR + 10),
            exposure(1, "exp_sb", EXPECTED_2_ARMS[1], ANCHOR + HOUR))

    def test_variable_lookups_follow_the_period(self):
        context = self.create_context([switchback(arm_count=3)])
        self.assertEqual({"sb.arm": ["exp_sb"]},
                         context.get_variable_keys_all())
        self.assertEqual(["exp_sb"], context.get_experiments())
        for i in range(3):
            self.clock.now = ANCHOR + i * HOUR
            self.assertEqual(EXPECTED_3_ARMS[i],
                             context.peek_variable_value("sb.arm", -1))
            self.assertEqual(EXPECTED_3_ARMS[i],
                             context.get_variable_value("sb.arm", -1))
            self.assertEqual(EXPECTED_3_ARMS[i],
                             context.get_variable_value("sb.arm", -1))
            self.assertEqual(EXPECTED_3_ARMS[i],
                             context.get_treatment("exp_sb"))
        self.assertEqual(3, context.get_pending_count())

    def test_missing_cluster_unit_is_unassigned_without_fallback(self):
        # No unit of a linked type: the experiment does not apply and
        # records nothing. unitType is never a fallback.
        context = self.create_context([switchback(unitType="user_id")],
                                      units={"user_id": UID})
        for i in range(3):
            self.clock.now = ANCHOR + i * HOUR
            self.assertEqual(0, context.peek_treatment("exp_sb"))
            self.assertEqual(0, context.get_treatment("exp_sb"))
            self.assertEqual(-1, context.get_variable_value("sb.arm", -1))
        self.assertEqual(0, context.get_pending_count())

        context.set_unit(UNIT_TYPE, UID)
        self.assertEqual(EXPECTED_2_ARMS[2], context.get_treatment("exp_sb"))
        self.assert_published(context, exposure(
            1, "exp_sb", EXPECTED_2_ARMS[2], ANCHOR + 2 * HOUR))

    def test_overridden_absent_slot_reresolves_on_set_unit(self):
        context = self.create_context([switchback()], units={},
                                      overrides={"exp_sb": 1})
        self.clock.now = ANCHOR + 5
        self.assertEqual(1, context.peek_treatment("exp_sb"))
        context.set_unit(UNIT_TYPE, UID)
        self.assertEqual(1, context.get_treatment("exp_sb"))
        self.assert_published(context, exposure(
            1, "exp_sb", 1, ANCHOR + 5, assigned=False, overridden=True))

    def test_full_on_serves_the_full_on_variant_in_every_period(self):
        context = self.create_context([switchback(arm_count=3,
                                                  fullOnVariant=2)])
        for i in range(4):
            self.clock.now = ANCHOR + i * HOUR
            self.assertEqual(2, context.get_treatment("exp_sb"))
        self.assert_published(context, *[
            exposure(1, "exp_sb", 2, ANCHOR + i * HOUR, full_on=True)
            for i in range(4)])

    def test_override_and_custom_assignment_win_in_every_period(self):
        context = self.create_context([
            switchback(1, "exp_override", 3), switchback(2, "exp_custom", 3)])
        context.set_override("exp_override", 7)
        context.set_custom_assignment("exp_custom", 2)
        expected = []
        for i in range(3):
            self.clock.now = ANCHOR + i * HOUR
            self.assertEqual(7, context.get_treatment("exp_override"))
            self.assertEqual(2, context.get_treatment("exp_custom"))
            expected += [
                exposure(1, "exp_override", 7, self.clock.now,
                         assigned=False, overridden=True),
                exposure(2, "exp_custom", 2, self.clock.now, custom=True)]
        self.assert_published(context, *expected)

    def test_traffic_miss_wins_over_a_custom_assignment(self):
        # Traffic is checked before the custom assignment (scenario 416's
        # exp_sb_custom_traffic_miss): the miss is recorded, custom=false.
        context = self.create_context([switchback(
            arm_count=3, trafficSplit=[1.0, 0.0])],
            custom_assignments={"exp_sb": 2})
        self.assertEqual(0, context.get_treatment("exp_sb"))
        self.assert_published(context, exposure(1, "exp_sb", 0, ANCHOR,
                                                eligible=False))

    def test_full_on_refresh_re_resolves_the_slot(self):
        context = self.create_context([switchback(arm_count=3)])
        self.clock.now = ANCHOR + 5
        self.assertEqual(EXPECTED_3_ARMS[0], context.get_treatment("exp_sb"))
        self.refresh_to(context, switchback(arm_count=3, fullOnVariant=2))
        self.assertEqual(2, context.get_treatment("exp_sb"))
        self.assert_published(
            context, exposure(1, "exp_sb", EXPECTED_3_ARMS[0], ANCHOR + 5),
            exposure(1, "exp_sb", 2, ANCHOR + 5, full_on=True))

    def test_custom_assignment_change_re_resolves_the_slot(self):
        context = self.create_context([switchback(arm_count=3)])
        self.clock.now = ANCHOR + 5
        self.assertEqual(EXPECTED_3_ARMS[0], context.get_treatment("exp_sb"))
        context.set_custom_assignment("exp_sb", 2)
        self.assertEqual(2, context.get_treatment("exp_sb"))
        self.assertEqual(2, context.get_treatment("exp_sb"))
        self.assertEqual(2, context.get_pending_count())

    def test_traffic_eligibility_is_cluster_sticky(self):
        eligible_count = 0
        ineligible_count = 0
        for u in range(24):
            self.client.published.clear()
            self.clock.now = ANCHOR
            context = self.create_context(
                [switchback(1, "exp_sb", trafficSplit=[0.5, 0.5]),
                 unit_twin(2, "exp_unit", trafficSplit=[0.5, 0.5])],
                units={UNIT_TYPE: f"store_{u}"})
            context.get_treatment("exp_unit")
            for i in range(4):
                self.clock.now = ANCHOR + i * HOUR
                context.get_treatment("exp_sb")
            exposures = self.publish_event(context).exposures
            self.assertEqual(5, len(exposures))
            twin_eligible = exposures[0].eligible
            for e in exposures[1:]:
                self.assertEqual("exp_sb", e.name)
                self.assertEqual(twin_eligible, e.eligible)
                if not twin_eligible:
                    self.assertEqual(0, e.variant)
            if twin_eligible:
                eligible_count += 1
            else:
                ineligible_count += 1
        self.assertGreater(eligible_count, 0)
        self.assertGreater(ineligible_count, 0)

    def test_unit_experiments_are_unaffected(self):
        context = self.create_context([
            switchback(randomizationType="unit"),
            switchback(2, "exp_absent", randomizationType=None),
            switchback(3, "exp_other", randomizationType="Switchback")])
        variants = [context.get_treatment(name)
                    for name in ("exp_sb", "exp_absent", "exp_other")]
        for i in range(1, 6):
            self.clock.now = ANCHOR + i * HOUR
            self.assertEqual(variants, [
                context.get_treatment(name)
                for name in ("exp_sb", "exp_absent", "exp_other")])
        self.assertEqual(3, context.get_pending_count())

    def test_refresh_invalidates_on_grid_fields_only(self):
        context = self.create_context([switchback()])
        self.clock.now = ANCHOR + 10
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual(1, context.get_pending_count())

        self.refresh_to(context, switchback(
            switchbackBurnInDurationMs=600_000,
            switchbackBurnOutDurationMs=300_000,
            switchbackCarryoverDurationMs=900_000,
            switchbackEstimand="other"))
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual(1, context.get_pending_count())

        # Same period index 0 under both grids, so only the identity
        # comparison can invalidate.
        self.refresh_to(context, switchback(period_ms=2 * HOUR))
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual(2, context.get_pending_count())

        self.refresh_to(context, switchback(
            period_ms=2 * HOUR, switchbackDesignType="other_design"))
        context.get_treatment("exp_sb")
        self.assertEqual(3, context.get_pending_count())

        self.refresh_to(context, switchback(period_ms=2 * HOUR,
                                            randomizationType="unit"))
        context.get_treatment("exp_sb")
        self.assertEqual(4, context.get_pending_count())

        self.refresh_to(context, switchback(period_ms=2 * HOUR))
        context.get_treatment("exp_sb")
        self.assertEqual(5, context.get_pending_count())

        # The cluster map (types, paths and their order) and the allow-list
        # are identity.
        path_changed = clusters(UNIT_TYPE, "'store_key'")
        self.refresh_to(context, switchback(period_ms=2 * HOUR,
                                            switchbackClusters=path_changed))
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual(6, context.get_pending_count())

        link_added = clusters(UNIT_TYPE, "'store_key'", "device_id", "city")
        self.refresh_to(context, switchback(period_ms=2 * HOUR,
                                            switchbackClusters=link_added))
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual(7, context.get_pending_count())

        reordered = clusters("device_id", "city", UNIT_TYPE, "'store_key'")
        self.refresh_to(context, switchback(period_ms=2 * HOUR,
                                            switchbackClusters=reordered))
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual(8, context.get_pending_count())

        self.refresh_to(context, switchback(
            period_ms=2 * HOUR, switchbackClusters=reordered,
            switchbackClusterValues=[CLUSTER_KEY]))
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual(9, context.get_pending_count())

        # An unrelated unitType edit is not identity: switchbacks never
        # read it.
        self.refresh_to(context, switchback(
            period_ms=2 * HOUR, switchbackClusters=reordered,
            switchbackClusterValues=[CLUSTER_KEY], unitType="anything"))
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual(9, context.get_pending_count())

    def test_seed_and_split_refreshes_keep_the_cached_slot(self):
        context = self.create_context([switchback(arm_count=3)])
        self.clock.now = ANCHOR + 10
        self.assertEqual(EXPECTED_3_ARMS[0], context.get_treatment("exp_sb"))
        self.refresh_to(context, switchback(arm_count=3, seedHi=99,
                                            split=[0.2, 0.3, 0.5]))
        self.assertEqual(EXPECTED_3_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual(1, context.get_pending_count())
        # The next period uses the new seed.
        self.clock.now = ANCHOR + HOUR
        self.assertEqual(draw(CLUSTER_KEY, 1, 3, (99 << 32) |
                              (SEED_LO & 0xffffffff)),
                         context.get_treatment("exp_sb"))

    def test_refresh_setting_start_at_starts_the_grid(self):
        context = self.create_context([switchback(switchbackStartAt=None)])
        self.clock.now = ANCHOR + 10
        self.assertEqual(0, context.get_treatment("exp_sb"))
        self.refresh_to(context, switchback())
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual(1, context.get_pending_count())

    def test_holdout_suppression_and_exposure_span_periods(self):
        # Holdouts never apply to a switchback: a holdout that would hold
        # the unit out neither suppresses it nor records its own exposure.
        context = self.create_context(
            [switchback(holdoutIds=[11])], holdouts=[sb_holdout([0.1, 0.9])])
        for i in range(3):
            self.clock.now = ANCHOR + i * HOUR
            self.assertEqual(EXPECTED_2_ARMS[i],
                             context.get_treatment("exp_sb"))
            self.assertEqual(EXPECTED_2_ARMS[i],
                             context.get_variable_value("sb.arm", -1))
        self.assert_published(context, *[
            exposure(1, "exp_sb", EXPECTED_2_ARMS[i], ANCHOR + i * HOUR)
            for i in range(3)])

    def test_holdout_is_never_resolved_for_a_switchback(self):
        context = self.create_context(
            [switchback(holdoutIds=[11]),
             unit_twin(2, "exp_unit", holdoutIds=[11])],
            holdouts=[sb_holdout([0.1, 0.9])])
        context.get_treatment("exp_sb")
        self.assertIsNone(context.get_experiment("exp_sb").holdouts)
        self.assertEqual({}, context._holdout_assignments)
        # The unit experiment sharing the holdout is still held out by it.
        self.assertEqual(0, context.get_treatment("exp_unit"))
        self.assert_published(
            context, exposure(1, "exp_sb", EXPECTED_2_ARMS[0], ANCHOR),
            exposure(11, "holdout_a", 0, ANCHOR))

    def test_assignment_rule_overrides_the_schedule(self):
        for u in range(10):
            self.client.published.clear()
            self.clock.now = ANCHOR - 1
            context = self.create_context(
                [switchback(assignmentRules=ASSIGN_VARIANT_1)],
                units={UNIT_TYPE: f"user-{u}"})
            self.assertEqual(1, context.get_treatment("exp_sb"))
            self.assertEqual(1, context.get_variable_value("sb.arm", -1))
            for i in range(4):
                self.clock.now = ANCHOR + i * HOUR
                self.assertEqual(1, context.get_treatment("exp_sb"))
            self.assert_published(
                context, rule_exposure("exp_sb", 1, ANCHOR - 1),
                *[rule_exposure("exp_sb", 1, ANCHOR + i * HOUR)
                  for i in range(4)])

    def test_unservable_only_replaces_the_draw(self):
        context = self.create_context([
            switchback(1, "sb_full_on", switchbackStartAt=None,
                       fullOnVariant=1),
            switchback(2, "sb_rules", switchbackPeriodMs=0,
                       assignmentRules=ASSIGN_VARIANT_1),
            switchback(3, "sb_unaligned_rules", switchbackStartAt=ANCHOR + 1,
                       assignmentRules=ASSIGN_VARIANT_1)],
            units={UNIT_TYPE: "15"})
        self.assertEqual(1, context.get_treatment("sb_full_on"))
        self.assertEqual(1, context.get_treatment("sb_rules"))
        self.assertEqual(1, context.get_treatment("sb_unaligned_rules"))
        self.assert_published(
            context, exposure(1, "sb_full_on", 1, ANCHOR, full_on=True),
            rule_exposure("sb_rules", 1, ANCHOR, id=2),
            rule_exposure("sb_unaligned_rules", 1, ANCHOR, id=3))

    def test_assignment_rules_do_not_apply_to_an_ineligible_cluster(self):
        context = self.create_context([switchback(
            assignmentRules=ASSIGN_VARIANT_1,
            switchbackClusterValues=["other-store"])])
        self.assertEqual(0, context.get_treatment("exp_sb"))
        self.assertEqual(0, context.get_pending_count())

    def test_split_rule_randomizes_over_the_serving_unit(self):
        rules = json.dumps({"rules": [{"type": "split", "environments": [],
                                       "percentages": "50/50"}]})
        ones = 0
        for u in range(32):
            self.client.published.clear()
            uid = f"store-{u}"
            expected = VariantAssigner(bytearray(hash_unit(uid).encode())) \
                .assign([0.5, 0.5], SEED_HI, SEED_LO)
            context = self.create_context(
                [switchback(unitType="user_id", assignmentRules=rules)],
                units={UNIT_TYPE: uid, "user_id": "fixed-user"})
            self.assertEqual(expected, context.get_treatment("exp_sb"), uid)
            self.assert_published(context,
                                  rule_exposure("exp_sb", expected, ANCHOR))
            ones += expected
        self.assertTrue(0 < ones < 32)

    def test_audience_strict_mismatch_is_recorded_as_control(self):
        context = self.create_context([switchback(
            audience=STRICT_GOLD_AUDIENCE, audienceStrict=True)])
        self.clock.now = ANCHOR + HOUR
        self.assertEqual(0, context.get_treatment("exp_sb"))
        self.assert_published(context, strict_mismatch_exposure(ANCHOR + HOUR))

    def test_audience_strict_mismatch_exposure_serializes_exactly(self):
        context = self.create_context([switchback(
            audience=STRICT_GOLD_AUDIENCE, audienceStrict=True)])
        self.assertEqual(1, EXPECTED_2_ARMS[1])
        self.clock.now = ANCHOR + HOUR + 5
        context.get_treatment("exp_sb")
        self.clock.now = ANCHOR + HOUR + 9
        event = self.publish_event(context)
        self.assertEqual(
            '{"attributes": [{"name": "store_key", "setAt": %d, '
            '"value": "store-42"}], '
            '"exposures": [{"assigned": false, "audienceMismatch": true, '
            '"custom": false, "eligible": true, "exposedAt": %d, '
            '"fullOn": false, "id": 1, "name": "exp_sb", '
            '"overridden": false, "ruleOverride": false, '
            '"unit": "store_id", "variant": 0}], '
            '"hashed": true, "historic": false, "publishedAt": %d, '
            '"units": [{"type": "store_id", "uid": "%s"}]}'
            % (ANCHOR, ANCHOR + HOUR + 5, ANCHOR + HOUR + 9, UID_HASH),
            self.serialized(event))

    def test_audience_strict_mismatch_before_the_anchor_is_recorded(self):
        self.clock.now = ANCHOR - 1
        context = self.create_context([switchback(
            audience=STRICT_GOLD_AUDIENCE, audienceStrict=True)])
        self.assertEqual(0, context.get_treatment("exp_sb"))
        self.assert_published(context, strict_mismatch_exposure(ANCHOR - 1))

    def test_strict_mismatch_on_unservable_schedule_is_recorded(self):
        self.clock.now = ANCHOR + HOUR + 3
        context = self.create_context([switchback(
            audience=STRICT_GOLD_AUDIENCE, audienceStrict=True,
            switchbackStartAt=None)])
        self.assertEqual(0, context.get_treatment("exp_sb"))
        self.assert_published(context,
                              strict_mismatch_exposure(ANCHOR + HOUR + 3))

    def test_strict_mismatch_on_legacy_path_records_nothing(self):
        for cluster_map in (None, clusters(UNIT_TYPE, "'geo")):
            self.clock.now = ANCHOR + HOUR + 3
            context = self.create_context([switchback(
                audience=STRICT_GOLD_AUDIENCE, audienceStrict=True,
                switchbackClusters=cluster_map)])
            self.assertEqual(0, context.get_treatment("exp_sb"), cluster_map)
            self.assertEqual(0, context.get_pending_count(), cluster_map)

    def test_strict_mismatch_gives_way_on_a_shared_key(self):
        unit = unit_twin(2, "exp_unit", fullOnVariant=1, variants=[
            {"name": "A", "config": json.dumps({"sb.arm": 10})},
            {"name": "B", "config": json.dumps({"sb.arm": 11})}])
        self.clock.now = ANCHOR + HOUR + 3
        context = self.create_context([switchback(
            audience=STRICT_GOLD_AUDIENCE, audienceStrict=True), unit])
        self.assertEqual({"sb.arm": ["exp_sb", "exp_unit"]},
                         context.get_variable_keys_all())
        self.assertEqual(11, context.peek_variable_value("sb.arm", -1))
        self.assertEqual(0, context.get_pending_count())
        self.assertEqual(11, context.get_variable_value("sb.arm", -1))
        # Only the key's winner is exposed (0.4.0 shared-key rule): the
        # strict mismatch loses and records nothing.
        self.assert_published(
            context,
            exposure(2, "exp_unit", 1, ANCHOR + HOUR + 3, full_on=True))

    def test_strict_mismatch_alone_on_a_key_returns_default(self):
        self.clock.now = ANCHOR + HOUR + 3
        context = self.create_context([switchback(
            audience=STRICT_GOLD_AUDIENCE, audienceStrict=True)])
        self.assertEqual(-1, context.peek_variable_value("sb.arm", -1))
        self.assertEqual(-1, context.get_variable_value("sb.arm", -1))
        # Nothing wins the key, so nothing is exposed (0.4.0 rule).
        self.assertEqual(0, context.get_pending_count())

    def test_traffic_miss_on_eligible_cluster_is_recorded(self):
        context = self.create_context([
            switchback(1, "exp_miss", trafficSplit=[1.0, 0.0]),
            switchback(2, "exp_cluster_ineligible", trafficSplit=[1.0, 0.0],
                       switchbackClusterValues=["other-store"])])
        self.clock.now = ANCHOR + 2 * HOUR + 3
        self.assertEqual(0, context.get_treatment("exp_miss"))
        self.assertEqual(0, context.get_treatment("exp_cluster_ineligible"))
        self.assert_published(context, exposure(
            1, "exp_miss", 0, ANCHOR + 2 * HOUR + 3, eligible=False))

    def test_custom_field_values_and_unit_lookups_work(self):
        context = self.create_context([switchback()])
        self.assertEqual(UID, context.get_unit(UNIT_TYPE))
        self.assertEqual([], context.get_custom_field_keys())
        self.assertIsNone(context.get_custom_field_value("exp_sb", "missing"))

    def test_per_period_cache_is_bounded(self):
        context = self.create_context([switchback()])
        for i in range(50):
            self.clock.now = ANCHOR + i * HOUR
            context.get_treatment("exp_sb")
        self.assertEqual({("exp_sb", 48), ("exp_sb", 49)},
                         set(context.assignment_cache))
        self.assertEqual(50, context.get_pending_count())

    def test_unit_type_is_not_used_for_switchback_assignment(self):
        context = self.create_context([switchback(unitType="user_id")],
                                      units={UNIT_TYPE: UID, "user_id": "u1"})
        for i in range(3):
            self.clock.now = ANCHOR + i * HOUR
            self.assertEqual(EXPECTED_2_ARMS[i],
                             context.get_treatment("exp_sb"))
        self.assertEqual([UNIT_TYPE] * 3,
                         [e[2] for e in self.published_exposures(context)])

    def test_publish_payload_has_no_new_fields(self):
        context = self.create_context([switchback()])
        self.clock.now = ANCHOR + 5
        context.get_treatment("exp_sb")
        self.clock.now = ANCHOR + HOUR + 7
        context.get_treatment("exp_sb")
        self.clock.now = ANCHOR + HOUR + 9
        event = self.publish_event(context)

        def exposure_json(variant, exposed_at):
            return ('{"assigned": true, "audienceMismatch": false, '
                    '"custom": false, "eligible": true, "exposedAt": %d, '
                    '"fullOn": false, "id": 1, "name": "exp_sb", '
                    '"overridden": false, "ruleOverride": false, '
                    '"unit": "store_id", "variant": %d}'
                    % (exposed_at, variant))

        # The cluster attribute is published timestamped, as before: the
        # Collector re-resolves the cluster at exposedAt from it.
        self.assertEqual(
            '{"attributes": [{"name": "store_key", "setAt": %d, '
            '"value": "store-42"}], "exposures": [%s, %s], '
            '"hashed": true, "historic": false, "publishedAt": %d, '
            '"units": [{"type": "store_id", "uid": "%s"}]}'
            % (ANCHOR, exposure_json(EXPECTED_2_ARMS[0], ANCHOR + 5),
               exposure_json(EXPECTED_2_ARMS[1], ANCHOR + HOUR + 7),
               ANCHOR + HOUR + 9, UID_HASH),
            self.serialized(event))
        self.assertNotEqual(EXPECTED_2_ARMS[0], EXPECTED_2_ARMS[1])

    def test_periods_published_across_flushes_stay_one_per_period(self):
        context = self.create_context([switchback()])
        self.clock.now = ANCHOR
        context.get_treatment("exp_sb")
        context.publish()
        self.clock.now = ANCHOR + 1
        context.get_treatment("exp_sb")
        self.assertEqual(0, context.get_pending_count())
        self.clock.now = ANCHOR + HOUR
        context.get_treatment("exp_sb")
        context.publish()
        self.assertEqual(
            [EXPECTED_2_ARMS[0], EXPECTED_2_ARMS[1]],
            [e.variant for event in self.client.published
             for e in event.exposures])

    def test_treatment_exposure_is_stamped_with_the_resolution_instant(self):
        # The clock crosses into period 1 between resolution (the first
        # read) and any later read; the exposure keeps the instant that
        # selected period 0.
        context = self.create_context([switchback()])
        self.clock.now = ANCHOR + HOUR
        self.clock.next_read = ANCHOR + HOUR - 1
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assert_published(context, exposure(
            1, "exp_sb", EXPECTED_2_ARMS[0], ANCHOR + HOUR - 1))

    def test_variable_exposure_is_stamped_with_the_resolution_instant(self):
        # Holdouts never fire through a switchback.
        context = self.create_context([switchback(holdoutIds=[11])],
                                      holdouts=[sb_holdout([0.0, 1.0])])
        self.clock.now = ANCHOR + HOUR
        self.clock.next_read = ANCHOR + HOUR - 1
        self.assertEqual(EXPECTED_2_ARMS[0],
                         context.get_variable_value("sb.arm", -1))
        self.assert_published(context, exposure(
            1, "exp_sb", EXPECTED_2_ARMS[0], ANCHOR + HOUR - 1))

    def test_exposure_after_peek_uses_the_exposing_calls_instant(self):
        context = self.create_context([switchback()])
        self.clock.now = ANCHOR + 10
        self.assertEqual(EXPECTED_2_ARMS[0], context.peek_treatment("exp_sb"))
        self.clock.now = ANCHOR + 20 * 60_000
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assert_published(context, exposure(
            1, "exp_sb", EXPECTED_2_ARMS[0], ANCHOR + 20 * 60_000))

    def test_unit_exposure_timing_is_unchanged(self):
        # Unit experiments keep their single clock reading, at enqueue time,
        # also in a payload with switchbacks.
        context = self.create_context([switchback(randomizationType="unit"),
                                       switchback(2, "exp_other")])
        reads = []
        millis = self.clock.millis
        self.clock.millis = lambda: reads.append(1) or millis()
        self.clock.now = ANCHOR + HOUR
        variant = context.get_treatment("exp_sb")
        self.assertEqual(1, len(reads))
        self.clock.millis = millis
        self.assert_published(context, exposure(1, "exp_sb", variant,
                                                ANCHOR + HOUR))

    def test_historic_exposed_at_selects_the_period(self):
        context = self.create_context([switchback()])
        self.clock.now = ANCHOR + 5 * HOUR
        self.assertEqual(EXPECTED_2_ARMS[1], context.get_treatment(
            "exp_sb", exposed_at=ANCHOR + HOUR + 1))
        self.assertEqual(EXPECTED_2_ARMS[5], context.get_treatment("exp_sb"))
        self.assert_published(
            context, exposure(1, "exp_sb", EXPECTED_2_ARMS[1],
                              ANCHOR + HOUR + 1),
            exposure(1, "exp_sb", EXPECTED_2_ARMS[5], ANCHOR + 5 * HOUR))

    def test_grid_refresh_to_a_lower_index_exposes_once(self):
        context = self.create_context([switchback()])
        self.clock.now = ANCHOR + 99 * HOUR
        context.get_treatment("exp_sb")
        self.clock.now = ANCHOR + 100 * HOUR
        context.get_treatment("exp_sb")
        self.assertEqual(2, context.get_pending_count())
        self.refresh_to(context, switchback(
            switchbackStartAt=ANCHOR + 100 * HOUR))
        for _ in range(3):
            self.assertEqual(EXPECTED_2_ARMS[0],
                             context.get_treatment("exp_sb"))
        self.assertEqual(3, context.get_pending_count())

    def test_period_length_refresh_to_a_lower_index_exposes_once(self):
        context = self.create_context([switchback()])
        self.clock.now = ANCHOR + 100 * HOUR
        context.get_treatment("exp_sb")
        self.clock.now = ANCHOR + 101 * HOUR
        context.get_treatment("exp_sb")
        self.refresh_to(context, switchback(period_ms=200 * HOUR))
        context.get_treatment("exp_sb")
        context.get_treatment("exp_sb")
        self.assertEqual(3, context.get_pending_count())

    def test_clock_rewind_reexposes_an_evicted_period_at_most_once(self):
        context = self.create_context([switchback()])
        for i in range(3):
            self.clock.now = ANCHOR + i * HOUR
            context.get_treatment("exp_sb")
        self.assertEqual(3, context.get_pending_count())

        self.clock.now = ANCHOR
        for _ in range(3):
            self.assertEqual(EXPECTED_2_ARMS[0],
                             context.get_treatment("exp_sb"))
        self.assertEqual(4, context.get_pending_count())

        # Retained {0, 2}: period 2 is still deduplicated, 1 was evicted.
        self.clock.now = ANCHOR + 2 * HOUR
        context.get_treatment("exp_sb")
        self.assertEqual(4, context.get_pending_count())
        self.clock.now = ANCHOR + HOUR
        for _ in range(3):
            self.assertEqual(EXPECTED_2_ARMS[1],
                             context.get_treatment("exp_sb"))
        self.assertEqual(5, context.get_pending_count())

        exposures = self.published_exposures(context)
        self.assertEqual(exposure(1, "exp_sb", EXPECTED_2_ARMS[0], ANCHOR),
                         exposures[3])
        self.assertEqual(exposure(1, "exp_sb", EXPECTED_2_ARMS[1],
                                  ANCHOR + HOUR), exposures[4])

    def test_override_is_reresolved_when_the_grid_changes(self):
        holdouts = [sb_holdout([0.0, 1.0])]
        context = self.create_context(
            [switchback(arm_count=3, holdoutIds=[11])], holdouts=holdouts)
        context.set_override("exp_sb", 2)
        self.clock.now = ANCHOR + 10
        self.assertEqual(2, context.get_treatment("exp_sb"))
        self.assertEqual(2, context.get_variable_value("sb.arm", -1))
        self.assertEqual(1, context.get_pending_count())

        # Same index 0 under the new period length; variant 2 now carries a
        # different value.
        regridded = switchback(arm_count=3, period_ms=2 * HOUR,
                               holdoutIds=[11])
        regridded["variants"][2]["config"] = json.dumps({"sb.arm": 22})
        self.refresh_to(context, regridded, holdouts=holdouts)
        self.assertEqual(2, context.get_treatment("exp_sb"))
        self.assertEqual(22, context.get_variable_value("sb.arm", -1))
        self.assertEqual(2, context.get_pending_count())
        self.assert_published(context, *[
            exposure(1, "exp_sb", 2, ANCHOR + 10, assigned=False,
                     overridden=True)] * 2)

    def test_switchback_to_unit_to_identical_switchback_reresolves(self):
        context = self.create_context([switchback()])
        self.clock.now = ANCHOR + 10
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual(1, context.get_pending_count())
        self.refresh_to(context, switchback(randomizationType="unit"))
        context.get_treatment("exp_sb")
        self.assertEqual(2, context.get_pending_count())
        self.refresh_to(context, switchback())
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual(3, context.get_pending_count())

    def test_removed_and_restored_switchback_reresolves(self):
        context = self.create_context([switchback()])
        self.clock.now = ANCHOR + 10
        context.get_treatment("exp_sb")
        self.refresh_to(context)
        self.assertEqual(0, context.get_treatment("exp_sb"))
        self.assertEqual(2, context.get_pending_count())
        self.refresh_to(context, switchback())
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual(3, context.get_pending_count())

    def test_pre_anchor_slot_is_dropped_when_the_grid_changes(self):
        grid_a = switchback(switchbackStartAt=ANCHOR + 10 * HOUR)
        context = self.create_context([grid_a])
        self.clock.now = ANCHOR + 10
        self.assertEqual(0, context.get_treatment("exp_sb"))
        self.assertEqual(0, context.get_pending_count())
        self.refresh_to(context, switchback())
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual(1, context.get_pending_count())
        self.refresh_to(context, grid_a)
        self.assertEqual(0, context.get_treatment("exp_sb"))
        self.assertEqual(1, context.get_pending_count())
        self.assertEqual(0, context.get_variable_value("sb.arm", -1))
        self.assertEqual(1, context.get_pending_count())

    def test_transitions_without_an_intervening_lookup_still_reresolve(self):
        context = self.create_context([switchback()])
        self.clock.now = ANCHOR + 10
        context.get_treatment("exp_sb")
        self.assertEqual(1, context.get_pending_count())

        self.refresh_to(context, switchback(randomizationType="unit"))
        self.refresh_to(context, switchback())
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual(2, context.get_pending_count())

        self.refresh_to(context)
        self.refresh_to(context, switchback())
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual(3, context.get_pending_count())

        self.refresh_to(context, switchback(switchbackDesignType="other"))
        self.refresh_to(context, switchback())
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual(4, context.get_pending_count())

        self.refresh_to(context, switchback())
        context.get_treatment("exp_sb")
        self.assertEqual(4, context.get_pending_count())

    def test_failed_refresh_then_restored_switchback_reresolves(self):
        context = self.create_context([switchback()])
        self.clock.now = ANCHOR + 10
        context.get_treatment("exp_sb")
        context.publish()
        context.set_data_failed(RuntimeError("down"))
        self.refresh_to(context, switchback())
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual(1, context.get_pending_count())

    def test_stale_rule_transition_evaluates_the_rules_twice(self):
        matcher = CountingAudienceMatcher()
        context = self.create_context([switchback(
            randomizationType="unit", assignmentRules=ASSIGN_VARIANT_1_TO_US)],
            audience_matcher=matcher)
        context.peek_treatment("exp_sb")
        self.assertEqual(1, matcher.rule_evaluations)
        context.set_attribute("country", "US")
        matcher.rule_evaluations = 0
        self.assertEqual(1, context.peek_treatment("exp_sb"))
        self.assertEqual(2, matcher.rule_evaluations)
        self.assertEqual(1, context.peek_treatment("exp_sb"))
        self.assertEqual(2, matcher.rule_evaluations)

    def test_legacy_switchback_unit_type_change_is_identity(self):
        # A legacy (missing or unreadable cluster map) switchback serves
        # under its declared unitType, so a unitType change is identity.
        context = self.create_context([switchback(switchbackClusters=None)],
                                      units={UNIT_TYPE: UID, "user_id": "u1"})
        self.clock.now = ANCHOR + 10
        self.assertEqual(0, context.get_treatment("exp_sb"))
        self.assertEqual(0, context.get_variable_value("sb.arm", -1))
        self.assertEqual(UNIT_TYPE, self.resolution(context).unit_type)

        self.refresh_to(context, switchback(switchbackClusters=None,
                                            unitType="other"))
        self.assertEqual(0, context.get_treatment("exp_sb"))
        self.assertEqual(-1, context.get_variable_value("sb.arm", -1))

        self.refresh_to(context, switchback(switchbackClusters=None,
                                            unitType="user_id"))
        self.assertEqual(0, context.get_treatment("exp_sb"))
        self.assertEqual(0, context.get_variable_value("sb.arm", -1))
        resolution = self.resolution(context)
        self.assertEqual("user_id", resolution.unit_type)
        self.assertFalse(resolution.eligible)
        self.assertTrue(resolution.switchback_silent)
        self.assertEqual(0, context.get_pending_count())

    def test_rules_are_not_reevaluated_for_an_ineligible_or_absent_slot(self):
        matcher = CountingAudienceMatcher()
        absent_map = clusters("device_id", CLUSTER_PATH)
        context = self.create_context([
            switchback(1, "exp_ineligible", assignmentRules=ASSIGN_VARIANT_1,
                       switchbackClusterValues=["other-store"]),
            switchback(2, "exp_absent", assignmentRules=ASSIGN_VARIANT_1,
                       switchbackClusters=absent_map)],
            audience_matcher=matcher)
        self.clock.now = ANCHOR + 10
        self.assertEqual(0, context.get_treatment("exp_ineligible"))
        self.assertEqual(0, context.get_treatment("exp_absent"))
        self.assertEqual(0, matcher.rule_evaluations)

        context.set_attribute("x", 1)
        changed = json.dumps({"rules": [{"type": "assign", "environments": [],
                                         "variant": 1, "name": "changed"}]})
        self.refresh_to(
            context,
            switchback(1, "exp_ineligible", assignmentRules=changed,
                       switchbackClusterValues=["other-store"]),
            switchback(2, "exp_absent", assignmentRules=changed,
                       switchbackClusters=absent_map))
        self.assertEqual(0, context.get_treatment("exp_ineligible"))
        self.assertEqual(0, context.get_treatment("exp_absent"))
        self.assertEqual(0, matcher.rule_evaluations)
        self.assertEqual(0, context.get_pending_count())

    def test_in_period_rule_refresh_keeps_the_variant_and_exposes_once(self):
        context = self.create_context([switchback(
            assignmentRules=ASSIGN_VARIANT_1)])
        self.clock.now = ANCHOR + 5
        self.assertEqual(1, context.get_treatment("exp_sb"))
        context.set_attribute("tier", "x")
        self.refresh_to(context, switchback(assignmentRules=json.dumps(
            {"rules": [{"type": "assign", "environments": [], "variant": 1,
                        "conditions": {"and": [{"eq": [
                            {"var": "tier"}, {"value": "x"}]}]}}]})))
        self.clock.now = ANCHOR + 6
        self.assertEqual(1, context.get_treatment("exp_sb"))
        self.assert_published(context, rule_exposure("exp_sb", 1, ANCHOR + 5))

    def test_pre_anchor_traffic_miss_is_silent(self):
        # The cluster attribute is set before the call, so the cluster
        # itself is eligible.
        self.clock.now = ANCHOR - 1
        context = self.create_context([switchback(trafficSplit=[1.0, 0.0])])
        self.assertEqual(0, context.get_treatment("exp_sb"))
        self.assertEqual(0, context.get_pending_count())
        self.clock.now = ANCHOR
        self.assertEqual(0, context.get_treatment("exp_sb"))
        self.assert_published(context, exposure(1, "exp_sb", 0, ANCHOR,
                                                eligible=False))

    def test_legacy_override_uses_the_declared_unit_type(self):
        context = self.create_context([
            switchback(1, "exp_missing_map", unitType="user_id",
                       switchbackClusters=None),
            switchback(2, "exp_unreadable_map", unitType="user_id",
                       switchbackClusters=clusters(UNIT_TYPE,
                                                   "'unterminated"))])
        context.set_override("exp_missing_map", 1)
        context.set_override("exp_unreadable_map", 1)
        self.clock.now = ANCHOR + 5
        self.assertEqual(1, context.get_treatment("exp_missing_map"))
        self.assertEqual(1, context.get_treatment("exp_unreadable_map"))
        self.assert_published(
            context,
            exposure(1, "exp_missing_map", 1, ANCHOR + 5, unit="user_id",
                     assigned=False, overridden=True),
            exposure(2, "exp_unreadable_map", 1, ANCHOR + 5, unit="user_id",
                     assigned=False, overridden=True))

    def test_override_without_a_serving_unit_uses_the_first_linked_type(self):
        context = self.create_context([switchback(
            unitType="user_id",
            switchbackClusters=clusters("device_id", "x", UNIT_TYPE, "y"))],
            units={}, overrides={"exp_sb": 1})
        self.clock.now = ANCHOR + 5
        self.assertEqual(1, context.get_treatment("exp_sb"))
        self.assert_published(context, exposure(
            1, "exp_sb", 1, ANCHOR + 5, unit="device_id", assigned=False,
            overridden=True))

    def test_rule_won_and_traffic_miss_exposures_serialize_exactly(self):
        context = self.create_context([
            switchback(1, "exp_rule", assignmentRules=ASSIGN_VARIANT_1),
            switchback(2, "exp_miss", trafficSplit=[1.0, 0.0])])
        self.clock.now = ANCHOR + 5
        context.get_treatment("exp_rule")
        context.get_treatment("exp_miss")
        self.clock.now = ANCHOR + 9
        event = self.publish_event(context)
        self.assertEqual(
            '{"attributes": [{"name": "store_key", "setAt": %d, '
            '"value": "store-42"}], "exposures": ['
            '{"assigned": false, "audienceMismatch": false, "custom": false, '
            '"eligible": true, "exposedAt": %d, "fullOn": false, "id": 1, '
            '"name": "exp_rule", "overridden": false, "ruleOverride": true, '
            '"unit": "store_id", "variant": 1}, '
            '{"assigned": true, "audienceMismatch": false, "custom": false, '
            '"eligible": false, "exposedAt": %d, "fullOn": false, "id": 2, '
            '"name": "exp_miss", "overridden": false, "ruleOverride": false, '
            '"unit": "store_id", "variant": 0}], '
            '"hashed": true, "historic": false, "publishedAt": %d, '
            '"units": [{"type": "store_id", "uid": "%s"}]}'
            % (ANCHOR, ANCHOR + 5, ANCHOR + 5, ANCHOR + 9, UID_HASH),
            self.serialized(event))

    def test_queue_exposure_hook_sees_the_resolution_instant(self):
        context = self.create_context([switchback()])
        hooked = []
        original = context.queue_exposure

        def queue_exposure(assignment):
            hooked.append((assignment.name, assignment.exposedAt))
            return original(assignment)

        context.queue_exposure = queue_exposure
        self.clock.now = ANCHOR + HOUR
        self.clock.next_read = ANCHOR + HOUR - 1
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual([("exp_sb", ANCHOR + HOUR - 1)], hooked)
        self.assert_published(context, exposure(
            1, "exp_sb", EXPECTED_2_ARMS[0], ANCHOR + HOUR - 1))

    def test_unit_reads_call_a_one_argument_expose_override(self):
        # Context._expose(assignment) keeps its one-argument call for unit
        # experiments, also in a payload with switchbacks.
        context = self.create_context([switchback(),
                                       unit_twin(2, "exp_unit")])
        seen = []
        original = context._expose

        def expose(assignment):
            seen.append(assignment.name)
            return original(assignment)

        context._expose = expose
        context.get_treatment("exp_unit")
        context.get_treatment("exp_sb")
        self.assertEqual(["exp_unit"], seen)
        self.assertEqual(2, context.get_pending_count())

    def test_unchanged_revalidation_is_recorded_on_the_slot(self):
        # After set_attribute, one revalidation keeps the slot and records
        # the attribute sequence, so later reads do not evaluate again.
        matcher = CountingAudienceMatcher()
        context = self.create_context([switchback(
            assignmentRules=ASSIGN_VARIANT_1_TO_US)], audience_matcher=matcher)
        self.clock.now = ANCHOR + 5
        slot = context.get_assignment("exp_sb")
        self.assertEqual(1, matcher.rule_evaluations)
        context.set_attribute("country", "PT")
        for _ in range(5):
            self.assertEqual(EXPECTED_2_ARMS[0],
                             context.peek_treatment("exp_sb"))
        self.assertEqual(2, matcher.rule_evaluations)
        self.assertIs(slot, context.get_assignment("exp_sb"))

    def test_rule_won_slot_ignores_its_audience_on_revalidation(self):
        # A rule-won slot never consulted the audience (Java audienceMatches
        # returns early), so an attribute change keeps it and its exposure.
        context = self.create_context([switchback(
            assignmentRules=ASSIGN_VARIANT_1, audience=STRICT_GOLD_AUDIENCE,
            audienceStrict=True)])
        self.clock.now = ANCHOR + 5
        self.assertEqual(1, context.get_treatment("exp_sb"))
        slot = context.get_assignment("exp_sb")
        slot.audience_mismatch = True
        context.set_attribute("tier", "gold")
        self.assertEqual(1, context.get_treatment("exp_sb"))
        self.assertIs(slot, context.get_assignment("exp_sb"))
        self.assert_published(context, rule_exposure("exp_sb", 1, ANCHOR + 5))

    def test_pre_anchor_slot_refreshed_to_full_on_unit(self):
        # The pre-anchor slot uses the bare experiment name, which the unit
        # path also caches under: the stale slot is dropped first.
        context = self.create_context([switchback(
            switchbackStartAt=ANCHOR + HOUR)])
        self.clock.now = ANCHOR + 5
        self.assertEqual(0, context.get_treatment("exp_sb"))
        self.assertEqual(0, context.get_pending_count())
        self.refresh_to(context, switchback(randomizationType="unit",
                                            fullOnVariant=1))
        self.assertEqual(1, context.get_treatment("exp_sb"))
        self.assert_published(context, exposure(1, "exp_sb", 1, ANCHOR + 5,
                                                full_on=True))
        self.assertEqual(frozenset(), context._switchback_names)

    def test_pre_anchor_slot_refreshed_to_identical_unit(self):
        # The bare-name pre-anchor slot is still cached when the refresh
        # makes the name a unit experiment; the first read drops it.
        context = self.create_context([switchback(
            switchbackStartAt=ANCHOR + HOUR)])
        self.clock.now = ANCHOR + 5
        self.assertEqual(0, context.peek_treatment("exp_sb"))
        # Same id, unit type, iteration, full-on and traffic, so the unit
        # path alone would take the silent slot as current.
        self.refresh_to(context, unit_twin(1, "exp_sb"))
        context.get_treatment("exp_sb")
        exposures = self.published_exposures(context)
        self.assertEqual(1, len(exposures))
        self.assertTrue(exposures[0][5] and exposures[0][6])

    def test_override_value_change_re_resolves_the_slot(self):
        context = self.create_context([switchback(arm_count=3)])
        self.clock.now = ANCHOR + 5
        context.set_override("exp_sb", 1)
        self.assertEqual(1, context.get_treatment("exp_sb"))
        context.set_override("exp_sb", 2)
        self.assertEqual(2, context.get_treatment("exp_sb"))
        self.assertEqual(2, context.get_pending_count())

    def test_exposing_a_silent_slot_on_a_closing_context_raises(self):
        context = self.create_context([switchback(
            switchbackClusterValues=["other-store"])])
        self.clock.now = ANCHOR + 5
        slot = context.get_assignment("exp_sb")
        self.assertTrue(slot.switchback_silent)
        context.closing.set(True)
        with self.assertRaises(RuntimeError):
            context._expose_at(slot, ANCHOR + 5)
        self.assertFalse(slot.exposed.value)

    def test_a_declining_queue_exposure_hook_is_offered_once_per_read(self):
        # As for unit experiments since 0.4.0: a hook that returns False
        # without queuing is called once per read and the read keeps its
        # variant; the next read offers the exposure again, at its own
        # reading.
        context = self.create_context([switchback()])
        hooked = []
        original = context.queue_exposure

        def queue_exposure(assignment):
            hooked.append(assignment.exposedAt)
            if len(hooked) == 1:
                return False
            return original(assignment)

        context.queue_exposure = queue_exposure
        self.clock.now = ANCHOR + 20
        self.clock.next_read = ANCHOR + 10
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual([ANCHOR + 10], hooked)
        self.assertEqual(0, context.get_pending_count())
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual([ANCHOR + 10, ANCHOR + 20], hooked)
        self.assert_published(context, exposure(
            1, "exp_sb", EXPECTED_2_ARMS[0], ANCHOR + 20))

    def test_closed_context_rejects_switchback_reads(self):
        context = self.create_context([switchback()])
        context.close()
        with self.assertRaises(RuntimeError):
            context.get_treatment("exp_sb")


class ExposureFlagParityTest(SwitchbackTestCase):
    """The SWITCHBACK.md "Exposure flags" table: the same branch on a unit
    experiment and on an eligible-cluster switchback publishes the same
    flags; only the unit and the variant can differ."""

    # assigned, eligible, overridden, fullOn, custom, audienceMismatch,
    # ruleOverride; then the variant at period 2 (3-arm draw 1).
    BRANCHES = {
        "override": ((False, True, True, False, False, False, False), 2),
        "override_over_strict": (
            (False, True, True, False, False, False, False), 2),
        "rule": ((False, True, False, False, False, False, True), 2),
        "rule_over_strict": (
            (False, True, False, False, False, False, True), 2),
        "strict": ((False, True, False, False, False, True, False), 0),
        "strict_over_full_on": (
            (False, True, False, False, False, True, False), 0),
        "strict_over_traffic_miss": (
            (False, True, False, False, False, True, False), 0),
        "non_strict": ((True, True, False, False, False, True, False),
                       EXPECTED_3_ARMS[2]),
        "full_on": ((True, True, False, True, False, False, False), 2),
        "traffic_miss": ((True, False, False, False, False, False, False), 0),
        "custom": ((True, True, False, False, True, False, False), 2),
        "draw": ((True, True, False, False, False, False, False),
                 EXPECTED_3_ARMS[2]),
    }

    @staticmethod
    def configure(branch, data):
        if branch in ("override_over_strict", "rule_over_strict", "strict",
                      "strict_over_full_on", "strict_over_traffic_miss"):
            data["audience"] = STRICT_GOLD_AUDIENCE
            data["audienceStrict"] = True
        if branch == "non_strict":
            data["audience"] = STRICT_GOLD_AUDIENCE
        if branch in ("strict_over_full_on", "full_on"):
            data["fullOnVariant"] = 2
        if branch in ("strict_over_traffic_miss", "traffic_miss"):
            data["trafficSplit"] = [1.0, 0.0]
        if branch in ("rule", "rule_over_strict"):
            data["assignmentRules"] = ASSIGN_VARIANT_2
        return data

    def expose_once(self, data, branch):
        self.client.published.clear()
        context = self.create_context([self.configure(branch, data)])
        if branch in ("override", "override_over_strict"):
            context.set_override("exp_parity", 2)
        elif branch == "custom":
            context.set_custom_assignment("exp_parity", 2)
        context.get_treatment("exp_parity")
        exposures = self.published_exposures(context)
        self.assertEqual(1, len(exposures), branch)
        return exposures[0]

    def test_exposure_flags_match_a_unit_experiment_for_every_branch(self):
        self.clock.now = ANCHOR + 2 * HOUR + 3
        self.assertEqual(1, EXPECTED_3_ARMS[2])
        for branch, (flags, variant) in self.BRANCHES.items():
            unit = self.expose_once(unit_twin(1, "exp_parity", 3), branch)
            sb = self.expose_once(switchback(1, "exp_parity", 3), branch)
            self.assertEqual(flags, unit[5:], "unit " + branch)
            self.assertEqual(flags, sb[5:], "switchback " + branch)
            self.assertEqual(variant, sb[3], "switchback variant " + branch)
            if branch not in ("draw", "non_strict"):
                self.assertEqual(variant, unit[3], "unit variant " + branch)
            self.assertEqual(unit[:3], sb[:3])
            self.assertEqual(unit[4], sb[4])


class SwitchbackConcurrencyTest(SwitchbackTestCase):

    class BarrierAudienceMatcher(AudienceMatcher):
        # Unlike Java, the read path only reports a slot stale; the audience
        # is re-checked on the write path, one reader at a time. Both
        # readers start together at `readers`, and the re-check is slowed
        # so the second one queues on the write lock behind the first.
        def __init__(self):
            super().__init__(DefaultAudienceDeserializer())
            self.evaluations = 0
            self.lock = threading.Lock()
            self.readers = threading.Barrier(2, timeout=10)

        def evaluate(self, audience, attributes):
            with self.lock:
                self.evaluations += 1
            time.sleep(0.05)
            return super().evaluate(audience, attributes)

    def test_concurrent_resolution_of_the_same_period_exposes_once(self):
        matcher = self.BarrierAudienceMatcher()
        context = self.create_context([switchback(audience=TRUE_AUDIENCE)],
                                      audience_matcher=matcher)
        self.clock.now = ANCHOR + HOUR + 10
        self.assertEqual(EXPECTED_2_ARMS[1], context.peek_treatment("exp_sb"))
        context.set_attribute("country", "PT")
        variants = [None, None]

        def read(i):
            matcher.readers.wait()
            variants[i] = context.get_treatment("exp_sb")

        workers = [threading.Thread(target=read, args=(i,), daemon=True)
                   for i in range(2)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(10)
            self.assertFalse(worker.is_alive())
        self.assertFalse(matcher.readers.broken)
        self.assertEqual([EXPECTED_2_ARMS[1]] * 2, variants)
        self.assertEqual(1, context.get_pending_count())
        self.assert_published(context, exposure(
            1, "exp_sb", EXPECTED_2_ARMS[1], ANCHOR + HOUR + 10))

    def test_concurrent_set_attribute_does_not_move_the_slot(self):
        context = self.create_context([switchback(
            switchbackClusters=clusters(UNIT_TYPE, "city"))])
        self.clock.now = ANCHOR + HOUR + 10
        context.set_attribute("city", "Lisboa")
        expected = draw("Lisboa", 1, 2)
        self.assertEqual(expected, context.peek_treatment("exp_sb"))
        stop = threading.Event()

        def write():
            while not stop.is_set():
                context.set_attribute("city", "Faro")

        writer = threading.Thread(target=write, daemon=True)
        writer.start()
        try:
            results = [context.get_treatment("exp_sb") for _ in range(200)]
        finally:
            stop.set()
            writer.join(10)
        self.assertEqual({expected}, set(results))
        self.assertEqual(1, context.get_pending_count())

    def test_concurrent_resolution_and_set_attribute(self):
        # The cluster attribute changes before both readers re-resolve the
        # slot and a writer keeps setting it meanwhile: the slot keeps the
        # key read at its first resolution (Lisboa, variant 1 in period 1;
        # Faro is 0 there, so a re-read key would show).
        self.assertEqual((1, 0), (draw("Lisboa", 1, 2), draw("Faro", 1, 2)))
        matcher = self.BarrierAudienceMatcher()
        context = self.create_context([switchback(
            audience=TRUE_AUDIENCE,
            switchbackClusters=clusters(UNIT_TYPE, "city"))],
            audience_matcher=matcher)
        self.clock.now = ANCHOR + HOUR + 10
        context.set_attribute("city", "Lisboa")
        self.assertEqual(1, context.peek_treatment("exp_sb"))
        context.set_attribute("country", "PT")
        context.set_attribute("city", "Faro")
        variants = [None, None]
        failures = []
        readers_done = threading.Event()

        def read(i):
            try:
                matcher.readers.wait()
                variants[i] = context.get_treatment("exp_sb")
            except Exception as e:  # pragma: no cover - reported below
                failures.append(e)

        def write():
            writes = 0
            while (not readers_done.is_set() or writes < 1000) and \
                    writes < 100_000:
                context.set_attribute("city", "Faro")
                writes += 1

        readers = [threading.Thread(target=read, args=(i,), daemon=True)
                   for i in range(2)]
        writer = threading.Thread(target=write, daemon=True)
        for worker in readers + [writer]:
            worker.start()
        for worker in readers:
            worker.join(10)
            self.assertFalse(worker.is_alive())
        readers_done.set()
        writer.join(10)
        self.assertFalse(writer.is_alive())
        self.assertEqual([], failures)
        self.assertFalse(matcher.readers.broken)
        self.assertEqual([1, 1], variants)
        self.assertEqual(1, context.get_pending_count())
        self.assert_published(context, exposure(
            1, "exp_sb", 1, ANCHOR + HOUR + 10, audience_mismatch=False))

    class RefreshingAudienceMatcher(AudienceMatcher):
        # Refreshes the context from inside audience evaluation, which runs
        # under the context lock.
        def __init__(self):
            super().__init__(DefaultAudienceDeserializer())
            self.context = None
            self.refresh_on_next_evaluation = False

        def evaluate(self, audience, attributes):
            if self.refresh_on_next_evaluation:
                self.refresh_on_next_evaluation = False
                self.context.refresh()
            return super().evaluate(audience, attributes)

    def stub_refresh(self, data, on_another_thread):
        if not on_another_thread:
            self.client.refresh_data = data
            return
        client = self.client

        def get_context_data():
            future = Future()
            threading.Thread(target=lambda: (time.sleep(0.05),
                                             future.set_result(data)),
                             daemon=True).start()
            return future

        client.get_context_data = get_context_data

    def treatment_within(self, context, name, timeout=10):
        result = []
        worker = threading.Thread(
            target=lambda: result.append(context.get_treatment(name)),
            daemon=True)
        worker.start()
        worker.join(timeout)
        self.assertFalse(worker.is_alive(),
                         "refresh from audience evaluation deadlocked")
        return result[0]

    def refresh_from_audience_revalidation_completes(self, on_another_thread):
        experiment = switchback(audience=TRUE_AUDIENCE)
        matcher = self.RefreshingAudienceMatcher()
        context = self.create_context([experiment], audience_matcher=matcher)
        matcher.context = context
        self.stub_refresh(context_data([experiment]), on_another_thread)
        self.clock.now = ANCHOR + 5
        primed = context.get_treatment("exp_sb")
        context.set_attribute("country", "PT")
        matcher.refresh_on_next_evaluation = True
        self.assertEqual(primed, self.treatment_within(context, "exp_sb"))
        context.wait_until_ready()
        self.assertEqual(1, context.get_pending_count())

    def test_refresh_in_revalidation_sync_no_deadlock(self):
        self.refresh_from_audience_revalidation_completes(False)

    def test_refresh_in_revalidation_async_no_deadlock(self):
        self.refresh_from_audience_revalidation_completes(True)

    def test_refresh_during_the_first_read_keeps_the_name_routed(self):
        # The refresh turns the switchback into a unit experiment while its
        # first read is resolving, before its epoch exists: the stale slot
        # must still be dropped on the next read.
        experiment = switchback(audience=TRUE_AUDIENCE,
                                switchbackStartAt=ANCHOR + HOUR)
        matcher = self.RefreshingAudienceMatcher()
        context = self.create_context([experiment], audience_matcher=matcher)
        matcher.context = context
        self.client.refresh_data = context_data(
            [unit_twin(1, "exp_sb", split=[0.0, 1.0])])
        matcher.refresh_on_next_evaluation = True
        self.clock.now = ANCHOR + 5
        self.assertEqual(0, context.get_treatment("exp_sb"))
        # The first read opened an epoch after the refresh rebuilt the
        # names, so it re-added the name: the next read routes to the
        # switchback path, which drops the stale slot and epoch.
        self.assertIn("exp_sb", context._switchback_names)
        self.assertIn("exp_sb", context._switchback_epochs)
        self.assertEqual(1, context.get_treatment("exp_sb"))
        self.assertNotIn("exp_sb", context._switchback_names)
        self.assertNotIn("exp_sb", context._switchback_epochs)
        self.assertEqual(1, context.get_pending_count())

    def test_refresh_during_a_first_in_period_read_keeps_the_name_routed(self):
        # The post-anchor twin: the period slot of the first read must still
        # be dropped, so the unit experiment exposes once, not again on the
        # next refresh.
        matcher = self.RefreshingAudienceMatcher()
        context = self.create_context([switchback(audience=TRUE_AUDIENCE)],
                                      audience_matcher=matcher)
        matcher.context = context
        unit = unit_twin(1, "exp_sb", split=[0.0, 1.0])
        self.client.refresh_data = context_data([unit])
        matcher.refresh_on_next_evaluation = True
        self.clock.now = ANCHOR + 5
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual(1, context.get_treatment("exp_sb"))
        self.refresh_to(context, unit)
        self.assertEqual(1, context.get_treatment("exp_sb"))
        self.assertEqual(2, context.get_pending_count())

    def test_name_update_on_a_first_read_is_atomic_with_set_data(self):
        # A set_data that runs while the first read adds its name must not
        # lose the switchback it installs.
        context = self.create_context([switchback()])
        installed = []
        # Set once the refresh thread reaches set_data's install step:
        # either it is about to block on the data lock the name update holds
        # or, without that lock, it installs immediately.
        reached_install = threading.Event()
        data_lock = context.data_lock
        acquire_write = data_lock.acquire_write

        def acquire_write_marked():
            if threading.current_thread() is not threading.main_thread():
                reached_install.set()
            acquire_write()

        data_lock.acquire_write = acquire_write_marked

        class Names(frozenset):
            def __or__(names, other):
                if not installed:
                    installed.append(True)
                    worker = threading.Thread(target=self.refresh_to, args=(
                        context, switchback(), switchback(2, "exp_new")))
                    worker.start()
                    self.assertTrue(reached_install.wait(10))
                    # Without the lock the install completes right away; with
                    # it this short join just times out.
                    worker.join(0.2)
                    installed.append(worker)
                return frozenset(names) | other

        # Unrouted, as after a refresh during its first resolution: the unit
        # path hands it off, and its first epoch adds the name.
        context._switchback_names = Names(
            context._switchback_names - {"exp_sb"})
        self.clock.now = ANCHOR + 5
        context.get_treatment("exp_sb")
        installed[1].join(10)
        self.assertFalse(installed[1].is_alive())
        self.assertIn("exp_new", context._switchback_names)
        self.assertEqual(draw(CLUSTER_KEY, 0, 2),
                         context.get_treatment("exp_new"))

    def test_refresh_in_first_resolution_async_no_deadlock(self):
        experiment = switchback(audience=TRUE_AUDIENCE)
        matcher = self.RefreshingAudienceMatcher()
        context = self.create_context([experiment], audience_matcher=matcher)
        matcher.context = context
        self.stub_refresh(context_data([experiment]), True)
        matcher.refresh_on_next_evaluation = True
        self.clock.now = ANCHOR + 5
        self.treatment_within(context, "exp_sb")
        self.assertEqual(1, context.get_pending_count())


class SwitchbackRefreshAndPathTest(SwitchbackTestCase):

    def test_unit_to_switchback_refresh_between_routing_and_assignment(self):
        # A refresh installs a switchback after get_assignment routed the
        # name to the unit path: the unit path must hand over, never apply
        # the switchback definition as a unit experiment.
        # A full-on switchback with no cluster value is a silent control, so
        # serving 1 (or exposing at all) means the unit path applied it.
        # With full-on 0 the switchback matches the cached unit slot on every
        # field the unit path compares, so only the switchback check keeps
        # the read path from serving (and exposing) the stale unit slot.
        for primed, full_on in ((True, 1), (False, 1), (True, 0)):
            context = self.create_context([unit_twin(1, "exp_sb")],
                                          cluster_attribute=False)
            self.clock.now = ANCHOR + 5
            if primed:
                context.peek_treatment("exp_sb")
            refresh = context_data([switchback(fullOnVariant=full_on)])
            swapped = []
            acquire_read = context.context_lock.acquire_read

            def refresh_then_read():
                if not swapped:
                    swapped.append(True)
                    self.client.refresh_data = refresh
                    context.refresh()
                acquire_read()

            context.context_lock.acquire_read = refresh_then_read
            self.assertEqual(0, context.get_treatment("exp_sb"), primed)
            context.context_lock.acquire_read = acquire_read
            self.assertEqual(0, context.get_treatment("exp_sb"), primed)
            self.assertEqual(0, context.get_pending_count(), primed)

    def test_zero_timestamps_are_used_as_given(self):
        # Anchor 0: a read at 0 is in period 0 even when the clock moves on.
        self.clock.now = 0
        context = self.create_context([switchback(switchbackStartAt=0)])
        self.clock.now = HOUR
        self.clock.next_read = 0
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assert_published(context, exposure(
            1, "exp_sb", EXPECTED_2_ARMS[0], 0))
        self.clock.now = 0
        context = self.create_context([switchback(switchbackStartAt=0)])
        self.clock.now = HOUR
        self.assertEqual(EXPECTED_2_ARMS[0],
                         context.get_treatment("exp_sb", exposed_at=0))
        self.assert_published(context, exposure(
            1, "exp_sb", EXPECTED_2_ARMS[0], 0))

    def test_a_raising_queue_exposure_hook_leaves_no_stale_time(self):
        context = self.create_context([switchback()])
        calls = []
        original = context.queue_exposure

        def queue_exposure(assignment):
            calls.append(assignment.exposedAt)
            if len(calls) == 1:
                raise RuntimeError("hook down")
            return original(assignment)

        context.queue_exposure = queue_exposure
        self.clock.now = ANCHOR + 10
        with self.assertRaises(RuntimeError):
            context.get_treatment("exp_sb")
        self.assertIsNone(context.get_assignment("exp_sb").exposedAt)
        self.clock.now = ANCHOR + 20
        context.get_treatment("exp_sb")
        self.assertEqual([ANCHOR + 10, ANCHOR + 20], calls)
        self.assert_published(context, exposure(
            1, "exp_sb", EXPECTED_2_ARMS[0], ANCHOR + 20))

    def test_peek_then_attribute_update_is_reconstructible(self):
        # The Collector resolves the cluster from the published attributes
        # at exposedAt (latest setAt <= exposedAt): that must be the cluster
        # whose draw the exposure carries.
        context = self.create_context([switchback(
            arm_count=3, switchbackClusters=clusters(UNIT_TYPE, "city"))],
            cluster_attribute=False)
        self.assertNotEqual(draw("11", 0, 3), draw("10", 0, 3))
        self.clock.now = ANCHOR + 10
        context.set_attribute("city", "11")
        self.assertEqual(draw("11", 0, 3), context.peek_treatment("exp_sb"))
        self.clock.now = ANCHOR + 20
        context.set_attribute("city", "10")
        self.assertEqual(draw("11", 0, 3), context.get_treatment("exp_sb"))
        event = self.publish_event(context)
        exposed_at = event.exposures[0].exposedAt
        visible = [a for a in event.attributes
                   if a.name == "city" and a.setAt <= exposed_at]
        latest = max(visible, key=lambda a: a.setAt).value
        self.assertEqual("11", latest)
        self.assertEqual(draw(latest, 0, 3), event.exposures[0].variant)
        self.assertEqual(0, (exposed_at - ANCHOR) // HOUR)

    def test_peek_then_unchanged_cluster_keeps_the_exposing_time(self):
        context = self.create_context([switchback()])
        self.clock.now = ANCHOR + 10
        context.peek_treatment("exp_sb")
        self.clock.now = ANCHOR + 20
        context.set_attribute("other", "x")
        context.get_treatment("exp_sb")
        self.assert_published(context, exposure(
            1, "exp_sb", EXPECTED_2_ARMS[0], ANCHOR + 20))

    def test_a_long_digit_path_segment_does_not_reject_the_context(self):
        long_path = "geo/" + "9" * 4301 + "/city"
        context = self.create_context([
            switchback(switchbackClusters=clusters(UNIT_TYPE, long_path)),
            unit_twin(2, "exp_unit", fullOnVariant=1)])
        self.assertTrue(context.is_ready())
        self.assertFalse(context.is_failed())
        self.assertEqual(1, context.get_treatment("exp_unit"))
        self.assertEqual(0, context.get_treatment("exp_sb"))

    def test_an_unreadable_switchback_is_isolated_from_the_context(self):
        class Hostile(dict):
            def items(self):
                raise RuntimeError("unreadable")

        data = context_data([switchback(), unit_twin(2, "exp_unit",
                                                     fullOnVariant=1)])
        data.experiments[0].switchbackClusters = Hostile(store_id="x")
        context = self.create_context([])
        self.client.refresh_data = data
        context.refresh()
        self.assertFalse(context.is_failed())
        self.assertEqual(1, context.get_treatment("exp_unit"))
        self.assertEqual(0, context.get_treatment("exp_sb"))
        self.assertEqual(1, context.get_pending_count())

    def test_deep_identity_metadata_does_not_reject_the_refresh(self):
        # 900 levels decode with the default deserializer on every supported
        # Python (json.dumps cannot build it on 3.9), and exceed what a
        # recursive identity encoder survives once install adds its frames.
        depth = 900
        fields = json.dumps(switchback(switchbackDesignType="DEEP"))
        fields = fields.replace('"DEEP"', "[" * depth + '"x"' + "]" * depth)
        payload = '{"experiments": [%s, %s]}' % (
            fields, json.dumps(unit_twin(2, "exp_unit", fullOnVariant=1)))
        data = DefaultContextDataDeserializer().deserialize(
            payload.encode(), 0, len(payload))
        self.assertIsNotNone(data)
        context = self.create_context([unit_twin(2, "exp_unit")])
        self.client.refresh_data = data
        context.refresh()
        self.assertFalse(context.is_failed())
        self.assertEqual(1, context.get_treatment("exp_unit"))
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.client.refresh_data = DefaultContextDataDeserializer() \
            .deserialize(payload.encode(), 0, len(payload))
        context.refresh()
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual(2, context.get_pending_count())


class SwitchbackHandoffTimingTest(SwitchbackTestCase):

    def test_eligible_handoff_keeps_the_requested_period_time(self):
        context = self.create_context([unit_twin(1, "exp_sb")])
        self.clock.now = ANCHOR + HOUR
        acquire = context.context_lock.acquire_read
        changed = []

        def refresh_before_lock():
            if not changed:
                changed.append(True)
                self.refresh_to(context, switchback())
            acquire()

        context.context_lock.acquire_read = refresh_before_lock
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment(
            "exp_sb", exposed_at=ANCHOR))
        self.assert_published(context, exposure(
            1, "exp_sb", EXPECTED_2_ARMS[0], ANCHOR))

    def test_two_refresh_handoffs_never_return_none(self):
        # A refresh makes exp_sb a switchback once the unit read has passed
        # its routing check, and another makes it a unit experiment again
        # before the switchback lock: the read still returns a variant.
        context = self.create_context([unit_twin(1, "exp_sb")])
        lock = context.context_lock
        acquire = lock.acquire_read
        original_sb = context._get_switchback_assignment
        changes = []

        def unit_lock():
            if not changes:
                changes.append("sb")
                self.refresh_to(context, switchback())
            acquire()

        def sb(name, at, now):
            if changes == ["sb"]:
                changes.append("unit")
                unit_data = unit_twin(1, "exp_sb", fullOnVariant=1)
                self.refresh_to(context, unit_data)
            return original_sb(name, at, now)

        lock.acquire_read = unit_lock
        context._get_switchback_assignment = sb
        self.assertEqual(1, context.peek_treatment("exp_sb"))
        self.assertEqual(["sb", "unit"], changes)

    def test_attribute_writes_keep_the_clock_time_like_java(self):
        # Java stamps every attribute with the clock reading. A write in the
        # same tick as a cluster read is not moved later, so the SDK's own
        # later reads in that tick see it (the same-tick tie after a peek is
        # a limitation shared with Java and the Collector).
        context = self.create_context([
            switchback(1, "exp_a", 3,
                       switchbackClusters=clusters(UNIT_TYPE, "city")),
            switchback(2, "exp_b", 3,
                       switchbackClusters=clusters(UNIT_TYPE, "city"))],
            cluster_attribute=False)
        self.clock.now = ANCHOR + 10
        context.set_attribute("city", "11")
        context.peek_treatment("exp_a")
        context.set_attribute("city", "10")
        self.assertEqual(draw("10", 0, 3), context.peek_treatment("exp_b"))
        self.assertNotEqual(draw("10", 0, 3), draw("11", 0, 3))
        context.get_treatment("exp_b")
        event = self.publish_event(context)
        self.assertEqual([ANCHOR + 10, ANCHOR + 10],
                         [a.setAt for a in event.attributes])

    def test_cluster_set_after_ineligible_read_serves_next_switchback(self):
        # The startup order: read one switchback before its cluster is set,
        # set it, then read another in the same tick.
        context = self.create_context([
            switchback(1, "exp_a", switchbackClusters=clusters(UNIT_TYPE,
                                                               "city")),
            switchback(2, "exp_b", switchbackClusters=clusters(UNIT_TYPE,
                                                               "city"))],
            cluster_attribute=False)
        self.clock.now = ANCHOR + 10
        self.assertEqual(0, context.get_treatment("exp_a"))
        context.set_attribute("city", "10")
        self.assertEqual(draw("10", 0, 2), context.get_treatment("exp_b"))
        self.assert_published(context, exposure(
            2, "exp_b", draw("10", 0, 2), ANCHOR + 10))

    def test_set_unit_during_a_hook_call_is_seen_by_the_forwarded_view(self):
        # An overridden switchback with no linked unit; set_unit inside the
        # hook retires the slot, so the forwarded view must be rejected and
        # the next read publishes the one exposure.
        context = self.create_context([switchback()], units={},
                                      overrides={"exp_sb": 1})
        self.clock.now = ANCHOR + 5
        original = context.queue_exposure
        calls = []

        def hook(assignment):
            calls.append(assignment)
            if len(calls) == 1:
                context.set_unit(UNIT_TYPE, UID)
            return original(assignment)

        context.queue_exposure = hook
        self.assertEqual(1, context.get_treatment("exp_sb"))
        self.assertEqual(1, context.get_pending_count())
        self.assertEqual(2, len(calls))
        self.assertEqual(1, context.get_treatment("exp_sb"))
        self.assertEqual(2, len(calls))

    def test_variable_read_handoff_keeps_the_period_time(self):
        # A refresh installs the switchback while a variable read is on the
        # unit path, then the clock crosses the boundary before exposure.
        unit = unit_twin(1, "exp_sb", variants=[
            {"name": "A", "config": json.dumps({"sb.arm": 0})},
            {"name": "B", "config": json.dumps({"sb.arm": 1})}])
        context = self.create_context([unit])
        self.clock.now = ANCHOR + HOUR - 1
        acquire = context.context_lock.acquire_read
        changed = []

        def refresh_before_lock():
            if not changed:
                changed.append(True)
                self.refresh_to(context, switchback())
                self.clock.now = ANCHOR + HOUR - 1
                self.clock.next_read = None
            acquire()

        context.context_lock.acquire_read = refresh_before_lock
        reads = iter([ANCHOR + HOUR - 1])
        millis = self.clock.millis
        self.clock.millis = lambda: next(reads, ANCHOR + HOUR)
        value = context.get_variable_value("sb.arm", -1)
        self.clock.millis = millis
        context.context_lock.acquire_read = acquire
        self.assertEqual(EXPECTED_2_ARMS[0], value)
        self.assert_published(context, exposure(
            1, "exp_sb", EXPECTED_2_ARMS[0], ANCHOR + HOUR - 1))

    def test_variable_walk_resolves_every_switchback_at_one_reading(self):
        # exp_a has no linked unit (silent) and exp_b wins the key; the
        # boundary passes after the walk's single clock reading.
        silent = switchback(1, "exp_a", unitType="other_id",
                            switchbackClusters=clusters("other_id",
                                                        CLUSTER_PATH))
        context = self.create_context([silent, switchback(2, "exp_b")])
        reads = iter([ANCHOR + HOUR - 1])
        self.clock.millis = lambda: next(reads, ANCHOR + HOUR)
        self.assertEqual(EXPECTED_2_ARMS[0],
                         context.get_variable_value("sb.arm", -1))
        self.assertEqual([("exp_b", EXPECTED_2_ARMS[0], ANCHOR + HOUR - 1)],
                         [(e[1], e[3], e[4])
                          for e in self.published_exposures(context)])

    def test_variable_read_fallback_reads_the_clock_once(self):
        # Another switchback is installed, so the walk reads the clock once;
        # the refreshed experiment must resolve and expose at that reading.
        unit = unit_twin(1, "exp_sb", variants=[
            {"name": "A", "config": json.dumps({"sb.arm": 0})},
            {"name": "B", "config": json.dumps({"sb.arm": 1})}])
        other = switchback(9, "exp_other")
        context = self.create_context([unit, other])
        acquire = context.context_lock.acquire_read
        changed = []

        def refresh_before_lock():
            if not changed:
                changed.append(True)
                self.refresh_to(context, switchback(), other)
            acquire()

        reads = iter([ANCHOR + HOUR - 1])
        millis = self.clock.millis
        self.clock.millis = lambda: next(reads, ANCHOR + HOUR)
        context.context_lock.acquire_read = refresh_before_lock
        value = context.get_variable_value("sb.arm", -1)
        self.clock.millis = millis
        context.context_lock.acquire_read = acquire
        self.assertEqual(EXPECTED_2_ARMS[0], value)
        self.assert_published(context, exposure(
            1, "exp_sb", EXPECTED_2_ARMS[0], ANCHOR + HOUR - 1))

    def test_variable_walk_double_handoff_keeps_the_walk_reading(self):
        # exp_sb is a switchback when the walk reaches it; a refresh makes
        # it a unit experiment before its switchback lock, and another
        # makes it a switchback again before its unit lock. The retry must
        # resolve at the walk's single reading, not a later one.
        unit = unit_twin(1, "exp_sb", variants=[
            {"name": "A", "config": json.dumps({"sb.arm": 0})},
            {"name": "B", "config": json.dumps({"sb.arm": 1})}])
        context = self.create_context([switchback()])
        original_sb = context._get_switchback_assignment
        original_unit = context._get_unit_assignment
        changes = []

        def sb(name, at, now):
            if not changes:
                changes.append("unit")
                self.refresh_to(context, unit)
            return original_sb(name, at, now)

        def unit_path(name, at):
            if changes == ["unit"]:
                changes.append("sb")
                self.refresh_to(context, switchback())
            return original_unit(name, at)

        context._get_switchback_assignment = sb
        context._get_unit_assignment = unit_path
        reads = iter([ANCHOR + HOUR - 1])
        self.clock.millis = lambda: next(reads, ANCHOR + HOUR)
        self.assertEqual(EXPECTED_2_ARMS[0],
                         context.get_variable_value("sb.arm", -1))
        del self.clock.millis
        self.assertEqual(["unit", "sb"], changes)
        self.assert_published(context, exposure(
            1, "exp_sb", EXPECTED_2_ARMS[0], ANCHOR + HOUR - 1))

    def test_walk_double_handoff_after_a_switchback_keeps_the_reading(self):
        # exp_a (a silent switchback) takes the walk's reading at HOUR-1.
        # exp_b is a switchback when the walk reaches it; a refresh makes it
        # a unit experiment before its switchback lock, and another makes
        # it a switchback again before its unit lock. exp_b must resolve and
        # expose at the walk's reading, not a later one.
        silent = self._silent_exp_a()
        unit = unit_twin(2, "exp_b", variants=[
            {"name": "A", "config": json.dumps({"sb.arm": 0})},
            {"name": "B", "config": json.dumps({"sb.arm": 1})}])
        context = self.create_context([silent, switchback(2, "exp_b")])
        original_sb = context._get_switchback_assignment
        original_state = context._get_resolution_state
        changes = []

        def sb(name, at, now):
            if name == "exp_b" and not changes:
                changes.append("unit")
                self.refresh_to(context, silent, unit)
            return original_sb(name, at, now)

        def unit_resolution(name):
            # Inside the unit body, once it is resolving exp_b uncached.
            if name == "exp_b" and changes == ["unit"]:
                changes.append("sb")
                self.refresh_to(context, silent, switchback(2, "exp_b"))
            return original_state(name)

        context._get_switchback_assignment = sb
        context._get_resolution_state = unit_resolution
        reads = iter([ANCHOR + HOUR - 1])
        self.clock.millis = lambda: next(reads, ANCHOR + HOUR)
        self.assertEqual(EXPECTED_2_ARMS[0],
                         context.get_variable_value("sb.arm", -1))
        del self.clock.millis
        self.assertEqual(["unit", "sb"], changes)
        self.assert_published(context, exposure(
            2, "exp_b", EXPECTED_2_ARMS[0], ANCHOR + HOUR - 1))

    def test_walk_handoff_after_a_switchback_keeps_the_walk_reading(self):
        # exp_a (a silent switchback) takes the walk's reading at HOUR-1; a
        # refresh during exp_b's unit read makes exp_b a switchback, which
        # must resolve at that same reading, as Java does.
        silent = switchback(1, "exp_a", unitType="other_id",
                            switchbackClusters=clusters("other_id",
                                                        CLUSTER_PATH))
        context = self.create_context([silent, unit_twin(2, "exp_b")])
        readings = iter([ANCHOR + HOUR - 1])
        self.clock.millis = lambda: next(readings, ANCHOR + HOUR)

        def during():
            self.refresh_to(context, silent, switchback(2, "exp_b"))

        restore, done = self._race_unit_read(context, "exp_b", during)
        value = context.get_variable_value("sb.arm", -1)
        del self.clock.millis
        self.assertEqual([1], done)
        self.assertEqual(EXPECTED_2_ARMS[0], value)
        self.assert_published(context, exposure(
            2, "exp_b", EXPECTED_2_ARMS[0], ANCHOR + HOUR - 1))

    def test_peek_walk_handoff_after_a_switchback_keeps_the_walk_reading(self):
        silent = switchback(1, "exp_a", unitType="other_id",
                            switchbackClusters=clusters("other_id",
                                                        CLUSTER_PATH))
        context = self.create_context([silent, unit_twin(2, "exp_b")])
        readings = iter([ANCHOR + HOUR - 1])
        self.clock.millis = lambda: next(readings, ANCHOR + HOUR)

        def during():
            self.refresh_to(context, silent, switchback(2, "exp_b"))

        restore, done = self._race_unit_read(context, "exp_b", during)
        value = context.peek_variable_value("sb.arm", -1)
        del self.clock.millis
        self.assertEqual([1], done)
        self.assertEqual(EXPECTED_2_ARMS[0], value)

    def test_unit_candidate_after_a_switchback_skips_switchback_lookup(self):
        # Once the walk has read the clock at exp_a, the unit candidate
        # exp_b stays off the switchback lookup: on its first (uncached)
        # resolution, then on cached ones.
        silent = switchback(1, "exp_a", unitType="other_id",
                            switchbackClusters=clusters("other_id",
                                                        CLUSTER_PATH))
        self.clock.now = ANCHOR + 5
        for api in ("get_variable_value", "peek_variable_value"):
            context = self.create_context([silent, unit_twin(2, "exp_b")])
            seen = []
            original = context._get_switchback_assignment

            def first_spy(name, *args):
                seen.append(name)
                return original(name, *args)

            context._get_switchback_assignment = first_spy
            getattr(context, api)("sb.arm", -1)
            self.assertEqual(["exp_a"], seen, api)
        context = self.create_context([silent, unit_twin(2, "exp_b")])
        context.get_variable_value("sb.arm", -1)
        seen = []
        original = context._get_switchback_assignment

        def spy(name, *args):
            seen.append(name)
            return original(name, *args)

        routed = []
        original_at = context._assignment_at

        def spy_at(name, *args):
            routed.append(name)
            return original_at(name, *args)

        context._get_switchback_assignment = spy
        context._assignment_at = spy_at
        context.get_variable_value("sb.arm", -1)
        context.peek_variable_value("sb.arm", -1)
        self.assertEqual(["exp_a", "exp_a"], seen)
        self.assertEqual(["exp_a", "exp_a"], routed)

    def test_mixed_walk_writes_no_read_time_for_unit_candidates(self):
        # After the walk reads the clock at exp_a, the unit candidate exp_b
        # must not write the switchback read time either.
        silent = switchback(1, "exp_a", unitType="other_id",
                            switchbackClusters=clusters("other_id",
                                                        CLUSTER_PATH))
        self.clock.now = ANCHOR + 5

        resolving = []
        visits = []

        class Recorder:
            def __setattr__(self, name, value):
                # Only writes made while the unit candidate resolves.
                if resolving:
                    writes.append(name)
                object.__setattr__(self, name, value)

        def record(context):
            context._switchback_read = Recorder()
            original = context._unit_first_at

            def unit_first_at(name, now):
                self.assertEqual("exp_b", name)
                visits.append(name)
                resolving.append(name)
                try:
                    return original(name, now)
                finally:
                    resolving.pop()

            context._unit_first_at = unit_first_at

        # First (uncached) resolution through each API, then cached reads.
        for api in ("get_variable_value", "peek_variable_value"):
            context = self.create_context([silent, unit_twin(2, "exp_b")])
            writes = []
            record(context)
            getattr(context, api)("sb.arm", -1)
            self.assertEqual([], writes, api)
        context = self.create_context([silent, unit_twin(2, "exp_b")])
        context.get_variable_value("sb.arm", -1)
        writes = []
        record(context)
        context.get_variable_value("sb.arm", -1)
        context.peek_variable_value("sb.arm", -1)
        self.assertEqual([], writes)
        self.assertEqual(["exp_b"] * 4, visits)

    def test_unit_key_walk_next_to_a_switchback_writes_no_read_time(self):
        unit = unit_twin(2, "exp_unit", variants=[
            {"name": "A", "config": json.dumps({"unit.arm": 0})},
            {"name": "B", "config": json.dumps({"unit.arm": 1})}])
        context = self.create_context([switchback(), unit])
        writes = []

        class Recorder:
            def __setattr__(self, name, value):
                writes.append(name)
                object.__setattr__(self, name, value)

        context._switchback_read = Recorder()
        context.get_variable_value("unit.arm", -1)
        context.peek_variable_value("unit.arm", -1)
        self.assertEqual([], writes)

    def test_restored_unit_never_reuses_a_stale_switchback_slot(self):
        # Mid-walk, exp_b becomes a pre-anchor switchback (a peek caches its
        # silent slot under the bare name) and is then restored as a unit
        # experiment. Both variable APIs must resolve the unit definition,
        # and the exposing read must publish its exposure.
        silent = switchback(1, "exp_a", unitType="other_id",
                            switchbackClusters=clusters("other_id",
                                                        CLUSTER_PATH))
        unit = unit_twin(2, "exp_b", variants=[
            {"name": "A", "config": json.dumps({"sb.arm": "unit"})},
            {"name": "B", "config": json.dumps({"sb.arm": "unit"})}])
        for api in ("peek_variable_value", "get_variable_value"):
            self.client.published.clear()
            context = self.create_context([silent, unit])
            self.clock.now = ANCHOR + 5

            def during():
                self.refresh_to(context, silent, switchback(
                    2, "exp_b", switchbackStartAt=ANCHOR + HOUR))
                context.peek_treatment("exp_b")
                self.refresh_to(context, silent, unit)

            restore, done = self._race_unit_read(context, "exp_b", during)
            self.assertEqual("unit", getattr(context, api)("sb.arm", -1),
                             api)
            self.assertEqual([1], done)
            published = [e[1] for e in self.published_exposures(context)]
            self.assertEqual(["exp_b"] if api == "get_variable_value"
                             else [], published, api)

    def _restored_unit_reads(self, api, start):
        # exp_b becomes a switchback (anchored at `start`) mid-walk, a read
        # caches its slot and opens an epoch, then the unit definition is
        # restored. Returns the reads and the published exposure names.
        self.client.published.clear()
        silent = switchback(1, "exp_a", unitType="other_id",
                            switchbackClusters=clusters("other_id",
                                                        CLUSTER_PATH))
        unit = unit_twin(2, "exp_b", variants=[
            {"name": "A", "config": json.dumps({"sb.arm": "unit"})},
            {"name": "B", "config": json.dumps({"sb.arm": "unit"})}])
        context = self.create_context([silent, unit])
        self.clock.now = ANCHOR + 5

        def during():
            self.refresh_to(context, silent, switchback(
                2, "exp_b", switchbackStartAt=start))
            context.peek_treatment("exp_b")
            self.refresh_to(context, silent, unit)

        restore, done = self._race_unit_read(context, "exp_b", during)
        first = getattr(context, api)("sb.arm", -1)
        restore()
        second = getattr(context, api)("sb.arm", -1)
        context.get_treatment("exp_b")
        context.get_treatment("exp_b")
        return (first, second,
                [e[1] for e in self.published_exposures(context)])

    def test_restored_unit_exposes_once_after_a_post_anchor_switchback(self):
        for api in ("get_variable_value", "peek_variable_value"):
            for start in (ANCHOR, ANCHOR + HOUR):
                self.assertEqual(("unit", "unit", ["exp_b"]),
                                 self._restored_unit_reads(api, start),
                                 (api, start))

    def test_restored_unit_treatment_exposes_once(self):
        # The same race entered through get_treatment.
        silent = switchback(1, "exp_a", unitType="other_id",
                            switchbackClusters=clusters("other_id",
                                                        CLUSTER_PATH))
        for start in (ANCHOR, ANCHOR + HOUR):
            self.client.published.clear()
            context = self.create_context([silent, unit_twin(2, "exp_b",
                                                             fullOnVariant=1)])
            self.clock.now = ANCHOR + 5

            def during():
                self.refresh_to(context, silent, switchback(
                    2, "exp_b", switchbackStartAt=start))
                context.peek_treatment("exp_b")
                self.refresh_to(context, silent, unit_twin(
                    2, "exp_b", fullOnVariant=1))

            restore, done = self._race_unit_read(context, "exp_b", during)
            for _ in range(3):
                self.assertEqual(1, context.get_treatment("exp_b"), start)
            self.assertEqual(["exp_b"], [e[1] for e in
                                         self.published_exposures(context)],
                             start)

    def test_restored_unit_ignores_an_exposed_overridden_switchback_slot(self):
        # The stale bare-name slot is overridden, and in one case exposed.
        silent = switchback(1, "exp_a", unitType="other_id",
                            switchbackClusters=clusters("other_id",
                                                        CLUSTER_PATH))
        unit = unit_twin(2, "exp_b", variants=[
            {"name": "A", "config": json.dumps({"sb.arm": "unit A"})},
            {"name": "B", "config": json.dumps({"sb.arm": "unit B"})}])
        sb = switchback(2, "exp_b", switchbackStartAt=ANCHOR + HOUR,
                        variants=[
                            {"name": "A",
                             "config": json.dumps({"sb.arm": "sb A"})},
                            {"name": "B",
                             "config": json.dumps({"sb.arm": "sb B"})}])
        for hook_read in ("peek_treatment", "get_treatment"):
            for api in ("get_variable_value", "peek_variable_value"):
                context = self.create_context([silent, unit],
                                              overrides={"exp_b": 1})
                self.clock.now = ANCHOR + 5

                def during():
                    self.refresh_to(context, silent, sb)
                    getattr(context, hook_read)("exp_b")
                    self.refresh_to(context, silent, unit)

                restore, done = self._race_unit_read(context, "exp_b", during)
                self.assertEqual("unit B",
                                 getattr(context, api)("sb.arm", -1),
                                 (hook_read, api))

    def test_unit_read_never_reuses_a_stale_switchback_slot(self):
        # A unit read passes its routing check; a refresh then makes exp_b
        # a pre-anchor switchback, an overridden read caches (and here
        # exposes) its bare-name slot, and a refresh restores the unit
        # definition or removes exp_b. The unit read must not return that
        # slot: it resolves the current definition and exposes it.
        silent = self._silent_exp_a()
        sb = switchback(2, "exp_b", switchbackStartAt=ANCHOR + HOUR)
        unit = unit_twin(2, "exp_b")
        for restored in (unit, None):
            for hook_read in ("peek_treatment", "get_treatment"):
                self.client.published.clear()
                context = self.create_context([silent, unit],
                                              overrides={"exp_b": 1})
                self.clock.now = ANCHOR + 5

                def during():
                    self.refresh_to(context, silent, sb)
                    getattr(context, hook_read)("exp_b")
                    self.refresh_to(context, *([silent, restored]
                                               if restored else [silent]))

                restore, done = self._race_unit_read(context, "exp_b", during)
                self.assertEqual(1, context.get_treatment("exp_b"))
                restore()
                self.assertEqual([1], done)
                case = (restored is not None, hook_read)
                stale = context.assignment_cache.get("exp_b")
                self.assertFalse(stale.switchback, case)
                self.assertNotIn("exp_b", context._switchback_epochs, case)
                exposures = [(e[0], e[1], e[3]) for e in
                             self.published_exposures(context)]
                expected = [(2 if restored else 0, "exp_b", 1)]
                if hook_read == "get_treatment":
                    expected.insert(0, (2, "exp_b", 1))
                self.assertEqual(expected, exposures, case)

    def _race_unit_read(self, context, name, during):
        # Runs `during` once, when the unit path first resolves `name`: as a
        # unit read's get_assignment (past its routing check) takes the
        # context lock, or on the walk's and the handoff's
        # _get_unit_assignment, whichever comes first.
        original = context._get_unit_assignment
        original_get = context.get_assignment
        lock = context.context_lock
        acquire = lock.acquire_read
        done = []
        armed = []

        def race(target):
            if target == name and not done:
                done.append(1)
                during()

        def hooked(target, *args):
            race(target)
            return original(target, *args)

        def hooked_get(target, *args, **kwargs):
            if target == name and not done and \
                    target not in context._switchback_names:
                armed.append(target)
            try:
                return original_get(target, *args, **kwargs)
            finally:
                if armed:
                    armed.pop()

        def acquire_read():
            if armed:
                race(armed.pop())
            acquire()

        def restore():
            context._get_unit_assignment = original
            context.get_assignment = original_get
            lock.acquire_read = acquire

        # The seam is not a customer override: reads keep the native routing.
        hooked_get.__func__ = Context.get_assignment
        context._get_unit_assignment = hooked
        context.get_assignment = hooked_get
        lock.acquire_read = acquire_read
        return restore, done

    def _race_exp_b(self, context, during):
        return self._race_unit_read(context, "exp_b", during)[0]

    def _silent_exp_a(self):
        return switchback(1, "exp_a", unitType="other_id",
                          switchbackClusters=clusters("other_id",
                                                      CLUSTER_PATH))

    def test_removed_switchback_epoch_exposes_once(self):
        # The epoch opened mid-read belongs to an experiment the second
        # refresh removes; the stale epoch is still dropped on the unit
        # write, so later reads publish nothing further.
        for start in (ANCHOR, ANCHOR + HOUR):
            for api in ("get_treatment", "get_variable_value"):
                self.client.published.clear()
                silent = self._silent_exp_a()
                context = self.create_context([silent,
                                               unit_twin(2, "exp_b")])
                self.clock.now = ANCHOR + 5

                def during():
                    self.refresh_to(context, silent, switchback(
                        2, "exp_b", switchbackStartAt=start))
                    context.peek_treatment("exp_b")
                    self.refresh_to(context, silent)

                restore = self._race_exp_b(context, during)
                if api == "get_treatment":
                    context.get_treatment("exp_b")
                else:
                    context.get_variable_value("sb.arm", -1)
                restore()
                context.get_treatment("exp_b")
                context.get_treatment("exp_b")
                names = [e[1] for e in self.published_exposures(context)]
                self.assertEqual(["exp_b"], names, (start, api))
                self.assertNotIn("exp_b", context._switchback_epochs)
                self.assertNotIn("exp_b", context._switchback_names)

    def test_live_switchback_epoch_survives_unit_path_handoff(self):
        # The refresh leaves exp_b a live switchback whose period slot a
        # read already exposed: the unit path hands over without dropping
        # that epoch, so the period is not exposed again.
        for start in (ANCHOR, ANCHOR + HOUR):
            self.client.published.clear()
            silent = self._silent_exp_a()
            context = self.create_context([silent, unit_twin(2, "exp_b")])
            self.clock.now = ANCHOR + 5
            live = switchback(2, "exp_b", switchbackStartAt=start)

            def during():
                self.refresh_to(context, silent, live)
                context.get_treatment("exp_b")

            restore = self._race_exp_b(context, during)
            context.get_treatment("exp_b")
            restore()
            context.get_treatment("exp_b")
            # Before its anchor the switchback is a silent control.
            self.assertEqual(["exp_b"] if start == ANCHOR else [],
                             [e[1] for e in self.published_exposures(context)],
                             start)

    def test_restored_unit_leaves_the_switchback_route_at_once(self):
        silent = self._silent_exp_a()
        unit = unit_twin(2, "exp_b")
        context = self.create_context([silent, unit])
        self.clock.now = ANCHOR + 5

        def during():
            self.refresh_to(context, silent, switchback(
                2, "exp_b", switchbackStartAt=ANCHOR))
            context.peek_treatment("exp_b")
            self.refresh_to(context, silent, unit)

        restore = self._race_exp_b(context, during)
        context.get_treatment("exp_b")
        restore()
        self.assertNotIn("exp_b", context._switchback_names)
        calls = []
        lookup = context._get_switchback_assignment

        def spy(name, *args):
            if name == "exp_b":
                calls.append(name)
            return lookup(name, *args)

        context._get_switchback_assignment = spy
        context.get_treatment("exp_b")
        context.get_variable_value("sb.arm", -1)
        context.peek_treatment("exp_b")
        self.assertEqual([], calls)

    def test_pre_anchor_epoch_is_dropped_on_the_unit_write_path(self):
        # The race lands after the unit read path found no slot and before
        # the unit write path reads the definition: the name was a
        # pre-anchor switchback whose epoch holds only the bare-name slot
        # (no periods). The write path must still drop that epoch, or the
        # next read drops the new unit slot and exposes it again.
        silent = self._silent_exp_a()
        context = self.create_context([silent, unit_twin(2, "exp_b")])
        self.clock.now = ANCHOR + 5
        original = context._get_resolution_state
        done = []

        def hooked(name):
            if name == "exp_b" and not done:
                done.append(1)
                self.refresh_to(context, silent, switchback(
                    2, "exp_b", switchbackStartAt=ANCHOR + HOUR))
                context.peek_treatment("exp_b")
                self.refresh_to(context, silent, unit_twin(2, "exp_b"))
            return original(name)

        context._get_resolution_state = hooked
        for _ in range(3):
            context.get_treatment("exp_b")
        self.assertEqual([1], done)
        self.assertEqual(["exp_b"],
                         [e[1] for e in self.published_exposures(context)])
        self.assertNotIn("exp_b", context._switchback_epochs)

    def test_stale_period_slots_are_dropped_with_the_epoch(self):
        silent = self._silent_exp_a()
        unit = unit_twin(2, "exp_b")
        context = self.create_context([silent, unit])
        self.clock.now = ANCHOR + 5

        def during():
            self.refresh_to(context, silent, switchback(
                2, "exp_b", switchbackStartAt=ANCHOR))
            context.peek_treatment("exp_b")
            self.refresh_to(context, silent, unit)

        restore = self._race_exp_b(context, during)
        context.get_treatment("exp_b")
        restore()
        self.assertEqual(["exp_b"], [
            key for key in context.assignment_cache
            if (key[0] if isinstance(key, tuple) else key) == "exp_b"])

    def test_removed_experiment_never_serves_a_stale_switchback_slot(self):
        silent = switchback(1, "exp_a", unitType="other_id",
                            switchbackClusters=clusters("other_id",
                                                        CLUSTER_PATH))
        sb = switchback(2, "exp_b", switchbackStartAt=ANCHOR + HOUR,
                        variants=[
                            {"name": "A",
                             "config": json.dumps({"sb.arm": "sb A"})},
                            {"name": "B",
                             "config": json.dumps({"sb.arm": "sb B"})}])
        for api in ("get_variable_value", "peek_variable_value"):
            self.client.published.clear()
            context = self.create_context([silent, unit_twin(2, "exp_b")],
                                          overrides={"exp_b": 1})
            self.clock.now = ANCHOR + 5

            def during():
                self.refresh_to(context, silent, sb)
                context.peek_treatment("exp_b")
                self.refresh_to(context, silent)

            restore, done = self._race_unit_read(context, "exp_b", during)
            self.assertEqual(-1, getattr(context, api)("sb.arm", -1), api)
            self.assertEqual([], self.published_exposures(context), api)

    def test_treatment_retry_handoff_keeps_the_resolution_time(self):
        # set_unit retires the unit assignment during its first exposure and
        # a refresh makes the name a switchback; the retry resolves the
        # switchback at HOUR-1 and must expose at that time, though the next
        # clock reading is already in period 1.
        context = self.create_context([unit_twin(1, "exp_sb",
                                                 unitType="late_id")],
                                      units={UNIT_TYPE: UID})
        self.assertNotEqual(EXPECTED_2_ARMS[0], EXPECTED_2_ARMS[1])
        original_queue = context.queue_exposure
        calls = []

        def queue_exposure(assignment):
            calls.append(assignment.switchback)
            if len(calls) == 1:
                context.set_unit("late_id", "late")
                self.refresh_to(context, switchback())
                # Readings: the retired unit attempt's enqueue, then the
                # retry's resolution, then a later one in period 1.
                readings = iter([ANCHOR + 1, ANCHOR + HOUR - 1])
                self.clock.millis = lambda: next(readings, ANCHOR + HOUR)
            return original_queue(assignment)

        context.queue_exposure = queue_exposure
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        del self.clock.millis
        self.assertEqual([False, True], calls)
        self.assert_published(context, exposure(
            1, "exp_sb", EXPECTED_2_ARMS[0], ANCHOR + HOUR - 1))

    def test_overlapping_hook_failure_cannot_change_forwarded_time(self):
        context = self.create_context([switchback()])
        self.clock.now = ANCHOR + 10
        entered = threading.Event()
        resume = threading.Event()
        original = context.queue_exposure
        calls = []
        errors = []

        def hook(assignment):
            calls.append(assignment)
            if len(calls) == 1:
                entered.set()
                if not resume.wait(5):
                    raise AssertionError("forwarder not resumed")
                return original(assignment)
            raise RuntimeError("second hook failed")

        def first():
            try:
                context.get_treatment("exp_sb")
            except Exception as e:
                errors.append(e)

        context.queue_exposure = hook
        worker = threading.Thread(target=first, daemon=True)
        worker.start()
        self.assertTrue(entered.wait(5))
        self.clock.now = ANCHOR + 20
        with self.assertRaises(RuntimeError):
            context.get_treatment("exp_sb")
        self.clock.now = ANCHOR + HOUR
        resume.set()
        worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual([], errors)
        self.assertIsNot(calls[0], calls[1])
        self.assert_published(context, exposure(
            1, "exp_sb", EXPECTED_2_ARMS[0], ANCHOR + 10))


class SwitchbackEpochAndKeyTest(SwitchbackTestCase):

    def test_renaming_a_linked_unit_type_is_a_new_epoch(self):
        context = self.create_context(
            [switchback(switchbackClusters=clusters(UNIT_TYPE, CLUSTER_PATH))],
            units={UNIT_TYPE: UID, "user_id": "u1"})
        self.clock.now = ANCHOR + 5
        context.get_treatment("exp_sb")
        self.refresh_to(context, switchback(
            switchbackClusters=clusters("user_id", CLUSTER_PATH)))
        context.get_treatment("exp_sb")
        self.assertEqual([UNIT_TYPE, "user_id"],
                         [e[2] for e in self.published_exposures(context)])

    def test_set_unit_keeps_an_exposed_absent_override(self):
        # An overridden switchback with no linked unit is exposed under the
        # first linked type; setting that unit later must not expose again.
        context = self.create_context([switchback()], units={"other": "o"},
                                      overrides={"exp_sb": 1})
        self.clock.now = ANCHOR + 5
        self.assertEqual(1, context.get_treatment("exp_sb"))
        context.set_unit(UNIT_TYPE, UID)
        self.assertEqual(1, context.get_treatment("exp_sb"))
        self.assertEqual(1, context.get_pending_count())

    def test_absent_serving_is_read_again_on_replacement(self):
        # No linked unit at first: the override is exposed under the first
        # linked type (a_id). After set_unit("b_id") the replaced slot reads
        # the serving unit again and exposes under b_id; Java does the same.
        sources = clusters("a_id", CLUSTER_PATH, "b_id", CLUSTER_PATH)
        context = self.create_context(
            [switchback(switchbackClusters=sources)],
            units={"c_id": "c"}, overrides={"exp_sb": 1})
        self.clock.now = ANCHOR + 5
        context.get_treatment("exp_sb")
        context.set_unit("b_id", "b")
        context.set_override("exp_sb", 0)
        context.get_treatment("exp_sb")
        self.assertEqual(["a_id", "b_id"],
                         [e[2] for e in self.published_exposures(context)])

    def test_attribute_names_are_trimmed_like_java_only(self):
        # Java trim() removes code points up to U+0020, not U+00A0.
        context = self.create_context([switchback()],
                                      cluster_attribute=False,
                                      attributes={CLUSTER_PATH + "\xa0":
                                                  CLUSTER_KEY})
        self.assertEqual(0, context.get_treatment("exp_sb"))
        self.assertEqual(0, context.get_pending_count())

    def test_an_int_too_long_to_render_gives_no_cluster_value(self):
        # Only CPythons with the int-to-text digit limit (3.9.14+, 3.10.7+)
        # refuse to render it; pin the default limit for the test.
        if not hasattr(sys, "set_int_max_str_digits"):
            self.skipTest("this CPython renders ints of any length")
        limit = sys.get_int_max_str_digits()
        sys.set_int_max_str_digits(4300)
        self.addCleanup(sys.set_int_max_str_digits, limit)
        context = self.create_context([switchback()],
                                      cluster_attribute=False,
                                      attributes={CLUSTER_PATH: 10 ** 5000})
        self.assertEqual(0, context.peek_treatment("exp_sb"))
        self.assertEqual(0, context.get_treatment("exp_sb"))
        self.assertEqual(0, context.get_variable_value("sb.arm", -1))
        self.assertEqual(0, context.get_pending_count())

    def test_unit_revalidation_hands_over_to_an_installed_switchback(self):
        # The refresh lands while the unit path revalidates a cached slot
        # after set_attribute (its write-lock branch).
        context = self.create_context(
            [unit_twin(1, "exp_sb", audience=TRUE_AUDIENCE)],
            cluster_attribute=False)
        self.clock.now = ANCHOR + 5
        context.peek_treatment("exp_sb")
        context.set_attribute("x", 1)
        refresh = context_data([switchback(fullOnVariant=0,
                                           audience=TRUE_AUDIENCE)])
        acquire_write = context.context_lock.acquire_write
        swapped = []

        def refresh_then_write():
            if not swapped:
                swapped.append(True)
                self.client.refresh_data = refresh
                context.refresh()
            acquire_write()

        context.context_lock.acquire_write = refresh_then_write
        self.assertEqual(0, context.get_treatment("exp_sb"))
        context.context_lock.acquire_write = acquire_write
        self.assertEqual(0, context.get_pending_count())


class NoSwitchbackCostTest(SwitchbackTestCase):

    def test_unit_variable_walk_next_to_a_switchback_keeps_unit_timing(self):
        # unit.arm is defined only by a unit experiment; an unrelated
        # switchback on sb.arm must not add a clock read or move the unit
        # exposure's time (it is stamped at enqueue, as before).
        unit = unit_twin(2, "exp_unit", variants=[
            {"name": "A", "config": json.dumps({"unit.arm": 0})},
            {"name": "B", "config": json.dumps({"unit.arm": 1})}])
        for payload in ([unit], [switchback(), unit]):
            self.client.published.clear()
            context = self.create_context(payload)
            readings = iter([ANCHOR + 1, ANCHOR + 2])
            reads = []

            def millis():
                reads.append(1)
                return next(readings, ANCHOR + 3)

            self.clock.millis = millis
            context.peek_variable_value("unit.arm", -1)
            self.assertEqual([], reads, len(payload))
            context.get_variable_value("unit.arm", -1)
            self.assertEqual(1, len(reads), len(payload))
            del self.clock.millis
            self.assertEqual([ANCHOR + 1], [e[4] for e in
                                            self.published_exposures(context)],
                             len(payload))

    def test_switchback_reads_skip_the_unit_path(self):
        # The unit fast path is only for names that are not switchbacks; a
        # warmed switchback read must not pay for a unit lookup first.
        context = self.create_context([switchback(),
                                       unit_twin(2, "exp_unit")])
        context.peek_treatment("exp_sb")
        seen = []
        original = context._get_unit_assignment

        def spy(name, *args):
            seen.append(name)
            return original(name, *args)

        context._get_unit_assignment = spy
        handed_off = []
        hand_off = context._hand_off

        def spy_hand_off(name, *args):
            handed_off.append(name)
            return hand_off(name, *args)

        context._hand_off = spy_hand_off
        context.peek_treatment("exp_sb")
        context.get_treatment("exp_sb")
        context.get_assignment("exp_sb")
        context.peek_variable_value("sb.arm", -1)
        self.assertNotIn("exp_sb", seen)
        # Routed before the unit body: it never reaches the unit path's
        # late handoff either.
        self.assertEqual([], handed_off)

    def test_unit_reads_leave_the_switchback_read_time_alone(self):
        context = self.create_context([unit_twin(1, "exp_unit")])
        writes = []

        class Recorder:
            def __setattr__(self, name, value):
                writes.append(name)
                object.__setattr__(self, name, value)

        context._switchback_read = Recorder()
        context.get_treatment("exp_unit")
        context.peek_treatment("exp_unit")
        context.get_variable_value("sb.arm", -1)
        context.peek_variable_value("sb.arm", -1)
        context.get_assignment("exp_unit")
        self.assertEqual([], writes)

    def test_unit_reads_next_to_a_switchback_skip_the_switchback_path(self):
        unit = unit_twin(2, "exp_unit", variants=[
            {"name": "A", "config": json.dumps({"unit.arm": 0})},
            {"name": "B", "config": json.dumps({"unit.arm": 1})}])
        context = self.create_context([switchback(), unit])
        seen = []
        original = context._get_switchback_assignment

        def spy(name, *args):
            seen.append(name)
            return original(name, *args)

        context._get_switchback_assignment = spy
        context.get_treatment("exp_unit")
        context.peek_treatment("exp_unit")
        context.get_variable_value("unit.arm", -1)
        context.peek_variable_value("unit.arm", -1)
        self.assertEqual([], seen)
        context.get_treatment("exp_sb")
        self.assertEqual(["exp_sb"], seen)

    def test_assignment_switchback_fields_are_class_defaults(self):
        fields = {"switchback", "switchback_generation", "switchback_serving",
                  "switchback_custom", "switchback_silent"}
        self.assertEqual(set(), fields & set(vars(Assignment())))

    def test_two_pre_anchor_switchbacks_refreshed_to_unit_experiments(self):
        # Reading the first after the refresh drops its slots and prunes the
        # names; the second still has pending slots and must stay routed.
        context = self.create_context([
            switchback(1, "a", switchbackStartAt=ANCHOR + HOUR),
            switchback(2, "b", switchbackStartAt=ANCHOR + HOUR)])
        self.clock.now = ANCHOR + 5
        self.assertEqual(0, context.get_treatment("a"))
        self.assertEqual(0, context.get_treatment("b"))
        self.refresh_to(context, unit_twin(1, "a", split=[0.0, 1.0]),
                        unit_twin(2, "b", split=[0.0, 1.0]))
        self.assertEqual(1, context.get_treatment("a"))
        self.assertEqual(1, context.get_treatment("b"))
        self.assertEqual(2, context.get_pending_count())

    def test_no_switchbacks_never_takes_the_switchback_path(self):
        context = self.create_context([unit_twin(1, "exp_unit")])
        self.assertEqual(frozenset(), context._switchback_names)
        calls = []
        context._get_switchback_assignment = \
            lambda *args: calls.append(args)
        context.clock = self.clock
        self.clock.next_read = None
        reads_before = []
        original_millis = self.clock.millis

        def counting_millis():
            reads_before.append(1)
            return original_millis()

        self.clock.millis = counting_millis
        context.get_treatment("exp_unit")
        context.peek_treatment("exp_unit")
        context.get_variable_value("sb.arm", -1)
        self.assertEqual([], calls)
        # One reading, at enqueue time, exactly as before switchbacks.
        self.assertEqual(1, len(reads_before))

    def test_switchback_fields_on_a_unit_experiment_publish_identically(self):
        fields = {k: v for k, v in switchback().items()
                  if k.startswith("switchback")}
        published = []
        for data in (unit_twin(1, "exp_unit"),
                     unit_twin(1, "exp_unit", randomizationType="unit",
                               **fields)):
            self.client.published.clear()
            self.clock.now = ANCHOR
            context = self.create_context([data])
            self.assertEqual(frozenset(), context._switchback_names)
            for i in range(3):
                self.clock.now = ANCHOR + i * HOUR
                context.get_treatment("exp_unit")
            published.append(self.serialized(self.publish_event(context)))
        self.assertEqual(published[0], published[1])

    def test_unknown_switchback_fields_are_ignored(self):
        context = self.create_context([switchback(
            switchbackClusterUnitType=UNIT_TYPE, switchbackClusterCount=10,
            switchbackClusterAttribute="city", futureSwitchback={"x": 1})])
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))


class SwitchbackReentrancyTest(SwitchbackTestCase):
    """Released contracts the unit-path routing must keep."""

    def test_reentrant_custom_field_callbacks_never_hang_two_threads(self):
        # A malformed json custom field logs an error to the customer's
        # logger, which reads the context. Two threads reading the field at
        # once must both finish: the field is coerced outside data_lock.
        from sdk.context_event_logger import ContextEventLogger
        unit = unit_twin(1, "exp_unit", customFieldValues=[
            {"name": "meta", "value": "{not json", "type": "json"}])
        gate = threading.Barrier(2, timeout=5)
        context = None

        class ReentrantLogger(ContextEventLogger):
            def handle_event(self, event_type, data):
                if event_type == EventType.ERROR and \
                        threading.current_thread().name.startswith("w"):
                    try:
                        gate.wait()
                    except threading.BrokenBarrierError:
                        pass
                    context.peek_treatment("exp_unit")

        self.logger = ReentrantLogger()
        context = self.create_context([unit])
        results = {}

        def read(i):
            results[i] = context.get_custom_field_value("exp_unit", "meta")

        threads = [threading.Thread(target=read, args=(i,), name="w%d" % i,
                                    daemon=True) for i in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual([], [t.name for t in threads if t.is_alive()])
        self.assertEqual({0: None, 1: None}, results)

    def test_released_get_assignment_override_survives_a_switchback_walk(self):
        # A subclass overriding get_assignment with its released signature
        # (no _unit_only). A variable walk that visits a switchback first
        # and then a unit candidate must not pass the override switchback
        # parameters, and still consults it for the unit candidate, as in
        # 0.4.0: its customised variables are what the read returns.
        from sdk.context import Context

        class CustomerContext(Context):
            calls = []

            def get_assignment(self, experiment_name, exposed_at=None):
                CustomerContext.calls.append(experiment_name)
                assignment = super().get_assignment(experiment_name,
                                                    exposed_at)
                if experiment_name == "exp_unit" and \
                        assignment.variables is not None:
                    assignment.variables = dict(assignment.variables,
                                                **{"sb.arm": 11})
                return assignment

        unit = unit_twin(3, "exp_unit", fullOnVariant=1, variants=[
            {"name": "A", "config": json.dumps({"sb.arm": 10})},
            {"name": "B", "config": json.dumps({"sb.arm": 10})}])
        strict = switchback(2, audience=STRICT_GOLD_AUDIENCE,
                            audienceStrict=True)
        self.clock.now = ANCHOR + HOUR + 3
        plain = self.create_context([strict, unit])
        context = CustomerContext.__new__(CustomerContext)
        context.__dict__.update(plain.__dict__)
        self.assertEqual(11, context.peek_variable_value("sb.arm", -1))
        self.assertEqual(11, context.get_variable_value("sb.arm", -1))
        self.assertEqual(1, context.get_treatment("exp_unit"))
        self.assertIn("exp_unit", CustomerContext.calls)
        self.assert_published(context, exposure(
            3, "exp_unit", 1, ANCHOR + HOUR + 3, full_on=True))

    def test_context_without_switchbacks_never_makes_switchback_state(self):
        # The per-context switchback state stays the shared class defaults
        # until a switchback is resolved, so building a context costs what
        # it did in 0.4.0.
        from sdk import context as context_module
        context = self.create_context([unit_twin(1, "exp_unit"),
                                       unit_twin(2, "exp_other")])
        context.get_treatment("exp_unit")
        context.peek_treatment("exp_other")
        context.get_variable_value("sb.arm", -1)
        context.peek_variable_value("sb.arm", -1)
        for name in ("_switchback_read", "_switchback_epochs",
                     "_switchback_generations"):
            self.assertNotIn(name, vars(context), name)
        self.assertIs(context_module._NO_SWITCHBACK_READ,
                      context._switchback_read)
        self.assertIs(context_module._NO_SWITCHBACK_NAMES,
                      context._switchback_names)
        switchbacks = self.create_context([switchback()])
        switchbacks.get_treatment("exp_sb")
        self.assertIn("_switchback_epochs", vars(switchbacks))
        # A routed switchback read carries its reading per call; only the
        # handoff of a unit read makes the thread-local.
        self.assertNotIn("_switchback_read", vars(switchbacks))
        switchbacks.peek_treatment("exp_sb")
        self.assertIn("_switchback_read", vars(switchbacks))


class SwitchbackRoutingStallTest(SwitchbackTestCase):
    """Routing of former switchbacks and stalled handoffs."""

    def test_historic_exposure_after_a_switchback_became_a_unit(self):
        # A peek opens the switchback's epoch; a refresh restores the name
        # as a unit experiment. A historic get_treatment goes through the
        # handoff's unit attempt, which must keep the caller's exposed_at.
        context = self.create_context([switchback(name="exp")])
        context.peek_treatment("exp")
        self.assertIn("exp", context._switchback_names)
        self.refresh_to(context, unit_twin(name="exp"))
        historic = ANCHOR - 12345
        context.get_treatment("exp", exposed_at=historic)
        self.assertEqual(
            [historic],
            [e[4] for e in self.published_exposures(context)
             if e[1] == "exp"])

    def test_a_former_switchback_stays_routed_until_its_epoch_is_dropped(self):
        # A refresh (and a later prune for another name) keeps a former
        # switchback's name routed while its epoch is cached, so its next
        # read takes the switchback path, which drops the stale slots; only
        # then does the name leave the route.
        context = self.create_context([switchback(name="exp"),
                                       switchback(2, "exp_other")])
        self.clock.now = ANCHOR + 5
        context.get_treatment("exp")
        context.get_treatment("exp_other")
        self.refresh_to(context, unit_twin(name="exp"), unit_twin(
            2, "exp_other"))
        self.assertIn("exp", context._switchback_names)
        self.assertIn("exp_other", context._switchback_names)
        context.get_treatment("exp_other")
        # Dropping exp_other's epoch prunes the names: exp's is kept.
        self.assertNotIn("exp_other", context._switchback_names)
        self.assertIn("exp", context._switchback_names)
        self.assertIn("exp", context._switchback_epochs)
        context.get_treatment("exp")
        self.assertNotIn("exp", context._switchback_names)
        self.assertNotIn("exp", context._switchback_epochs)

    def _read_bounded(self, context, name):
        # A read on a daemon thread: a spinning handoff fails the test in
        # 10 s instead of hanging the suite.
        result = []
        thread = threading.Thread(
            target=lambda: result.append(context.get_treatment(name)),
            daemon=True)
        thread.start()
        thread.join(10)
        self.assertFalse(thread.is_alive(), "the read did not return")
        return result

    def test_a_stale_empty_route_still_resolves_the_switchback(self):
        # The name route lost the switchback: the unit path hands off and
        # the handoff resolves it on the switchback path anyway.
        context = self.create_context([switchback()])
        self.clock.now = ANCHOR + 5
        context._switchback_names = frozenset()
        self.assertEqual([EXPECTED_2_ARMS[0]],
                         self._read_bounded(context, "exp_sb"))
        self.assert_published(context, exposure(
            1, "exp_sb", EXPECTED_2_ARMS[0], ANCHOR + 5))

    def test_a_handoff_that_never_settles_serves_control_and_logs(self):
        # Neither path resolves the name under one unchanged payload (a
        # routing bug): the read gives up after a few handoffs, serves
        # control with no exposure and logs an error.
        context = self.create_context([switchback()])
        self.clock.now = ANCHOR + 5
        calls = []

        def never(name, at, now):
            calls.append(name)
            return None

        context._get_switchback_assignment = never
        self.assertEqual([0], self._read_bounded(context, "exp_sb"))
        # One direct lookup by get_treatment, then three handoffs.
        self.assertEqual(4, len(calls))
        self.assertEqual(0, context.get_pending_count())
        errors = [data for kind, data in self.logger.events
                  if kind == EventType.ERROR]
        self.assertEqual(1, len(errors))
        self.assertIn("exp_sb", str(errors[0]))

    def test_a_refresh_between_handoffs_is_not_a_stall(self):
        # Each refresh replaces the payload, so the cap counts only repeats
        # under one unchanged payload: two refreshes, then a settled read.
        context = self.create_context([switchback()])
        self.clock.now = ANCHOR + 5
        original = context._get_switchback_assignment
        calls = []

        def flaky(name, at, now):
            # Repeats twice under each of four payloads, each time below
            # the cap; the cap would give up on the third repeat in total if
            # refreshes did not reset it.
            calls.append(name)
            if len(calls) <= 8:
                if len(calls) % 2 == 0:
                    self.refresh_to(context, switchback())
                return None
            return original(name, at, now)

        context._get_switchback_assignment = flaky
        self.assertEqual([EXPECTED_2_ARMS[0]],
                         self._read_bounded(context, "exp_sb"))
        self.assertEqual(9, len(calls))
        self.assertEqual([], [data for kind, data in self.logger.events
                              if kind == EventType.ERROR])

    def test_a_handoff_stalls_after_a_refresh_still_gives_up(self):
        # One refresh during the read, then the payload stops changing:
        # the cap counts against the latest payload, so it still fires.
        context = self.create_context([switchback()])
        self.clock.now = ANCHOR + 5
        calls = []

        def refresh_once_then_never(name, at, now):
            # get_treatment's own lookup is call 1; the handoff loop's
            # first lookup (call 2) refreshes once.
            calls.append(name)
            if len(calls) == 2:
                self.refresh_to(context, switchback())
            return None

        context._get_switchback_assignment = refresh_once_then_never
        self.assertEqual([0], self._read_bounded(context, "exp_sb"))
        self.assertLessEqual(len(calls), 6)
        self.assertEqual(1, len([data for kind, data in self.logger.events
                                 if kind == EventType.ERROR]))

    def test_a_variable_walk_moves_past_a_stalled_switchback(self):
        # The give-up placeholder has no variables: a shared key's walk
        # moves on and the next candidate wins and is exposed.
        unit = unit_twin(2, "exp_unit", fullOnVariant=1, variants=[
            {"name": "A", "config": json.dumps({"sb.arm": 10})},
            {"name": "B", "config": json.dumps({"sb.arm": 11})}])
        context = self.create_context([switchback(), unit])
        self.clock.now = ANCHOR + 5
        context._get_switchback_assignment = lambda name, at, now: None
        context._switchback_names = frozenset()
        result = []
        thread = threading.Thread(target=lambda: result.append(
            context.get_variable_value("sb.arm", -1)), daemon=True)
        thread.start()
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual([11], result)
        self.assertEqual(["exp_unit"], [e[1] for e in
                                        self.published_exposures(context)])


class SwitchbackHookAndNestedReadTest(SwitchbackTestCase):
    """Queue hooks, override fills and nested reads around switchbacks."""

    def test_override_fill_never_serves_a_unit_slot_for_a_switchback(self):
        # A unit override cached for a variant the experiment lacks; a
        # refresh adds the variant, and another installs a same-name,
        # same-id switchback as the fill takes its write lock. The read
        # must resolve the switchback: no unit holdout, one exposure.
        two_arms = unit_twin(1, "exp_sb", holdoutIds=[11], variants=[
            {"name": "A", "config": json.dumps({"sb.arm": 0})}],
            split=[1.0])
        three = unit_twin(1, "exp_sb", holdoutIds=[11], variants=[
            {"name": "A", "config": json.dumps({"sb.arm": 0})},
            {"name": "B", "config": json.dumps({"sb.arm": 1})}])
        holdouts = [sb_holdout([0.1, 0.9])]
        context = self.create_context([two_arms], holdouts=holdouts,
                                      overrides={"exp_sb": 1})
        self.clock.now = ANCHOR + 5
        context.peek_treatment("exp_sb")
        self.refresh_to(context, three, holdouts=holdouts)
        lock = context.context_lock
        acquire_write = lock.acquire_write
        done = []

        def install_switchback():
            if not done:
                done.append(1)
                self.refresh_to(context, switchback(holdoutIds=[11]),
                                holdouts=holdouts)
            acquire_write()

        lock.acquire_write = install_switchback
        first = context.get_treatment("exp_sb")
        lock.acquire_write = acquire_write
        self.assertEqual([1], done)
        self.assertEqual(1, first)
        self.assertEqual(1, context.get_treatment("exp_sb"))
        self.assertEqual(["exp_sb"], [e[1] for e in
                                      self.published_exposures(context)])

    def test_a_declining_hook_keeps_the_switchback_variable_value(self):
        # A queue_exposure override returning False without queuing is a
        # telemetry decision: the variable read still returns the value.
        context = self.create_context([switchback()])
        self.clock.now = ANCHOR + 5
        calls = []

        def decline(assignment):
            calls.append(assignment.name)
            return False

        context.queue_exposure = decline
        expected = context.peek_variable_value("sb.arm", -1)
        self.assertNotEqual(-1, expected)
        self.assertEqual(expected, context.get_variable_value("sb.arm", -1))
        self.assertEqual(expected, context.get_treatment("exp_sb"))
        self.assertEqual(["exp_sb", "exp_sb"], calls)

    def test_a_hook_that_queues_then_returns_false_is_not_retried(self):
        # The hook forwards to the built-in queue, then returns False; the
        # clock crosses a period boundary inside it. The read keeps its
        # period-0 arm and queues one exposure.
        context = self.create_context([switchback()])
        original = context.queue_exposure
        calls = []

        def forward_then_false(assignment):
            calls.append(assignment.exposedAt)
            original(assignment)
            self.clock.now = ANCHOR + HOUR
            return False

        context.queue_exposure = forward_then_false
        self.clock.now = ANCHOR + HOUR - 1
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual([ANCHOR + HOUR - 1], calls)
        self.assert_published(context, exposure(
            1, "exp_sb", EXPECTED_2_ARMS[0], ANCHOR + HOUR - 1))

    def test_a_nested_read_cannot_move_the_outer_exposure_period(self):
        # A released get_assignment override that, for the outer
        # switchback, peeks another switchback after the period boundary
        # and returns the outer slot. Both read APIs carry their reading
        # per call, so they expose the outer arm in the outer read's
        # period.
        from sdk.context import Context

        class Nested(Context):
            def get_assignment(self, experiment_name, exposed_at=None):
                assignment = super().get_assignment(experiment_name,
                                                    exposed_at)
                if experiment_name == "exp_sb" and self.nest:
                    self.nest = False
                    self.clock.now = ANCHOR + HOUR
                    self.peek_treatment("exp_other")
                return assignment

        for api in ("get_treatment", "get_variable_value"):
            self.client.published.clear()
            self.clock.now = ANCHOR
            plain = self.create_context([switchback(),
                                         switchback(2, "exp_other",
                                                    variants=[
                                                        {"name": "A",
                                                         "config": None},
                                                        {"name": "B",
                                                         "config": None}])])
            context = Nested.__new__(Nested)
            context.__dict__.update(plain.__dict__)
            context.nest = True
            self.clock.now = ANCHOR + HOUR - 1
            if api == "get_treatment":
                value = context.get_treatment("exp_sb")
            else:
                value = context.get_variable_value("sb.arm", -1)
            self.assertFalse(context.nest, "the override must actually run")
            self.assertEqual(EXPECTED_2_ARMS[0], value, api)
            stamps = [(e[1], e[4]) for e in self.published_exposures(context)
                      if e[1] == "exp_sb"]
            self.assertEqual([("exp_sb", ANCHOR + HOUR - 1)], stamps, api)

    def test_a_nested_read_cannot_move_a_handed_off_exposure(self):
        # get_treatment on a unit name that a refresh turns into a
        # switchback: get_assignment hands it off at HOUR-1. A released
        # override then peeks another switchback after the boundary, which
        # replaces this thread's handoff reading, and returns the handed-off
        # slot. The read must not take that later reading: it resolves the
        # experiment afresh and exposes in one period.
        from sdk.context import Context
        other = switchback(2, "exp_other", variants=[
            {"name": "A", "config": None}, {"name": "B", "config": None}])

        class Nested(Context):
            nest = False

            def get_assignment(self, experiment_name, exposed_at=None):
                assignment = super().get_assignment(experiment_name,
                                                    exposed_at)
                if experiment_name == "exp_sb" and self.nest:
                    self.nest = False
                    self.clock.now = ANCHOR + HOUR
                    self.peek_treatment("exp_other")
                return assignment

        plain = self.create_context([unit_twin(1, "exp_sb"), other])
        context = Nested.__new__(Nested)
        context.__dict__.update(plain.__dict__)
        self.clock.now = ANCHOR + HOUR - 1
        context.peek_treatment("exp_other")
        self.refresh_to(context, switchback(), other)
        context._switchback_names = context._switchback_names - {"exp_sb"}
        context.nest = True
        value = context.get_treatment("exp_sb")
        stamps = [(e[3], e[4]) for e in self.published_exposures(context)
                  if e[1] == "exp_sb"]
        self.assertEqual(1, len(stamps))
        variant, exposed_at = stamps[0]
        self.assertIn(exposed_at, (ANCHOR + HOUR - 1, ANCHOR + HOUR))
        self.assertEqual(value, variant)
        period = (exposed_at - ANCHOR) // HOUR
        self.assertEqual(EXPECTED_2_ARMS[period], variant)

    def test_a_handed_off_historic_read_at_zero_keeps_period_zero(self):
        # A unit name a refresh turns into a switchback anchored at 0: the
        # historic get_treatment(exposed_at=0) is handed off by the unit
        # path and must resolve and expose at 0, not at the clock.
        self.clock.now = 0
        context = self.create_context([unit_twin(1, "exp_sb")])
        self.refresh_to(context, switchback(switchbackStartAt=0))
        context._switchback_names = frozenset()
        self.clock.now = HOUR
        self.assertEqual(EXPECTED_2_ARMS[0],
                         context.get_treatment("exp_sb", exposed_at=0))
        self.assert_published(context, exposure(
            1, "exp_sb", EXPECTED_2_ARMS[0], 0))

    def test_the_unit_body_never_returns_an_exposed_switchback_slot(self):
        # A unit read already past its routing check meets an exposed,
        # overridden switchback slot left under the bare name by a refresh
        # that has since restored the unit definition. The unit body must
        # hand it off (which drops the stale epoch), never return it.
        silent = switchback(1, "exp_a", unitType="other_id",
                            switchbackClusters=clusters("other_id",
                                                        CLUSTER_PATH))
        sb = switchback(2, "exp_b", switchbackStartAt=ANCHOR + HOUR)
        unit = unit_twin(2, "exp_b", variants=[
            {"name": "A", "config": json.dumps({"sb.arm": "unit A"})},
            {"name": "B", "config": json.dumps({"sb.arm": "unit B"})}])
        context = self.create_context([silent, unit], overrides={"exp_b": 1})
        self.clock.now = ANCHOR + 5
        self.refresh_to(context, silent, sb)
        context.get_treatment("exp_b")
        slot = context.assignment_cache["exp_b"]
        self.assertTrue(slot.switchback and slot.exposed.value)
        self.refresh_to(context, silent, unit)
        # The route still names exp_b while its epoch is cached; read the
        # unit body directly, as a read racing that route would.
        assignment = context.get_assignment("exp_b", _unit_only=True)
        self.assertIsNone(assignment)
        self.assertIs(slot, context.assignment_cache["exp_b"])
        resolved = context.get_assignment("exp_b")
        self.assertFalse(resolved.switchback)
        self.assertEqual({"sb.arm": "unit B"}, resolved.variables)

    def test_a_peek_walk_keeps_a_handoffs_reading_for_later_switchbacks(self):
        # exp_a, the first candidate, is a unit experiment that a refresh
        # turns into a switchback during its get_assignment: the handoff
        # resolves it at HOUR-1. exp_b, a later switchback candidate, must
        # resolve at that same reading in a peek as in a get, though the
        # clock has crossed the boundary.
        silent_a = switchback(1, "exp_a", unitType="other_id",
                              switchbackClusters=clusters("other_id",
                                                          CLUSTER_PATH))
        for api in ("peek_variable_value", "get_variable_value"):
            context = self.create_context([unit_twin(1, "exp_a"),
                                           switchback(2, "exp_b")])
            lock = context.context_lock
            acquire = lock.acquire_read
            done = []

            def refresh_on_first_unit_lock():
                if not done:
                    done.append(1)
                    self.refresh_to(context, silent_a, switchback(2, "exp_b"))
                acquire()

            lock.acquire_read = refresh_on_first_unit_lock
            readings = iter([ANCHOR + HOUR - 1])
            self.clock.millis = lambda: next(readings, ANCHOR + HOUR)
            value = getattr(context, api)("sb.arm", -1)
            del self.clock.millis
            lock.acquire_read = acquire
            self.assertEqual([1], done, api)
            self.assertEqual(EXPECTED_2_ARMS[0], value, api)

    def test_revalidation_records_only_the_attribute_state_it_checked(self):
        # The audience matcher, checking tier=gold, sets tier=silver before
        # returning gold's result. The slot must not be recorded as checked
        # against silver: the next exposing read re-checks and moves the
        # unit out of the strict audience.
        from sdk.audience_matcher import AudienceMatcher as Matcher

        class Rewriting(Matcher):
            context = None
            rewrite = False

            def evaluate(self, audience, attributes):
                result = super().evaluate(audience, attributes)
                if self.rewrite:
                    self.rewrite = False
                    self.context.set_attribute("tier", "silver")
                return result

        matcher = Rewriting(DefaultAudienceDeserializer())
        context = self.create_context(
            [switchback(audience=STRICT_GOLD_AUDIENCE, audienceStrict=True)],
            attributes={"tier": "gold"}, audience_matcher=matcher)
        matcher.context = context
        self.clock.now = ANCHOR + 5
        self.assertEqual(EXPECTED_2_ARMS[0], context.peek_treatment("exp_sb"))
        context.set_attribute("tier", "gold")
        matcher.rewrite = True
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        slot = context.assignment_cache[("exp_sb", 0)]
        self.assertLess(slot.attrs_seq, context._attrs_seq)
        self.assertEqual(0, context.peek_treatment("exp_sb"))


class SwitchbackOverrideAndHookTest(SwitchbackTestCase):
    def test_all_read_apis_consult_a_switchback_assignment_override(self):
        import copy
        from sdk.context import Context

        class Customized(Context):
            def get_assignment(self, name, exposed_at=None):
                self.calls.append(name)
                result = copy.copy(super().get_assignment(name, exposed_at))
                result.variant = 1
                result.variables = {"sb.arm": 99}
                return result

        for api in ("get_treatment", "peek_treatment", "get_variable_value",
                    "peek_variable_value"):
            self.clock.now = ANCHOR + 5
            context = self.subclass_context(Customized, [switchback()])
            context.calls = []
            if "variable" in api:
                self.assertEqual(99, getattr(context, api)("sb.arm", -1))
            else:
                self.assertEqual(1, getattr(context, api)("exp_sb"))
            self.assertEqual(["exp_sb"], context.calls, api)
            events = self.published_exposures(context)
            self.assertEqual([] if api.startswith("peek") else [1],
                             [e[3] for e in events], api)

    def test_exposed_switchback_calls_a_forwarding_hook_only_once(self):
        context = self.create_context([switchback()])
        self.clock.now = ANCHOR + 5
        queue = context.queue_exposure
        calls = []

        def hook(assignment):
            calls.append(assignment)
            return queue(assignment)

        context.queue_exposure = hook
        for _ in range(5):
            context.get_treatment("exp_sb")
        self.assertEqual(1, len(calls))
        self.assertEqual(1, len(self.published_exposures(context)))

    def test_a_slot_retired_before_hook_entry_is_not_offered(self):
        context = self.create_context([switchback()], units={},
                                      overrides={"exp_sb": 1})
        self.clock.now = ANCHOR + 5
        slot = context.get_assignment("exp_sb")
        context.set_unit(UNIT_TYPE, UID)
        self.assertTrue(slot.retired)
        queue = context.queue_exposure
        calls = []

        def hook(assignment):
            calls.append(assignment)
            return queue(assignment)

        context.queue_exposure = hook
        self.assertFalse(context._expose_at(slot, ANCHOR + 5))
        self.assertEqual([], calls)
        self.assertEqual(1, context.get_treatment("exp_sb"))
        self.assertEqual(1, len(calls))
        self.assertEqual(1, len(self.published_exposures(context)))

    def test_revalidation_stamp_precedes_rule_callbacks(self):
        class Rewriting(AudienceMatcher):
            rewrite = False
            calls = 0

            def evaluate_parsed_rules(self, *args, **kwargs):
                self.calls += 1
                result = super().evaluate_parsed_rules(*args, **kwargs)
                if self.rewrite:
                    self.rewrite = False
                    self.context.set_attribute("tier", "silver")
                return result

        matcher = Rewriting(DefaultAudienceDeserializer())
        rules = json.dumps({"rules": [{
            "type": "assign", "environments": [], "variant": 1,
            "condition": {"filter": [
                {"eq": [{"var": "vip"}, {"value": True}]}]}}]})
        context = self.create_context(
            [switchback(assignmentRules=rules)],
            attributes={"tier": "gold"}, audience_matcher=matcher)
        matcher.context = context
        self.clock.now = ANCHOR + 5
        context.peek_treatment("exp_sb")
        context.set_attribute("tier", "gold")
        matcher.rewrite = True
        context.get_treatment("exp_sb")
        slot = context.assignment_cache[("exp_sb", 0)]
        self.assertLess(slot.attrs_seq, context._attrs_seq)
        calls = matcher.calls
        context.peek_treatment("exp_sb")
        self.assertGreater(matcher.calls, calls)

    def test_intact_handoff_time_is_not_discarded_when_clock_advances(self):
        from sdk.context import Context

        class Advancing(Context):
            def get_assignment(self, name, exposed_at=None):
                result = super().get_assignment(name, exposed_at)
                self.called = True
                self.clock.now = ANCHOR + HOUR
                return result

        context = self.subclass_context(Advancing, [switchback()])
        context._switchback_names = frozenset()
        self.clock.now = ANCHOR + HOUR - 1
        value = context.get_treatment("exp_sb")
        self.assertTrue(context.called)
        self.assertEqual(EXPECTED_2_ARMS[0], value)
        self.assertEqual([(value, ANCHOR + HOUR - 1)],
                         [(e[3], e[4]) for e in
                          self.published_exposures(context)])

    def test_nested_variable_handoff_reresolves_when_its_time_is_lost(self):
        from sdk.context import Context

        class Nested(Context):
            nest = True

            def get_assignment(self, name, exposed_at=None):
                result = super().get_assignment(name, exposed_at)
                if name == "exp_sb" and self.nest:
                    self.nest = False
                    self.clock.now = ANCHOR + HOUR
                    self.peek_treatment("exp_other")
                return result

        other = switchback(5, "exp_other", variants=[
            {"name": "A", "config": None}, {"name": "B", "config": None}])
        context = self.subclass_context(Nested, [switchback(), other])
        context._switchback_names -= {"exp_sb"}
        self.clock.now = ANCHOR + HOUR - 1
        value = context.get_variable_value("sb.arm", -1)
        self.assertFalse(context.nest)
        # The override's read has its own scope, so the nested peek cannot
        # take the returned slot's reading: it is served and exposed in the
        # period it was looked up in.
        self.assertEqual(EXPECTED_2_ARMS[0], value)
        self.assertEqual([(value, ANCHOR + HOUR - 1)],
                         [(e[3], e[4]) for e in
                          self.published_exposures(context)])

    def test_later_unit_override_handoff_uses_the_walks_reading(self):
        from sdk.context import Context

        class Later(Context):
            called = False

            def get_assignment(self, name, exposed_at=None):
                if name == "exp_b":
                    self.called = True
                    self.clock.now = ANCHOR + HOUR
                return super().get_assignment(name, exposed_at)

        silent = switchback(1, "exp_a", unitType="other_id",
                            switchbackClusters=clusters("other_id", CLUSTER_PATH))
        context = self.subclass_context(Later, [silent, switchback(2, "exp_b")])
        context._switchback_names -= {"exp_b"}
        self.clock.now = ANCHOR + HOUR - 1
        value = context.get_variable_value("sb.arm", -1)
        self.assertTrue(context.called)
        self.assertEqual(EXPECTED_2_ARMS[0], value)
        self.assertEqual([(value, ANCHOR + HOUR - 1)],
                         [(e[3], e[4]) for e in
                          self.published_exposures(context)])


class SwitchbackOverrideConventionTest(SwitchbackTestCase):
    def test_keyword_compatible_overrides_keep_the_released_convention(self):
        # 0.4.0 called get_assignment(name) in variable walks and
        # get_assignment(name, exposed_at=...) in treatment reads, so an
        # override taking exposed_at keyword-only, or **kwargs, worked
        # through every read API. It must on a switchback too.
        from sdk.context import Context

        class KeywordOnly(Context):
            def get_assignment(self, name, *, exposed_at=None):
                self.calls.append((name, exposed_at))
                return super().get_assignment(name, exposed_at=exposed_at)

        class Kwargs(Context):
            def get_assignment(self, name, **kwargs):
                self.calls.append((name, kwargs.get("exposed_at")))
                return super().get_assignment(name, **kwargs)

        for cls in (KeywordOnly, Kwargs):
            for api in ("get_treatment", "peek_treatment",
                        "get_variable_value", "peek_variable_value"):
                self.clock.now = ANCHOR + 5
                context = self.subclass_context(cls, [switchback()])
                context.calls = []
                if "variable" in api:
                    value = getattr(context, api)("sb.arm", -1)
                else:
                    value = getattr(context, api)("exp_sb")
                self.assertEqual(EXPECTED_2_ARMS[0], value, (cls, api))
                self.assertEqual([("exp_sb", None)], context.calls,
                                 (cls, api))
            context = self.subclass_context(cls, [switchback()])
            context.calls = []
            context.get_treatment("exp_sb", exposed_at=ANCHOR + 7)
            self.assertEqual([("exp_sb", ANCHOR + 7)], context.calls, cls)

    def test_warm_switchback_reads_never_reparse_the_definition(self):
        # The installed definition (paths, allow-list, identity) is parsed
        # once per payload; warm reads of a cached period slot parse none.
        from unittest import mock
        from sdk import context as context_module
        context = self.create_context([switchback()])
        self.clock.now = ANCHOR + 5
        context.get_treatment("exp_sb")
        installed = context_module._Switchback.installed
        calls = []

        def counted(experiment):
            calls.append(experiment)
            return installed(experiment)

        with mock.patch.object(context_module._Switchback, "installed",
                               counted):
            for _ in range(10):
                context.get_treatment("exp_sb")
                context.peek_treatment("exp_sb")
                context.get_variable_value("sb.arm", -1)
                context.peek_variable_value("sb.arm", -1)
        self.assertEqual([], calls)


class SwitchbackSlotStateTest(SwitchbackTestCase):
    def test_treatment_passes_exposed_at_to_a_required_parameter(self):
        # 0.4.0's get_treatment always called get_assignment(name,
        # exposed_at=exposed_at), None included: an override requiring the
        # parameter worked with get_treatment, on a switchback too.
        from sdk.context import Context

        class Required(Context):
            def get_assignment(self, name, exposed_at):
                self.calls.append((name, exposed_at))
                return super().get_assignment(name, exposed_at)

        self.clock.now = ANCHOR + 5
        context = self.subclass_context(Required, [switchback()])
        context.calls = []
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual([("exp_sb", None)], context.calls)
        self.assertEqual(EXPECTED_2_ARMS[0],
                         context.get_treatment("exp_sb", exposed_at=ANCHOR))
        self.assertEqual(("exp_sb", ANCHOR), context.calls[-1])

    def test_an_identity_change_in_id_or_iteration_exposes_again(self):
        # Java sameSwitchbackIdentity compares id and iteration: a refresh
        # that changes either starts a new epoch, which is exposed again in
        # the same period.
        for change in ({"iteration": 2}, {"id": 7}):
            self.client.published.clear()
            self.clock.now = ANCHOR + 5
            context = self.create_context([switchback()])
            context.get_treatment("exp_sb")
            self.assertEqual(1, len(self.published_exposures(context)),
                             change)
            self.refresh_to(context, switchback(**change))
            self.clock.now = ANCHOR + 6
            context.get_treatment("exp_sb")
            published = self.published_exposures(context)
            self.assertEqual(1, len(published), change)
            self.assertEqual(ANCHOR + 6, published[0][4], change)

    def test_peeks_and_variable_reads_call_an_override_with_the_name(self):
        # 0.4.0's variable walk and peek_treatment called get_assignment
        # with the name alone, so an override taking only the name worked
        # with them; it must on a switchback too.
        from sdk.context import Context

        class NameOnly(Context):
            def get_assignment(self, name):
                self.calls.append(name)
                return super().get_assignment(name)

        for api, args in (("peek_variable_value", ("sb.arm", -1)),
                          ("get_variable_value", ("sb.arm", -1)),
                          ("peek_treatment", ("exp_sb",))):
            self.clock.now = ANCHOR + 5
            context = self.subclass_context(NameOnly, [switchback()])
            context.calls = []
            self.assertEqual(EXPECTED_2_ARMS[0],
                             getattr(context, api)(*args), api)
            self.assertEqual(["exp_sb"], context.calls, api)

    def test_a_new_slot_records_the_attribute_state_it_was_resolved_at(self):
        # A new period slot stamps the attribute sequence it was resolved
        # against, so its first reads do not re-check the rules.
        matcher = CountingAudienceMatcher()
        context = self.create_context(
            [switchback(assignmentRules=ASSIGN_VARIANT_1_TO_US)],
            attributes={"country": "US"}, audience_matcher=matcher)
        self.clock.now = ANCHOR + 5
        for _ in range(5):
            self.assertEqual(1, context.peek_treatment("exp_sb"))
        self.assertEqual(1, matcher.rule_evaluations)

    def test_a_non_finite_exposed_at_serves_silent_control(self):
        # inf, -inf and nan select no period and are no exposure time: the
        # switchback serves control and records nothing, on every route,
        # even where the cluster's draw (arm 1 for key "0" in period 0) or
        # full-on would otherwise serve and expose.
        self.assertEqual(1, draw("0", 0, 2))
        cases = (
            ("draw", {}, {CLUSTER_PATH: "0"}),
            ("full-on", {"fullOnVariant": 1}, {}),
        )
        for label, fields, attributes in cases:
            for exposed_at in (float("inf"), float("-inf"), float("nan")):
                case = (label, exposed_at)
                self.clock.now = ANCHOR + 5
                context = self.create_context([switchback(**fields)],
                                              attributes=attributes)
                self.assertEqual(0, context.get_treatment(
                    "exp_sb", exposed_at=exposed_at), case)
                self.assertEqual(0, context.get_pending_count(), case)
                # A unit read handed off to the switchback path too.
                context._switchback_names = frozenset()
                self.assertEqual(0, context.get_treatment(
                    "exp_sb", exposed_at=exposed_at), case)
                self.assertEqual(0, context.get_pending_count(), case)
                # A finite time still serves the draw or full-on.
                self.assertEqual(1, context.get_treatment(
                    "exp_sb", exposed_at=ANCHOR + 5), case)
                self.assertEqual(1, context.get_pending_count(), case)

    def test_the_period_of_a_non_finite_time_is_none(self):
        # _Switchback.period itself rejects non-finite floats (the read
        # paths stop them earlier; this keeps the helper total).
        context = self.create_context([switchback()])
        definition = context.get_experiment("exp_sb").switchback
        for now in (float("inf"), float("-inf"), float("nan")):
            self.assertIsNone(definition.period(now), now)
        self.assertEqual(0, definition.period(ANCHOR + 0.5))

    def test_an_override_chooses_the_time_it_passes_to_super(self):
        # A released get_assignment override that passes its own exposed_at
        # to super() selects that period, and the exposure is stamped with
        # it, whatever the clock says.
        from sdk.context import Context

        class Pinned(Context):
            def get_assignment(self, name, exposed_at=None):
                if exposed_at is None:
                    exposed_at = ANCHOR + 7
                return super().get_assignment(name, exposed_at=exposed_at)

        self.assertNotEqual(EXPECTED_2_ARMS[0], EXPECTED_2_ARMS[1])
        for api in ("get_treatment", "get_variable_value"):
            self.client.published.clear()
            # The cluster attribute is set before the pinned time; the read
            # itself happens in period 1.
            self.clock.now = ANCHOR
            context = self.subclass_context(Pinned, [switchback()])
            self.clock.now = ANCHOR + HOUR + 5
            if api == "get_treatment":
                value = context.get_treatment("exp_sb")
            else:
                value = context.get_variable_value("sb.arm", -1)
            self.assertEqual(EXPECTED_2_ARMS[0], value, api)
            self.assertEqual([(EXPECTED_2_ARMS[0], ANCHOR + 7)],
                             [(e[3], e[4]) for e in
                              self.published_exposures(context)], api)

    def test_a_same_name_nested_peek_reads_its_own_period(self):
        # An override resolves exp_sb just before the boundary, then peeks
        # exp_sb just after it: the peek is its own read, in period 1; the
        # outer read keeps period 0 for its value and its exposure.
        from sdk.context import Context

        class Nested(Context):
            peeked = None

            def get_assignment(self, name, exposed_at=None):
                result = super().get_assignment(name, exposed_at)
                if self.peeked is None:
                    self.peeked = []
                    self.clock.now = ANCHOR + HOUR
                    self.peeked.append(self.peek_treatment(name))
                return result

        self.clock.now = ANCHOR + HOUR - 1
        context = self.subclass_context(Nested, [switchback()])
        value = context.get_treatment("exp_sb")
        self.assertEqual([EXPECTED_2_ARMS[1]], context.peeked)
        self.assertEqual(EXPECTED_2_ARMS[0], value)
        self.assertEqual([(EXPECTED_2_ARMS[0], ANCHOR + HOUR - 1)],
                         [(e[3], e[4]) for e in
                          self.published_exposures(context)])

    def test_a_float_exposed_at_is_floored_into_its_period(self):
        context = self.create_context([switchback()])
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment(
            "exp_sb", exposed_at=ANCHOR + HOUR - 0.5))


class SwitchbackOverrideTimingTest(SwitchbackTestCase):
    def test_subclass_peek_on_unit_experiment_makes_no_switchback_state(self):
        # A peek through a get_assignment override keeps 0.4.0's path for a
        # unit experiment: no switchback state, no timing scope.
        from sdk.context import Context

        class Sub(Context):
            def get_assignment(self, name, exposed_at=None):
                return super().get_assignment(name, exposed_at)

        context = self.subclass_context(Sub, [unit_twin(1, "exp_unit")])
        context.peek_treatment("exp_unit")
        self.assertNotIn("_switchback_read", vars(context))

    def test_copying_override_exposes_at_the_time_it_chose(self):
        # An override returning a copy of super()'s slot, at a time it
        # chose: the exposure is stamped with that time, so the collector
        # sees the variant in the period that served it.
        import copy
        from sdk.context import Context

        class PinnedCopy(Context):
            def get_assignment(self, name, exposed_at=None):
                if exposed_at is None:
                    exposed_at = ANCHOR + 7
                return copy.copy(super().get_assignment(
                    name, exposed_at=exposed_at))

        for api in ("get_treatment", "get_variable_value"):
            self.client.published.clear()
            self.clock.now = ANCHOR
            context = self.subclass_context(PinnedCopy, [switchback()])
            self.clock.now = ANCHOR + HOUR + 5
            if api == "get_treatment":
                value = context.get_treatment("exp_sb")
            else:
                value = context.get_variable_value("sb.arm", -1)
            self.assertEqual(EXPECTED_2_ARMS[0], value, api)
            self.assertEqual([(EXPECTED_2_ARMS[0], ANCHOR + 7)],
                             [(e[3], e[4]) for e in
                              self.published_exposures(context)], api)

    def test_a_walk_handoff_through_a_pinning_override_uses_its_time(self):
        # exp_a (a silent switchback) sets the walk's reading in period 1.
        # exp_b, a unit experiment by name, has become a switchback; the
        # override resolves it at the time it pins (period 0), and the walk
        # exposes it at that time.
        from sdk.context import Context

        class Pinned(Context):
            def get_assignment(self, name, exposed_at=None):
                if name == "exp_b" and exposed_at is None:
                    exposed_at = ANCHOR + 7
                return super().get_assignment(name, exposed_at=exposed_at)

        silent = switchback(1, "exp_a", unitType="other_id",
                            switchbackClusters=clusters("other_id",
                                                        CLUSTER_PATH))
        self.clock.now = ANCHOR
        context = self.subclass_context(Pinned,
                                        [silent, switchback(2, "exp_b")])
        context._switchback_names = context._switchback_names - {"exp_b"}
        self.clock.now = ANCHOR + HOUR + 5
        self.assertEqual(EXPECTED_2_ARMS[0],
                         context.get_variable_value("sb.arm", -1))
        self.assertEqual([("exp_b", EXPECTED_2_ARMS[0], ANCHOR + 7)],
                         [(e[1], e[3], e[4]) for e in
                          self.published_exposures(context)])

    def test_override_returning_another_period_slot_exposes_at_its_reading(self):
        # The override resolves the current slot, then another period's slot
        # of the same experiment, and returns the first: its exposure is at
        # the read's reading, not at the other slot's time.
        from sdk.context import Context

        class PeekThenReturn(Context):
            def get_assignment(self, name, exposed_at=None):
                current = super().get_assignment(name, exposed_at=exposed_at)
                super().get_assignment(name, exposed_at=ANCHOR + 7)
                return current

        self.clock.now = ANCHOR
        context = self.subclass_context(PeekThenReturn, [switchback()])
        self.clock.now = ANCHOR + HOUR + 5
        value = context.get_treatment("exp_sb")
        self.assertEqual(EXPECTED_2_ARMS[1], value)
        self.assertEqual([(EXPECTED_2_ARMS[1], ANCHOR + HOUR + 5)],
                         [(e[3], e[4]) for e in
                          self.published_exposures(context)])

    def test_an_override_returning_an_earlier_lookup_exposes_at_its_time(self):
        # Outer read in period 1; the override looks up period 0, then
        # period 2, and returns (a copy of) the period-0 slot: the read
        # serves period 0's arm and exposes it at the period-0 time.
        import copy
        from sdk.context import Context

        class TwoLookups(Context):
            copying = False

            def get_assignment(self, name, exposed_at=None):
                first = super().get_assignment(name, exposed_at=ANCHOR + 7)
                super().get_assignment(name, exposed_at=ANCHOR + 2 * HOUR + 9)
                return copy.copy(first) if self.copying else first

        self.assertNotEqual(EXPECTED_2_ARMS[0], EXPECTED_2_ARMS[1])
        for copying in (False, True):
            for api in ("get_treatment", "get_variable_value"):
                case = (copying, api)
                self.client.published.clear()
                self.clock.now = ANCHOR
                context = self.subclass_context(TwoLookups, [switchback()])
                context.copying = copying
                self.clock.now = ANCHOR + HOUR + 5
                if api == "get_treatment":
                    value = context.get_treatment("exp_sb")
                else:
                    value = context.get_variable_value("sb.arm", -1)
                self.assertEqual(EXPECTED_2_ARMS[0], value, case)
                self.assertEqual([(EXPECTED_2_ARMS[0], ANCHOR + 7)],
                                 [(e[3], e[4]) for e in
                                  self.published_exposures(context)], case)

    def test_a_refresh_before_the_write_side_rechecks_a_non_finite_time(self):
        # The read side sees exp_sb as a unit experiment (a former
        # switchback, epoch cached); a refresh installs an eligible full-on
        # switchback before the write side. inf still serves silent control.
        context = self.create_context([switchback()])
        self.clock.now = ANCHOR + 5
        context.get_treatment("exp_sb")
        context.publish()
        self.client.published.clear()
        self.refresh_to(context, unit_twin(1, "exp_sb"))
        lock = context.context_lock
        acquire_write = lock.acquire_write
        done = []

        def install_on_write():
            if not done:
                done.append(1)
                self.refresh_to(context, switchback(fullOnVariant=1,
                                                    iteration=2))
            acquire_write()

        lock.acquire_write = install_on_write
        value = context.get_treatment("exp_sb", exposed_at=float("inf"))
        lock.acquire_write = acquire_write
        self.assertEqual([1], done)
        self.assertEqual(0, value)
        self.assertEqual(0, context.get_pending_count())

    def test_a_non_finite_time_never_reuses_a_cached_bare_slot(self):
        # A pending or unservable schedule caches its slot under the bare
        # name, the key a non-finite time maps to: a later non-finite read
        # must still serve silent control and queue nothing.
        cases = (
            ("pending full-on", {"fullOnVariant": 1}, ANCHOR - 5, {}),
            ("unservable full-on",
             {"fullOnVariant": 1, "switchbackPeriodMs": 0}, ANCHOR + 5, {}),
            ("pending override", {}, ANCHOR - 5, {"exp_sb": 1}),
        )
        for label, fields, now, overrides in cases:
            for value in (math.inf, -math.inf, math.nan):
                case = (label, value)
                self.clock.now = now
                context = self.create_context([switchback(**fields)],
                                              overrides=overrides)
                self.assertEqual(1, context.peek_treatment("exp_sb"), case)
                self.assertEqual(0, context.get_treatment(
                    "exp_sb", exposed_at=value), case)
                self.assertEqual(0, context.get_pending_count(), case)

    def test_an_override_with_a_non_finite_time_queues_nothing(self):
        # Through a get_assignment override too, for each non-finite value.
        from sdk.context import Context

        class Pass(Context):
            def get_assignment(self, name, exposed_at=None):
                return super().get_assignment(name, exposed_at=exposed_at)

        for value in (math.inf, -math.inf, math.nan):
            self.clock.now = ANCHOR + 5
            context = self.subclass_context(Pass, [switchback()],
                                            overrides={"exp_sb": 1})
            self.assertEqual(0, context.get_treatment(
                "exp_sb", exposed_at=value), value)
            self.assertEqual(0, context.get_pending_count(), value)

    def test_the_last_lookup_of_the_returned_slot_sets_its_time(self):
        # Two lookups of the same period slot at different times: the one
        # that produced the returned result is the latest, so its time
        # stamps the exposure.
        from sdk.context import Context

        class Twice(Context):
            def get_assignment(self, name, exposed_at=None):
                super().get_assignment(name, exposed_at=ANCHOR + 7)
                return super().get_assignment(name, exposed_at=ANCHOR + 9)

        self.clock.now = ANCHOR
        context = self.subclass_context(Twice, [switchback()])
        self.clock.now = ANCHOR + HOUR + 5
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual([(EXPECTED_2_ARMS[0], ANCHOR + 9)],
                         [(e[3], e[4]) for e in
                          self.published_exposures(context)])

    def test_a_stale_override_time_never_stamps_another_slot(self):
        # An override lookup of exp_a at a pinned time leaves its record;
        # a later read of exp_b must expose at its own reading.
        from sdk.context import Context

        class Pinned(Context):
            def get_assignment(self, name, exposed_at=None):
                if name == "exp_a" and exposed_at is None:
                    exposed_at = ANCHOR + 7
                return super().get_assignment(name, exposed_at=exposed_at)

        self.clock.now = ANCHOR
        context = self.subclass_context(Pinned, [
            switchback(1, "exp_a", variants=[
                {"name": "A", "config": None},
                {"name": "B", "config": None}]),
            switchback(2, "exp_b")])
        self.clock.now = ANCHOR + HOUR + 5
        context.peek_treatment("exp_a")
        context._switchback_names = context._switchback_names - {"exp_b"}
        value = context.get_treatment("exp_b")
        self.assertEqual([("exp_b", value, ANCHOR + HOUR + 5)],
                         [(e[1], e[3], e[4]) for e in
                          self.published_exposures(context)])


class SwitchbackSlotReplacementTest(SwitchbackTestCase):
    def test_a_same_period_replacement_keeps_the_returned_slots_time(self):
        # Strict audience. The override resolves arm-1's slot (gold) at +7,
        # sets tier=silver at +800, resolves the replacement slot (strict
        # mismatch, arm 0) at +900, and returns the first (or a copy). The
        # read serves and exposes the first slot, at +7 with its audience
        # result, not at the replacement's time.
        import copy
        from sdk.context import Context

        class Replace(Context):
            copying = False

            def get_assignment(self, name, exposed_at=None):
                first = super().get_assignment(
                    name, exposed_at=ANCHOR + HOUR + 7)
                self.clock.now = ANCHOR + HOUR + 800
                self.set_attribute("tier", "silver")
                super().get_assignment(name, exposed_at=ANCHOR + HOUR + 900)
                return copy.copy(first) if self.copying else first

        for copying in (False, True):
            for api in ("get_treatment", "get_variable_value"):
                case = (copying, api)
                self.client.published.clear()
                self.clock.now = ANCHOR + HOUR + 5
                context = self.subclass_context(
                    Replace, [switchback(audience=STRICT_GOLD_AUDIENCE,
                                         audienceStrict=True)],
                    attributes={"tier": "gold"})
                context.copying = copying
                if api == "get_treatment":
                    value = context.get_treatment("exp_sb")
                else:
                    value = context.get_variable_value("sb.arm", -1)
                self.assertEqual(EXPECTED_2_ARMS[1], value, case)
                published = [(e[3], e[4], e[10]) for e in
                             self.published_exposures(context)]
                self.assertEqual([(EXPECTED_2_ARMS[1], ANCHOR + HOUR + 7,
                                   False)], published, case)

    def test_one_candidates_explicit_time_never_sets_the_walks_period(self):
        # exp_a is a unit name refreshed into a silent switchback; the
        # override pins it at +7 (period 0). exp_b, the next candidate,
        # resolves at the walk's clock reading (period 1), not at +7.
        from sdk.context import Context

        class PinA(Context):
            def get_assignment(self, name, exposed_at=None):
                if name == "exp_a" and exposed_at is None:
                    exposed_at = ANCHOR + 7
                return super().get_assignment(name, exposed_at=exposed_at)

        silent = switchback(1, "exp_a", unitType="other_id",
                            switchbackClusters=clusters("other_id",
                                                        CLUSTER_PATH))
        self.clock.now = ANCHOR
        context = self.subclass_context(PinA, [silent,
                                               switchback(2, "exp_b")])
        context._switchback_names = context._switchback_names - {"exp_a"}
        self.clock.now = ANCHOR + HOUR + 5
        self.assertEqual(EXPECTED_2_ARMS[1],
                         context.get_variable_value("sb.arm", -1))
        self.assertEqual([("exp_b", EXPECTED_2_ARMS[1], ANCHOR + HOUR + 5)],
                         [(e[1], e[3], e[4]) for e in
                          self.published_exposures(context)])

    def test_a_copy_of_a_retired_slot_is_never_exposed(self):
        # An override for arm 1 with no linked unit: the override copies
        # super()'s slot, then set_unit retires that slot, and it returns
        # the copy. Original or copy, only the exposure under store_id is
        # published.
        import copy
        from sdk.context import Context

        class CopyThenSetUnit(Context):
            copying = False

            def get_assignment(self, name, exposed_at=None):
                result = super().get_assignment(name, exposed_at)
                if UNIT_TYPE not in self.units:
                    snapshot = copy.copy(result) if self.copying else result
                    self.set_unit(UNIT_TYPE, UID)
                    return snapshot
                return copy.copy(result) if self.copying else result

        for copying in (False, True):
            self.client.published.clear()
            self.clock.now = ANCHOR + 5
            context = self.subclass_context(CopyThenSetUnit, [switchback()],
                                            units={},
                                            overrides={"exp_sb": 1})
            context.copying = copying
            self.assertEqual(1, context.get_treatment("exp_sb"), copying)
            self.assertEqual(1, context.get_treatment("exp_sb"), copying)
            self.assertEqual([(UNIT_TYPE, 1)],
                             [(e[2], e[3]) for e in
                              self.published_exposures(context)], copying)


class SwitchbackHandoffExplicitTimeTest(SwitchbackTestCase):
    def test_a_handed_off_candidates_explicit_time_is_its_exposure_time(self):
        # exp_sb is routed as a unit (a refresh made it a switchback) and
        # the override pins it at +7: it wins the key and is exposed at
        # +7, whether it returns the slot or a copy. A second lookup of the
        # same period slot at +9 makes +9 that slot's latest lookup.
        import copy
        from sdk.context import Context

        class Pin(Context):
            copying = False
            nesting = False

            def get_assignment(self, name, exposed_at=None):
                if exposed_at is None:
                    exposed_at = ANCHOR + 7
                result = super().get_assignment(name, exposed_at=exposed_at)
                if self.nesting:
                    super().get_assignment(name, exposed_at=ANCHOR + 9)
                return copy.copy(result) if self.copying else result

        for copying in (False, True):
            for nesting in (False, True):
                case = (copying, nesting)
                self.client.published.clear()
                self.clock.now = ANCHOR
                context = self.subclass_context(Pin, [switchback()])
                context.copying, context.nesting = copying, nesting
                context._switchback_names = frozenset()
                self.clock.now = ANCHOR + HOUR + 5
                self.assertEqual(EXPECTED_2_ARMS[0],
                                 context.get_variable_value("sb.arm", -1),
                                 case)
                expected = ANCHOR + 9 if nesting else ANCHOR + 7
                self.assertEqual([("exp_sb", EXPECTED_2_ARMS[0], expected)],
                                 [(e[1], e[3], e[4]) for e in
                                  self.published_exposures(context)], case)

    def test_a_copy_of_an_earlier_lookup_keeps_that_lookups_time(self):
        # The override copies the slot after looking it up at +7, looks the
        # same slot up again at +9, and returns the copy: the copy is
        # exposed at +7. Returning the slot itself exposes at +9.
        import copy
        from sdk.context import Context

        class EarlierCopy(Context):
            copying = True

            def get_assignment(self, name, exposed_at=None):
                first = super().get_assignment(name, exposed_at=ANCHOR + 7)
                saved = copy.copy(first) if self.copying else first
                super().get_assignment(name, exposed_at=ANCHOR + 9)
                return saved

        for copying, expected in ((True, ANCHOR + 7), (False, ANCHOR + 9)):
            for api in ("get_treatment", "get_variable_value"):
                case = (copying, api)
                self.client.published.clear()
                self.clock.now = ANCHOR
                context = self.subclass_context(EarlierCopy, [switchback()])
                context.copying = copying
                self.clock.now = ANCHOR + HOUR + 5
                if api == "get_treatment":
                    value = context.get_treatment("exp_sb")
                else:
                    value = context.get_variable_value("sb.arm", -1)
                self.assertEqual(EXPECTED_2_ARMS[0], value, case)
                self.assertEqual([(EXPECTED_2_ARMS[0], expected)],
                                 [(e[3], e[4]) for e in
                                  self.published_exposures(context)], case)

    def test_a_hook_is_never_offered_a_copy_of_a_retired_slot(self):
        # The override copies super()'s no-linked-unit override slot, then
        # set_unit retires the slot, and it returns the copy: a recording
        # queue_exposure override is offered only the live exposure.
        import copy
        from sdk.context import Context

        class CopyThenSetUnit(Context):
            def get_assignment(self, name, exposed_at=None):
                result = super().get_assignment(name, exposed_at)
                if UNIT_TYPE not in self.units:
                    snapshot = copy.copy(result)
                    self.set_unit(UNIT_TYPE, UID)
                    return snapshot
                return copy.copy(result)

        self.clock.now = ANCHOR + 5
        context = self.subclass_context(CopyThenSetUnit, [switchback()],
                                        units={}, overrides={"exp_sb": 1})
        queue = context.queue_exposure
        offered = []

        def record(assignment):
            offered.append(assignment.unit_type)
            return queue(assignment)

        context.queue_exposure = record
        self.assertEqual(1, context.get_treatment("exp_sb"))
        self.assertEqual(1, context.get_treatment("exp_sb"))
        self.assertEqual([UNIT_TYPE], offered)
        self.assertEqual([(UNIT_TYPE, 1)],
                         [(e[2], e[3]) for e in
                          self.published_exposures(context)])


class SwitchbackScopedCopyTest(SwitchbackTestCase):
    def test_a_copy_keeps_its_scoped_time_across_other_lookups(self):
        import copy
        from sdk.context import Context

        class Pin(Context):
            inner = False

            def get_assignment(self, name, exposed_at=None):
                if self.inner:
                    return super().get_assignment(name, exposed_at=ANCHOR + 15)
                result = super().get_assignment(name, exposed_at=ANCHOR + 7)
                if self.order == "before_copy":
                    super().get_assignment(name, exposed_at=ANCHOR + 20)
                self.inner = True
                try:
                    if self.mode == "nested":
                        self.peek_treatment(name)
                    else:
                        outcome = Future()

                        def peek():
                            try:
                                outcome.set_result(self.peek_treatment(name))
                            except BaseException as error:
                                outcome.set_exception(error)

                        worker = threading.Thread(target=peek, daemon=True)
                        worker.start()
                        worker.join(timeout=5)
                        outcome.result(timeout=0)
                finally:
                    self.inner = False
                saved = result if self.order == "original" else copy.copy(result)
                if self.order in ("original", "after_copy", "copy_again"):
                    super().get_assignment(name, exposed_at=ANCHOR + 20)
                elif self.order == "other_slot":
                    super().get_assignment(name, exposed_at=ANCHOR + HOUR + 9)
                return copy.copy(saved) if self.order == "copy_again" else saved

        for mode in ("nested", "thread"):
            for order, expected in (("original", 20), ("before_copy", 20),
                                    ("after_copy", 7), ("copy_again", 7),
                                    ("other_slot", 7)):
                for api in ("get_treatment", "get_variable_value"):
                    with self.subTest(mode=mode, order=order, api=api):
                        self.client.published.clear()
                        self.clock.now = ANCHOR
                        context = self.subclass_context(Pin, [switchback()])
                        context.mode, context.order = mode, order
                        self.clock.now = ANCHOR + HOUR + 5
                        if api == "get_treatment":
                            value = context.get_treatment("exp_sb")
                        else:
                            value = context.get_variable_value("sb.arm", -1)
                        self.assertEqual(EXPECTED_2_ARMS[0], value)
                        self.assertEqual(
                            [("exp_sb", EXPECTED_2_ARMS[0], ANCHOR + expected)],
                            [(e[1], e[3], e[4]) for e in
                             self.published_exposures(context)])

    def test_a_saved_copy_does_not_transfer_time_to_a_later_read(self):
        import copy
        from sdk.context import Context

        class Save(Context):
            saved = None

            def get_assignment(self, name, exposed_at=None):
                if self.saved is None:
                    self.saved = copy.copy(super().get_assignment(
                        name, exposed_at=ANCHOR + 7))
                else:
                    # A lookup in this read's scope too: the copy from the
                    # earlier read still does not lend this scope its +7.
                    super().get_assignment(name)
                return self.saved

        self.clock.now = ANCHOR + 7
        context = self.subclass_context(Save, [switchback()])
        context.peek_treatment("exp_sb")
        self.clock.now = ANCHOR + 9
        context.get_treatment("exp_sb")
        self.assertEqual([(EXPECTED_2_ARMS[0], ANCHOR + 9)],
                         [(e[3], e[4]) for e in
                          self.published_exposures(context)])

    def test_silent_switchback_is_not_offered_to_queue_hook(self):
        self.clock.now = ANCHOR - 1
        context = self.create_context([switchback()])
        offered = []
        context.queue_exposure = offered.append
        self.assertEqual(0, context.get_treatment("exp_sb"))
        self.assertEqual([], offered)

    def test_direct_queue_rejects_silent_switchback_assignments(self):
        self.clock.now = ANCHOR + 7
        context = self.create_context([switchback()])
        for now in (ANCHOR - 1, math.inf, -math.inf, math.nan):
            with self.subTest(now=now):
                control = context.get_assignment("exp_sb", exposed_at=now)
                self.assertTrue(control.switchback_silent)
                context.queue_exposure(control)
                self.assertFalse(control.exposed.value)
        self.assertEqual([], self.published_exposures(context))

    def test_direct_queue_rejects_non_finite_switchback_exposure_times(self):
        self.clock.now = ANCHOR + 7
        context = self.create_context([switchback()])
        slot = context.get_assignment("exp_sb")
        self.assertFalse(slot.switchback_silent)
        for now in (math.inf, -math.inf, math.nan):
            with self.subTest(now=now):
                slot.exposedAt = now
                context.queue_exposure(slot)
                self.assertFalse(slot.exposed.value)
        slot.exposedAt = ANCHOR + 9
        context.queue_exposure(slot)
        self.assertEqual([(EXPECTED_2_ARMS[0], ANCHOR + 9)],
                         [(e[3], e[4]) for e in
                          self.published_exposures(context)])

    def test_the_overrides_last_lookup_without_a_time_sets_the_time(self):
        # The override looks the slot up at +HOUR+9, then again without a
        # time (the clock, +HOUR+5), and returns the second: exposed at the
        # clock's reading.
        from sdk.context import Context

        class Twice(Context):
            def get_assignment(self, name, exposed_at=None):
                super().get_assignment(name, exposed_at=ANCHOR + HOUR + 9)
                return super().get_assignment(name)

        self.clock.now = ANCHOR
        context = self.subclass_context(Twice, [switchback()])
        self.clock.now = ANCHOR + HOUR + 5
        context.get_treatment("exp_sb")
        self.assertEqual([("exp_sb", ANCHOR + HOUR + 5)],
                         [(e[1], e[4]) for e in
                          self.published_exposures(context)])


class DirectQueueTimingTest(SwitchbackTestCase):
    def test_unit_queue_reads_the_clock_under_the_event_lock(self):
        context = self.create_context([unit_twin()])
        context.get_assignment("exp_unit")
        acquire = context.event_lock.acquire_write

        def acquire_and_advance():
            acquire()
            self.clock.now = ANCHOR + 2000

        context.event_lock.acquire_write = acquire_and_advance
        try:
            context.get_treatment("exp_unit")
        finally:
            context.event_lock.acquire_write = acquire
        self.assertEqual([ANCHOR + 2000],
                         [e[4] for e in self.published_exposures(context)])

    def test_unit_queue_zero_uses_the_clock(self):
        context = self.create_context([unit_twin()])
        slot = context.get_assignment("exp_unit")
        slot.exposedAt = 0
        context.queue_exposure(slot)
        self.assertEqual([ANCHOR],
                         [e[4] for e in self.published_exposures(context)])

    def test_closed_unit_queue_checks_lifecycle_before_reading_clock(self):
        from sdk.context_error import ContextError

        context = self.create_context([unit_twin()])
        slot = context.get_assignment("exp_unit")
        context.close()

        def fail():
            raise AssertionError("closed queue should not read the clock")

        self.clock.millis = fail
        with self.assertRaises(ContextError):
            context.queue_exposure(slot)
        self.assertFalse(slot.exposed.value)

    def test_direct_queue_rejects_another_switchback_period(self):
        for explicit in (False, True):
            with self.subTest(explicit=explicit):
                self.client.published.clear()
                first, second = ANCHOR + 7, ANCHOR + HOUR + 9
                self.clock.now = first
                context = self.create_context([switchback()])
                now = second if explicit else first
                slot = context.get_assignment(
                    "exp_sb", exposed_at=now if explicit else None)
                self.clock.now = first if explicit else second
                context.queue_exposure(slot)
                self.assertFalse(slot.exposed.value)
                self.assertEqual(0, context.get_pending_count())
                slot.exposedAt = now
                context.queue_exposure(slot)
                self.assertEqual([(EXPECTED_2_ARMS[int(explicit)], now)],
                                 [(e[3], e[4]) for e in
                                  self.published_exposures(context)])

    def test_direct_queue_rejects_non_finite_time_for_pending_override(self):
        self.clock.now = ANCHOR - 1
        context = self.create_context([switchback()], overrides={"exp_sb": 1})
        slot = context.get_assignment("exp_sb")
        self.assertTrue(slot.overridden)
        self.assertFalse(slot.switchback_silent)
        for now in (math.inf, -math.inf, math.nan):
            with self.subTest(now=now):
                slot.exposedAt = now
                context.queue_exposure(slot)
                self.assertFalse(slot.exposed.value)
        self.assertEqual([], self.published_exposures(context))

    def test_direct_switchback_queue_keeps_an_explicit_zero(self):
        self.clock.now = 0
        context = self.create_context([switchback(switchbackStartAt=0)])
        self.clock.now = 1
        slot = context.get_assignment("exp_sb", exposed_at=0)
        slot.exposedAt = 0
        context.queue_exposure(slot)
        self.assertEqual([(EXPECTED_2_ARMS[0], 0)],
                         [(e[3], e[4]) for e in
                          self.published_exposures(context)])


class WrappedUnitAssignmentTest(SwitchbackTestCase):
    def test_released_override_can_return_a_wrapper_of_the_unit_assignment(self):
        from types import SimpleNamespace
        from sdk.context import Context

        class Wrapped(Context):
            def get_assignment(self, experiment_name, exposed_at=None):
                slot = super().get_assignment(experiment_name, exposed_at)
                return SimpleNamespace(**vars(slot))

        for api in ("get_treatment", "peek_treatment",
                    "get_variable_value", "peek_variable_value"):
            with self.subTest(api=api):
                self.client.published.clear()
                context = self.subclass_context(
                    Wrapped, [unit_twin()], overrides={"exp_unit": 1})
                args = ("exp_unit",) if api.endswith("treatment") else (
                    "sb.arm", -1)
                self.assertEqual(1, getattr(context, api)(*args))
                expected = [] if api.startswith("peek_") else [(1, ANCHOR)]
                self.assertEqual(expected, [(e[3], e[4]) for e in
                                            self.published_exposures(context)])


class WrappedSwitchbackAssignmentTest(SwitchbackTestCase):
    shape = "namespace"

    def wrap(self, slot):
        from types import SimpleNamespace

        class Custom(Assignment):
            pass

        if self.shape == "namespace":
            return SimpleNamespace(**vars(slot))
        wrapper = Assignment() if self.shape == "assignment" else Custom()
        wrapper.__dict__.update(vars(slot))
        return wrapper

    def wrapped_context(self, **kwargs):
        from sdk.context import Context
        wrap = self.wrap

        class Wrapped(Context):
            def get_assignment(self, experiment_name, exposed_at=None):
                slot = super().get_assignment(experiment_name, ANCHOR + 7)
                return wrap(slot)

        self.clock.now = ANCHOR
        return self.subclass_context(Wrapped, [switchback()], **kwargs)

    def run(self, result=None):
        # Every wrapper shape an override can return: a plain object, an
        # Assignment copy and a customer Assignment subclass.
        for shape in ("namespace", "assignment", "subclass"):
            self.shape = shape
            super().run(result)

    def test_wrapped_switchback_reads_keep_the_resolved_period(self):
        for api in ("get_treatment", "get_variable_value", "peek_treatment",
                    "peek_variable_value"):
            with self.subTest(api=api):
                context = self.wrapped_context()
                self.clock.now = ANCHOR + HOUR + 9
                args = ("exp_sb",) if api.endswith("treatment") else (
                    "sb.arm", -1)
                arm = EXPECTED_2_ARMS[0]
                self.assertEqual(arm, getattr(context, api)(*args))
                expected = [] if api.startswith("peek_") else [(arm, ANCHOR + 7)]
                self.assertEqual(expected, [(e[3], e[4]) for e in
                                            self.published_exposures(context)])

    def test_wrapped_silent_controls_do_not_publish(self):
        for kwargs in ({"units": {}}, {"cluster_attribute": False}):
            for api, args in (("get_treatment", ("exp_sb",)),
                              ("get_variable_value", ("sb.arm", -1))):
                with self.subTest(api=api, kwargs=kwargs):
                    context = self.wrapped_context(**kwargs)
                    getattr(context, api)(*args)
                    context.queue_exposure(context.get_assignment("exp_sb"))
                    self.assertEqual([], self.published_exposures(context))

    def test_direct_queue_rejects_wrapped_wrong_period_and_retired_slot(self):
        context = self.wrapped_context()
        slot = context.get_assignment("exp_sb")
        self.clock.now = ANCHOR + HOUR + 9
        context.queue_exposure(slot)
        self.assertFalse(slot.exposed.value)
        slot.exposedAt = ANCHOR + 7
        context.queue_exposure(slot)
        self.assertEqual([(EXPECTED_2_ARMS[0], ANCHOR + 7)],
                         [(e[3], e[4]) for e in
                          self.published_exposures(context)])

        context = self.wrapped_context(units={}, overrides={"exp_sb": 1})
        slot = context.get_assignment("exp_sb")
        context.set_unit(UNIT_TYPE, UID)
        self.assertIs(False, context.queue_exposure(slot))
        self.assertFalse(slot.exposed.value)
        self.assertEqual([], self.published_exposures(context))


class SwitchbackSlotMarkerTest(SwitchbackTestCase):
    def test_a_customer_switchback_slot_value_is_an_ordinary_assignment(self):
        from sdk.context import Context

        class Marked(Context):
            def get_assignment(self, experiment_name, exposed_at=None):
                slot = super().get_assignment(experiment_name, exposed_at)
                slot.switchback_slot = "marker"
                return slot

        for api, args in (("get_treatment", ("exp_unit",)),
                          ("get_variable_value", ("sb.arm", -1))):
            with self.subTest(api=api):
                self.client.published.clear()
                context = self.subclass_context(
                    Marked, [unit_twin()], overrides={"exp_unit": 1})
                self.assertEqual(1, getattr(context, api)(*args))
                self.assertEqual([(1, ANCHOR)],
                                 [(e[3], e[4]) for e in
                                  self.published_exposures(context)])

    def test_an_assignment_copy_after_a_refresh_handoff_stays_silent(self):
        from sdk.context import Context

        class Copying(Context):
            def get_assignment(self, experiment_name, exposed_at=None):
                slot = super().get_assignment(experiment_name, exposed_at)
                wrapper = Assignment()
                wrapper.__dict__.update(vars(slot))
                return wrapper

        for kwargs in ({"units": {}}, {"cluster_attribute": False}):
            with self.subTest(kwargs=kwargs):
                self.client.published.clear()
                self.clock.now = ANCHOR + 5
                context = self.subclass_context(
                    Copying, [unit_twin(1, "exp_sb")], **kwargs)
                self.refresh_to(context, switchback())
                context._switchback_names = frozenset()
                offered = []
                queue = context.queue_exposure

                def record(assignment):
                    offered.append(assignment.name)
                    return queue(assignment)

                context.queue_exposure = record
                self.assertEqual(0, context.get_treatment("exp_sb"))
                self.assertEqual([], offered)
                self.assertEqual([], self.published_exposures(context))


class AssignmentCopyVariableHandoffTest(SwitchbackTestCase):
    def test_an_assignment_copy_handed_off_by_a_variable_read_is_resolved(self):
        # A refresh made exp_sb a switchback; the override returns an
        # Assignment copy after the period rolled over. The copy keeps the
        # lookup it was made from: served and exposed in that period, and
        # the override is not consulted again.
        from sdk.context import Context
        test = self

        class Copying(Context):
            def get_assignment(self, experiment_name, exposed_at=None):
                slot = super().get_assignment(experiment_name, exposed_at)
                test.clock.now = ANCHOR + HOUR + 1
                wrapper = Assignment()
                wrapper.__dict__.update(vars(slot))
                return wrapper

        self.clock.now = ANCHOR + HOUR - 1
        context = self.subclass_context(Copying, [unit_twin(1, "exp_sb")])
        self.refresh_to(context, switchback())
        context._switchback_names = frozenset()
        self.assertEqual(EXPECTED_2_ARMS[0],
                         context.get_variable_value("sb.arm", -1))
        self.assertEqual([(EXPECTED_2_ARMS[0], ANCHOR + HOUR - 1)],
                         [(e[3], e[4]) for e in
                          self.published_exposures(context)])


class TreatmentRetryResolutionTest(SwitchbackTestCase):
    def test_a_treatment_retry_after_a_refresh_exposes_at_its_resolution(self):
        # The first unit attempt is retired by set_unit and a refresh makes
        # the name a switchback; the retry resolves it at HOUR-1 and exposes
        # it there, though the next reading is in period 1, whether the
        # override returns the slot, a copy or a wrapper.
        import copy
        from types import SimpleNamespace
        from sdk.context import Context

        shapes = {"slot": lambda slot: slot, "copy": copy.copy,
                  "wrapper": lambda slot: SimpleNamespace(**vars(slot))}
        for name, shape in shapes.items():
            with self.subTest(shape=name):
                self.client.published.clear()

                class Override(Context):
                    def get_assignment(self, experiment_name,
                                       exposed_at=None):
                        slot = super().get_assignment(experiment_name,
                                                      exposed_at)
                        return shape(slot) if slot.switchback else slot

                context = self.subclass_context(
                    Override, [unit_twin(1, "exp_sb", unitType="late_id")],
                    units={UNIT_TYPE: UID})
                queue = context.queue_exposure
                calls = []

                def hook(assignment, context=context, queue=queue,
                         calls=calls):
                    calls.append(getattr(assignment, "switchback", None))
                    if len(calls) == 1:
                        context.set_unit("late_id", "late")
                        self.refresh_to(context, switchback())
                        readings = iter([ANCHOR + 1, ANCHOR + HOUR - 1])
                        self.clock.millis = lambda: next(readings,
                                                         ANCHOR + HOUR)
                    return queue(assignment)

                context.queue_exposure = hook
                try:
                    self.assertEqual(EXPECTED_2_ARMS[0],
                                     context.get_treatment("exp_sb"))
                finally:
                    self.clock.__dict__.pop("millis", None)
                self.assert_published(context, exposure(
                    1, "exp_sb", EXPECTED_2_ARMS[0], ANCHOR + HOUR - 1))

    def test_a_refresh_inside_the_retry_lookup_exposes_at_its_resolution(self):
        # The first unit attempt is retired by set_unit; the retry's own
        # get_assignment call refreshes the name into a switchback before
        # looking it up, so the retry gets a handed-off slot resolved at
        # HOUR-1 and exposes it there, though the next reading is in period 1.
        from sdk.context import Context
        test = self

        class RefreshOnRetry(Context):
            calls = 0

            def get_assignment(self, experiment_name, exposed_at=None):
                self.calls += 1
                if self.calls == 2:
                    test.refresh_to(self, switchback())
                    readings = iter([ANCHOR + HOUR - 1])
                    test.clock.millis = lambda: next(readings,
                                                     ANCHOR + HOUR)
                return super().get_assignment(experiment_name, exposed_at)

        context = self.subclass_context(
            RefreshOnRetry, [unit_twin(1, "exp_sb", unitType="late_id")],
            units={UNIT_TYPE: UID})
        queue = context.queue_exposure

        def hook(assignment):
            if not getattr(assignment, "switchback", False):
                context.set_unit("late_id", "late")
            return queue(assignment)

        context.queue_exposure = hook
        try:
            self.assertEqual(EXPECTED_2_ARMS[0],
                             context.get_treatment("exp_sb"))
        finally:
            self.clock.__dict__.pop("millis", None)
        self.assert_published(context, exposure(
            1, "exp_sb", EXPECTED_2_ARMS[0], ANCHOR + HOUR - 1))

    def test_direct_queue_rejects_a_time_that_cannot_identify_the_cluster(self):
        # The only cluster attribute is set at +5: an exposure at +1 cannot
        # be attributed to the cluster the slot was served under.
        self.clock.now = ANCHOR + 5
        context = self.create_context([switchback()],
                                      cluster_attribute=False)
        context.set_attribute(CLUSTER_PATH, CLUSTER_KEY)
        self.clock.now = ANCHOR + 10
        slot = context.get_assignment("exp_sb")
        slot.exposedAt = ANCHOR + 1
        self.assertIsNone(context.queue_exposure(slot))
        self.assertFalse(slot.exposed.value)
        self.assertEqual(0, context.get_pending_count())
        slot.exposedAt = ANCHOR + 10
        context.queue_exposure(slot)
        self.assertEqual([(EXPECTED_2_ARMS[0], ANCHOR + 10)],
                         [(e[3], e[4]) for e in
                          self.published_exposures(context)])


class RetryAndDirectQueueTest(SwitchbackTestCase):
    def test_a_retry_keeps_its_lookup_across_a_nested_read(self):
        # The first unit attempt is retired by set_unit. The retry's own
        # get_assignment refreshes exp_sb into a switchback and looks it up
        # at HOUR-1, then peeks another switchback after the period ended.
        # The retry reads in its own scope, so the nested peek cannot take
        # the slot's reading: exposed in the period it was looked up in.
        from sdk.context import Context
        test = self

        class NestedRead(Context):
            calls = 0

            def get_assignment(self, experiment_name, exposed_at=None):
                if experiment_name != "exp_sb":
                    return super().get_assignment(experiment_name, exposed_at)
                self.calls += 1
                if self.calls == 2:
                    test.refresh_to(self, switchback(),
                                    switchback(2, "exp_other"))
                slot = super().get_assignment(experiment_name, exposed_at)
                if self.calls == 2:
                    test.clock.now = ANCHOR + HOUR + 1
                    self.peek_treatment("exp_other")
                return slot

        self.clock.now = ANCHOR + HOUR - 1
        context = self.subclass_context(
            NestedRead, [unit_twin(1, "exp_sb", unitType="late_id"),
                         switchback(2, "exp_other")],
            units={UNIT_TYPE: UID})
        queue = context.queue_exposure

        def hook(assignment):
            if not getattr(assignment, "switchback", False):
                context.set_unit("late_id", "late")
            return queue(assignment)

        context.queue_exposure = hook
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual([("exp_sb", EXPECTED_2_ARMS[0], ANCHOR + HOUR - 1)],
                         [(e[1], e[3], e[4]) for e in
                          self.published_exposures(context)
                          if e[1] == "exp_sb"])

    def test_direct_queue_rejects_a_time_with_another_serving_unit(self):
        # Two linked sources carry the same key. At +5 only the second one
        # (store_id) has a value; at +7 the first (other_id) has one too, so
        # the serving unit at +7 is other_id. A slot served under store_id at
        # +5 cannot be queued at +7, though the key is the same.
        sources = clusters("other_id", "other_key", UNIT_TYPE, CLUSTER_PATH)
        self.clock.now = ANCHOR + 5
        context = self.create_context(
            [switchback(switchbackClusters=sources)],
            units={UNIT_TYPE: UID, "other_id": "o1"})
        slot = context.get_assignment("exp_sb")
        self.assertEqual(UNIT_TYPE, slot.unit_type)
        self.clock.now = ANCHOR + 7
        context.set_attribute("other_key", CLUSTER_KEY)
        slot.exposedAt = ANCHOR + 7
        self.assertIsNone(context.queue_exposure(slot))
        self.assertFalse(slot.exposed.value)
        slot.exposedAt = ANCHOR + 5
        context.queue_exposure(slot)
        self.assertEqual([(UNIT_TYPE, ANCHOR + 5)],
                         [(e[2], e[4]) for e in
                          self.published_exposures(context)])

    def test_direct_queue_rejects_a_slot_whose_definition_was_replaced(self):
        # A refresh removed the switchback, or made it a unit experiment:
        # a slot resolved before is rejected and not consumed.
        for replacement in ([], [unit_twin(1, "exp_sb")]):
            with self.subTest(replacement=len(replacement)):
                self.client.published.clear()
                self.clock.now = ANCHOR + 5
                context = self.create_context([switchback()])
                slot = context.get_assignment("exp_sb")
                self.refresh_to(context, *replacement)
                self.assertIsNone(context.queue_exposure(slot))
                self.assertFalse(slot.exposed.value)
                self.assertEqual(0, context.get_pending_count())


class ForwardedViewTest(SwitchbackTestCase):
    def forwarding_context(self, retime=None):
        # A queue_exposure override that refreshes exp_sb to a unit
        # definition and then forwards the SDK's view, unchanged or with
        # another time.
        from sdk.context import Context
        test = self

        class Forwarding(Context):
            def queue_exposure(self, assignment):
                if getattr(assignment, "switchback", False):
                    test.refresh_to(self, unit_twin(1, "exp_sb"))
                    if retime is not None:
                        assignment.exposedAt = retime
                return super().queue_exposure(assignment)

        self.clock.now = ANCHOR + 5
        return self.subclass_context(Forwarding, [switchback()])

    def test_a_forwarded_view_keeps_its_exposure_after_a_refresh(self):
        for api, args in (("get_treatment", ("exp_sb",)),
                          ("get_variable_value", ("sb.arm", -1))):
            with self.subTest(api=api):
                self.client.published.clear()
                context = self.forwarding_context()
                self.assertEqual(EXPECTED_2_ARMS[0],
                                 getattr(context, api)(*args))
                self.assertEqual([("exp_sb", EXPECTED_2_ARMS[0],
                                   ANCHOR + 5)],
                                 [(e[1], e[3], e[4]) for e in
                                  self.published_exposures(context)])

    def test_a_retimed_forwarded_view_is_checked_again(self):
        # The hook moves the view to a time the replaced definition cannot
        # attribute: rejected, as a direct queue of the stale slot is.
        context = self.forwarding_context(retime=ANCHOR + 6)
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("exp_sb"))
        self.assertEqual([], self.published_exposures(context))


class SwitchbackHookScopeTest(SwitchbackTestCase):
    def test_slotted_wrapper_can_be_forwarded(self):
        from sdk.context import Context

        class Wrapper:
            __slots__ = ("slot", "exposedAt")

            def __init__(self, slot):
                self.slot = slot
                self.exposedAt = slot.exposedAt

            def __getattr__(self, name):
                return getattr(self.slot, name)

            def __copy__(self):
                return Wrapper(self.slot)

        class Forwarding(Context):
            def get_assignment(self, experiment_name, exposed_at=None):
                return Wrapper(super().get_assignment(experiment_name,
                                                        exposed_at))

            def queue_exposure(self, assignment):
                return super().queue_exposure(assignment)

        for api, args in (("get_treatment", ("exp_sb",)),
                          ("get_variable_value", ("sb.arm", -1))):
            with self.subTest(api=api):
                self.clock.now = ANCHOR + 5
                context = self.subclass_context(Forwarding, [switchback()])
                self.client.published.clear()
                self.assertEqual(EXPECTED_2_ARMS[0],
                                 getattr(context, api)(*args))
                self.assertEqual([(EXPECTED_2_ARMS[0], ANCHOR + 5)],
                                 [(e[3], e[4]) for e in
                                  self.published_exposures(context)])

    def test_only_the_original_view_during_the_hook_can_skip_attribution(self):
        import copy

        for mode in ("saved", "copied", "raised"):
            with self.subTest(mode=mode):
                self.clock.now = ANCHOR + 5
                context = self.create_context([switchback()])
                queue = context.queue_exposure
                views = []

                def hook(view):
                    views.append(view)
                    self.refresh_to(context, unit_twin(1, "exp_sb"))
                    if mode == "copied":
                        queue(copy.copy(view))
                    elif mode == "raised":
                        raise ValueError("hook declined")

                context.queue_exposure = hook
                if mode == "raised":
                    with self.assertRaisesRegex(ValueError, "hook declined"):
                        context.get_treatment("exp_sb")
                else:
                    context.get_treatment("exp_sb")
                queue(views[0])
                self.assertFalse(views[0].exposed.value)
                self.assertEqual([], self.published_exposures(context))

    def test_a_nested_hook_restores_the_outer_forwarding_record(self):
        # The hook refreshes exp_sb to a unit definition and forwards its
        # view unchanged after a nested hook ran: both exposures are kept.
        self.clock.now = ANCHOR + 5
        context = self.create_context([switchback(),
                                       switchback(2, "exp_sb2")])
        queue = context.queue_exposure

        def hook(view):
            if view.name == "exp_sb":
                context.get_treatment("exp_sb2")
                self.refresh_to(context, unit_twin(1, "exp_sb"),
                                switchback(2, "exp_sb2"))
            return queue(view)

        context.queue_exposure = hook
        context.get_treatment("exp_sb")
        self.assertEqual([("exp_sb", ANCHOR + 5), ("exp_sb2", ANCHOR + 5)],
                         sorted((e[1], e[4]) for e in
                                self.published_exposures(context)))

    def test_a_view_pointed_at_another_slot_requires_attribution(self):
        from sdk.context import _switchback_slot
        self.clock.now = ANCHOR + 5
        context = self.create_context([switchback(),
                                       switchback(2, "exp_sb2")])
        other = _switchback_slot(context.get_assignment("exp_sb2"))
        queue = context.queue_exposure

        def hook(view):
            self.refresh_to(context, switchback(), unit_twin(2, "exp_sb2"))
            view.switchback_slot = other
            return queue(view)

        context.queue_exposure = hook
        context.get_treatment("exp_sb")
        self.assertEqual([], self.published_exposures(context))

    def test_a_linked_unit_added_by_the_hook_requires_attribution_again(self):
        self.clock.now = ANCHOR + 5
        context = self.create_context([switchback(switchbackClusters=clusters(
            UNIT_TYPE, CLUSTER_PATH, "late_id", "late_key"))],
            attributes={"late_key": "different"})
        queue = context.queue_exposure
        views = []

        def hook(view):
            views.append(view)
            context.set_unit("late_id", "linked")
            return queue(view)

        context.queue_exposure = hook
        context.get_treatment("exp_sb")
        self.assertEqual(1, len(views))
        self.assertFalse(views[0].switchback_slot.retired)
        self.assertFalse(views[0].exposed.value)
        self.assertEqual([], self.published_exposures(context))


class ForwardedViewAttributionTest(SwitchbackTestCase):
    def test_forwarding_survives_an_unrelated_unit_added_by_the_hook(self):
        from sdk.context import Context
        test = self

        class Forwarding(Context):
            def queue_exposure(self, assignment):
                if getattr(assignment, "switchback", False):
                    self.set_unit("visitor_id", "visitor")
                    test.refresh_to(self, unit_twin(1, "exp_sb"))
                return super().queue_exposure(assignment)

        for api, args in (("get_treatment", ("exp_sb",)),
                          ("get_variable_value", ("sb.arm", -1))):
            with self.subTest(api=api):
                self.client.published.clear()
                self.clock.now = ANCHOR + 5
                context = self.subclass_context(Forwarding, [switchback()])
                self.assertEqual(EXPECTED_2_ARMS[0],
                                 getattr(context, api)(*args))
                self.assertEqual([("exp_sb", EXPECTED_2_ARMS[0],
                                   ANCHOR + 5)],
                                 [(e[1], e[3], e[4]) for e in
                                  self.published_exposures(context)])

    def test_direct_queue_rejects_a_slot_of_a_replaced_schedule(self):
        # A slot saved in period 1 of a one-hour grid; a refresh to
        # iteration 2 on a two-hour grid puts the same time in period 0.
        self.clock.now = ANCHOR + HOUR + 10
        context = self.create_context([switchback()])
        old = context.get_assignment("exp_sb")
        self.assertEqual(EXPECTED_2_ARMS[1], old.variant)
        self.refresh_to(context, switchback(iteration=2,
                                            switchbackPeriodMs=2 * HOUR))
        self.clock.now = ANCHOR + HOUR + 11
        self.assertIsNone(context.queue_exposure(old))
        self.assertFalse(old.exposed.value)
        new = context.get_treatment("exp_sb")
        self.assertEqual([(new, ANCHOR + HOUR + 11)],
                         [(e[3], e[4]) for e in
                          self.published_exposures(context)])

    def test_same_schedule_direct_queue_still_publishes(self):
        self.clock.now = ANCHOR + HOUR + 10
        context = self.create_context([switchback()])
        slot = context.get_assignment("exp_sb")
        self.refresh_to(context, switchback())
        self.clock.now = ANCHOR + HOUR + 11
        context.queue_exposure(slot)
        self.assertEqual([(EXPECTED_2_ARMS[1], ANCHOR + HOUR + 11)],
                         [(e[3], e[4]) for e in
                          self.published_exposures(context)])

    def test_a_namespace_snapshot_follows_the_slots_last_lookup(self):
        # Documented contract: only copy.copy snapshots keep the time of
        # the lookup they were taken after. A namespace wrapper built from
        # vars(slot) follows the slot's latest lookup in the override.
        import copy
        from types import SimpleNamespace
        from sdk.context import Context

        for shape, expected in (("copy", ANCHOR + 7),
                                ("namespace", ANCHOR + 9)):
            with self.subTest(shape=shape):
                self.client.published.clear()

                class Snapshot(Context):
                    def get_assignment(self, name, exposed_at=None):
                        slot = super().get_assignment(name,
                                                      exposed_at=ANCHOR + 7)
                        saved = copy.copy(slot) if shape == "copy" else \
                            SimpleNamespace(**vars(slot))
                        super().get_assignment(name, exposed_at=ANCHOR + 9)
                        return saved

                self.clock.now = ANCHOR
                context = self.subclass_context(Snapshot, [switchback()])
                self.clock.now = ANCHOR + 20
                context.get_treatment("exp_sb")
                self.assertEqual([("exp_sb", expected)],
                                 [(e[1], e[4]) for e in
                                  self.published_exposures(context)])


class LegacyForwardingTest(SwitchbackTestCase):
    def legacy_forwarding_context(self, add_unit, replace_definition=False,
                                  *, peek=True):
        # Legacy path (no cluster map), no store_id, an override to arm 1.
        # The hook sets the override to 0, peeks unless peek=False
        # (replacing the cached slot, so set_unit cannot retire the
        # original), adds a unit, optionally refreshes exp_sb to a unit
        # definition (so only the active hook record can let the view
        # through) and forwards the original view unchanged.
        from sdk.context import Context
        test = self

        class Forwarding(Context):
            def queue_exposure(self, assignment):
                if getattr(assignment, "switchback", False) and \
                        self.get_override("exp_sb") == 1:
                    self.set_override("exp_sb", 0)
                    if peek:
                        self.peek_treatment("exp_sb")
                    self.set_unit(*add_unit)
                    if replace_definition:
                        test.refresh_to(self, unit_twin(1, "exp_sb"))
                return super().queue_exposure(assignment)

        self.clock.now = ANCHOR + 5
        return self.subclass_context(
            Forwarding, [switchback(switchbackClusters=None)],
            units={}, overrides={"exp_sb": 1})

    def test_a_legacy_view_is_rechecked_when_its_unit_is_added(self):
        for api, args in (("get_treatment", ("exp_sb",)),
                          ("get_variable_value", ("sb.arm", -1))):
            with self.subTest(api=api):
                self.client.published.clear()
                context = self.legacy_forwarding_context(
                    (UNIT_TYPE, UID))
                getattr(context, api)(*args)
                getattr(context, api)(*args)
                self.assertEqual([("exp_sb", UNIT_TYPE, 0, ANCHOR + 5)],
                                 [(e[1], e[2], e[3], e[4]) for e in
                                  self.published_exposures(context)])

    def test_a_legacy_view_survives_an_unrelated_unit(self):
        for api, args in (("get_treatment", ("exp_sb",)),
                          ("get_variable_value", ("sb.arm", -1))):
            with self.subTest(api=api):
                self.client.published.clear()
                context = self.legacy_forwarding_context(
                    ("visitor_id", "v1"), replace_definition=True)
                self.assertEqual(1, getattr(context, api)(*args))
                self.assertEqual([("exp_sb", 1, ANCHOR + 5)],
                                 [(e[1], e[3], e[4]) for e in
                                  self.published_exposures(context)])

    def test_an_unrelated_unit_keeps_a_cached_legacy_exposure(self):
        # No re-entrant peek: the cached legacy slot, resolved before its
        # unit was set, is not retired by a unit it does not link, so the
        # forwarded exposure and the served arm stay 1. Adding the
        # declared unitType still retires it.
        for unit, expected in ((("visitor_id", "v1"), 1),
                               ((UNIT_TYPE, UID), 0)):
            for api, args in (("get_treatment", ("exp_sb",)),
                              ("get_variable_value", ("sb.arm", -1))):
                with self.subTest(unit=unit[0], api=api):
                    self.client.published.clear()
                    context = self.legacy_forwarding_context(unit, peek=False)
                    self.assertEqual(expected, getattr(context, api)(*args))
                    self.assertEqual([("exp_sb", expected, ANCHOR + 5)],
                                     [(e[1], e[3], e[4]) for e in
                                      self.published_exposures(context)])


class NonFiniteUnitExposureTest(SwitchbackTestCase):
    def test_an_ordinary_read_never_queues_a_non_finite_time(self):
        # 0.4.0 published "exposedAt": Infinity (or -Infinity, NaN) for an
        # ordinary experiment. The variant is still served, nothing is
        # queued, and the next read without a time exposes at the clock.
        self.clock.now = ANCHOR + 5
        for value in (math.inf, -math.inf, math.nan):
            with self.subTest(value=value):
                self.client.published.clear()
                context = self.create_context([unit_twin()])
                expected = context.peek_treatment("exp_unit")
                self.assertEqual(expected, context.get_treatment(
                    "exp_unit", exposed_at=value))
                self.assertEqual(0, context.get_pending_count())
                self.assertEqual(expected, context.get_treatment("exp_unit"))
                self.assertEqual([("exp_unit", expected, ANCHOR + 5)],
                                 [(e[1], e[3], e[4]) for e in
                                  self.published_exposures(context)])

    def test_a_non_finite_time_queues_no_holdout_exposure(self):
        self.clock.now = ANCHOR + 5
        for value in (math.inf, -math.inf, math.nan):
            with self.subTest(value=value):
                self.client.published.clear()
                context = self.create_context(
                    [unit_twin(holdoutIds=[11])],
                    holdouts=[sb_holdout([0.0, 1.0])])
                context.get_treatment("exp_unit", exposed_at=value)
                self.assertEqual(0, context.get_pending_count())

    def test_a_non_finite_time_through_a_queue_hook_is_never_offered(self):
        self.clock.now = ANCHOR + 5
        context = self.create_context([unit_twin()])
        offered = []
        context.queue_exposure = offered.append
        for value in (math.inf, -math.inf, math.nan):
            context.get_treatment("exp_unit", exposed_at=value)
        self.assertEqual([], offered)

    def test_a_slot_first_looked_up_at_a_non_finite_time_keeps_none(self):
        # The first lookup caches the assignment; a non-finite time is not
        # kept on it, so a later read or a direct queue uses the clock.
        self.clock.now = ANCHOR + 5
        for value in (math.inf, -math.inf, math.nan):
            for later in ("read", "queue"):
                with self.subTest(value=value, later=later):
                    self.client.published.clear()
                    context = self.create_context([unit_twin()])
                    if later == "read":
                        variant = context.get_treatment("exp_unit",
                                                        exposed_at=value)
                        context.get_treatment("exp_unit")
                    else:
                        slot = context.get_assignment("exp_unit",
                                                      exposed_at=value)
                        self.assertIsNone(slot.exposedAt)
                        variant = slot.variant
                        context.queue_exposure(slot)
                    self.assertEqual([("exp_unit", variant, ANCHOR + 5)],
                                     [(e[1], e[3], e[4]) for e in
                                      self.published_exposures(context)])

    def test_a_switchback_handed_back_for_an_ordinary_name_is_exposed(self):
        # With a non-finite time on the read the slot is exposed at its own
        # reading, not suppressed as an ordinary read is.
        from sdk.context import Context

        class Redirect(Context):
            def get_assignment(self, experiment_name, exposed_at=None):
                if experiment_name == "exp_unit":
                    return super().get_assignment("exp_sb")
                return super().get_assignment(experiment_name, exposed_at)

        for value in (math.inf, math.nan):
            with self.subTest(value=value):
                self.client.published.clear()
                self.clock.now = ANCHOR + 5
                context = self.subclass_context(
                    Redirect, [switchback(), unit_twin(2, "exp_unit")])
                variant = context.get_treatment("exp_unit", exposed_at=value)
                self.assertEqual([("exp_sb", variant, ANCHOR + 5)],
                                 [(e[1], e[3], e[4]) for e in
                                  self.published_exposures(context)])

    def test_a_non_finite_read_after_a_refresh_to_ordinary_publishes_nothing(self):
        # exp_sb was a switchback (its epoch keeps the switchback route) and
        # a refresh made it an ordinary full-on experiment with a holdout. A
        # non-finite read serves the variant and publishes neither the
        # experiment nor the holdout, also when an override returns the
        # ordinary assignment as an Assignment subclass copy or a wrapper;
        # a later valid read publishes both.
        from types import SimpleNamespace
        from sdk.context import Context

        class Custom(Assignment):
            pass

        def subclass_copy(assignment):
            copied = Custom()
            copied.__dict__.update(vars(assignment))
            return copied

        shapes = {"native": None, "subclass": subclass_copy,
                  "wrapper": lambda a: SimpleNamespace(**vars(a)),
                  "foreign-slot": lambda a: SimpleNamespace(
                      **dict(vars(a), switchback_slot=object()))}
        for (name, shape), value in ((s, v) for s in shapes.items()
                                     for v in (math.inf, -math.inf,
                                               math.nan)):
            with self.subTest(shape=name, value=value):
                class Override(Context):
                    def get_assignment(self, experiment_name,
                                       exposed_at=None):
                        slot = super().get_assignment(experiment_name,
                                                      exposed_at)
                        return shape(slot) if shape is not None and \
                            not slot.switchback else slot

                self.client.published.clear()
                self.clock.now = ANCHOR + 5
                context = self.subclass_context(Override, [switchback()])
                context.peek_treatment("exp_sb")
                self.refresh_to(context, unit_twin(
                    1, "exp_sb", fullOnVariant=1, holdoutIds=[11]),
                    holdouts=[sb_holdout([0.0, 1.0])])
                self.assertEqual(1, context.get_treatment("exp_sb",
                                                          exposed_at=value))
                self.assertEqual(0, context.get_pending_count())
                self.clock.now = ANCHOR + 10
                self.assertEqual(1, context.get_treatment("exp_sb"))
                self.assertEqual(
                    [("exp_sb", ANCHOR + 10), ("holdout_a", ANCHOR + 10)],
                    sorted((e[1], e[4]) for e in
                           self.published_exposures(context)))

    def test_a_switchback_override_pinning_a_finite_time_still_exposes(self):
        from sdk.context import Context

        class Pin(Context):
            def get_assignment(self, experiment_name, exposed_at=None):
                return super().get_assignment(experiment_name,
                                              exposed_at=ANCHOR + 7)

        for value in (math.inf, -math.inf, math.nan):
            with self.subTest(value=value):
                self.client.published.clear()
                self.clock.now = ANCHOR + 5
                context = self.subclass_context(Pin, [switchback()])
                variant = context.get_treatment("exp_sb", exposed_at=value)
                self.assertEqual([("exp_sb", variant, ANCHOR + 7)],
                                 [(e[1], e[3], e[4]) for e in
                                  self.published_exposures(context)])

    def test_a_retry_that_resolves_an_ordinary_assignment_publishes_nothing(self):
        # The override redirects the ordinary name x to exp_sb's switchback
        # slot until the hook retires it (set_unit of its linked unit), then
        # returns x's own assignment: the retry serves x's variant and, on a
        # non-finite read, queues neither x nor its holdout.
        from sdk.context import Context

        for value in (math.inf, -math.inf, math.nan):
            with self.subTest(value=value):
                class Redirect(Context):
                    redirect = True

                    def get_assignment(self, experiment_name,
                                       exposed_at=None):
                        if experiment_name == "x" and self.redirect:
                            return super().get_assignment("exp_sb")
                        return super().get_assignment(experiment_name,
                                                      exposed_at)

                    def queue_exposure(self, assignment):
                        if getattr(assignment, "switchback", False) and \
                                self.redirect:
                            self.redirect = False
                            self.set_unit(UNIT_TYPE, "uid2")
                            return False
                        return super().queue_exposure(assignment)

                self.client.published.clear()
                self.clock.now = ANCHOR + 5
                context = self.subclass_context(
                    Redirect,
                    [switchback(), unit_twin(2, "x", unitType="visitor",
                                             holdoutIds=[11],
                                             split=[1.0, 0.0])],
                    holdouts=[sb_holdout([0.0, 1.0])],
                    units={"visitor": "v1"}, overrides={"exp_sb": 1})
                self.assertEqual(0, context.get_treatment(
                    "x", exposed_at=value))
                self.assertEqual(0, context.get_pending_count())

    def test_a_finite_time_is_still_used_as_given(self):
        self.clock.now = ANCHOR + 5
        context = self.create_context([unit_twin()])
        variant = context.get_treatment("exp_unit", exposed_at=ANCHOR + 1)
        self.assertEqual([("exp_unit", variant, ANCHOR + 1)],
                         [(e[1], e[3], e[4]) for e in
                          self.published_exposures(context)])


class RedirectedSwitchbackTimingTest(SwitchbackTestCase):
    def test_a_redirected_slot_copy_or_wrapper_keeps_its_lookup_time(self):
        # The override for the ordinary name exp_unit looks exp_sb up, at +7
        # or with no time (the clock, +5), and returns the slot, a copy or a
        # wrapper: each is exposed once at that lookup's time, whether the
        # read passes a non-finite time or a finite one in the next period.
        import copy
        from types import SimpleNamespace
        from sdk.context import Context

        shapes = {"slot": lambda slot: slot, "copy": copy.copy,
                  "wrapper": lambda slot: SimpleNamespace(**vars(slot))}
        for pinned in (ANCHOR + 7, None):
            for (name, shape), value in ((s, v) for s in shapes.items()
                                         for v in (math.inf, math.nan,
                                                   ANCHOR + HOUR + 1)):
                with self.subTest(pinned=pinned, shape=name, value=value):
                    class Redirect(Context):
                        def get_assignment(self, experiment_name,
                                           exposed_at=None):
                            if experiment_name == "exp_unit":
                                if pinned is None:
                                    return shape(super().get_assignment(
                                        "exp_sb"))
                                return shape(super().get_assignment(
                                    "exp_sb", exposed_at=pinned))
                            return super().get_assignment(experiment_name,
                                                          exposed_at)

                    self.client.published.clear()
                    self.clock.now = ANCHOR + 5
                    context = self.subclass_context(
                        Redirect, [switchback(), unit_twin(2, "exp_unit")])
                    self.assertEqual(EXPECTED_2_ARMS[0],
                                     context.get_treatment(
                                         "exp_unit", exposed_at=value))
                    self.assertEqual(
                        [("exp_sb", EXPECTED_2_ARMS[0],
                          ANCHOR + 5 if pinned is None else pinned)],
                        [(e[1], e[3], e[4]) for e in
                         self.published_exposures(context)])

    def test_a_lookup_of_another_switchback_never_lends_its_time(self):
        # The override looks exp_sb up at +7 for its own logic and returns
        # exp_sb2's slot, copy or wrapper: exp_sb2 is exposed at its own
        # lookup time (+5), never at +7, and exp_sb not at all.
        import copy
        from types import SimpleNamespace
        from sdk.context import Context

        shapes = {"slot": lambda slot: slot, "copy": copy.copy,
                  "wrapper": lambda slot: SimpleNamespace(**vars(slot))}
        for (name, shape), value, last in (
                (s, v, o) for s in shapes.items()
                for v in (math.inf, ANCHOR + HOUR + 1)
                for o in (False, True)):
            with self.subTest(shape=name, value=value, unrelated_last=last):
                class Redirect(Context):
                    def get_assignment(self, experiment_name,
                                       exposed_at=None):
                        if experiment_name == "exp_unit":
                            if last:
                                result = shape(super().get_assignment(
                                    "exp_sb2"))
                                super().get_assignment(
                                    "exp_sb", exposed_at=ANCHOR + 7)
                                return result
                            super().get_assignment("exp_sb",
                                                   exposed_at=ANCHOR + 7)
                            return shape(super().get_assignment("exp_sb2"))
                        return super().get_assignment(experiment_name,
                                                      exposed_at)

                self.client.published.clear()
                self.clock.now = ANCHOR + 5
                context = self.subclass_context(
                    Redirect, [switchback(), switchback(3, "exp_sb2"),
                               unit_twin(2, "exp_unit")])
                variant = context.get_treatment("exp_unit", exposed_at=value)
                self.assertEqual([("exp_sb2", variant, ANCHOR + 5)],
                                 [(e[1], e[3], e[4]) for e in
                                  self.published_exposures(context)])


class NestedPeekAndRedirectTest(SwitchbackTestCase):
    SHAPES = None

    def shapes(self):
        import copy
        from types import SimpleNamespace
        return {"slot": lambda slot: slot, "copy": copy.copy,
                "wrapper": lambda slot: SimpleNamespace(**vars(slot))}

    def test_a_nested_peek_never_moves_the_outer_lookup_time(self):
        # The override for outer looks exp_sb up at +7, peeks the ordinary
        # alias (whose override looks the same slot up at +9) and returns
        # its result: exposed at +7 whatever the shape.
        from sdk.context import Context

        for name, shape in self.shapes().items():
            with self.subTest(shape=name):
                class Nested(Context):
                    def get_assignment(self, experiment_name,
                                       exposed_at=None):
                        if experiment_name == "outer":
                            slot = super().get_assignment(
                                "exp_sb", exposed_at=ANCHOR + 7)
                            self.peek_treatment("alias")
                            return shape(slot)
                        if experiment_name == "alias":
                            return super().get_assignment(
                                "exp_sb", exposed_at=ANCHOR + 9)
                        return super().get_assignment(experiment_name,
                                                      exposed_at)

                self.client.published.clear()
                self.clock.now = ANCHOR + 5
                context = self.subclass_context(
                    Nested, [switchback(), switchback(3, "outer"),
                             unit_twin(2, "alias")])
                context.get_treatment("outer", exposed_at=ANCHOR + 7)
                self.assertEqual([("exp_sb", EXPECTED_2_ARMS[0], ANCHOR + 7)],
                                 [(e[1], e[3], e[4]) for e in
                                  self.published_exposures(context)])

    def test_a_redirect_across_a_period_boundary_keeps_its_result(self):
        # The override for the ordinary exp_unit returns exp_sb looked up
        # with no time. The first reading is the last ms of period 0, later
        # ones are in period 1: every shape is resolved once, serves period
        # 0's arm and is exposed at that reading.
        from sdk.context import Context

        for api in ("get_treatment", "get_variable_value",
                    "peek_variable_value"):
            for name, shape in self.shapes().items():
                with self.subTest(api=api, shape=name):
                    calls = []

                    class Redirect(Context):
                        def get_assignment(self, experiment_name,
                                           exposed_at=None):
                            if experiment_name == "exp_unit":
                                calls.append(experiment_name)
                                return shape(super().get_assignment("exp_sb"))
                            return super().get_assignment(experiment_name,
                                                          exposed_at)

                    self.client.published.clear()
                    self.clock.now = ANCHOR
                    context = self.subclass_context(
                        Redirect, [unit_twin(1, "exp_unit"),
                                   switchback(2, "exp_sb")])
                    self.clock.now = ANCHOR + HOUR
                    self.clock.next_read = ANCHOR + HOUR - 1
                    if api == "get_treatment":
                        value = context.get_treatment("exp_unit")
                    else:
                        value = getattr(context, api)("sb.arm", -1)
                    self.assertEqual(EXPECTED_2_ARMS[0], value)
                    self.assertEqual(["exp_unit"], calls)
                    expected = [] if api.startswith("peek") else \
                        [("exp_sb", EXPECTED_2_ARMS[0], ANCHOR + HOUR - 1)]
                    self.assertEqual(expected,
                                     [(e[1], e[3], e[4]) for e in
                                      self.published_exposures(context)])

    def test_a_switched_route_retries_pending_ordinary_holdouts(self):
        # get_treatment("alias") (a switchback name) is redirected to the
        # ordinary unit with a holdout; the queue hook declines the holdout
        # once. The next alias read offers it again, without exposing the
        # experiment twice.
        from sdk.context import Context

        class Redirect(Context):
            declined = False

            def get_assignment(self, experiment_name, exposed_at=None):
                if experiment_name == "alias":
                    return super().get_assignment("unit")
                return super().get_assignment(experiment_name, exposed_at)

            def queue_exposure(self, assignment):
                if assignment.name == "holdout_a" and not self.declined:
                    self.declined = True
                    return False
                return super().queue_exposure(assignment)

        self.clock.now = ANCHOR + 5
        context = self.subclass_context(
            Redirect, [switchback(1, "alias"),
                       unit_twin(2, "unit", holdoutIds=[11])],
            holdouts=[sb_holdout([0.0, 1.0])])
        context.get_treatment("alias")
        context.get_treatment("alias")
        self.assertEqual(["holdout_a", "unit"],
                         sorted(e[1] for e in
                                self.published_exposures(context)))

    def test_a_newly_linked_unit_keeps_a_resolved_slot(self):
        # As in the Java SDK 1.10.0 and JS 1.14.1, the cluster is read once
        # per period: a slot resolved with a linked unit set is kept when
        # another linked unit is added, agreeing or not, and an override
        # slot keeps its serving unit. Only a slot resolved with no linked
        # unit set (ABSENT) is resolved again.
        sources = clusters(UNIT_TYPE, CLUSTER_PATH, "visitor", "visitor_key")
        for key in ("other", CLUSTER_KEY):
            with self.subTest(key=key):
                self.client.published.clear()
                self.clock.now = ANCHOR + HOUR + 5
                context = self.create_context(
                    [switchback(switchbackClusters=sources)],
                    attributes={"visitor_key": key})
                self.assertEqual(EXPECTED_2_ARMS[1],
                                 context.peek_treatment("exp_sb"))
                context.set_unit("visitor", "v1")
                self.assertEqual(EXPECTED_2_ARMS[1],
                                 context.get_treatment("exp_sb"))
                self.assertEqual([(UNIT_TYPE, EXPECTED_2_ARMS[1])],
                                 [(e[2], e[3]) for e in
                                  self.published_exposures(context)])
        # An override slot keeps the serving unit it was resolved under,
        # even when the added unit comes first in the cluster map.
        first = clusters("visitor", "visitor_key", UNIT_TYPE, CLUSTER_PATH)
        self.client.published.clear()
        context = self.create_context(
            [switchback(switchbackClusters=first)],
            attributes={"visitor_key": CLUSTER_KEY},
            overrides={"exp_sb": 1})
        context.peek_treatment("exp_sb")
        context.set_unit("visitor", "v1")
        self.assertEqual(1, context.get_treatment("exp_sb"))
        self.assertEqual([(UNIT_TYPE, 1)],
                         [(e[2], e[3]) for e in
                          self.published_exposures(context)])


class ScopedOverrideRouteTest(SwitchbackTestCase):
    def test_a_walk_re_resolves_a_slot_returned_outside_its_scope(self):
        # The override first returns a period-0 slot it saved earlier (not
        # looked up in this read's scope), so the walk resolves the name
        # again through the override, which pins period 1 at +HOUR+7: that
        # slot is served and exposed at its lookup time.
        class Stash(Context):
            stash = None
            calls = 0

            def get_assignment(self, experiment_name, exposed_at=None):
                if experiment_name == "exp_sb" and self.stash is not None:
                    self.calls += 1
                    if self.calls == 1:
                        return self.stash
                    return super().get_assignment(
                        experiment_name, exposed_at=ANCHOR + HOUR + 7)
                return super().get_assignment(experiment_name, exposed_at)

        self.clock.now = ANCHOR + 5
        context = self.subclass_context(Stash, [switchback()])
        context.stash = Context.get_assignment(context, "exp_sb")
        context._switchback_names = frozenset()
        self.clock.now = ANCHOR + HOUR + 5
        self.assertEqual(EXPECTED_2_ARMS[1],
                         context.get_variable_value("sb.arm", -1))
        self.assertEqual(2, context.calls)
        self.assertEqual([("exp_sb", EXPECTED_2_ARMS[1], ANCHOR + HOUR + 7)],
                         [(e[1], e[3], e[4]) for e in
                          self.published_exposures(context)])

    def test_an_untimed_redirect_from_a_switchback_reads_the_clock(self):
        # get_treatment of the switchback exp_a at a caller time; its
        # override looks exp_b up with no time and returns it: exp_b is
        # read at the clock, not at the caller's time for exp_a.
        class Redirect(Context):
            def get_assignment(self, experiment_name, exposed_at=None):
                if experiment_name == "exp_a":
                    return super().get_assignment("exp_b")
                return super().get_assignment(experiment_name, exposed_at)

        self.clock.now = ANCHOR + 5
        context = self.subclass_context(
            Redirect, [switchback(1, "exp_a"), switchback(2, "exp_b")])
        value = context.get_treatment("exp_a", exposed_at=ANCHOR + HOUR + 1)
        self.assertEqual(EXPECTED_2_ARMS[0], value)
        self.assertEqual([("exp_b", EXPECTED_2_ARMS[0], ANCHOR + 5)],
                         [(e[1], e[3], e[4]) for e in
                          self.published_exposures(context)])


class OverrideCallingConventionTest(SwitchbackTestCase):
    def test_a_retry_keeps_the_outer_lookup_over_a_nested_peek(self):
        # The override for outer looks exp_sb up at +7 and peeks the
        # ordinary alias, whose override looks the same slot up at +9. The
        # first attempt's slot is retired by a queue hook (set_unit of its
        # unit while it was an override slot with no linked unit), so the
        # treatment retries: the retry is exposed at its own +7 lookup.
        class Nested(Context):
            def get_assignment(self, experiment_name, exposed_at=None):
                if experiment_name == "outer":
                    slot = super().get_assignment(
                        "exp_sb", exposed_at=ANCHOR + 7)
                    self.peek_treatment("alias")
                    return slot
                if experiment_name == "alias":
                    return super().get_assignment(
                        "exp_sb", exposed_at=ANCHOR + 9)
                return super().get_assignment(experiment_name, exposed_at)

        self.clock.now = ANCHOR + 5
        context = self.subclass_context(
            Nested, [switchback(), unit_twin(3, "outer"),
                     unit_twin(2, "alias")],
            units={}, overrides={"exp_sb": 1})
        queue = context.queue_exposure
        retired = []

        def hook(assignment):
            if not retired:
                retired.append(1)
                context.set_unit(UNIT_TYPE, UID)
                return False
            return queue(assignment)

        context.queue_exposure = hook
        self.assertEqual(1, context.get_treatment("outer"))
        self.assertEqual([("exp_sb", 1, ANCHOR + 7)],
                         [(e[1], e[3], e[4]) for e in
                          self.published_exposures(context)])

    def test_treatment_passes_exposed_at_on_an_ordinary_name(self):
        # 0.4.0's calling convention also holds on the scoped route an
        # ordinary name takes in a context with switchbacks.
        class Required(Context):
            def get_assignment(self, name, exposed_at):
                self.calls.append((name, exposed_at))
                return super().get_assignment(name, exposed_at)

        class KeywordOnly(Context):
            def get_assignment(self, name, *, exposed_at=None):
                self.calls.append((name, exposed_at))
                return super().get_assignment(name, exposed_at)

        for cls in (Required, KeywordOnly):
            with self.subTest(cls=cls.__name__):
                self.clock.now = ANCHOR + 5
                context = self.subclass_context(
                    cls, [switchback(), unit_twin(2, "exp_unit")])
                context.calls = []
                context.get_treatment("exp_unit")
                self.assertEqual([("exp_unit", None)], context.calls)

    def test_the_retry_passes_exposed_at_to_a_required_signature(self):
        # 0.4.0's retry called get_assignment(name, exposed_at=...); an
        # override whose exposed_at is required, positional or keyword-only,
        # is still called that way on the scoped retry.
        class Required(Context):
            def get_assignment(self, name, exposed_at):
                self.calls.append((name, exposed_at))
                if name == "outer":
                    return super().get_assignment("exp_sb", exposed_at)
                return super().get_assignment(name, exposed_at)

        class KeywordOnly(Context):
            def get_assignment(self, name, *, exposed_at):
                self.calls.append((name, exposed_at))
                if name == "outer":
                    return super().get_assignment("exp_sb", exposed_at)
                return super().get_assignment(name, exposed_at)

        for cls in (Required, KeywordOnly):
            with self.subTest(cls=cls.__name__):
                self.clock.now = ANCHOR + 5
                context = self.subclass_context(
                    cls, [switchback(), unit_twin(3, "outer")],
                    units={}, overrides={"exp_sb": 1})
                context.calls = []
                queue = context.queue_exposure
                retired = []

                def hook(assignment, context=context, queue=queue,
                         retired=retired):
                    if not retired:
                        retired.append(1)
                        context.set_unit(UNIT_TYPE, UID)
                        return False
                    return queue(assignment)

                context.queue_exposure = hook
                self.assertEqual(1, context.get_treatment("outer"))
                self.assertEqual([("outer", None)] * 2, context.calls)
                self.assertEqual([("exp_sb", 1, ANCHOR + 5)],
                                 [(e[1], e[3], e[4]) for e in
                                  self.published_exposures(context)])

    def test_the_retry_keeps_an_explicit_exposed_at(self):
        class Recording(Context):
            def get_assignment(self, name, exposed_at=None):
                self.calls.append((name, exposed_at))
                return super().get_assignment(name, exposed_at)

        self.clock.now = ANCHOR + 5
        context = self.subclass_context(
            Recording, [switchback(), unit_twin(3, "outer")],
            units={}, overrides={"outer": 1})
        context.calls = []
        self.retire_first_exposure(context)
        self.assertEqual(1, context.get_treatment("outer",
                                                  exposed_at=ANCHOR + 3))
        self.assertEqual([("outer", ANCHOR + 3)] * 2, context.calls)

    def test_the_unscoped_retry_keeps_the_keyword_convention(self):
        # With no switchback ever, the retry is 0.4.0's own: a keyword-only
        # override is still called with exposed_at= on it.
        class KeywordOnly(Context):
            def get_assignment(self, name, *, exposed_at):
                self.calls.append((name, exposed_at))
                return super().get_assignment(name, exposed_at)

        self.clock.now = ANCHOR + 5
        context = self.subclass_context(
            KeywordOnly, [unit_twin(3, "outer")],
            units={}, overrides={"outer": 1})
        context.calls = []
        self.retire_first_exposure(context)
        self.assertEqual(1, context.get_treatment("outer"))
        self.assertEqual([("outer", None)] * 2, context.calls)

    def test_a_walk_calls_a_name_only_override_on_a_unit_candidate(self):
        # 0.4.0's walk called get_assignment(name); the scoped walk keeps
        # that for a unit experiment it visits before the switchback.
        class NameOnly(Context):
            def get_assignment(self, name):
                self.calls.append(name)
                return super().get_assignment(name)

        for api in ("peek_variable_value", "get_variable_value"):
            with self.subTest(api=api):
                self.clock.now = ANCHOR + 5
                context = self.subclass_context(
                    NameOnly, [unit_twin(1, "exp_unit"), switchback(2)])
                context.calls = []
                getattr(context, api)("sb.arm", -1)
                self.assertEqual(["exp_unit"], context.calls)

    def test_a_copy_of_a_slot_from_a_closed_scope_is_served(self):
        # An earlier override read looked exp_sb up in its own scope, now
        # closed; a later read copies that slot after looking up only
        # exp_sb2. Its scope has no lookup of exp_sb, so the copy records
        # nothing and is served as the slot.
        import copy

        stash = []

        class Stale(Context):
            def get_assignment(self, name, exposed_at=None):
                if name == "early":
                    stash.append(super().get_assignment("exp_sb"))
                    return stash[-1]
                if name == "outer":
                    super().get_assignment("exp_sb2")
                    return copy.copy(stash[0])
                return super().get_assignment(name, exposed_at)

        for api in ("peek_treatment", "get_treatment"):
            with self.subTest(api=api):
                stash.clear()
                self.client.published.clear()
                self.clock.now = ANCHOR + 5
                context = self.subclass_context(
                    Stale, [switchback(), switchback(2, "exp_sb2"),
                            unit_twin(3, "outer"), unit_twin(4, "early")])
                context.peek_treatment("early")
                self.assertEqual(EXPECTED_2_ARMS[0],
                                 getattr(context, api)("outer"))
                # The copy served is exp_sb's, not exp_sb2's (the slot this
                # read looked up, which serves the same arm).
                expected = [] if api == "peek_treatment" else \
                    [(1, "exp_sb", EXPECTED_2_ARMS[0], ANCHOR + 5)]
                self.assertEqual(expected,
                                 [(e[0], e[1], e[3], e[4]) for e in
                                  self.published_exposures(context)])

    def test_a_stale_slot_is_resolved_again_at_the_callers_time(self):
        # The override returns exp_sb's slot (or a copy) fetched by an
        # earlier read; this read has no lookup for it, so get_treatment
        # resolves exp_sb again at the caller's explicit time, never at the
        # clock.
        import copy

        for shape in ("slot", "copy"):
            with self.subTest(shape=shape):
                stash = []

                class Stale(Context):
                    def get_assignment(self, name, exposed_at=None):
                        if name == "outer":
                            self.calls.append(exposed_at)
                            slot = stash[0]
                            return copy.copy(slot) if shape == "copy" \
                                else slot
                        return super().get_assignment(name, exposed_at)

                self.client.published.clear()
                self.clock.now = ANCHOR + 5
                context = self.subclass_context(
                    Stale, [switchback(), unit_twin(3, "outer")])
                context.calls = []
                stash.append(Context.get_assignment(context, "exp_sb"))
                self.clock.now = ANCHOR + 10
                self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment(
                    "outer", exposed_at=ANCHOR + 7))
                self.assertEqual([ANCHOR + 7] * 2, context.calls)
                self.assertEqual([("exp_sb", EXPECTED_2_ARMS[0], ANCHOR + 7)],
                                 [(e[1], e[3], e[4]) for e in
                                  self.published_exposures(context)])

    def test_a_variable_retry_keeps_the_walks_reading(self):
        # set_unit retires the winning switchback while it is exposed and the
        # clock crosses into period 1: the walk is retried at its own
        # reading, so the exposure stays in period 0.
        for hooked in (False, True):
            with self.subTest(hooked=hooked):
                self.client.published.clear()
                self.clock.now = ANCHOR + 5
                context = self.create_context([switchback()], units={},
                                              overrides={"exp_sb": 1})
                retired = []

                def retire(context=context, retired=retired):
                    if not retired:
                        retired.append(1)
                        context.set_unit(UNIT_TYPE, UID)
                        self.clock.now = ANCHOR + HOUR + 5
                        return True
                    return False

                if hooked:
                    queue = context.queue_exposure

                    def hook(assignment, queue=queue, retire=retire):
                        return False if retire() else queue(assignment)

                    context.queue_exposure = hook
                else:
                    expose = context._expose_switchback

                    def expose_at(assignment, at, expose=expose,
                                  retire=retire):
                        retire()
                        return expose(assignment, at)

                    context._expose_switchback = expose_at
                self.assertEqual(1, context.get_variable_value("sb.arm", -1))
                self.assertEqual([("exp_sb", 1, ANCHOR + 5)],
                                 [(e[1], e[3], e[4]) for e in
                                  self.published_exposures(context)])

    @staticmethod
    def retire_first_exposure(context):
        queue = context.queue_exposure
        retired = []

        def hook(assignment):
            if not retired:
                retired.append(1)
                context.set_unit(UNIT_TYPE, UID)
                return False
            return queue(assignment)

        context.queue_exposure = hook

    def test_scoping_outlives_the_last_switchback(self):
        # A refresh removed every switchback. An override still reads in its
        # own scope, so a slot it saved in period 0 (looked up outside this
        # read) is not exposed at a later read's time in period 1.
        class Saved(Context):
            saved = None

            def get_assignment(self, experiment_name, exposed_at=None):
                if experiment_name == "exp_unit" and self.saved is not None:
                    return self.saved
                return super().get_assignment(experiment_name, exposed_at)

        self.clock.now = ANCHOR + HOUR - 1
        context = self.subclass_context(
            Saved, [switchback(), unit_twin(2, "exp_unit")])
        context.saved = Context.get_assignment(context, "exp_sb")
        self.refresh_to(context, unit_twin(2, "exp_unit"))
        self.clock.now = ANCHOR + HOUR + 5
        context.get_treatment("exp_unit")
        self.assertEqual([], [e for e in self.published_exposures(context)
                              if e[1] == "exp_sb" and e[4] < ANCHOR + HOUR])


class RetryReResolveTest(SwitchbackTestCase):
    def test_a_retry_resolves_again_when_its_slot_has_no_reading(self):
        # The first unit attempt is retired by set_unit; a refresh makes
        # exp_sb a switchback (its route not yet updated) and the clock
        # moves to period 1. On the retry the override returns a period-0
        # slot it looked up outside the read, so the retry has no reading
        # for it and resolves exp_sb again, exposing period 1's slot.
        class Stash(Context):
            stash = None
            calls = 0

            def get_assignment(self, experiment_name, exposed_at=None):
                if experiment_name == "exp_sb":
                    self.calls += 1
                    if self.calls == 2:
                        return self.stash
                return super().get_assignment(experiment_name, exposed_at)

        self.clock.now = ANCHOR + 5
        other = switchback(2, "exp_other")
        context = self.subclass_context(
            Stash, [unit_twin(1, "exp_sb", unitType="late_id"), other],
            units={UNIT_TYPE: UID})
        queue = context.queue_exposure

        def hook(assignment):
            if not getattr(assignment, "switchback", False):
                context.set_unit("late_id", "late")
                self.refresh_to(context, switchback(), other)
                context.stash = Context.get_assignment(
                    context, "exp_sb", exposed_at=ANCHOR + 5)
                context._switchback_names = frozenset(["exp_other"])
                self.clock.now = ANCHOR + HOUR + 5
            return queue(assignment)

        context.queue_exposure = hook
        self.assertEqual(EXPECTED_2_ARMS[1], context.get_treatment("exp_sb"))
        self.assertEqual([("exp_sb", EXPECTED_2_ARMS[1], ANCHOR + HOUR + 5)],
                         [(e[1], e[3], e[4]) for e in
                          self.published_exposures(context)
                          if e[1] == "exp_sb"])


class ScopedWalkCandidateTest(SwitchbackTestCase):
    def test_a_walk_candidate_keeps_its_own_lookup_explicitness(self):
        # The override for exp_unit looks the strict exp_strict up at an
        # explicit +HOUR+7 (a mismatch, so it does not win the key) and then
        # another switchback with no time. The walk's shared reading stays
        # the clock's: exp_sb3 wins in period 0 and is exposed at +5.
        class Redirect(Context):
            nested = None

            def get_assignment(self, name, exposed_at=None):
                if name == "exp_unit":
                    slot = super().get_assignment(
                        "exp_strict", exposed_at=ANCHOR + HOUR + 7)
                    if self.nested == "untimed":
                        super().get_assignment("exp_other")
                    elif self.nested == "timed":
                        super().get_assignment("exp_other",
                                               exposed_at=ANCHOR + 3)
                    return slot
                return super().get_assignment(name, exposed_at)

        arms = [{"name": "A", "config": None}, {"name": "B", "config": None}]
        for nested in (None, "untimed", "timed"):
            for api in ("get_variable_value", "peek_variable_value"):
                with self.subTest(nested=nested, api=api):
                    self.client.published.clear()
                    self.clock.now = ANCHOR + 5
                    context = self.subclass_context(Redirect, [
                        unit_twin(1, "exp_unit"), switchback(3, "exp_sb3"),
                        switchback(2, "exp_strict", audienceStrict=True,
                                   audience=STRICT_GOLD_AUDIENCE,
                                   variants=arms),
                        switchback(4, "exp_other", variants=arms)])
                    context.nested = nested
                    self.assertEqual(EXPECTED_2_ARMS[0],
                                     getattr(context, api)("sb.arm", -1))
                    expected = [] if api.startswith("peek") else \
                        [("exp_sb3", EXPECTED_2_ARMS[0], ANCHOR + 5)]
                    self.assertEqual(expected,
                                     [(e[1], e[3], e[4]) for e in
                                      self.published_exposures(context)])

    def test_a_copy_in_a_nested_read_keeps_that_reads_lookup(self):
        # The nested alias read looks exp_sb up at +9, copies it, then
        # looks it up again at +11 and returns the copy: exposed at +9.
        import copy

        class Nested(Context):
            def get_assignment(self, name, exposed_at=None):
                if name == "outer":
                    super().get_assignment("exp_sb", exposed_at=ANCHOR + 7)
                    self.get_treatment("alias")
                    return super().get_assignment("outer2")
                if name == "alias":
                    slot = super().get_assignment("exp_sb",
                                                  exposed_at=ANCHOR + 9)
                    saved = copy.copy(slot)
                    super().get_assignment("exp_sb", exposed_at=ANCHOR + 11)
                    return saved
                return super().get_assignment(name, exposed_at)

        self.clock.now = ANCHOR + 5
        context = self.subclass_context(Nested, [
            switchback(), unit_twin(3, "outer"), unit_twin(2, "alias"),
            unit_twin(4, "outer2")])
        context.get_treatment("outer")
        self.assertIn(("exp_sb", ANCHOR + 9),
                      [(e[1], e[4]) for e in
                       self.published_exposures(context)])

    def test_a_slot_only_a_nested_read_looked_up_is_exposed(self):
        # The outer override peeks alias (whose override looks exp_sb up,
        # with or without a time, and saves a slot, copy or wrapper) and
        # returns that saved assignment: it is exposed at the nested
        # read's lookup, never lost.
        import copy
        from types import SimpleNamespace

        shapes = {"slot": lambda slot: slot, "copy": copy.copy,
                  "wrapper": lambda slot: SimpleNamespace(**vars(slot))}
        for pinned in (None, ANCHOR + 7):
            for name, shape in shapes.items():
                with self.subTest(pinned=pinned, shape=name):
                    class Nested(Context):
                        saved = None

                        def get_assignment(self, experiment_name,
                                           exposed_at=None):
                            if experiment_name == "outer":
                                self.peek_treatment("alias")
                                return self.saved
                            if experiment_name == "alias":
                                slot = super().get_assignment(
                                    "exp_sb", exposed_at=pinned)
                                self.saved = shape(slot)
                                return slot
                            return super().get_assignment(experiment_name,
                                                          exposed_at)

                    self.client.published.clear()
                    self.clock.now = ANCHOR + 5
                    context = self.subclass_context(Nested, [
                        switchback(), unit_twin(2, "alias"),
                        unit_twin(3, "outer")])
                    context.get_treatment("outer")
                    self.assertEqual(
                        [("exp_sb", ANCHOR + 5 if pinned is None
                          else pinned)],
                        [(e[1], e[4]) for e in
                         self.published_exposures(context)])

    def test_an_override_assigned_on_the_instance_is_scoped(self):
        # get_assignment assigned on the context instance: the outer lookup
        # at +7 is not moved by the nested alias peek of the same slot at +9.
        self.clock.now = ANCHOR + 5
        context = self.create_context([switchback(), unit_twin(3, "outer"),
                                       unit_twin(2, "alias")])
        original = context.get_assignment

        def get_assignment(name, exposed_at=None):
            if name == "outer":
                slot = original("exp_sb", exposed_at=ANCHOR + 7)
                context.peek_treatment("alias")
                return slot
            if name == "alias":
                return original("exp_sb", exposed_at=ANCHOR + 9)
            return original(name, exposed_at)

        context.get_assignment = get_assignment
        self.assertEqual(EXPECTED_2_ARMS[0], context.get_treatment("outer"))
        self.assertEqual([("exp_sb", EXPECTED_2_ARMS[0], ANCHOR + 7)],
                         [(e[1], e[3], e[4]) for e in
                          self.published_exposures(context)])

    def test_a_raising_override_leaves_no_scope_behind(self):
        class Boom(Context):
            raised = False

            def get_assignment(self, name, exposed_at=None):
                if name == "exp_unit" and not self.raised:
                    self.raised = True
                    super().get_assignment("exp_sb")
                    raise RuntimeError("override failed")
                return super().get_assignment(name, exposed_at)

        self.clock.now = ANCHOR + 5
        context = self.subclass_context(
            Boom, [switchback(), unit_twin(2, "exp_unit")])
        for api in ("peek_treatment", "get_treatment"):
            context.raised = False
            with self.assertRaisesRegex(RuntimeError, "override failed"):
                getattr(context, api)("exp_unit")
            self.assertEqual([], context._switchback_read.scopes, api)

    def test_native_reads_open_no_scope(self):
        # Without an override, reads in a switchback context never take the
        # scoped route (its cost is only paid by overrides): no scope is on
        # the thread while the native read takes the context lock.
        self.clock.now = ANCHOR + 5
        context = self.create_context([switchback(),
                                       unit_twin(2, "exp_unit")])
        context.peek_treatment("exp_sb")
        read = context._switchback_read
        lock = context.context_lock
        acquire = lock.acquire_read
        depths = []

        def acquire_read():
            depths.append(len(read.scopes))
            acquire()

        lock.acquire_read = acquire_read
        try:
            context.get_treatment("exp_unit")
            context.peek_treatment("exp_unit")
            context.get_variable_value("sb.arm", -1)
            context.peek_variable_value("sb.arm", -1)
        finally:
            lock.acquire_read = acquire
        self.assertTrue(depths)
        self.assertEqual([0] * len(depths), depths)


class WalkExplicitnessTest(SwitchbackTestCase):
    ARMS = [{"name": "A", "config": None}, {"name": "B", "config": None}]

    def strict_context(self, cls):
        return self.subclass_context(cls, [
            unit_twin(1, "exp_unit"), switchback(3, "exp_sb3"),
            switchback(2, "exp_strict", audienceStrict=True,
                       audience=STRICT_GOLD_AUDIENCE, variants=self.ARMS)])

    def test_a_copy_keeps_its_lookups_explicitness_in_the_walk(self):
        # The override returns the strict exp_strict (a mismatch, so it does
        # not win the key) looked up at an explicit +HOUR+7, as the slot or
        # a copy: its time governs it alone, so exp_sb3 still wins in the
        # walk's own period 0. In the "nested" shape the lookup is made in a
        # nested peek of alias and stashed there: its explicitness is merged
        # up with its time.
        import copy

        for shape in ("slot", "copy", "nested"):
            for api in ("get_variable_value", "peek_variable_value"):
                with self.subTest(shape=shape, api=api):
                    stash = []

                    class Explicit(Context):
                        def get_assignment(self, name, exposed_at=None):
                            if name == "alias":
                                stash.append(super().get_assignment(
                                    "exp_strict",
                                    exposed_at=ANCHOR + HOUR + 7))
                            if name == "exp_unit":
                                if shape == "nested":
                                    self.peek_treatment("alias")
                                    return stash[-1]
                                slot = super().get_assignment(
                                    "exp_strict",
                                    exposed_at=ANCHOR + HOUR + 7)
                                return copy.copy(slot) \
                                    if shape == "copy" else slot
                            return super().get_assignment(name, exposed_at)

                    self.client.published.clear()
                    self.clock.now = ANCHOR + 5
                    context = self.strict_context(Explicit)
                    self.assertEqual(EXPECTED_2_ARMS[0],
                                     getattr(context, api)("sb.arm", -1))
                    expected = [] if api.startswith("peek") else \
                        [("exp_sb3", EXPECTED_2_ARMS[0], ANCHOR + 5)]
                    self.assertEqual(expected,
                                     [(e[1], e[3], e[4]) for e in
                                      self.published_exposures(context)])

    def test_an_untimed_redirect_shares_the_walks_reading(self):
        # The override returns exp_strict looked up with no time; the clock
        # moves on after its first reading. The walk keeps that one reading
        # for every switchback: exp_sb3 wins at +5, the clock read once.
        # The slot is returned as is or as a copy. Stashed (as the slot or a
        # copy) by a nested peek of alias, it is that read's lookup, not the
        # walk's: the loser keeps it and the walk reads the clock for exp_sb3
        # (+HOUR+7, period 1), as the walk had not read it. In "own-first"
        # the override's own untimed lookup is followed by a nested peek
        # that looks the same slot up at an explicit +7, which must not
        # make the outer lookup explicit.
        import copy

        for shape, api in ((s, a) for s in ("slot", "copy", "nested",
                                            "nested-copy", "own-first")
                           for a in ("get_variable_value",
                                     "peek_variable_value")):
            with self.subTest(shape=shape, api=api):
                stash = []

                class Untimed(Context):
                    def get_assignment(self, name, exposed_at=None):
                        if name == "alias":
                            slot = super().get_assignment(
                                "exp_strict", exposed_at=ANCHOR + 7
                                if shape == "own-first" else None)
                            stash.append(copy.copy(slot)
                                         if shape == "nested-copy" else slot)
                        if name == "exp_unit":
                            if shape == "own-first":
                                slot = super().get_assignment("exp_strict")
                                self.peek_treatment("alias")
                                return slot
                            if shape in ("nested", "nested-copy"):
                                self.peek_treatment("alias")
                                return stash[-1]
                            slot = super().get_assignment("exp_strict")
                            return copy.copy(slot) \
                                if shape == "copy" else slot
                        return super().get_assignment(name, exposed_at)

                self.client.published.clear()
                self.clock.now = ANCHOR + 5
                context = self.strict_context(Untimed)
                readings = []
                times = iter([ANCHOR + 5])

                def millis():
                    value = next(times, ANCHOR + HOUR + 7)
                    readings.append(value)
                    return value

                self.clock.millis = millis
                try:
                    value = getattr(context, api)("sb.arm", -1)
                finally:
                    del self.clock.millis
                # A losing slot a nested peek looked up keeps that read's
                # time: the walk reads the clock itself for exp_sb3.
                nested = shape in ("nested", "nested-copy")
                at = ANCHOR + HOUR + 7 if nested else ANCHOR + 5
                arm = EXPECTED_2_ARMS[1 if nested else 0]
                self.assertEqual(arm, value)
                self.assertEqual([ANCHOR + 5, at] if nested
                                 else [ANCHOR + 5], readings)
                expected = [] if api.startswith("peek") else \
                    [("exp_sb3", arm, at)]
                self.assertEqual(expected,
                                 [(e[1], e[3], e[4]) for e in
                                  self.published_exposures(context)])

    def test_a_nested_untimed_lookup_keeps_an_explicit_one_explicit(self):
        # The override looks exp_strict up at an explicit +7, then peeks
        # alias, whose untimed lookup of the same slot reads the clock (+5),
        # and returns its own slot. Its explicit time governs exp_strict only
        # and is never the walk's reading: exp_sb3 is resolved at the clock's
        # next reading, +H+7.
        class ExplicitOwn(Context):
            def get_assignment(self, name, exposed_at=None):
                if name == "alias":
                    super().get_assignment("exp_strict")
                if name == "exp_unit":
                    slot = super().get_assignment(
                        "exp_strict", exposed_at=ANCHOR + 7)
                    self.peek_treatment("alias")
                    return slot
                return super().get_assignment(name, exposed_at)

        self.client.published.clear()
        self.clock.now = ANCHOR + 5
        context = self.strict_context(ExplicitOwn)
        times = iter([ANCHOR + 5])
        self.clock.millis = lambda: next(times, ANCHOR + HOUR + 7)
        try:
            value = context.get_variable_value("sb.arm", -1)
        finally:
            del self.clock.millis
        self.assertEqual(EXPECTED_2_ARMS[1], value)
        self.assertEqual([("exp_sb3", EXPECTED_2_ARMS[1], ANCHOR + HOUR + 7)],
                         [(e[1], e[3], e[4]) for e in
                          self.published_exposures(context)])

    def test_an_instance_override_reads_the_walk_in_its_own_scope(self):
        # The same shapes through a get_assignment assigned on the context
        # instance: the walk scopes it as it scopes a subclass override.
        import copy

        for shape, api in ((s, a) for s in ("copy", "nested", "own-first")
                           for a in ("get_variable_value",
                                     "peek_variable_value")):
            with self.subTest(shape=shape, api=api):
                self.client.published.clear()
                self.clock.now = ANCHOR + 5
                context = self.strict_context(Context)
                original = context.get_assignment
                stash = []

                def get_assignment(name, exposed_at=None, shape=shape,
                                   context=context, original=original,
                                   stash=stash):
                    if name == "alias":
                        stash.append(original(
                            "exp_strict", exposed_at=ANCHOR + 7
                            if shape == "own-first" else None))
                    if name == "exp_unit":
                        if shape == "own-first":
                            slot = original("exp_strict")
                            context.peek_treatment("alias")
                            return slot
                        if shape == "nested":
                            context.peek_treatment("alias")
                            return stash[-1]
                        return copy.copy(original("exp_strict"))
                    return original(name, exposed_at)

                context.get_assignment = get_assignment
                readings = []
                times = iter([ANCHOR + 5])

                def millis(times=times, readings=readings):
                    value = next(times, ANCHOR + HOUR + 7)
                    readings.append(value)
                    return value

                self.clock.millis = millis
                try:
                    value = getattr(context, api)("sb.arm", -1)
                finally:
                    del self.clock.millis
                # A losing slot a nested peek looked up keeps that read's
                # time: the walk reads the clock itself for exp_sb3.
                nested = shape in ("nested", "nested-copy")
                at = ANCHOR + HOUR + 7 if nested else ANCHOR + 5
                arm = EXPECTED_2_ARMS[1 if nested else 0]
                self.assertEqual(arm, value)
                self.assertEqual([ANCHOR + 5, at] if nested
                                 else [ANCHOR + 5], readings)
                expected = [] if api.startswith("peek") else \
                    [("exp_sb3", arm, at)]
                self.assertEqual(expected,
                                 [(e[1], e[3], e[4]) for e in
                                  self.published_exposures(context)])

    def test_a_copy_made_two_reads_deep_keeps_its_lookup(self):
        # outer peeks alias1, which peeks alias2, which copies exp_sb looked
        # up at +HOUR+9; outer returns that copy: served and exposed in
        # period 1 at +HOUR+9.
        import copy

        class Deep(Context):
            saved = None

            def get_assignment(self, name, exposed_at=None):
                if name == "outer":
                    self.peek_treatment("alias1")
                    return self.saved
                if name == "alias1":
                    self.peek_treatment("alias2")
                elif name == "alias2":
                    slot = super().get_assignment(
                        "exp_sb", exposed_at=ANCHOR + HOUR + 9)
                    self.saved = copy.copy(slot)
                    return slot
                return super().get_assignment(name, exposed_at)

        self.clock.now = ANCHOR + 5
        context = self.subclass_context(Deep, [
            switchback(), unit_twin(2, "alias1"), unit_twin(4, "alias2"),
            unit_twin(3, "outer")])
        self.assertEqual(EXPECTED_2_ARMS[1], context.get_treatment("outer"))
        self.assertEqual([("exp_sb", EXPECTED_2_ARMS[1], ANCHOR + HOUR + 9)],
                         [(e[1], e[3], e[4]) for e in
                          self.published_exposures(context)])


class WalkReadingTest(SwitchbackTestCase):
    def test_a_walk_redirect_inherits_the_walks_reading(self):
        # exp_strict (id 1) is a strict-mismatch switchback the walk visits
        # first, which reads the clock at +5. exp_unit's override then
        # redirects untimed to exp_sb3 after the clock moved to the next
        # period. As in Java and JS the walk reads the clock once: exp_sb3
        # is served and exposed at +5, never in the later period. Only an
        # explicit time the override passes chooses its own.
        import copy
        from types import SimpleNamespace

        shapes = {"slot": lambda slot: slot, "copy": copy.copy,
                  "wrapper": lambda slot: SimpleNamespace(**vars(slot))}
        for (shape, wrap), api, pinned in (
                (s, a, p) for s in shapes.items()
                for a in ("get_variable_value", "peek_variable_value")
                for p in (None, ANCHOR + HOUR + 9)):
            with self.subTest(shape=shape, api=api, pinned=pinned):
                class Redirect(Context):
                    def get_assignment(self, name, exposed_at=None):
                        if name == "exp_unit":
                            return wrap(super().get_assignment(
                                "exp_sb3", exposed_at=pinned))
                        return super().get_assignment(name, exposed_at)

                value, readings, published = self.walk_readings(
                    Redirect, [
                        switchback(1, "exp_strict", audienceStrict=True,
                                   audience=STRICT_GOLD_AUDIENCE),
                        unit_twin(2, "exp_unit"), switchback(3, "exp_sb3")],
                    api, "sb.arm", -1)
                at = ANCHOR + 5 if pinned is None else pinned
                arm = EXPECTED_2_ARMS[0 if pinned is None else 1]
                self.assertEqual(arm, value)
                self.assertEqual([ANCHOR + 5], readings)
                expected = [] if api.startswith("peek") else \
                    [("exp_sb3", arm, at)]
                self.assertEqual(expected, published)

    def test_a_walk_override_reads_the_clock_once_for_its_lookups(self):
        # exp_unit, the walk's first candidate, has an override that looks
        # exp_sb up untimed (the walk's first clock reading, at +5), then
        # returns exp_sb3 looked up untimed after the clock moved to the
        # next period. Both lookups share the walk's one reading.
        class TwoLookups(Context):
            def get_assignment(self, name, exposed_at=None):
                if name == "exp_unit":
                    super().get_assignment("exp_sb")
                    return super().get_assignment("exp_sb3")
                return super().get_assignment(name, exposed_at)

        experiments = [unit_twin(1, "exp_unit"), switchback(2),
                       switchback(3, "exp_sb3")]
        for api in ("get_variable_value", "peek_variable_value"):
            with self.subTest(api=api):
                value, readings, published = self.walk_readings(
                    TwoLookups, experiments, api, "sb.arm", -1)
                self.assertEqual(EXPECTED_2_ARMS[0], value)
                self.assertEqual([ANCHOR + 5], readings)
                expected = [] if api.startswith("peek") else \
                    [("exp_sb3", EXPECTED_2_ARMS[0], ANCHOR + 5)]
                self.assertEqual(expected, published)

    def test_a_losing_candidates_side_lookup_sets_the_walks_reading(self):
        # exp_unit's override looks exp_sb up untimed, then returns exp_unit,
        # which loses (its unit is not set). That lookup took the walk's one
        # reading, so exp_sb3, the next candidate, is resolved at +5 too.
        class SideLookup(Context):
            def get_assignment(self, name, exposed_at=None):
                if name == "exp_unit":
                    super().get_assignment("exp_sb")
                return super().get_assignment(name, exposed_at)

        experiments = [unit_twin(1, "exp_unit", unitType="absent"),
                       switchback(2, config=None),
                       switchback(3, "exp_sb3")]
        experiments[1]["variants"] = [{"name": "A", "config": None},
                                      {"name": "B", "config": None}]
        for api in ("get_variable_value", "peek_variable_value"):
            with self.subTest(api=api):
                value, readings, published = self.walk_readings(
                    SideLookup, experiments, api, "sb.arm", -1)
                self.assertEqual(EXPECTED_2_ARMS[0], value)
                self.assertEqual([ANCHOR + 5], readings)
                self.assertEqual(
                    [] if api.startswith("peek") else
                    [("exp_sb3", EXPECTED_2_ARMS[0], ANCHOR + 5)], published)

    def test_an_explicit_lookup_never_becomes_the_walks_reading(self):
        # exp_unit's override looks exp_sb up at an explicit +H+9, then
        # returns exp_sb3 looked up untimed: the explicit time governs only
        # exp_sb's lookup, so exp_sb3 takes the walk's clock reading, +5.
        class ExplicitFirst(Context):
            def get_assignment(self, name, exposed_at=None):
                if name == "exp_unit":
                    super().get_assignment("exp_sb",
                                           exposed_at=ANCHOR + HOUR + 9)
                    return super().get_assignment("exp_sb3")
                return super().get_assignment(name, exposed_at)

        experiments = [unit_twin(1, "exp_unit"), switchback(2),
                       switchback(3, "exp_sb3")]
        for api in ("get_variable_value", "peek_variable_value"):
            with self.subTest(api=api):
                value, readings, published = self.walk_readings(
                    ExplicitFirst, experiments, api, "sb.arm", -1)
                self.assertEqual(EXPECTED_2_ARMS[0], value)
                self.assertEqual([ANCHOR + 5], readings)
                self.assertEqual(
                    [] if api.startswith("peek") else
                    [("exp_sb3", EXPECTED_2_ARMS[0], ANCHOR + 5)], published)

    def test_a_treatment_read_keeps_reading_the_clock_per_name(self):
        # Outside a variable walk the walk rule does not apply: a unit-named
        # get_treatment or peek_treatment whose override looks exp_sb up,
        # then returns exp_sb3 looked up untimed, reads the clock for each,
        # as before.
        class TwoLookups(Context):
            def get_assignment(self, name, exposed_at=None):
                if name == "outer":
                    super().get_assignment("exp_sb")
                    return super().get_assignment("exp_sb3")
                return super().get_assignment(name, exposed_at)

        experiments = [unit_twin(1, "outer"), switchback(2),
                       switchback(3, "exp_sb3")]
        for api in ("get_treatment", "peek_treatment"):
            with self.subTest(api=api):
                value, readings, published = self.walk_readings(
                    TwoLookups, experiments, api, "outer")
                self.assertEqual(EXPECTED_2_ARMS[1], value)
                self.assertEqual([ANCHOR + 5, ANCHOR + HOUR + 7], readings)
                self.assertEqual(
                    [] if api == "peek_treatment" else
                    [("exp_sb3", EXPECTED_2_ARMS[1], ANCHOR + HOUR + 7)],
                    published)

    def test_a_peek_reads_the_clock_for_each_untimed_lookup(self):
        # A peek whose override looks its own switchback up twice untimed
        # reads the clock for each, and serves the second lookup.
        class Twice(Context):
            def get_assignment(self, name, exposed_at=None):
                if name == "exp_sb":
                    super().get_assignment(name)
                    return super().get_assignment(name)
                return super().get_assignment(name, exposed_at)

        value, readings, _ = self.walk_readings(
            Twice, [switchback()], "peek_treatment", "exp_sb")
        self.assertEqual(EXPECTED_2_ARMS[1], value)
        self.assertEqual([ANCHOR + 5, ANCHOR + HOUR + 7], readings)

    def test_a_first_install_read_matches_its_returned_slot(self):
        # The override's first call installs exp_sb and exp_sb2, returns
        # exp_sb's slot and looks exp_sb2 up after it, across a period
        # boundary. The read has no scope, so the thread's last lookup
        # (exp_sb2, in period 1) is not exp_sb's: exp_sb is resolved again
        # and exposed exactly once, never at exp_sb2's reading.
        test = self

        class InstallsTwo(Context):
            calls = 0

            def get_assignment(self, name, exposed_at=None):
                if name == "exp_sb":
                    self.calls += 1
                    if self.calls == 1:
                        test.refresh_to(self, switchback(),
                                        switchback(2, "exp_sb2"))
                    slot = super().get_assignment(name, exposed_at)
                    super().get_assignment("exp_sb2")
                    return slot
                return super().get_assignment(name, exposed_at)

        self.client.published.clear()
        self.clock.now = ANCHOR + HOUR - 1
        context = self.subclass_context(InstallsTwo, [unit_twin(1, "exp_sb")])
        times = iter([ANCHOR + HOUR - 1])
        self.clock.millis = lambda: next(times, ANCHOR + HOUR)
        try:
            variant = context.get_treatment("exp_sb")
        finally:
            del self.clock.millis
        self.assertEqual([("exp_sb", variant)],
                         [(e[1], e[3]) for e in
                          self.published_exposures(context)])

    def test_a_retry_after_a_refresh_takes_the_switchback_route(self):
        # set_unit retires the first unit attempt and a refresh makes exp_sb
        # a switchback. The retry takes the switchback route: it resolves
        # exp_sb at its own reading (HOUR-1) and the override's untimed
        # redirect to exp_b reads the clock itself (HOUR), as any treatment
        # redirect does, so exp_b's period-1 arm is exposed there.
        class Redirect(Context):
            calls = 0

            def get_assignment(self, name, exposed_at=None):
                if name == "exp_sb":
                    self.calls += 1
                    if self.calls > 1:
                        return super().get_assignment("exp_b")
                return super().get_assignment(name, exposed_at)

        installed = [switchback(), switchback(3, "exp_b")]
        self.client.published.clear()
        context = self.subclass_context(
            Redirect, [unit_twin(1, "exp_sb", unitType="late_id"),
                       switchback(3, "exp_b")], units={UNIT_TYPE: UID})
        queue = context.queue_exposure
        hooked = []

        def hook(assignment):
            hooked.append(assignment)
            if len(hooked) == 1:
                context.set_unit("late_id", "late")
                self.refresh_to(context, *installed)
                readings = iter([ANCHOR + 1, ANCHOR + HOUR - 1])
                self.clock.millis = lambda: next(readings, ANCHOR + HOUR)
            return queue(assignment)

        context.queue_exposure = hook
        try:
            variant = context.get_treatment("exp_sb")
        finally:
            self.clock.__dict__.pop("millis", None)
        self.assertEqual(EXPECTED_2_ARMS[1], variant)
        self.assertEqual([("exp_b", EXPECTED_2_ARMS[1], ANCHOR + HOUR)],
                         [(e[1], e[3], e[4]) for e in
                          self.published_exposures(context)])

    def test_a_later_redirect_stays_on_the_walks_clock(self):
        # sb.arm's candidates are a strict switchback
        # that loses (it reads the walk's clock at HOUR-1), an ordinary
        # alias, and target. The alias override returns target untimed
        # after the clock moved to HOUR: target is served and exposed at
        # HOUR-1. With retry, the override's first call adds a unit, so the
        # walk is retried and must keep that reading; an explicit time still
        # governs its own lookup.
        for pinned, retry, api in (
                (p, r, a) for p in (None, ANCHOR + HOUR + 1)
                for r in (False, True)
                for a in ("get_variable_value", "peek_variable_value")):
            with self.subTest(pinned=pinned, retry=retry, api=api):
                class Alias(Context):
                    calls = 0

                    def get_assignment(self, name, exposed_at=None):
                        if name == "alias":
                            self.calls += 1
                            if retry and self.calls == 1:
                                self.set_unit("late_id", "late")
                            return super().get_assignment(
                                "target", exposed_at=pinned)
                        return super().get_assignment(name, exposed_at)

                self.client.published.clear()
                self.clock.now = ANCHOR + HOUR - 1
                context = self.subclass_context(Alias, [
                    switchback(1, "strict", audienceStrict=True,
                               audience=STRICT_GOLD_AUDIENCE),
                    unit_twin(2, "alias"), switchback(3, "target")])
                readings = []
                times = iter([ANCHOR + HOUR - 1])

                def millis(times=times, readings=readings):
                    value = next(times, ANCHOR + HOUR)
                    readings.append(value)
                    return value

                self.clock.millis = millis
                try:
                    value = getattr(context, api)("sb.arm", -1)
                finally:
                    del self.clock.millis
                at = ANCHOR + HOUR - 1 if pinned is None else pinned
                arm = EXPECTED_2_ARMS[0 if pinned is None else 1]
                self.assertEqual(2 if retry else 1, context.calls)
                self.assertEqual(arm, value)
                self.assertEqual([ANCHOR + HOUR - 1], readings)
                self.assertEqual(
                    [] if api.startswith("peek") else [("target", arm, at)],
                    [(e[1], e[3], e[4]) for e in
                     self.published_exposures(context)])

    def test_a_nested_read_never_moves_the_walks_reading(self):
        # exp_unit's override looks exp_sb up untimed (the walk's reading,
        # +5), then a public peek or treatment of exp_strict reads the clock
        # itself (+H+7); it returns the slot that nested read looked up (or
        # a copy), which loses. exp_sb3, the next candidate, is still
        # resolved at +5, never at the nested read's reading.
        import copy

        for nested, shape, api in (
                (n, s, a) for n in ("peek_treatment", "get_treatment")
                for s in ("slot", "copy")
                for a in ("get_variable_value", "peek_variable_value")):
            with self.subTest(nested=nested, shape=shape, api=api):
                class Nested(Context):
                    stash = None

                    def get_assignment(self, name, exposed_at=None):
                        if name == "exp_unit":
                            super().get_assignment("exp_sb")
                            getattr(self, nested)("exp_strict")
                            return copy.copy(self.stash) \
                                if shape == "copy" else self.stash
                        assignment = super().get_assignment(name, exposed_at)
                        if name == "exp_strict":
                            self.stash = assignment
                        return assignment

                experiments = [unit_twin(1, "exp_unit"), switchback(2),
                               switchback(3, "exp_sb3"),
                               switchback(5, "exp_strict", audienceStrict=True,
                                          audience=STRICT_GOLD_AUDIENCE)]
                experiments[1]["variants"] = [
                    {"name": "A", "config": None},
                    {"name": "B", "config": None}]
                value, readings, published = self.walk_readings(
                    Nested, experiments, api, "sb.arm", -1)
                self.assertEqual(EXPECTED_2_ARMS[0], value)
                self.assertEqual(
                    [] if api.startswith("peek") else
                    [("exp_sb3", EXPECTED_2_ARMS[0], ANCHOR + 5)],
                    [p for p in published if p[0] == "exp_sb3"])

    def test_a_winning_nested_slot_keeps_its_own_reading(self):
        # The override makes an untimed side lookup (the walk's reading,
        # +5), then a public peek of exp_sb3 reads the clock itself (+H+7),
        # and returns that slot (or a copy), which wins. The winner keeps its
        # own lookup's reading: exp_sb3's period-1 arm, exposed at +H+7.
        import copy

        for shape in ("slot", "copy"):
            with self.subTest(shape=shape):
                class NestedWinner(Context):
                    stash = None

                    def get_assignment(self, name, exposed_at=None):
                        if name == "exp_unit":
                            super().get_assignment("exp_sb")
                            self.peek_treatment("exp_sb3")
                            return copy.copy(self.stash) \
                                if shape == "copy" else self.stash
                        assignment = super().get_assignment(name, exposed_at)
                        if name == "exp_sb3":
                            self.stash = assignment
                        return assignment

                experiments = [unit_twin(1, "exp_unit"), switchback(2),
                               switchback(3, "exp_sb3")]
                experiments[1]["variants"] = [
                    {"name": "A", "config": None},
                    {"name": "B", "config": None}]
                value, _, published = self.walk_readings(
                    NestedWinner, experiments, "get_variable_value",
                    "sb.arm", -1)
                self.assertEqual(EXPECTED_2_ARMS[1], value)
                self.assertEqual(
                    [("exp_sb3", EXPECTED_2_ARMS[1], ANCHOR + HOUR + 7)],
                    published)

    def test_a_first_install_read_ignores_an_explicit_relookup(self):
        # The override's first call installs exp_sb, takes its slot (+5),
        # then looks exp_sb up again at an explicit +2H+9 and returns the
        # first slot. A read that installs the first switchback has no timing
        # scope, so the relookup's other slot replaced the
        # handoff and the returned one is resolved again (the override is
        # called again) at one new reading (+H+7, period 1), which serves
        # and stamps the one exposure. The discarded +2H+9 is never
        # published (period 2 would serve arm 0).
        test = self
        calls = []

        class Relookup(Context):
            def get_assignment(self, name, exposed_at=None):
                if name == "exp_sb":
                    calls.append(name)
                    if len(calls) == 1:
                        test.refresh_to(self, switchback())
                    slot = super().get_assignment(name, exposed_at)
                    super().get_assignment(
                        name, exposed_at=ANCHOR + 2 * HOUR + 9)
                    return slot
                return super().get_assignment(name, exposed_at)

        value, readings, published = self.walk_readings(
            Relookup, [unit_twin(1, "exp_sb")], "get_treatment", "exp_sb")
        self.assertEqual(EXPECTED_2_ARMS[1], value)
        self.assertEqual(2, len(calls))
        self.assertEqual([ANCHOR + 5, ANCHOR + HOUR + 7], readings)
        self.assertEqual([("exp_sb", EXPECTED_2_ARMS[1], ANCHOR + HOUR + 7)],
                         published)

    def test_a_later_walk_reads_the_clock_afresh(self):
        # The first walk's override makes an untimed side lookup (+5); the
        # second walk's override makes none. Each walk has its own reading:
        # the second resolves exp_sb3 at the clock's next reading, +H+7.
        class SideOnce(Context):
            calls = 0

            def get_assignment(self, name, exposed_at=None):
                if name == "exp_unit":
                    self.calls += 1
                    if self.calls == 1:
                        super().get_assignment("exp_sb")
                return super().get_assignment(name, exposed_at)

        experiments = [unit_twin(1, "exp_unit", unitType="absent"),
                       switchback(2), switchback(3, "exp_sb3")]
        experiments[1]["variants"] = [{"name": "A", "config": None},
                                      {"name": "B", "config": None}]
        self.client.published.clear()
        self.clock.now = ANCHOR + 5
        context = self.subclass_context(SideOnce, experiments)
        times = iter([ANCHOR + 5])
        self.clock.millis = lambda: next(times, ANCHOR + HOUR + 7)
        try:
            first = context.peek_variable_value("sb.arm", -1)
            second = context.get_variable_value("sb.arm", -1)
        finally:
            del self.clock.millis
        self.assertEqual((EXPECTED_2_ARMS[0], EXPECTED_2_ARMS[1]),
                         (first, second))
        self.assertEqual([("exp_sb3", EXPECTED_2_ARMS[1], ANCHOR + HOUR + 7)],
                         [(e[1], e[3], e[4]) for e in
                          self.published_exposures(context)])

    def test_a_stale_slot_after_a_side_lookup_takes_the_walks_reading(self):
        # An earlier peek caches exp_sb3's slot. The walk's override then
        # makes an untimed side lookup (+5) and returns that stale slot: the
        # walk resolves exp_sb3 again at its reading, +5, without reading
        # the clock again.
        class Cached(Context):
            stash = None
            armed = False

            def get_assignment(self, name, exposed_at=None):
                if name == "exp_unit" and self.armed:
                    super().get_assignment("exp_sb")
                    return self.stash
                assignment = super().get_assignment(name, exposed_at)
                if name == "exp_sb3" and self.stash is None:
                    self.stash = assignment
                return assignment

        experiments = [unit_twin(1, "exp_unit"), switchback(2),
                       switchback(3, "exp_sb3")]
        experiments[1]["variants"] = [{"name": "A", "config": None},
                                      {"name": "B", "config": None}]
        self.client.published.clear()
        self.clock.now = ANCHOR + 1
        context = self.subclass_context(Cached, experiments)
        readings = []
        times = iter([ANCHOR + 1, ANCHOR + 5])

        def millis():
            value = next(times, ANCHOR + HOUR + 7)
            readings.append(value)
            return value

        self.clock.millis = millis
        try:
            context.peek_treatment("exp_sb3")
            context.armed = True
            value = context.get_variable_value("sb.arm", -1)
        finally:
            del self.clock.millis
        self.assertEqual(EXPECTED_2_ARMS[0], value)
        self.assertEqual([ANCHOR + 1, ANCHOR + 5], readings)
        self.assertEqual([("exp_sb3", EXPECTED_2_ARMS[0], ANCHOR + 5)],
                         [(e[1], e[3], e[4]) for e in
                          self.published_exposures(context)])

    def test_an_explicit_loser_after_a_side_lookup_keeps_the_reading(self):
        # The override makes an untimed side lookup (+5), then returns
        # exp_strict looked up at an explicit +H+9, which loses. The explicit
        # time governs exp_strict only: exp_sb3 is still resolved at +5.
        class ExplicitLoser(Context):
            def get_assignment(self, name, exposed_at=None):
                if name == "exp_unit":
                    super().get_assignment("exp_sb")
                    return super().get_assignment(
                        "exp_strict", exposed_at=ANCHOR + HOUR + 9)
                return super().get_assignment(name, exposed_at)

        experiments = [unit_twin(1, "exp_unit"), switchback(2),
                       switchback(3, "exp_sb3"),
                       switchback(5, "exp_strict", audienceStrict=True,
                                  audience=STRICT_GOLD_AUDIENCE)]
        for experiment in (experiments[1], experiments[3]):
            experiment["variants"] = [{"name": "A", "config": None},
                                      {"name": "B", "config": None}]
        for api in ("get_variable_value", "peek_variable_value"):
            with self.subTest(api=api):
                value, readings, published = self.walk_readings(
                    ExplicitLoser, experiments, api, "sb.arm", -1)
                self.assertEqual(EXPECTED_2_ARMS[0], value)
                self.assertEqual([ANCHOR + 5], readings)
                self.assertEqual(
                    [] if api.startswith("peek") else
                    [("exp_sb3", EXPECTED_2_ARMS[0], ANCHOR + 5)], published)

    def test_a_first_installed_switchback_keeps_its_lookup(self):
        # exp_sb is ordinary when the read starts. The override's first call
        # refreshes it into a switchback, then returns its lookup as the
        # slot, a copy or a wrapper, just before a period boundary. Every
        # shape keeps that first valid result: one override call, period
        # 0's arm, exposed at the lookup's time.
        import copy
        from types import SimpleNamespace

        shapes = {"slot": lambda slot: slot, "copy": copy.copy,
                  "wrapper": lambda slot: SimpleNamespace(**vars(slot))}
        for shape, wrap in shapes.items():
            with self.subTest(shape=shape):
                test = self

                class Installs(Context):
                    calls = 0

                    def get_assignment(self, name, exposed_at=None):
                        if name == "exp_sb":
                            self.calls += 1
                            if self.calls == 1:
                                test.refresh_to(self, switchback())
                            return wrap(super().get_assignment(
                                name, exposed_at))
                        return super().get_assignment(name, exposed_at)

                self.client.published.clear()
                self.clock.now = ANCHOR + HOUR - 1
                context = self.subclass_context(
                    Installs, [unit_twin(1, "exp_sb")])
                times = iter([ANCHOR + HOUR - 1])
                self.clock.millis = lambda times=times: next(
                    times, ANCHOR + HOUR)
                try:
                    variant = context.get_treatment("exp_sb")
                finally:
                    del self.clock.millis
                self.assertEqual(EXPECTED_2_ARMS[0], variant)
                self.assertEqual(1, context.calls)
                self.assertEqual(
                    [("exp_sb", EXPECTED_2_ARMS[0], ANCHOR + HOUR - 1)],
                    [(e[1], e[3], e[4]) for e in
                     self.published_exposures(context)])

    def test_a_first_installed_copy_follows_the_latest_lookup(self):
        # The override copies exp_sb looked up at +7, looks the same slot up
        # again at +9 and returns the copy, the slot or a wrapper of it.
        # With exp_sb a switchback before the read, a native copy keeps its
        # own lookup (+7); the slot and a wrapper use the slot's latest
        # (+9). When the override's first call installs exp_sb, the read has
        # no timing scope, so every shape follows that latest lookup (+9).
        # Each is exposed once,
        # with one override call, at the time that served it.
        import copy
        from types import SimpleNamespace

        shapes = {"slot": lambda slot: slot, "copy": copy.copy,
                  "wrapper": lambda slot: SimpleNamespace(**vars(slot))}
        for installs in (False, True):
            for shape, wrap in shapes.items():
                with self.subTest(installs=installs, shape=shape):
                    test = self
                    calls = []

                    class Relookup(Context):
                        def get_assignment(self, name, exposed_at=None):
                            if name == "exp_sb":
                                calls.append(name)
                                if installs and len(calls) == 1:
                                    test.refresh_to(self, switchback())
                                kept = wrap(super().get_assignment(
                                    name, exposed_at=ANCHOR + 7))
                                super().get_assignment(
                                    name, exposed_at=ANCHOR + 9)
                                return kept
                            return super().get_assignment(name, exposed_at)

                    value, _, published = self.walk_readings(
                        Relookup, [unit_twin(1, "exp_sb") if installs
                                   else switchback()],
                        "get_treatment", "exp_sb")
                    at = ANCHOR + (7 if shape == "copy" and not installs
                                   else 9)
                    self.assertEqual(EXPECTED_2_ARMS[0], value)
                    self.assertEqual(1, len(calls))
                    self.assertEqual([("exp_sb", EXPECTED_2_ARMS[0], at)],
                                     published)

    def test_a_first_install_walk_may_take_a_nested_losers_reading(self):
        # alias's override peeks the strict-audience loser and returns it.
        # With the switchbacks installed before the read, that peek is its
        # own read: the walk reads the clock itself for target (+H+7,
        # period 1). When alias's first call installs them, the read has no
        # timing scope, so the walk takes the peek's reading (+5, period 0)
        # for target. Either way
        # one reading serves the arm and stamps its exposure.
        test = self
        arms = [{"name": "A", "config": None}, {"name": "B", "config": None}]
        switchbacks = [
            switchback(2, "strict", audienceStrict=True,
                       audience=STRICT_GOLD_AUDIENCE, variants=arms),
            switchback(3, "target")]
        for installs in (False, True):
            stash = []

            class Alias(Context):
                calls = 0

                def get_assignment(self, name, exposed_at=None):
                    if name == "alias":
                        self.calls += 1
                        if installs and self.calls == 1:
                            test.refresh_to(self, unit_twin(1, "alias"),
                                            *switchbacks)
                        self.peek_treatment("strict")
                        return stash[-1]
                    slot = super().get_assignment(name, exposed_at)
                    if name == "strict":
                        stash.append(slot)
                    return slot

            experiments = [unit_twin(1, "alias")] + \
                ([] if installs else switchbacks)
            at = ANCHOR + 5 if installs else ANCHOR + HOUR + 7
            arm = EXPECTED_2_ARMS[0 if installs else 1]
            for api in ("get_variable_value", "peek_variable_value"):
                with self.subTest(installs=installs, api=api):
                    value, readings, published = self.walk_readings(
                        Alias, experiments, api, "sb.arm", -1)
                    self.assertEqual(arm, value)
                    self.assertEqual([ANCHOR + 5, ANCHOR + HOUR + 7],
                                     readings)
                    self.assertEqual(
                        [] if api.startswith("peek") else
                        [("target", arm, at)], published)

    def test_a_first_install_walk_never_takes_an_explicit_losers_time(self):
        # alias's first call installs the switchbacks and returns strict
        # looked up at an explicit +H+9, which loses. That time is strict's
        # alone: the walk reads the clock for target (+5, period 0) and
        # never serves or publishes at +H+9 (period 1).
        test = self
        arms = [{"name": "A", "config": None}, {"name": "B", "config": None}]

        class Alias(Context):
            calls = 0

            def get_assignment(self, name, exposed_at=None):
                if name == "alias":
                    self.calls += 1
                    if self.calls == 1:
                        test.refresh_to(
                            self, unit_twin(1, "alias"),
                            switchback(2, "strict", audienceStrict=True,
                                       audience=STRICT_GOLD_AUDIENCE,
                                       variants=arms),
                            switchback(3, "target"))
                    return super().get_assignment(
                        "strict", exposed_at=ANCHOR + HOUR + 9)
                return super().get_assignment(name, exposed_at)

        for api in ("get_variable_value", "peek_variable_value"):
            with self.subTest(api=api):
                value, readings, published = self.walk_readings(
                    Alias, [unit_twin(1, "alias")], api, "sb.arm", -1)
                self.assertEqual(EXPECTED_2_ARMS[0], value)
                self.assertEqual([ANCHOR + 5], readings)
                self.assertEqual(
                    [] if api.startswith("peek") else
                    [("target", EXPECTED_2_ARMS[0], ANCHOR + 5)], published)

    def test_an_explicit_loser_starts_the_walks_reading(self):
        # exp_unit's override returns strict looked up at an explicit +H+9
        # (inside its scope, as a copy, from a nested peek, or its own
        # explicit lookup followed by a nested untimed one of the same
        # slot): it loses. Its time is strict's alone (the nested lookup,
        # at +H+5, hits the same period slot and must not make it untimed),
        # and the walk takes its own reading right there, before alias's
        # override peeks exp_sb. The clock reads +H+5 (the nested untimed
        # lookup, if any), then H-1, then +H+7: target is served and
        # exposed at the walk's reading, in period 0.
        import copy

        arms = [{"name": "A", "config": None}, {"name": "B", "config": None}]
        experiments = [
            unit_twin(1, "exp_unit"),
            unit_twin(2, "alias", unitType="absent"),
            switchback(3, "target"),
            switchback(4, "exp_sb", variants=arms),
            switchback(5, "strict", audienceStrict=True,
                       audience=STRICT_GOLD_AUDIENCE, variants=arms),
            unit_twin(6, "inner"), unit_twin(7, "inner_untimed")]
        for shape in ("slot", "copy", "nested", "own-then-nested"):
            stash = []

            class Explicit(Context):
                def get_assignment(self, name, exposed_at=None):
                    if name == "inner":
                        stash.append(super().get_assignment(
                            "strict", exposed_at=ANCHOR + HOUR + 9))
                        return stash[-1]
                    if name == "inner_untimed":
                        return super().get_assignment("strict")
                    if name == "exp_unit":
                        if shape == "nested":
                            self.peek_treatment("inner")
                            return stash[-1]
                        slot = super().get_assignment(
                            "strict", exposed_at=ANCHOR + HOUR + 9)
                        if shape == "own-then-nested":
                            self.peek_treatment("inner_untimed")
                        return copy.copy(slot) if shape == "copy" else slot
                    if name == "alias":
                        self.peek_treatment("exp_sb")
                    return super().get_assignment(name, exposed_at)

            nested = shape == "own-then-nested"
            first = (ANCHOR + HOUR + 5, ANCHOR + HOUR - 1) if nested \
                else (ANCHOR + HOUR - 1,)
            for api in ("get_variable_value", "peek_variable_value"):
                with self.subTest(shape=shape, api=api):
                    value, readings, published = self.walk_readings(
                        Explicit, experiments, api, "sb.arm", -1,
                        first=first)
                    self.assertEqual(EXPECTED_2_ARMS[0], value)
                    self.assertEqual(
                        list(first) + [ANCHOR + HOUR + 7], readings)
                    self.assertEqual(
                        [] if api.startswith("peek") else
                        [("target", EXPECTED_2_ARMS[0], ANCHOR + HOUR - 1)],
                        published)

    def test_an_untimed_loser_leaves_the_walks_reading_to_the_next(self):
        # exp_unit's override returns strict looked up untimed inside its
        # nested peek of inner (as the slot or a copy), which then looks
        # exp_sb up at an explicit +2H+9: strict's time (+5) is the
        # nested read's, and it loses. The walk takes no reading there, so
        # alias's override peek of exp_sb reads first (H-1) and the walk
        # reads for target afterwards (+H+7): target is served and exposed
        # in period 1.
        import copy

        arms = [{"name": "A", "config": None}, {"name": "B", "config": None}]
        experiments = [
            unit_twin(1, "exp_unit"),
            unit_twin(2, "alias", unitType="absent"),
            switchback(3, "target"),
            switchback(4, "exp_sb", variants=arms),
            switchback(5, "strict", audienceStrict=True,
                       audience=STRICT_GOLD_AUDIENCE, variants=arms),
            unit_twin(6, "inner")]
        for shape in ("slot", "copy"):
            stash = []

            class Untimed(Context):
                def get_assignment(self, name, exposed_at=None):
                    if name == "inner":
                        slot = super().get_assignment("strict")
                        stash.append(copy.copy(slot) if shape == "copy"
                                     else slot)
                        super().get_assignment(
                            "exp_sb", exposed_at=ANCHOR + 2 * HOUR + 9)
                        return slot
                    if name == "exp_unit":
                        self.peek_treatment("inner")
                        return stash[-1]
                    if name == "alias":
                        self.peek_treatment("exp_sb")
                    return super().get_assignment(name, exposed_at)

            for api in ("get_variable_value", "peek_variable_value"):
                with self.subTest(shape=shape, api=api):
                    value, readings, published = self.walk_readings(
                        Untimed, experiments, api, "sb.arm", -1,
                        first=(ANCHOR + 5, ANCHOR + HOUR - 1))
                    self.assertEqual(EXPECTED_2_ARMS[1], value)
                    self.assertEqual(
                        [ANCHOR + 5, ANCHOR + HOUR - 1, ANCHOR + HOUR + 7],
                        readings)
                    self.assertEqual(
                        [] if api.startswith("peek") else
                        [("target", EXPECTED_2_ARMS[1], ANCHOR + HOUR + 7)],
                        published)


class DiscardedLookupTest(SwitchbackTestCase):
    def test_a_discarded_lookup_leaves_no_trace(self):
        # store-42 from the period start, store-43 from +8, both set before
        # either lookup. The override looks exp_sb up at +9 (store-43),
        # discards it, and returns its +7 lookup (store-42) as the slot, a
        # copy or a wrapper. The +7 lookup is the read's one resolution:
        # store-42's arm is served and exposed once, at +7 (not relabelled,
        # not dropped). The +9 lookup neither stamps the exposure nor seeds
        # the period's cluster; the +7 read then pins the period's arm.
        import copy
        from types import SimpleNamespace

        shapes = {"slot": lambda slot: slot, "copy": copy.copy,
                  "wrapper": lambda slot: SimpleNamespace(**vars(slot))}
        for shape, wrap in shapes.items():
            for api, args in (("get_treatment", ("exp_sb",)),
                              ("get_variable_value", ("sb.arm", -1))):
                with self.subTest(shape=shape, api=api):
                    class Discard(Context):
                        def get_assignment(self, name, exposed_at=None):
                            if name == "exp_sb":
                                super().get_assignment(
                                    name, exposed_at=ANCHOR + 9)
                                return wrap(super().get_assignment(
                                    name, exposed_at=ANCHOR + 7))
                            return super().get_assignment(name, exposed_at)

                    self.client.published.clear()
                    self.clock.now = ANCHOR
                    context = self.subclass_context(Discard, [switchback()])
                    context.set_attribute(CLUSTER_PATH, "store-42")
                    self.clock.now = ANCHOR + 8
                    context.set_attribute(CLUSTER_PATH, "store-43")
                    self.clock.now = ANCHOR + 20
                    expected = draw("store-42", 0, 2)
                    self.assertNotEqual(expected, draw("store-43", 0, 2))
                    self.assertEqual(expected, getattr(context, api)(*args))
                    self.assertEqual(
                        [("exp_sb", expected, ANCHOR + 7)],
                        [(e[1], e[3], e[4]) for e in
                         self.published_exposures(context)])
                    # The +7 read was the period's first effective read: the
                    # arm stays pinned for the period (a later cluster
                    # change takes effect next period) and nothing more is
                    # exposed in it.
                    context.set_attribute(CLUSTER_PATH, "store-43")
                    self.clock.now = ANCHOR + 30
                    self.assertEqual(expected, context.get_treatment("exp_sb"))
                    self.assertEqual(expected,
                                     context.get_variable_value("sb.arm", -1))
                    self.assertEqual([], self.published_exposures(context))

    def test_a_handed_off_treatment_drops_a_discarded_seed(self):
        # exp_sb is installed but not routed by name (as after a refresh
        # during its first resolution), so get_treatment hands it off
        # through its own timing scope. The override discards a +9 lookup
        # (store-43) and returns a copy of its +7 lookup (store-42): one
        # override call, store-42's arm served and exposed at +7.
        import copy

        calls = []

        class Discard(Context):
            def get_assignment(self, name, exposed_at=None):
                if name == "exp_sb":
                    calls.append(name)
                    super().get_assignment(name, exposed_at=ANCHOR + 9)
                    return copy.copy(super().get_assignment(
                        name, exposed_at=ANCHOR + 7))
                return super().get_assignment(name, exposed_at)

        self.client.published.clear()
        self.clock.now = ANCHOR
        context = self.subclass_context(Discard, [switchback()])
        context.set_attribute(CLUSTER_PATH, "store-42")
        self.clock.now = ANCHOR + 8
        context.set_attribute(CLUSTER_PATH, "store-43")
        self.clock.now = ANCHOR + 20
        context._switchback_names = frozenset()
        expected = draw("store-42", 0, 2)
        self.assertEqual(expected, context.get_treatment("exp_sb"))
        self.assertEqual(1, len(calls))
        self.assertEqual([("exp_sb", expected, ANCHOR + 7)],
                         [(e[1], e[3], e[4]) for e in
                          self.published_exposures(context)])

    def test_an_exposed_seed_is_kept(self):
        # The override exposes its +9 lookup (store-43) directly, then
        # returns a copy of its +7 lookup (store-42). The slot is already
        # exposed in this period, so it is not resolved again: one exposure
        # per period slot, and the read serves the exposed arm.
        import copy

        class ExposeThenReturn(Context):
            def get_assignment(self, name, exposed_at=None):
                if name == "exp_sb":
                    seeded = super().get_assignment(
                        name, exposed_at=ANCHOR + 9)
                    self.queue_exposure(seeded)
                    return copy.copy(super().get_assignment(
                        name, exposed_at=ANCHOR + 7))
                return super().get_assignment(name, exposed_at)

        self.client.published.clear()
        self.clock.now = ANCHOR
        context = self.subclass_context(ExposeThenReturn, [switchback()])
        context.set_attribute(CLUSTER_PATH, "store-42")
        self.clock.now = ANCHOR + 8
        context.set_attribute(CLUSTER_PATH, "store-43")
        self.clock.now = ANCHOR + 20
        exposed = draw("store-43", 0, 2)
        self.assertEqual(exposed, context.get_treatment("exp_sb"))
        self.assertEqual([("exp_sb", exposed, ANCHOR + 20)],
                         [(e[1], e[3], e[4]) for e in
                          self.published_exposures(context)])

    def setup_clusters(self, cls):
        # store-42 from the period start, store-43 from +8; the read at +20.
        self.client.published.clear()
        self.clock.now = ANCHOR
        context = self.subclass_context(cls, [switchback()])
        context.set_attribute(CLUSTER_PATH, "store-42")
        self.clock.now = ANCHOR + 8
        context.set_attribute(CLUSTER_PATH, "store-43")
        self.clock.now = ANCHOR + 20
        return context

    def test_a_kept_discarded_lookup_cannot_be_exposed_later(self):
        # The override keeps its discarded +9 lookup and queues it after the
        # read. The read replaced that slot, so the period slot is exposed
        # once, for the returned +7 lookup.
        import copy

        kept = []

        class Keep(Context):
            def get_assignment(self, name, exposed_at=None):
                if name == "exp_sb":
                    kept.append(super().get_assignment(
                        name, exposed_at=ANCHOR + 9))
                    return copy.copy(super().get_assignment(
                        name, exposed_at=ANCHOR + 7))
                return super().get_assignment(name, exposed_at)

        context = self.setup_clusters(Keep)
        expected = draw("store-42", 0, 2)
        self.assertEqual(expected, context.get_treatment("exp_sb"))
        context.queue_exposure(kept[0])
        self.assertTrue(kept[0].retired)
        self.assertEqual([("exp_sb", expected, ANCHOR + 7)],
                         [(e[1], e[3], e[4]) for e in
                          self.published_exposures(context)])

    def test_a_customised_copy_keeps_the_overrides_variant(self):
        # The override flips the variant on the copy or wrapper it returns
        # (built from the slot its +9 lookup seeded, so with store-43 set
        # at +8 it flips store-43's arm). With the cluster unchanged the
        # slot is not resolved again; with it changed the slot is resolved
        # again for store-42 at +7. Either way the variant the override set
        # is served and exposed at +7.
        import copy
        from types import SimpleNamespace

        shapes = {"copy": copy.copy,
                  "wrapper": lambda slot: SimpleNamespace(**vars(slot))}
        for changes in (False, True):
            for shape, wrap in shapes.items():
                for api, args in (("get_treatment", ("exp_sb",)),
                                  ("get_variable_value", ("sb.arm", -1))):
                    with self.subTest(changes=changes, shape=shape, api=api):
                        class Flip(Context):
                            def get_assignment(self, name, exposed_at=None):
                                if name == "exp_sb":
                                    super().get_assignment(
                                        name, exposed_at=ANCHOR + 9)
                                    result = wrap(super().get_assignment(
                                        name, exposed_at=ANCHOR + 7))
                                    result.variant = 1 - result.variant
                                    result.variables = \
                                        {"sb.arm": 10 + result.variant}
                                    return result
                                return super().get_assignment(name,
                                                              exposed_at)

                        if changes:
                            context = self.setup_clusters(Flip)
                            flipped = 1 - draw("store-43", 0, 2)
                        else:
                            self.client.published.clear()
                            self.clock.now = ANCHOR
                            context = self.subclass_context(
                                Flip, [switchback()])
                            context.set_attribute(CLUSTER_PATH, "store-42")
                            self.clock.now = ANCHOR + 20
                            flipped = 1 - draw("store-42", 0, 2)
                        self.assertEqual(
                            flipped if api == "get_treatment"
                            else 10 + flipped,
                            getattr(context, api)(*args))
                        self.assertEqual(
                            [("exp_sb", flipped, ANCHOR + 7)],
                            [(e[1], e[3], e[4]) for e in
                             self.published_exposures(context)])

    def test_overridden_variables_alone_keep_the_clusters_arm(self):
        # The override changes only the variables on the copy or wrapper it
        # returns: store-42's arm is still served and exposed at +7 (not the
        # discarded lookup's), with the variables it set.
        import copy
        from types import SimpleNamespace

        shapes = {"copy": copy.copy,
                  "wrapper": lambda slot: SimpleNamespace(**vars(slot))}
        for shape, wrap in shapes.items():
            with self.subTest(shape=shape):
                class Variables(Context):
                    def get_assignment(self, name, exposed_at=None):
                        if name == "exp_sb":
                            super().get_assignment(
                                name, exposed_at=ANCHOR + 9)
                            result = wrap(super().get_assignment(
                                name, exposed_at=ANCHOR + 7))
                            result.variables = {"sb.arm": 42}
                            return result
                        return super().get_assignment(name, exposed_at)

                context = self.setup_clusters(Variables)
                expected = draw("store-42", 0, 2)
                self.assertEqual(42, context.get_variable_value("sb.arm", -1))
                self.assertEqual(
                    [("exp_sb", expected, ANCHOR + 7)],
                    [(e[1], e[3], e[4]) for e in
                     self.published_exposures(context)])

    def test_a_defensive_copy_of_the_variables_is_no_customisation(self):
        # The override returns a copy or wrapper whose variables dict it
        # copied (equal values) without changing anything: store-42's arm
        # is served and exposed at +7, not the discarded lookup's.
        import copy
        from types import SimpleNamespace

        shapes = {"copy": copy.copy,
                  "wrapper": lambda slot: SimpleNamespace(**vars(slot))}
        for shape, wrap in shapes.items():
            for api, args in (("get_treatment", ("exp_sb",)),
                              ("get_variable_value", ("sb.arm", -1))):
                with self.subTest(shape=shape, api=api):
                    class Defensive(Context):
                        def get_assignment(self, name, exposed_at=None):
                            if name == "exp_sb":
                                super().get_assignment(
                                    name, exposed_at=ANCHOR + 9)
                                result = wrap(super().get_assignment(
                                    name, exposed_at=ANCHOR + 7))
                                result.variables = dict(result.variables)
                                return result
                            return super().get_assignment(name, exposed_at)

                    context = self.setup_clusters(Defensive)
                    expected = draw("store-42", 0, 2)
                    self.assertEqual(expected, getattr(context, api)(*args))
                    self.assertEqual(
                        [("exp_sb", expected, ANCHOR + 7)],
                        [(e[1], e[3], e[4]) for e in
                         self.published_exposures(context)])

    def test_an_unchanged_cluster_keeps_the_slot(self):
        # The discarded +9 lookup and the returned +7 lookup give the same
        # cluster (store-42 throughout): the slot is neither retired nor
        # replaced, so the read serves and exposes that very slot.
        import copy

        slots = []

        class Same(Context):
            def get_assignment(self, name, exposed_at=None):
                if name == "exp_sb":
                    super().get_assignment(name, exposed_at=ANCHOR + 9)
                    slots.append(super().get_assignment(
                        name, exposed_at=ANCHOR + 7))
                    return copy.copy(slots[-1])
                return super().get_assignment(name, exposed_at)

        self.client.published.clear()
        self.clock.now = ANCHOR
        context = self.subclass_context(Same, [switchback()])
        context.set_attribute(CLUSTER_PATH, "store-42")
        self.clock.now = ANCHOR + 20
        expected = draw("store-42", 0, 2)
        self.assertEqual(expected, context.get_treatment("exp_sb"))
        self.assertFalse(slots[0].retired)
        self.assertTrue(slots[0].exposed.value)
        self.assertEqual([("exp_sb", expected, ANCHOR + 7)],
                         [(e[1], e[3], e[4]) for e in
                          self.published_exposures(context)])

    def test_a_discarded_nested_read_leaves_no_trace(self):
        # The override peeks exp_sb at +9 (store-43) in a nested read, then
        # returns its own +7 lookup (store-42): store-42's arm is served
        # and exposed at +7.
        import copy
        from types import SimpleNamespace

        shapes = {"slot": lambda slot: slot, "copy": copy.copy,
                  "wrapper": lambda slot: SimpleNamespace(**vars(slot))}
        for nested in ("peek_treatment", "peek_variable_value"):
            for shape, wrap in shapes.items():
                for api, args in (("get_treatment", ("exp_sb",)),
                                  ("get_variable_value", ("sb.arm", -1))):
                    with self.subTest(nested=nested, shape=shape, api=api):
                        class Nested(Context):
                            inside = False

                            def get_assignment(self, name, exposed_at=None):
                                if name == "exp_sb" and not self.inside:
                                    self.inside = True
                                    try:
                                        self.clock.now = ANCHOR + 9
                                        if nested == "peek_treatment":
                                            self.peek_treatment("exp_sb")
                                        else:
                                            self.peek_variable_value(
                                                "sb.arm", -1)
                                    finally:
                                        self.inside = False
                                        self.clock.now = ANCHOR + 20
                                    return wrap(super().get_assignment(
                                        name, exposed_at=ANCHOR + 7))
                                return super().get_assignment(name,
                                                              exposed_at)

                        context = self.setup_clusters(Nested)
                        expected = draw("store-42", 0, 2)
                        self.assertEqual(expected,
                                         getattr(context, api)(*args))
                        self.assertEqual(
                            [("exp_sb", expected, ANCHOR + 7)],
                            [(e[1], e[3], e[4]) for e in
                             self.published_exposures(context)])

    def test_a_discarded_lookup_never_seeds_another_period(self):
        # store-42 from the anchor, store-43 from +H+8. The override
        # discards a period-1 lookup at +H+9 (store-43) and returns its +7
        # lookup: period 0, store-42, exposed at +7. A later plain read at
        # +H+7 is period 1's first effective read: the cluster then is
        # store-42, so its period-1 arm is served and exposed at +H+7, never
        # the discarded lookup's store-43 arm or its +H+9.
        for api, args in (("get_treatment", ("exp_sb",)),
                          ("get_variable_value", ("sb.arm", -1))):
            with self.subTest(api=api):
                class Discard(Context):
                    armed = True

                    def get_assignment(self, name, exposed_at=None):
                        if name == "exp_sb" and self.armed:
                            super().get_assignment(
                                name, exposed_at=ANCHOR + HOUR + 9)
                            return super().get_assignment(
                                name, exposed_at=ANCHOR + 7)
                        return super().get_assignment(name, exposed_at)

                self.client.published.clear()
                self.clock.now = ANCHOR
                context = self.subclass_context(Discard, [switchback()])
                context.set_attribute(CLUSTER_PATH, "store-42")
                self.clock.now = ANCHOR + HOUR + 8
                context.set_attribute(CLUSTER_PATH, "store-43")
                self.clock.now = ANCHOR + HOUR + 20
                first = draw("store-42", 0, 2)
                self.assertEqual(first, getattr(context, api)(*args))
                context.armed = False
                self.clock.now = ANCHOR + HOUR + 7
                second = draw("store-42", 1, 2)
                self.assertNotEqual(second, draw("store-43", 1, 2))
                self.assertEqual(second, getattr(context, api)(*args))
                self.assertEqual(
                    [("exp_sb", first, ANCHOR + 7),
                     ("exp_sb", second, ANCHOR + HOUR + 7)],
                    [(e[1], e[3], e[4]) for e in
                     self.published_exposures(context)])

    def test_a_discarded_lookup_never_evicts_an_exposed_period(self):
        # Periods 0 (store-42, at +5) and 1 (store-43, at +H+5) are exposed,
        # filling the two retained periods. The override then discards a
        # period-2 lookup and returns a period-0 lookup at +7: period 0 is
        # still retained and exposed, so its arm is served and nothing new
        # is published.
        for api, args in (("get_treatment", ("exp_sb",)),
                          ("get_variable_value", ("sb.arm", -1))):
            with self.subTest(api=api):
                class Discard(Context):
                    armed = False

                    def get_assignment(self, name, exposed_at=None):
                        if name == "exp_sb" and self.armed:
                            super().get_assignment(
                                name, exposed_at=ANCHOR + 2 * HOUR + 1)
                            return super().get_assignment(
                                name, exposed_at=ANCHOR + 7)
                        return super().get_assignment(name, exposed_at)

                self.client.published.clear()
                self.clock.now = ANCHOR
                context = self.subclass_context(Discard, [switchback()])
                context.set_attribute(CLUSTER_PATH, "store-42")
                self.clock.now = ANCHOR + 5
                period0 = getattr(context, api)(*args)
                self.clock.now = ANCHOR + 6
                context.set_attribute(CLUSTER_PATH, "store-43")
                self.clock.now = ANCHOR + HOUR + 5
                period1 = getattr(context, api)(*args)
                context.armed = True
                self.clock.now = ANCHOR + HOUR + 10
                self.assertEqual(period0, getattr(context, api)(*args))
                self.assertEqual(
                    [("exp_sb", period0, ANCHOR + 5),
                     ("exp_sb", period1, ANCHOR + HOUR + 5)],
                    [(e[1], e[3], e[4]) for e in
                     self.published_exposures(context)])

    def test_a_typed_variable_customisation_is_kept(self):
        # The override returns a copy whose variables hold True where the
        # slot holds 1 (True == 1 in Python): the caller gets True, and
        # store-42's arm is exposed at +7.
        import copy

        class Typed(Context):
            def get_assignment(self, name, exposed_at=None):
                if name == "exp_sb":
                    super().get_assignment(name, exposed_at=ANCHOR + 9)
                    result = copy.copy(super().get_assignment(
                        name, exposed_at=ANCHOR + 7))
                    result.variables = {"sb.arm": True}
                    return result
                return super().get_assignment(name, exposed_at)

        context = self.setup_clusters(Typed)
        value = context.get_variable_value("sb.arm", -1)
        self.assertIs(True, value)
        self.assertEqual(
            [("exp_sb", draw("store-42", 0, 2), ANCHOR + 7)],
            [(e[1], e[3], e[4]) for e in
             self.published_exposures(context)])

    def test_a_discarded_period_lookup_leaves_no_retained_period(self):
        # The override discards a period-1 lookup and returns its period-0
        # lookup. Only period 0 is retained afterwards; period 1 is
        # resolved afresh (and its slot was never exposed) on a later read.
        from sdk.context import _switchback_slot_key

        class Discard(Context):
            def get_assignment(self, name, exposed_at=None):
                if name == "exp_sb":
                    super().get_assignment(name, exposed_at=ANCHOR + HOUR + 9)
                    return super().get_assignment(name, exposed_at=ANCHOR + 7)
                return super().get_assignment(name, exposed_at)

        self.clock.now = ANCHOR + 20
        context = self.subclass_context(Discard, [switchback()])
        context.get_treatment("exp_sb")
        self.assertEqual({0}, context._switchback_epochs["exp_sb"].periods)
        self.assertNotIn(_switchback_slot_key("exp_sb", 1),
                         context.assignment_cache)

    def test_a_discarded_lookup_restores_the_slot_it_replaced(self):
        # Period 1's slot is cached by a peek. A refresh changes full-on so
        # that slot is no longer current; the override then discards a new
        # period-1 lookup (which replaces it) and returns its period-0
        # lookup. The replaced period-1 slot is restored, not left retired.
        from sdk.context import _switchback_slot_key

        class Discard(Context):
            armed = False

            def get_assignment(self, name, exposed_at=None):
                if name == "exp_sb" and self.armed:
                    super().get_assignment(name, exposed_at=ANCHOR + HOUR + 9)
                    return super().get_assignment(name, exposed_at=ANCHOR + 7)
                return super().get_assignment(name, exposed_at)

        self.clock.now = ANCHOR + HOUR + 5
        context = self.subclass_context(Discard,
                                        [switchback(fullOnVariant=0)])
        context.peek_treatment("exp_sb")
        key = _switchback_slot_key("exp_sb", 1)
        before = context.assignment_cache[key]
        self.refresh_to(context, switchback(fullOnVariant=1))
        context.armed = True
        self.clock.now = ANCHOR + HOUR + 20
        context.get_treatment("exp_sb")
        self.assertIs(before, context.assignment_cache[key])
        self.assertFalse(before.retired)

    def test_a_discarded_nested_period_lookup_is_settled_by_the_outer_read(
            self):
        # A nested peek the override makes at +H+9 installs period 1; the
        # override returns its own period-0 lookup. The nested install is
        # the outer read's to discard: period 1 is not retained.
        from sdk.context import _switchback_slot_key

        class Nested(Context):
            inside = False

            def get_assignment(self, name, exposed_at=None):
                if name == "exp_sb" and not self.inside:
                    self.inside = True
                    try:
                        self.clock.now = ANCHOR + HOUR + 9
                        self.peek_treatment("exp_sb")
                    finally:
                        self.inside = False
                        self.clock.now = ANCHOR + 20
                    return super().get_assignment(name, exposed_at=ANCHOR + 7)
                return super().get_assignment(name, exposed_at)

        self.clock.now = ANCHOR + 20
        context = self.subclass_context(Nested, [switchback()])
        context.get_treatment("exp_sb")
        self.assertEqual({0}, context._switchback_epochs["exp_sb"].periods)
        self.assertNotIn(_switchback_slot_key("exp_sb", 1),
                         context.assignment_cache)

    def test_a_handed_off_treatment_settles_its_lookups(self):
        # get_treatment's own scoped path (exp_sb not routed by name): the
        # override discards a period-1 lookup and returns its period-0
        # lookup; period 1 is not retained afterwards.
        from sdk.context import _switchback_slot_key

        class Discard(Context):
            def get_assignment(self, name, exposed_at=None):
                if name == "exp_sb":
                    super().get_assignment(name, exposed_at=ANCHOR + HOUR + 9)
                    return super().get_assignment(name, exposed_at=ANCHOR + 7)
                return super().get_assignment(name, exposed_at)

        self.clock.now = ANCHOR + 20
        context = self.subclass_context(Discard, [switchback()])
        context._switchback_names = frozenset()
        context.get_treatment("exp_sb")
        self.assertNotIn(_switchback_slot_key("exp_sb", 1),
                         context.assignment_cache)

    def test_an_effective_scoped_read_still_trims_old_periods(self):
        # Periods 0 and 1 are retained; a read through the override that
        # returns its period-2 lookup keeps periods 1 and 2 only.
        class Pass(Context):
            def get_assignment(self, name, exposed_at=None):
                return super().get_assignment(name, exposed_at)

        self.clock.now = ANCHOR + 5
        context = self.subclass_context(Pass, [switchback()])
        context.peek_treatment("exp_sb")
        self.clock.now = ANCHOR + HOUR + 5
        context.peek_treatment("exp_sb")
        self.clock.now = ANCHOR + 2 * HOUR + 5
        context.get_treatment("exp_sb")
        self.assertEqual({1, 2}, context._switchback_epochs["exp_sb"].periods)

    def test_a_raising_override_keeps_none_of_its_lookups(self):
        # An inner override looks exp_sb up at +H+9 (period 1, store-43)
        # and raises; the outer override catches it and returns its own +7
        # lookup. A later plain read at +H+7 is period 1's first effective
        # read: store-42's period-1 arm, exposed at +H+7.
        class Raising(Context):
            armed = True

            def get_assignment(self, name, exposed_at=None):
                if name == "inner":
                    super().get_assignment("exp_sb",
                                           exposed_at=ANCHOR + HOUR + 9)
                    raise RuntimeError("inner")
                if name == "exp_sb" and self.armed:
                    try:
                        self.peek_treatment("inner")
                    except RuntimeError:
                        pass
                    return super().get_assignment(name, exposed_at=ANCHOR + 7)
                return super().get_assignment(name, exposed_at)

        self.client.published.clear()
        self.clock.now = ANCHOR
        context = self.subclass_context(
            Raising, [switchback(), unit_twin(2, "inner")])
        context.set_attribute(CLUSTER_PATH, "store-42")
        self.clock.now = ANCHOR + HOUR + 8
        context.set_attribute(CLUSTER_PATH, "store-43")
        self.clock.now = ANCHOR + HOUR + 20
        first = draw("store-42", 0, 2)
        self.assertEqual(first, context.get_treatment("exp_sb"))
        context.armed = False
        self.clock.now = ANCHOR + HOUR + 7
        second = draw("store-42", 1, 2)
        self.assertEqual(second, context.get_treatment("exp_sb"))
        self.assertEqual(
            [("exp_sb", first, ANCHOR + 7),
             ("exp_sb", second, ANCHOR + HOUR + 7)],
            [(e[1], e[3], e[4]) for e in
             self.published_exposures(context)])

    def test_raising_overrides_leave_the_cache_bounded(self):
        # Each read's override looks up a new period, then raises: no period
        # it looked up is retained.
        class Raising(Context):
            def get_assignment(self, name, exposed_at=None):
                if name == "exp_sb":
                    super().get_assignment(
                        name, exposed_at=ANCHOR + self.period * HOUR + 5)
                    raise RuntimeError("raise")
                return super().get_assignment(name, exposed_at)

        self.clock.now = ANCHOR + 5
        context = self.subclass_context(Raising, [switchback()])
        context.peek_treatment = Context.peek_treatment.__get__(context)
        for period in range(20):
            context.period = period
            with self.assertRaises(RuntimeError):
                context.get_treatment("exp_sb")
        epoch = context._switchback_epochs.get("exp_sb")
        self.assertTrue(epoch is None or not epoch.periods, epoch.periods)
        self.assertEqual(
            [], [k for k in context.assignment_cache
                 if isinstance(k, tuple) and k[0] == "exp_sb"])

    def test_a_re_resolved_read_never_evicts_an_exposed_period(self):
        # Periods 0 and 1 are exposed (store-42). store-43 is set; the
        # override discards lookups at +3H+1 and +2H+9 and returns its
        # +2H+7 lookup, which is re-resolved for its cluster. Periods 1 and
        # 2 are retained, and a later read in period 1 serves its exposed
        # arm and publishes nothing new.
        class Discard(Context):
            armed = False

            def get_assignment(self, name, exposed_at=None):
                if name == "exp_sb" and self.armed:
                    super().get_assignment(name,
                                           exposed_at=ANCHOR + 3 * HOUR + 1)
                    super().get_assignment(name,
                                           exposed_at=ANCHOR + 2 * HOUR + 9)
                    return super().get_assignment(
                        name, exposed_at=ANCHOR + 2 * HOUR + 7)
                return super().get_assignment(name, exposed_at)

        self.client.published.clear()
        self.clock.now = ANCHOR
        context = self.subclass_context(Discard, [switchback()])
        context.set_attribute(CLUSTER_PATH, "store-42")
        self.clock.now = ANCHOR + 5
        context.get_treatment("exp_sb")
        self.clock.now = ANCHOR + HOUR + 5
        period1 = context.get_treatment("exp_sb")
        self.clock.now = ANCHOR + 2 * HOUR + 8
        context.set_attribute(CLUSTER_PATH, "store-43")
        context.armed = True
        self.clock.now = ANCHOR + 2 * HOUR + 20
        context.get_treatment("exp_sb")
        self.assertEqual({1, 2}, context._switchback_epochs["exp_sb"].periods)
        published = [(e[3], e[4]) for e in
                     self.published_exposures(context)]
        context.armed = False
        self.clock.now = ANCHOR + HOUR + 10
        self.assertEqual(period1, context.get_treatment("exp_sb"))
        self.assertEqual([], self.published_exposures(context))
        self.assertEqual(3, len(published))

    def test_a_concurrent_read_never_evicts_for_a_pending_lookup(self):
        # Thread A's override looks up period 3 and waits before returning
        # its period-2 lookup. Meanwhile thread B reads period 2 plainly.
        # Exposed period 1 must survive B's trim: A's period 3 is still
        # provisional, and A discards it.
        import threading

        looked_up = threading.Event()
        release = threading.Event()

        class Pausing(Context):
            def get_assignment(self, name, exposed_at=None):
                if name == "exp_sb" and \
                        threading.current_thread().name == "A":
                    super().get_assignment(name,
                                           exposed_at=ANCHOR + 3 * HOUR + 1)
                    looked_up.set()
                    release.wait(10)
                    return super().get_assignment(
                        name, exposed_at=ANCHOR + 2 * HOUR + 7)
                return super().get_assignment(name, exposed_at)

        self.client.published.clear()
        self.clock.now = ANCHOR + 5
        context = self.subclass_context(Pausing, [switchback()])
        context.get_treatment("exp_sb")
        self.clock.now = ANCHOR + HOUR + 5
        period1 = context.get_treatment("exp_sb")
        self.clock.now = ANCHOR + 2 * HOUR + 5
        thread = threading.Thread(
            target=lambda: context.get_treatment("exp_sb"), name="A")
        thread.start()
        self.assertTrue(looked_up.wait(10))
        Context.get_treatment(context, "exp_sb")
        release.set()
        thread.join(10)
        self.assertIn(1, context._switchback_epochs["exp_sb"].periods)
        self.published_exposures(context)
        self.clock.now = ANCHOR + HOUR + 10
        self.assertEqual(period1, context.get_treatment("exp_sb"))
        self.assertEqual([], self.published_exposures(context))

    def test_a_raising_handed_off_treatment_keeps_none_of_its_lookups(self):
        # get_treatment's own scoped path (exp_sb not routed by name): the
        # override looks up period 1 and raises. Period 1 is not retained.
        from sdk.context import _switchback_slot_key

        class Raising(Context):
            def get_assignment(self, name, exposed_at=None):
                if name == "exp_sb":
                    super().get_assignment(name, exposed_at=ANCHOR + HOUR + 9)
                    raise RuntimeError("raise")
                return super().get_assignment(name, exposed_at)

        self.clock.now = ANCHOR + 20
        context = self.subclass_context(Raising, [switchback()])
        context._switchback_names = frozenset()
        with self.assertRaises(RuntimeError):
            context.get_treatment("exp_sb")
        self.assertNotIn(_switchback_slot_key("exp_sb", 1),
                         context.assignment_cache)

    def test_a_re_resolved_slot_waits_for_the_read_to_trim(self):
        # Periods 0 and 1 are retained (not exposed: peeks). store-43 is set;
        # the override discards a +3H+1 lookup and returns its +2H+7 lookup
        # after a +2H+9 one, so +2H+7 is re-resolved. While the re-resolved
        # install is made, the +3H+1 install is still provisional: it is not
        # counted, so period 1 survives the read and period 3 does not.
        class Discard(Context):
            armed = False

            def get_assignment(self, name, exposed_at=None):
                if name == "exp_sb" and self.armed:
                    super().get_assignment(name,
                                           exposed_at=ANCHOR + 3 * HOUR + 1)
                    super().get_assignment(name,
                                           exposed_at=ANCHOR + 2 * HOUR + 9)
                    return super().get_assignment(
                        name, exposed_at=ANCHOR + 2 * HOUR + 7)
                return super().get_assignment(name, exposed_at)

        self.clock.now = ANCHOR
        context = self.subclass_context(Discard, [switchback()])
        context.set_attribute(CLUSTER_PATH, "store-42")
        self.clock.now = ANCHOR + 5
        context.peek_treatment("exp_sb")
        self.clock.now = ANCHOR + HOUR + 5
        context.peek_treatment("exp_sb")
        self.clock.now = ANCHOR + 2 * HOUR + 8
        context.set_attribute(CLUSTER_PATH, "store-43")
        context.armed = True
        observed = []
        trim = context._trim_switchback_periods

        def watch(name, keep):
            epoch = context._switchback_epochs[name]
            observed.append((sorted(epoch.periods), sorted(epoch.pending)))
            return trim(name, keep)

        context._trim_switchback_periods = watch
        self.clock.now = ANCHOR + 2 * HOUR + 20
        context.get_treatment("exp_sb")
        self.assertEqual({1, 2}, context._switchback_epochs["exp_sb"].periods)
        for periods, pending in observed:
            self.assertEqual([], pending, observed)

    def test_a_read_settling_after_a_refresh_leaves_the_new_epoch_alone(
            self):
        # Thread A's override looks period 1 up (old epoch), then a refresh
        # to a new iteration replaces the epoch. Thread B's override looks
        # period 1 up in the new epoch and waits. When A settles, B's
        # pending count on the new epoch must stay held.
        import threading

        a_looked = threading.Event()
        refreshed = threading.Event()
        b_looked = threading.Event()
        a_done = threading.Event()
        seen = []

        class Paired(Context):
            def get_assignment(self, name, exposed_at=None):
                if name != "exp_sb":
                    return super().get_assignment(name, exposed_at)
                who = threading.current_thread().name
                super().get_assignment(name, exposed_at=ANCHOR + HOUR + 9)
                if who == "A":
                    a_looked.set()
                    refreshed.wait(10)
                elif who == "B":
                    b_looked.set()
                    a_done.wait(10)
                    seen.append(dict(
                        self._switchback_epochs["exp_sb"].pending))
                return super().get_assignment(name, exposed_at=ANCHOR + 7)

        self.clock.now = ANCHOR + 20
        context = self.subclass_context(Paired, [switchback()])
        a = threading.Thread(
            target=lambda: context.get_treatment("exp_sb"), name="A")
        a.start()
        self.assertTrue(a_looked.wait(10))
        self.refresh_to(context, switchback(iteration=2))
        b = threading.Thread(
            target=lambda: context.peek_treatment("exp_sb"), name="B")
        b.start()
        self.assertTrue(b_looked.wait(10))
        refreshed.set()
        a.join(10)
        a_done.set()
        b.join(10)
        self.assertEqual([{1: 1}], seen)
        self.assertEqual({}, context._switchback_epochs["exp_sb"].pending)

class DegradedDefinitionDiagnosticTest(SwitchbackTestCase):
    def warnings_for(self, *definitions):
        with self.assertLogs("sdk.context", level="WARNING") as logs:
            import logging
            logging.getLogger("sdk.context").warning("marker")
            self.clock.now = ANCHOR + 5
            context = self.create_context([definitions[0]])
            for definition in definitions[1:]:
                self.refresh_to(context, definition)
        return [line for line in logs.output if "marker" not in line]

    def test_an_unusable_field_is_named_once_without_values(self):
        # Each malformed value carries a marker that must not be logged.
        cases = (
            ({"switchbackClusters": {UNIT_TYPE: "secret..marker"}},
             "unusable switchbackClusters: serving the legacy path (control "
             "with no exposure, unless an override is set)",
             ("secret", "marker", UNIT_TYPE)),
            ({"switchbackStartAt": ANCHOR + 7919},
             "unusable switchbackStartAt: no schedule draw",
             (str(ANCHOR + 7919),)),
            ({"switchbackPeriodMs": -7919},
             "unusable switchbackPeriodMs: no schedule draw",
             ("7919",)),
            ({"split": [0.7919]},
             "unusable split: no schedule draw",
             ("7919",)))
        for fields, message, markers in cases:
            with self.subTest(fields=sorted(fields)):
                definition = switchback(**fields)
                lines = self.warnings_for(definition, definition)
                self.assertEqual(1, len(lines), lines)
                self.assertTrue(lines[0].endswith(
                    "Switchback experiment 'exp_sb' has an " + message),
                    lines[0])
                for marker in markers:
                    self.assertNotIn(marker, lines[0])

    def test_a_valid_or_legacy_definition_logs_nothing(self):
        self.assertEqual([], self.warnings_for(
            switchback(), switchback(switchbackClusters=None)))

    def test_an_unreadable_field_never_stops_a_refresh(self):
        # A custom data provider's Experiment whose switchbackClusters
        # accessor raises: the switchback degrades, and a valid sibling
        # updated in the same refresh is still installed.
        from sdk.json.experiment import Experiment

        class Unreadable(Experiment):
            @property
            def switchbackClusters(self):
                raise RuntimeError("unreadable")

            @switchbackClusters.setter
            def switchbackClusters(self, value):
                pass

        self.clock.now = ANCHOR + 5
        context = self.create_context([unit_twin(2, "exp_unit",
                                                 fullOnVariant=0)])
        self.assertIsNone(context.get_experiment("exp_sb"))
        data = context_data([switchback(),
                             unit_twin(2, "exp_unit", fullOnVariant=1)])
        for experiment in data.experiments:
            if experiment.name == "exp_sb":
                experiment.__class__ = Unreadable
        self.client.refresh_data = data
        context.refresh()
        self.assertEqual(1, context.peek_treatment("exp_unit"))
        self.assertIsNotNone(context.get_experiment("exp_sb"))

    def test_a_diagnostic_that_raises_never_stops_the_install(self):
        # A field that reads fine for the definition but raises when the
        # diagnostic reads it again: the switchback and its siblings are
        # still installed.
        from sdk.json.experiment import Experiment

        class Flaky(Experiment):
            reads = 0

            @property
            def split(self):
                Flaky.reads += 1
                if Flaky.reads > 1:
                    raise RuntimeError("flaky")
                return [1.0]

            @split.setter
            def split(self, value):
                pass

        self.clock.now = ANCHOR + 5
        context = self.create_context([unit_twin(2, "exp_unit",
                                                 fullOnVariant=0)])
        data = context_data([switchback(),
                             unit_twin(2, "exp_unit", fullOnVariant=1)])
        for experiment in data.experiments:
            if experiment.name == "exp_sb":
                experiment.__class__ = Flaky
        self.client.refresh_data = data
        Flaky.reads = 0
        context.refresh()
        self.assertGreaterEqual(Flaky.reads, 2)
        self.assertEqual(1, context.peek_treatment("exp_unit"))
        self.assertIsNotNone(context.get_experiment("exp_sb"))


if __name__ == "__main__":
    unittest.main()
