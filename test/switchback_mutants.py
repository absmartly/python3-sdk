"""Mutation probes for switchback serving.

Run with `python -m test.switchback_mutants`. Each mutant is applied to a
temporary copy of the repository (the working tree is never modified) and the
switchback tests must fail against it. Exits non-zero if any mutant survives
or no longer matches the source.
"""
import pathlib
import shutil
import subprocess
import sys
import tempfile

REPO = pathlib.Path(__file__).resolve().parent.parent
TESTS = ["test.test_switchback_assigner", "test.test_context_switchback",
         "test.test_context_switchback_cluster",
         "test.test_default_context_event_serializer",
         "test.test_local_server_integration", "test.test_system_clock_utc"]
CONTEXT = "sdk/context.py"
SERVING = "sdk/internal/switchback_serving.py"
KEYS = "sdk/internal/switchback_cluster_keys.py"
PATH = "sdk/internal/switchback_attribute_path.py"
ASSIGNER = "sdk/internal/switchback_assigner.py"
SERIALIZER = "sdk/default_context_event_serializer.py"
DRAW = ("        assignment.variant = switchback_assigner.assign(\n"
        "            serving.cluster_key, period,"
        " experiment.switchback.seed,\n"
        "            len(data.split))")
DESIGN = ('        _identity_value(getattr(experiment, '
          '"switchbackDesignType", None)),\n')


def analysis_field(name):
    return (DESIGN, DESIGN + '        _identity_value(getattr(experiment, '
            '"%s", None)),\n' % name)


# Not probed: forcing _assignment_at's name check to True, and widening
# _get_assignment_at's check to any routed name. They are reached for a
# routed switchback name, or after the unit path returned None; that can be
# a unit name when a refresh restored a unit definition, but the switchback
# path then returns None for it and the unit path resolves it, so neither
# changes a result. Also not probed: dropping _resolved_time's slot check.
# _override_assignment_at sets read.resolved to the slot it is about to
# return, as the last step of every override lookup, and every caller reads
# it right after its own lookup, so the record always names the caller's
# slot (or a copy); the check is defensive only. The cost they would add
# is outside these probes; the unit fast paths are pinned by the routing
# tests. Also not probed: making
# _assignment_at's fallback read the clock again (get_assignment instead of
# _get_assignment_at with the walk's reading). Only the shared-key walk
# reaches it, after a refresh changed the definition mid-walk, and that
# refresh always invalidates the walk, which then retries at its kept
# reading: the slot resolved at the later reading is neither returned nor
# exposed. test_walk_double_handoff_after_a_switchback_keeps_the_reading
# pins the result. _read_time_of's slot check is probed below: an
# overridden read that began before the first switchback was installed has
# no scope and reaches it, so it must match only the slot returned.
MUTANTS = [
    # Cluster order and serving unit.
    ("cluster-order-sorted", SERVING,
     "for unit_type, path in clusters.items():",
     "for unit_type, path in sorted(clusters.items()):"),
    ("cluster-order-reversed", SERVING,
     "for unit_type, path in zip(source_types, source_paths):",
     "for unit_type, path in reversed(list(zip(source_types, "
     "source_paths))):"),
    ("cluster-order-unit-order", SERVING,
     "    for unit_type, path in zip(source_types, source_paths):\n",
     "    for unit_type, path in sorted(zip(source_types, source_paths), "
     "key=lambda e: list(units).index(e[0]) if e[0] in units else 99):\n"),
    ("disagreement-ignored", SERVING,
     "            disagreement = True", "            pass"),
    ("last-value-wins", SERVING,
     "        if key is None:\n            key = value",
     "        if True:\n            key = value"),
    ("allow-list-ignored", SERVING,
     "    if key is None or disagreement or not allowed(allowed_values, key):",
     "    if key is None or disagreement:"),
    ("empty-allow-list-blocks", SERVING,
     "    if not allowed_values:\n        return True",
     "    if allowed_values is None:\n        return True"),
    ("allow-list-str-coerce", SERVING,
     "        elif isinstance(value, int) and not isinstance(value, bool):\n"
     "            text = switchback_cluster_keys.normalize(value)\n",
     "        else:\n"
     "            text = str(value)\n"),
    ("ineligible-under-serving-unit", SERVING,
     "        return SwitchbackServing(INELIGIBLE, first, units[first])",
     "        return SwitchbackServing(INELIGIBLE, serving or first, "
     "units[serving or first])"),
    ("legacy-draws", SERVING,
     "        return SwitchbackServing(INELIGIBLE, unit_type, "
     "units[unit_type])",
     "        return SwitchbackServing(ELIGIBLE, unit_type, units[unit_type], "
     "str(units[unit_type]))"),
    # Raw, unhashed cluster key.
    ("hashed-key", CONTEXT, DRAW, DRAW.replace(
        "serving.cluster_key,", "hash_unit(serving.cluster_key),")),
    ("uid-as-key", CONTEXT, DRAW, DRAW.replace(
        "serving.cluster_key,", "str(serving.uid),")),
    ("hashed-uid-as-key", CONTEXT, DRAW, DRAW.replace(
        "serving.cluster_key,", "hash_unit(serving.uid),")),
    ("sticky-unit-draw", CONTEXT, DRAW,
     "        assignment.variant = assigner.assign(data.split, data.seedHi, "
     "data.seedLo)"),
    # Cluster-value rule.
    ("bool-is-int", KEYS,
     "    if isinstance(value, int) and not isinstance(value, bool):",
     "    if isinstance(value, int):"),
    ("whole-float-is-int", KEYS,
     "    if isinstance(value, int) and not isinstance(value, bool):",
     "    if (isinstance(value, int) and not isinstance(value, bool)) or "
     "(isinstance(value, float) and value.is_integer()):"),
    ("float-as-text", KEYS,
     "    if isinstance(value, int) and not isinstance(value, bool):",
     "    if isinstance(value, float):\n        return str(value)\n"
     "    if isinstance(value, int) and not isinstance(value, bool):"),
    ("empty-string-key", KEYS,
     "        return value if len(value) > 0 else None",
     "        return value"),
    ("container-as-key", KEYS,
     "    if isinstance(value, int) and not isinstance(value, bool):",
     "    if isinstance(value, (dict, list)):\n        return str(value)\n"
     "    if isinstance(value, int) and not isinstance(value, bool):"),
    # Period index, schedule and anchor.
    ("period-truncating-division", CONTEXT,
     "        return (now - self.start_at) // self.period_ms",
     "        return int((now - self.start_at) / self.period_ms)"),
    ("period-off-by-one", CONTEXT,
     "        return (now - self.start_at) // self.period_ms",
     "        return (now - self.start_at) // self.period_ms + 1"),
    ("period-ceiling", CONTEXT,
     "        return (now - self.start_at) // self.period_ms",
     "        return -((self.start_at - now) // self.period_ms)"),
    ("pre-anchor-draws", CONTEXT,
     "                not isinstance(now, int) or now < self.start_at:",
     "                not isinstance(now, int):"),
    ("unaligned-anchor-servable", CONTEXT,
     "            self.start_at % _SWITCHBACK_ANCHOR_ALIGNMENT_MS == 0 and \\",
     "            True and \\"),
    ("anchor-upper-bound-dropped", CONTEXT,
     "            0 <= self.start_at < _SWITCHBACK_MAX_ANCHOR_MS and \\",
     "            0 <= self.start_at and \\"),
    ("negative-anchor-servable", CONTEXT,
     "            0 <= self.start_at < _SWITCHBACK_MAX_ANCHOR_MS and \\",
     "            self.start_at < _SWITCHBACK_MAX_ANCHOR_MS and \\"),
    ("one-arm-servable", CONTEXT,
     "isinstance(split, (list, tuple)) and len(split) >= 2",
     "isinstance(split, (list, tuple)) and len(split) >= 1"),
    ("non-positive-period-servable", CONTEXT,
     "self.period_ms is not None and self.period_ms > 0 and \\",
     "self.period_ms is not None and self.period_ms != 0 and \\"),
    ('historic-exposed-at-ignored', CONTEXT,
     '                if now is None:\n                    now = exposed_at if exposed_at is not None else \\\n                        self.clock.millis()\n',
     '                if now is None:\n                    now = self.clock.millis()\n'),
    # Carryover, burn-in and burn-out (and the estimand) are analysis-only:
    # making any of them identity re-exposes on a refresh.
    ("carryover-is-identity", CONTEXT,
     *analysis_field("switchbackCarryoverDurationMs")),
    ("burn-in-is-identity", CONTEXT,
     *analysis_field("switchbackBurnInDurationMs")),
    ("burn-out-is-identity", CONTEXT,
     *analysis_field("switchbackBurnOutDurationMs")),
    ("estimand-is-identity", CONTEXT, *analysis_field("switchbackEstimand")),
    ("design-not-identity", CONTEXT, DESIGN, ""),
    ("clusters-not-identity", CONTEXT,
     '        _identity_value(getattr(experiment, "switchbackClusters", '
     'None)),\n', ""),
    ("allow-list-not-identity", CONTEXT,
     '        _identity_value(getattr(experiment, "switchbackClusterValues", '
     'None)),\n', ""),
    ("cluster-order-not-identity", CONTEXT,
     "            for key, child in reversed(list(item.items())):",
     "            for key, child in reversed(sorted(item.items(), "
     "key=lambda e: repr(e[0]))):"),
    # Holdouts never apply to a switchback.
    ("holdouts-apply", CONTEXT,
     "                switchbacks.append(experiment_variables)\n"
     "            elif holdouts_by_id:",
     "                switchbacks.append(experiment_variables)\n"
     "            if holdouts_by_id:"),
    # The schedule guard moved below traffic, intact: a pre-anchor traffic
    # hit is still silent, only a pre-anchor traffic miss is recorded.
    ("pre-anchor-check-after-traffic", CONTEXT,
     "        if period is None:\n            # Before the anchor or with an unservable schedule there is no\n            # draw: control, and nothing is recorded (the Java SDK's choice;\n            # the Collector would record it). This precedes traffic, so a\n            # traffic miss before the anchor is silent too.\n            assignment.eligible = False\n            assignment.switchback_silent = True\n            return\n\n        unit_hash = self.get_unit_hash(unit_type, serving.uid)\n        assigner = self.get_variant_assigner(unit_type, unit_hash)\n        if assigner.assign(data.trafficSplit, data.trafficSeedHi,\n                           data.trafficSeedLo) != 1:\n            # A traffic miss on an eligible cluster is recorded, as for a\n            # unit experiment.\n            assignment.eligible = False\n            return\n",
     '        unit_hash = self.get_unit_hash(unit_type, serving.uid)\n        assigner = self.get_variant_assigner(unit_type, unit_hash)\n        if assigner.assign(data.trafficSplit, data.trafficSeedHi,\n                           data.trafficSeedLo) != 1:\n            assignment.eligible = False\n            return\n        if period is None:\n            assignment.eligible = False\n            assignment.switchback_silent = True\n            return\n'),
    ("custom-before-traffic", CONTEXT,
     "        unit_hash = self.get_unit_hash(unit_type, serving.uid)\n",
     "        if custom is not None:\n           "
     " assignment.variant = custom\n"
     "            assignment.custom = True\n            return\n"
     "        unit_hash = self.get_unit_hash(unit_type, serving.uid)\n"),
    ("traffic-miss-silent", CONTEXT,
     "            # unit experiment.\n           "
     " assignment.eligible = False\n",
     "            # unit experiment.\n           "
     " assignment.eligible = False\n"
     "            assignment.switchback_silent = True\n"),
    ("ineligible-cluster-recorded", CONTEXT,
     "            assignment.eligible = False\n"
     "            assignment.switchback_silent = True\n"
     "            return\n\n        rule_variant",
     "            assignment.eligible = False\n            return\n\n"
     "        rule_variant"),
    ("strict-mismatch-silent", CONTEXT,
     "            # Recorded like a unit experiment's strict mismatch.\n"
     "            assignment.assigned = False\n",
     "            assignment.assigned = False\n"
     "            assignment.switchback_silent = True\n"),
    ("full-on-after-schedule-check", CONTEXT,
     "        if data.fullOnVariant != 0:\n"
     "            assignment.variant = data.fullOnVariant\n",
     "        if period is None:\n            assignment.eligible = False\n"
     "            assignment.switchback_silent = True\n            return\n"
     "        if data.fullOnVariant != 0:\n"
     "            assignment.variant = data.fullOnVariant\n"),
    ("rules-on-ineligible-cluster", CONTEXT,
     "        if serving.status == switchback_serving.INELIGIBLE:\n"
     "            # No value",
     "        if serving.status == switchback_serving.INELIGIBLE and "
     "data.assignmentRules is None:\n            # No value"),
    ("split-rule-on-unit-type", CONTEXT,
     "            data, unit_type=unit_type)\n        assignment.rule_variant",
     "            data)\n        assignment.rule_variant"),
    ("silent-slot-exposes", CONTEXT,
     "        if source.switchback_silent:\n",
     "        if source.switchback_silent and False:\n"),
    ("exposed-at-enqueue-time", CONTEXT,
     "            source, resolved_at if resolved_at is not None\n"
     "            else self.clock.millis())",
     "            source, self.clock.millis())"),
    ("override-under-unit-type", CONTEXT,
     "                assignment.unit_type = cached_serving.unit_type or \\\n"
     "                    self._switchback_fallback_unit_type(experiment)",
     "                assignment.unit_type = data.unitType"),
    ("fallback-is-declared-unit-type", CONTEXT,
     "        return sources[0][0] if sources is not None \\\n"
     "            else experiment.data.unitType",
     "        return experiment.data.unitType"),
    # Read once per period slot; retained periods.
    ("serving-reread-per-slot", CONTEXT,
     "            if cached_serving is None or \\\n"
     "                    cached_serving.status == switchback_serving.ABSENT:",
     "            if True:"),
    ("retain-three-periods", CONTEXT,
     "_SWITCHBACK_RETAINED_PERIODS = 2", "_SWITCHBACK_RETAINED_PERIODS = 3"),
    ("evict-newest-period", CONTEXT,
     "            evicted = min(p for p in settled if p != keep)",
     "            evicted = max(p for p in settled if p != keep)"),
    ("epoch-slots-kept", CONTEXT,
     "                self._drop_switchback_epoch(experiment_name)\n"
     "            if switchback is None:",
     "                self._switchback_epochs.pop(experiment_name, None)\n"
     "            if switchback is None:"),
    ("generation-kept-on-identity-change", CONTEXT,
     "                if previous is not None and previous.switchback is not "
     "None \\\n                        and"
     " previous.switchback.identity == \\\n"
     "                        switchback.identity:",
     "                if previous is not None and previous.switchback is not "
     "None:"),
    ("absent-slot-kept-on-set-unit", CONTEXT,
     "                        if not assignment.overridden or \\\n"
     "                                self._retire(assignment):\n"
     "                            del self.assignment_cache[name]",
     "                        pass"),
    ("custom-change-not-stale", CONTEXT,
     "        if not cached.rule_override and cached.switchback_custom != \\\n"
     "                self.custom_assignments.get(experiment_name):\n"
     "            return False", "        pass"),
    ("audience-change-not-stale", CONTEXT,
     "            if mismatch != cached.audience_mismatch:\n"
     "                return False\n",
     "            pass\n"),
    ("attributes-not-revalidated", CONTEXT,
     "        if rule_key == cached.rule_key and \\\n"
     "                self._attrs_seq <= (cached.attrs_seq or 0):",
     "        if rule_key == cached.rule_key:"),
    ("traffic-split-not-checked", CONTEXT,
     "        if data.fullOnVariant != cached.full_on_variant or \\\n"
     "                list(data.trafficSplit or []) != \\\n"
     "                list(cached.traffic_split or []):",
     "        if data.fullOnVariant != cached.full_on_variant:"),
    ("full-on-not-checked", CONTEXT,
     "        if data.fullOnVariant != cached.full_on_variant or \\\n"
     "                list(data.trafficSplit or []) != \\\n"
     "                list(cached.traffic_split or []):",
     "        if list(data.trafficSplit or []) != \\\n"
     "                list(cached.traffic_split or []):"),
    ('randomization-type-case-insensitive', CONTEXT,
     '            if randomization is not None and randomization == "switchback":',
     '            if str(randomization).lower() == "switchback":'),
    ("switchback-names-not-pruned", CONTEXT,
     "                self._prune_switchback_names()\n           "
     "     return None",
     "                return None"),
    ('names-without-pending-epochs', CONTEXT,
     '                self._switchback_names = frozenset(\n                    [e.data.name for e in switchbacks] +\n                    list(self._switchback_epochs))',
     '                self._switchback_names = frozenset(\n                    [e.data.name for e in switchbacks])'),
    ("name-not-kept-on-first-epoch", CONTEXT,
     "                    self._switchback_names = \\\n"
     "                        self._switchback_names | {experiment_name}",
     "                    pass"),
    ("name-kept-only-pre-anchor", CONTEXT,
     "            self._switchback_epochs[experiment_name] = epoch\n"
     "            # A refresh",
     "            self._switchback_epochs[experiment_name] = epoch\n"
     "            if period is not None:\n                return\n"
     "            # A refresh"),
    ("name-update-unlocked", CONTEXT,
     "            try:\n                self.data_lock.acquire_write()\n"
     "                if experiment_name not in self._switchback_names:\n"
     "                    self._switchback_names = \\\n"
     "                        self._switchback_names | {experiment_name}\n"
     "            finally:\n                self.data_lock.release_write()\n"
     "        if period is None:",
     "            self._switchback_names = \\\n"
     "                self._switchback_names | {experiment_name}\n"
     "        if period is None:"),
    ("prune-forgets-pending-epochs", CONTEXT,
     "                 if experiment.switchback is not None] +\n"
     "                list(self._switchback_epochs))\n        finally:",
     "                 if experiment.switchback is not None])\n"
     "        finally:"),
    ("assignment-fields-per-instance", CONTEXT,
     "        self.retired: bool = False\n",
     "        self.retired: bool = False\n"
     "        self.switchback_silent = False\n"),
    ('revalidation-not-recorded', CONTEXT,
     '        cached.rule_key = rule_key\n        cached.attrs_seq = checked_seq\n        return True',
     '        return True'),
    ("rule-won-audience-rechecked", CONTEXT,
     "        if not cached.rule_override and data.audience is"
     " not None and \\\n"
     "                len(data.audience) > 0:\n            match = self."
     "audience_matcher.evaluate(\n                data.audience, self."
     "_build_audience_attributes())\n            mismatch",
     "        if data.audience is not None and \\\n"
     "                len(data.audience) > 0:\n            match = self."
     "audience_matcher.evaluate(\n                data.audience, self."
     "_build_audience_attributes())\n            mismatch"),
    ("override-value-change-ignored", CONTEXT,
     "            return cached.overridden and \\\n"
     "                cached.variant == self.overrides[experiment_name]",
     "            return cached.overridden"),
    ('silent-slot-skips-close-check', CONTEXT,
     '                self.event_lock.acquire_write()\n                self.check_not_closed()\n                if source.retired:\n                    return False\n                assignment.exposed.compare_and_set(False, True)\n                return True',
     '                self.event_lock.acquire_write()\n                if source.retired:\n                    return False\n                assignment.exposed.compare_and_set(False, True)\n                return True'),
    ("hook-view-shared", CONTEXT,
     "            view = copy.copy(assignment)\n",
     "            view = assignment\n"),
    ("unit-path-applies-switchback", CONTEXT,
     "            if experiment is not None and experiment.switchback is not "
     "None:\n                return None\n"
     "            if experiment_name in self._switchback_epochs:",
     "            if experiment_name in self._switchback_epochs:"),
    ('unit-read-path-applies-switchback', CONTEXT,
     '                if (experiment is not None and\n                        experiment.switchback is not None) or \\\n                        assignment.switchback:',
     '                if assignment.switchback:'),
    ('zero-time-is-absent', CONTEXT,
     '            now = exposed_at if exposed_at is not None else \\\n                self.clock.millis()\n            assignment = self._assignment_at(experiment_name, exposed_at, now,\n',
     '            now = exposed_at if exposed_at else \\\n                self.clock.millis()\n            assignment = self._assignment_at(experiment_name, exposed_at, now,\n'),
    ('handoff-zero-time-is-absent', CONTEXT,
     '                if now is None:\n                    now = exposed_at if exposed_at is not None else \\\n                        self.clock.millis()\n',
     '                if now is None:\n                    now = exposed_at if exposed_at else \\\n                        self.clock.millis()\n'),
    ("resolved-zero-is-absent", CONTEXT,
     "            source, resolved_at if resolved_at is not None\n",
     "            source, resolved_at if resolved_at\n"),
    ("exposure-not-reconstructible", CONTEXT,
     "        if read_at is None or read_at == now:\n            return now",
     "        if True:\n            return now"),
    ("exposure-always-at-read", CONTEXT,
     "        if (current.status, current.unit_type, current.cluster_key) == "
     "\\\n                (serving.status, serving.unit_type, "
     "serving.cluster_key):\n            return now\n",
     ""),
    ("unbounded-digit-parse", PATH,
     "    if len(significant) > 10:\n        return None\n", ""),
    ("unreadable-switchback-fails-context", CONTEXT,
     "        try:\n            return cls(experiment)\n"
     "        except Exception as e:",
     "        try:\n            return cls(experiment)\n"
     "        except ZeroDivisionError as e:"),
    ("identity-ignores-map-keys", CONTEXT,
     "                stack.append((True, (\"key\", type(key).__name__, "
     "repr(key))))\n", ""),
    ("set-unit-re-exposes-absent-override", CONTEXT,
     "                        if not assignment.overridden or \\\n"
     "                                self._retire(assignment):\n"
     "                            del self.assignment_cache[name]",
     "                        if True:\n"
     "                            del self.assignment_cache[name]"),
    ("absent-serving-not-reread", CONTEXT,
     "            if cached_serving is None or \\\n"
     "                    cached_serving.status == switchback_serving.ABSENT:",
     "            if cached_serving is None:"),
    ('unit-revalidation-applies-switchback', CONTEXT,
     '                    if experiment is not None and \\\n                            experiment.switchback is not None:\n                        handoff = True\n                    elif experiment is not None and \\',
     '                    if experiment is not None and \\'),
    ("huge-int-raises", KEYS,
     "        try:\n            return str(int(value))\n"
     "        except ValueError:",
     "        try:\n            return str(int(value))\n"
     "        except ZeroDivisionError:"),
    ('variable-walk-clock-for-every-key', CONTEXT,
     '            elif now is None:\n                # A refresh may make the name a switchback in between',
     '            elif now is None and self._switchback_names:\n                now = self.clock.millis()\n                assignment = self._unit_first_at(name, now)\n            elif now is None:\n                # A refresh may make the name a switchback in between'),
    ('walk-handoff-only-when-exposing', CONTEXT,
     '                    elif scoped_explicit:\n',
     '                    elif scoped_explicit or not expose:\n'),
    ('treatment-retry-exposes-without-time', CONTEXT,
     '                if assignment.exposed.value or \\\n                        self._expose_at(assignment, resolved_at):\n                    break\n        return assignment.variant',
     '                if assignment.exposed.value or \\\n                        self._expose(assignment):\n                    break\n        return assignment.variant'),
    ('walk-unit-branch-rereads-clock', CONTEXT,
     '                assignment = self._unit_first_at(name, now)',
     '                assignment = self.get_assignment(name)'),
    ("unit-first-writes-read-time", CONTEXT,
     "    def _unit_first_at(self, experiment_name, now):\n",
     "    def _unit_first_at(self, experiment_name, now):\n"
     "        self._switchback_read.now = None\n"),
    ("unit-first-cold-switchback-lookup", CONTEXT,
     "    def _unit_first_at(self, experiment_name, now):\n",
     "    def _unit_first_at(self, experiment_name, now):\n"
     "        if experiment_name not in self.assignment_cache:\n"
     "            self._get_switchback_assignment(experiment_name, None, "
     "now)\n"),
    ("unit-first-cold-handoff", CONTEXT,
     "    def _unit_first_at(self, experiment_name, now):\n",
     "    def _unit_first_at(self, experiment_name, now):\n"
     "        if experiment_name not in self.assignment_cache:\n"
     "            return self._assignment_at(experiment_name, None, now)\n"),
    ('guard-silent-only', CONTEXT,
     '                        experiment.switchback is not None) or \\\n                        assignment.switchback:',
     '                        experiment.switchback is not None) or \\\n                        assignment.switchback_silent:'),
    ('guard-unexposed-only', CONTEXT,
     '                        experiment.switchback is not None) or \\\n                        assignment.switchback:',
     '                        experiment.switchback is not None) or \\\n                        (assignment.switchback and not assignment.exposed.value):'),
    ('guard-not-overridden-only', CONTEXT,
     '                        experiment.switchback is not None) or \\\n                        assignment.switchback:',
     '                        experiment.switchback is not None) or \\\n                        (assignment.switchback and experiment_name not in self.overrides):'),
    ('guard-installed-only', CONTEXT,
     '                        experiment.switchback is not None) or \\\n                        assignment.switchback:',
     '                        experiment.switchback is not None) or \\\n                        (assignment.switchback and experiment is not None):'),
    ("unit-write-keeps-stale-epoch", CONTEXT,
     "            if experiment_name in self._switchback_epochs:\n"
     "                # The name was a switchback until a refresh",
     "            if False:\n"
     "                # The name was a switchback until a refresh"),
    ("unit-write-drop-only-with-periods", CONTEXT,
     "            if experiment_name in self._switchback_epochs:\n"
     "                # The name was a switchback until a refresh",
     "            if experiment_name in self._switchback_epochs and \\\n"
     "                    self._switchback_epochs[experiment_name].periods:\n"
     "                # The name was a switchback until a refresh"),
    ("unit-write-drop-without-prune", CONTEXT,
     "                self._drop_switchback_epoch(experiment_name)\n"
     "                self._prune_switchback_names()\n"
     "            assignment = Assignment()",
     "                self._drop_switchback_epoch(experiment_name)\n"
     "            assignment = Assignment()"),
    ("unit-write-drop-only-if-installed", CONTEXT,
     "            if experiment_name in self._switchback_epochs:\n"
     "                # The name was a switchback until a refresh",
     "            if experiment_name in self._switchback_epochs and "
     "experiment is not None:\n"
     "                # The name was a switchback until a refresh"),
    ("unit-write-drop-before-switchback-check", CONTEXT,
     "            if experiment is not None and experiment.switchback is not "
     "None:\n                return None\n"
     "            if experiment_name in self._switchback_epochs:\n",
     "            if experiment_name in self._switchback_epochs:\n"
     "                self._drop_switchback_epoch(experiment_name)\n"
     "            if experiment is not None and experiment.switchback is not "
     "None:\n                return None\n"
     "            if experiment_name in self._switchback_epochs:\n"),
    ("unit-write-pops-epoch-only", CONTEXT,
     "                self._drop_switchback_epoch(experiment_name)\n"
     "                self._prune_switchback_names()\n"
     "            assignment = Assignment()",
     "                self._switchback_epochs.pop(experiment_name, None)\n"
     "                self._prune_switchback_names()\n"
     "            assignment = Assignment()"),
    ('unit-cache-reuses-switchback-slot', CONTEXT,
     '                        experiment.switchback is not None) or \\\n                        assignment.switchback:',
     '                        experiment.switchback is not None):'),
    ("unit-first-skipped-after-a-switchback", CONTEXT,
     "        assignment = self._get_unit_assignment(experiment_name, None)\n"
     "        if assignment is not None:\n"
     "            return assignment\n"
     "        return self._assignment_at(experiment_name, None, now)",
     "        return self._assignment_at(experiment_name, None, now)"),
    ('unit-fast-path-for-every-name', CONTEXT,
     '        if not _unit_only and experiment_name in self._switchback_names:\n            return self._get_assignment_at(',
     '        if False:\n            return self._get_assignment_at('),
    ('unit-fast-path-removed', CONTEXT,
     '        if not _unit_only and experiment_name in self._switchback_names:\n            return self._get_assignment_at(',
     '        if not _unit_only:\n            return self._get_assignment_at('),
    ('variable-walk-reads-per-experiment', CONTEXT,
     '            if name in self._switchback_names:\n                if now is None:\n                    now = self.clock.millis()\n                assignment = self._assignment_at(name, None, now)',
     '            if name in self._switchback_names:\n                now = self.clock.millis()\n                assignment = self._assignment_at(name, None, now)'),
    ("attribute-first-wins", CONTEXT,
     "                    (selected is None or set_at >= selected.setAt):",
     "                    (selected is None):"),
    ("future-attribute-visible", CONTEXT,
     "isinstance(set_at, (int, float)) and set_at <= now and \\",
     "isinstance(set_at, (int, float)) and \\"),
    ("attribute-name-python-strip", CONTEXT,
     "                    attribute.name.strip(_JAVA_TRIM) == name and \\",
     "                    attribute.name.strip() == name and \\"),
    ("attribute-name-not-trimmed", CONTEXT,
     "                    attribute.name.strip(_JAVA_TRIM) == name and \\",
     "                    attribute.name == name and \\"),
    # Attribute paths.
    ("dotted-path-readable", PATH,
     '    if "." in path:\n        return None', "    pass"),
    ("unterminated-quote-readable", PATH,
     "            if end < 0:\n                return None",
     "            if end < 0:\n                end = length"),
    ("trailing-index-supported", PATH,
     "(index < 0 or i == 0 or i == n - 1 or",
     "(index < 0 or i == 0 or"),
    ("plus-sign-index", PATH,
     '    negative = s.startswith("-")',
     '    s = s.lstrip("+")\n    negative = s.startswith("-")'),
    # 64-bit seed and the assigner.
    ("seed-low-word-sign-extended", CONTEXT,
     "        self.seed = (seed_hi << 32) | (seed_lo & 0xffffffff)",
     "        self.seed = (seed_hi << 32) | seed_lo"),
    ("seed-words-swapped", CONTEXT,
     "        self.seed = (seed_hi << 32) | (seed_lo & 0xffffffff)",
     "        self.seed = (seed_lo << 32) | (seed_hi & 0xffffffff)"),
    ("assigner-separator", ASSIGNER,
     '_SEPARATOR = "\\u001f"', '_SEPARATOR = ":"'),
    ("assigner-truncating-cycle", ASSIGNER,
     "    cycle_index = period_index // arm_count\n"
     "    cycle_slot = period_index % arm_count",
     "    cycle_index = int(period_index / arm_count)\n"
     "    cycle_slot = period_index - cycle_index * arm_count"),
    ("assigner-seed-high-word-first", ASSIGNER,
     "    buffers.put_uint32(buffer, 0, seed & 0xffffffff)\n"
     "    buffers.put_uint32(buffer, 4, (seed >> 32) & 0xffffffff)",
     "    buffers.put_uint32(buffer, 4, seed & 0xffffffff)\n"
     "    buffers.put_uint32(buffer, 0, (seed >> 32) & 0xffffffff)"),
    # Per-context switchback state is made on first use, not per context.
    ("switchback-read-made-eagerly", CONTEXT,
     "        self.publish_delay = config.publish_delay\n",
     "        self.publish_delay = config.publish_delay\n"
     "        self._switchback_read = threading.local()\n"),
    ("custom-field-coerced-under-data-lock", CONTEXT,
     "        finally:\n            self.data_lock.release_read()\n\n"
     "        if field is None:\n            return None\n",
     "            if field is not None and field_attr == 'value':\n"
     "                return self._coerce_custom_field_value(\n"
     "                    experiment_name, key, field.type, field.value)\n"
     "        finally:\n            self.data_lock.release_read()\n\n"
     "        if field is None:\n            return None\n"),
    # The handoff loop: a stale route still resolves, and repeats under one
    # unchanged payload give up instead of spinning.
    ("handoff-ignores-stale-route", CONTEXT,
     "            handed_off = True\n",
     "            pass\n"),
    ("handoff-never-gives-up", CONTEXT,
     "                    if stalled >= _MAX_STALLED_HANDOFFS:\n",
     "                    if False:\n"),
    ("handoff-stall-ignores-refresh", CONTEXT,
     "                else:\n                    stalled = 0\n",
     "                else:\n                    stalled += 1\n"),
    ("handoff-stall-compares-first-payload", CONTEXT,
     "            index = self.index\n            if handed_off or",
     "            index = index if index is not None else self.index\n"
     "            if handed_off or"),
    ("handoff-stall-exposes", CONTEXT,
     "        assignment.switchback_silent = True\n        assignment.eligible = False\n        return assignment\n",
     "        assignment.eligible = False\n        return assignment\n"),
    ("unit-attempt-drops-exposed-at", CONTEXT,
     "        return Context.get_assignment(self, experiment_name, exposed_at,\n"
     "                                      _unit_only=True)",
     "        return Context.get_assignment(self, experiment_name, None,\n"
     "                                      _unit_only=True)"),
    ("unit-attempt-through-the-override", CONTEXT,
     "        return Context.get_assignment(self, experiment_name, exposed_at,\n"
     "                                      _unit_only=True)",
     "        return self.get_assignment(experiment_name, exposed_at,\n"
     "                                   _unit_only=True)"),
    # Allow-list entries: an integer matches its decimal text, as Java's
    # decoder reads it (owner decision 2026-12-01).
    ("allow-list-drops-integers", SERVING,
     "        elif isinstance(value, int) and not isinstance(value, bool):\n",
     "        elif False:\n"),
    ("allow-list-integer-unnormalized", SERVING,
     "            text = switchback_cluster_keys.normalize(value)\n",
     "            text = repr(float(value))\n"),
    ("fill-ignores-a-switchback", CONTEXT,
     "                if experiment is not None and \\\n"
     "                        experiment.switchback is not None:\n"
     "                    # A refresh made the name a switchback after the routing\n",
     "                if False:\n"
     "                    # A refresh made the name a switchback after the routing\n"),
    ('hook-decline-is-retirement', CONTEXT,
     '            try:\n                self.queue_exposure(view)\n'
     '            finally:\n                read.forwarded = previous\n'
     '            return assignment.exposed.value or not source.retired\n',
     '            try:\n                queued = self.queue_exposure(view)\n'
     '            finally:\n                read.forwarded = previous\n'
     '            return queued is not False\n'),
    ("revalidation-records-the-newer-sequence", CONTEXT,
     "        cached.attrs_seq = checked_seq\n",
     "        cached.attrs_seq = self._attrs_seq\n"),
    ("cycle-check-unbounded-visits", PATH,
     "    budget[0] -= 1\n",
     "    pass\n"),
    ('override-scope-bypassed', CONTEXT,
     '        if getattr(self.get_assignment, "__func__", None) is not \\\n                Context.get_assignment:\n            return self._override_assignment_at',
     '        if False:\n            return self._override_assignment_at'),
    ('override-scope-not-used', CONTEXT,
     "            # override passed to super() chooses instead.\n            now = scope[1]\n",
     '            # override passed to super() chooses instead.\n            pass\n'),
    ('treatment-retires-without-retry', CONTEXT,
     '        for _ in range(_MAX_EXPOSURE_ATTEMPTS):\n            now = exposed_at',
     '        for _ in range(1):\n            now = exposed_at'),
    ('treatment-reoffers-exposed-slot', CONTEXT,
     '            if done or self._expose_at(assignment, resolved_at):',
     '            if self._expose_at(assignment, resolved_at):'),
    ('hook-retirement-ignored', CONTEXT,
     '                read.forwarded = previous\n'
     '            return assignment.exposed.value or not source.retired\n',
     '                read.forwarded = previous\n'
     '            return True\n'),
    ('rule-callback-stamp-too-late', CONTEXT,
     '        checked_seq = self._attrs_seq\n        rule_variant, _ = self._resolve_rule(\n            data, unit_type=serving.unit_type)\n',
     '        rule_variant, _ = self._resolve_rule(\n            data, unit_type=serving.unit_type)\n        checked_seq = self._attrs_seq\n'),
    ('intact-handoff-reresolved', CONTEXT,
     '            if resolved_at is None:\n'
     '                return self._switchback_treatment(experiment_name,\n',
     '            if True:\n'
     '                return self._switchback_treatment(experiment_name,\n'),
    ('nested-handoff-stale-slot-kept', CONTEXT,
     '                        now = self.clock.millis()\n                        assignment = self._assignment_at(name, None, now)\n',
     '                        now = self.clock.millis()\n'),
    ('retired-slot-offered-to-hook', CONTEXT,
     '                self.event_lock.acquire_write()\n                if source.retired:\n                    return False\n            finally:\n                self.event_lock.release_write()\n            view = copy.copy(assignment)',
     '                self.event_lock.acquire_write()\n            finally:\n                self.event_lock.release_write()\n            view = copy.copy(assignment)'),
    ('override-gets-positional-exposed-at', CONTEXT,
     '            else:\n                assignment = self.get_assignment(experiment_name,\n                                                 exposed_at=exposed_at)\n',
     '            else:\n                assignment = self.get_assignment(experiment_name,\n                                                 exposed_at)\n'),
    ("cached-slot-reparses-definition", CONTEXT,
     "        if not cached.switchback or cached.switchback_generation != \\\n"
     "                experiment.switchback.generation:\n"
     "            return False\n",
     "        _Switchback.installed(experiment.data)\n"
     "        if not cached.switchback or cached.switchback_generation != \\\n"
     "                experiment.switchback.generation:\n"
     "            return False\n"),
    ("treatment-drops-none-exposed-at", CONTEXT,
     "            if exposed_at is None and not treatment:\n",
     "            if exposed_at is None:\n"),
    ("identity-ignores-iteration", CONTEXT,
     '        _identity_value(getattr(experiment, "iteration", None)),\n',
     ""),
    ("identity-ignores-id", CONTEXT,
     '        _identity_value(getattr(experiment, "id", None)),\n',
     ""),
    ("float-exposed-at-ceiled", CONTEXT,
     "            now = math.floor(now)\n",
     "            now = math.ceil(now)\n"),
    ("walk-passes-none-exposed-at", CONTEXT,
     "            if exposed_at is None and not treatment:\n",
     "            if False:\n"),
    ("new-slot-attrs-seq-unstamped", CONTEXT,
     "        assignment.switchback_custom = custom\n",
     "        assignment.switchback_custom = custom\n"
     "        assignment.attrs_seq = 0\n"),
    ("non-finite-exposed-at-floored", CONTEXT,
     "        if isinstance(now, float) and math.isfinite(now):\n",
     "        if isinstance(now, float):\n"),
    ("serializer-strips-caller-nulls", SERIALIZER,
     "        event = jsons.dump(publish_event)\n",
     "        event = jsons.dump(publish_event, strip_nulls=True)\n"),
    ("serializer-keeps-entry-null-fields", SERIALIZER,
     "                    event[key] = [_without_null_fields(entry)\n"
     "                                  if isinstance(entry, dict) else entry\n"
     "                                  for entry in entries]\n",
     "                    pass\n"),
    ("serializer-keeps-event-null-fields", SERIALIZER,
     "            event = _without_null_fields(event)\n",
     ""),
    ("serializer-sorts-caller-keys", SERIALIZER,
     "        return bytearray(json.dumps(event), encoding='utf-8')\n",
     "        return bytearray(json.dumps(event, sort_keys=True), "
     "encoding='utf-8')\n"),
    ("serializer-raw-utf8", SERIALIZER,
     "        return bytearray(json.dumps(event), encoding='utf-8')\n",
     "        return bytearray(json.dumps(event, ensure_ascii=False), "
     "encoding='utf-8')\n"),
    ("serializer-assumes-an-event", SERIALIZER,
     "        if not isinstance(publish_event, PublishEvent):\n",
     "        if False:\n"),
    ("override-explicit-time-ignored", CONTEXT,
     "        if scope is not None and exposed_at is None and now is None and \\\n",
     "        if scope is not None and now is None and \\\n"),
    ("treatment-exposes-at-outer-reading", CONTEXT,
     "            resolved_at = self._resolved_time(assignment, now)\n",
     "            resolved_at = now\n"),
    ("walk-exposes-at-outer-reading", CONTEXT,
     "        resolved_at = candidate_at\n",
     "        resolved_at = now if candidate_at is not None else None\n"),
    ('peek-shares-the-outer-scope', CONTEXT,
     '            return self._scoped_lookup(experiment_name, None,\n                                       None)[0].variant\n',
     '            return self.get_assignment(experiment_name).variant\n'),
    ("walk-unit-branch-time-dropped", CONTEXT,
     "                assignment = self._unit_first_at(name, now)\n"
     "                if _switchback_slot(assignment) is not None:\n"
     "                    candidate_at = self._resolved_time(assignment, now)\n",
     "                assignment = self._unit_first_at(name, now)\n"),
    ('peek-without-own-scope', CONTEXT,
     "            # A peek through an override has its own timing scope, so a\n            # peek it makes while resolving an experiment reads the clock\n            # afresh and never moves the outer read's lookup time.\n            return self._scoped_lookup(",
     "            # A peek through an override has its own timing scope, so a\n            # peek it makes while resolving an experiment reads the clock\n            # afresh and never moves the outer read's lookup time.\n            return self.get_assignment(experiment_name), None\n            return self._scoped_lookup("),
    ("non-finite-time-served", CONTEXT,
     "            if self._non_finite(now):\n"
     "                # A non-finite time selects no period and cannot be an\n",
     "            if False:\n"
     "                # A non-finite time selects no period and cannot be an\n"),
    ("serializer-strips-attribute-nulls", SERIALIZER,
     "        event = jsons.dump(publish_event)\n",
     "        event = jsons.dump(publish_event)\n"
     "        if isinstance(event, dict) and event.get(\"attributes\"):\n"
     "            event[\"attributes\"] = jsons.dump(\n"
     "                publish_event.attributes, strip_nulls=True)\n"),
    ("read-side-non-finite-reuses-bare-slot", CONTEXT,
     "            if switchback is not None and not self._non_finite(now) and (\n",
     "            if switchback is not None and (\n"),
    ("non-finite-only-infinities", CONTEXT,
     "        return isinstance(value, float) and not math.isfinite(value)\n",
     "        return isinstance(value, float) and value in (math.inf, -math.inf)\n"),
    ("non-finite-only-positive", CONTEXT,
     "        return isinstance(value, float) and not math.isfinite(value)\n",
     "        return isinstance(value, float) and (value != value or value > 0 and not math.isfinite(value))\n"),
    ("copy-ignores-slot-retirement", CONTEXT,
     "    slot = getattr(assignment, \"switchback_slot\", None)\n"
     "    return slot if slot is not None else assignment\n",
     "    return assignment\n"),
    ('explicit-time-sets-the-walk', CONTEXT,
     '                    elif scoped_explicit:\n',
     '                    elif False:\n'),
    ("explicit-candidate-time-dropped", CONTEXT,
     "                        # shared reading is the clock's.\n"
     "                        candidate_at = handed\n",
     "                        # shared reading is the clock's.\n"),
    ("hook-precheck-on-the-copy", CONTEXT,
     "            try:\n"
     "                self.event_lock.acquire_write()\n"
     "                if source.retired:\n"
     "                    return False\n"
     "            finally:\n"
     "                self.event_lock.release_write()\n"
     "            view = copy.copy(assignment)\n",
     "            try:\n"
     "                self.event_lock.acquire_write()\n"
     "                if assignment.retired:\n"
     "                    return False\n"
     "            finally:\n"
     "                self.event_lock.release_write()\n"
     "            view = copy.copy(assignment)\n"),
    ("rerun-handoff-time-dropped", CONTEXT,
     "                            candidate_at = self._resolved_time(assignment, now)\n",
     "                            pass\n"),
    ("scope-keeps-only-the-last-slot", CONTEXT,
     "                        scope[2][assignment] = (now, exposed_at is not None)\n",
     "                        scope[2].clear()\n"
     "                        scope[2][assignment] = (now, exposed_at is not None)\n"),
    ("scope-keeps-first-time-per-slot", CONTEXT,
     "                        scope[2][assignment] = (now, exposed_at is not None)\n",
     "                        scope[2].setdefault(assignment, (now, exposed_at is not None))\n"),
    ('copy-does-not-capture-time', CONTEXT,
     '                clone._copied_lookup = (scope,) + lookups[self]\n',
     '                pass\n'),
    ('copy-ignores-scope', CONTEXT,
     '    if copied is not None and (\n            copied[0] is scope or',
     '    if copied is not None and (\n            True or'),
    ("only-timed-lookups-recorded", CONTEXT,
     "                    if scope is not None:\n"
     "                        # Keyed by the slot,",
     "                    if scope is not None and exposed_at is not None:\n"
     "                        # Keyed by the slot,"),
    ("queue-accepts-silent-switchback", CONTEXT,
     "            elif source.switchback_silent or \\\n"
     "                    self._non_finite(exposed_at) or \\\n",
     "            elif self._non_finite(exposed_at) or \\\n"),
    ("queue-accepts-non-finite-switchback-time", CONTEXT,
     "            elif source.switchback_silent or \\\n"
     "                    self._non_finite(exposed_at) or \\\n",
     "            elif source.switchback_silent or \\\n"),
    ("queue-accepts-wrong-period", CONTEXT,
     "                source._schedule.period(exposed_at) != source._period:\n",
     "                False:\n"),
    ("queue-reads-timestamp-before-lifecycle-check", CONTEXT,
     "            return self._queue_switchback_exposure(assignment)\n"
     "        try:\n",
     "            return self._queue_switchback_exposure(assignment)\n"
     "        self.clock.millis()\n"
     "        try:\n"),
    ("unit-queue-accepts-epoch-zero", CONTEXT,
     "                assignment.exposedAt or self.clock.millis())\n",
     "                assignment.exposedAt if assignment.exposedAt is not None\n"
     "                else self.clock.millis())\n"),
    ("switchback-queue-loses-epoch-zero", CONTEXT,
     "        exposed_at = assignment.exposedAt\n"
     "        if exposed_at is None:\n",
     "        exposed_at = assignment.exposedAt\n"
     "        if not exposed_at:\n"),
    ("slot-predicate-trusts-any-value", CONTEXT,
     "    if isinstance(slot, _SwitchbackAssignment):\n        return slot\n",
     "    if slot is not None:\n        return slot\n"),
    ("queue-skips-assignment-typed-copies", CONTEXT,
     "        if (type(assignment) is not Assignment or\n"
     "                assignment.switchback_slot is not None) and \\\n",
     "        if type(assignment) is not Assignment and \\\n"),
    ("treatment-skips-assignment-typed-copies", CONTEXT,
     "        switchback = (type(assignment) is not Assignment or\n"
     "                      assignment.switchback_slot is not None) and \\\n",
     "        switchback = type(assignment) is not Assignment and \\\n"),
    ("serializer-strips-event-subclass", SERIALIZER,
     "        if not isinstance(publish_event, PublishEvent):\n",
     "        if type(publish_event) is not PublishEvent:\n"),
    ("walk-skips-assignment-typed-copies", CONTEXT,
     "                if (type(assignment) is not Assignment or\n"
     "                        assignment.switchback_slot is not None) and \\\n"
     "                        _switchback_slot(assignment) is not None:\n"
     "                    if not scoped:",
     "                if type(assignment) is not Assignment and \\\n"
     "                        _switchback_slot(assignment) is not None:\n"
     "                    if not scoped:"),
    ('treatment-retry-skips-new-switchback', CONTEXT,
     '                if experiment_name in self._switchback_names:\n                    return self._switchback_treatment(experiment_name,\n                                                      exposed_at)\n                # The retry reads',
     '                # The retry reads'),
    ("direct-queue-skips-cluster-check", CONTEXT,
     "                not self._serves_at(source, exposed_at):\n",
     "                False:\n"),
    ("switchback-opt-in-ignored", CONTEXT,
     '            if randomization is not None and randomization == "switchback":',
     '            if False:'),
    ("contains-not-registered", "sdk/jsonexpr/json_expr.py",
     '        "contains": InOperator(),\n', ""),
    ("clock-float-division", "sdk/time/system_clock_utc.py",
     "time.time_ns() // 1_000_000", "int(time.time_ns() / 1_000_000)"),
    ('treatment-retry-trusts-a-replaced-reading', CONTEXT,
     '                    resolved_at = scoped_at if scoped \\\n                        else self._read_lookup_of(assignment)[0]\n                    if resolved_at is None:\n                        return self._switchback_treatment(experiment_name,\n                                                          exposed_at)\n                if self._ordinary_non_finite',
     '                    resolved_at = scoped_at if scoped \\\n                        else self._read_lookup_of(assignment)[0]\n                if self._ordinary_non_finite'),
    ("direct-queue-compares-only-the-key", CONTEXT,
     "        return (current.status, current.unit_type, current.cluster_key) == \\\n"
     "            (serving.status, serving.unit_type, serving.cluster_key)\n",
     "        return current.cluster_key == serving.cluster_key\n"),
    ("direct-queue-accepts-a-replaced-definition", CONTEXT,
     "                # refresh changed the grid, iteration or cluster map).\n"
     "                return False\n",
     "                # refresh changed the grid, iteration or cluster map).\n"
     "                return True\n"),
    ("forwarded-view-rechecked", CONTEXT,
     "                not forwarded and \\\n", ""),
    ("retimed-view-not-rechecked", CONTEXT,
     "            issued[1] is source and issued[2] == exposed_at and \\\n",
     "            issued[1] is source and \\\n"),
    ("copied-view-not-rechecked", CONTEXT,
     "        forwarded = issued is not None and issued[0] is assignment and \\\n",
     "        forwarded = issued is not None and \\\n"),
    ("saved-view-not-rechecked", CONTEXT,
     "                read.forwarded = previous\n",
     "                pass\n"),
    ("forwarding-ignores-new-linked-unit", CONTEXT,
     "            issued[1] is source and issued[2] == exposed_at and \\\n"
     "            issued[3] == self._linked_units(source)\n",
     "            issued[1] is source and issued[2] == exposed_at\n"),
    ("restore-forward-to-none", CONTEXT,
     "                read.forwarded = previous\n            return",
     "                read.forwarded = None\n            return"),
    ("forwarding-ignores-the-source", CONTEXT,
     "            issued[1] is source and issued[2] == exposed_at and \\\n",
     "            issued[2] == exposed_at and \\\n"),
    ("forwarding-uses-every-unit", CONTEXT,
     "            issued[3] == self._linked_units(source)\n",
     "            issued[3] == frozenset(self.units)\n"),
    ("linked-units-ignore-the-sources", CONTEXT,
     "        return frozenset(unit_type for unit_type in linked\n"
     "                         if unit_type in self.units)\n",
     "        return None\n"),
    ("legacy-slot-links-no-unit", CONTEXT,
     "            elif isinstance(data.unitType, str):\n"
     "                assignment._linked_types = (data.unitType,)\n",
     "            elif False:\n"
     "                assignment._linked_types = (data.unitType,)\n"),
    ("direct-queue-ignores-the-schedule", CONTEXT,
     "            if experiment is None or experiment.switchback is None or \\\n"
     "                    experiment.switchback.generation != \\\n"
     "                    slot.switchback_generation:\n"
     "                # Removed, now a unit experiment",
     "            if experiment is None or experiment.switchback is None:\n"
     "                # Removed, now a unit experiment"),
    ("legacy-forwarding-uses-every-unit", CONTEXT,
     "        linked = slot._linked_types\n"
     "        if linked is None:\n",
     "        if slot._schedule is not None and \\\n"
     "                slot._schedule.sources is None:\n"
     "            return frozenset(self.units)\n"
     "        linked = slot._linked_types\n"
     "        if linked is None:\n"),
    ("unrelated-unit-retires-absent-slot", CONTEXT,
     "                            (linked is None or unit_type in linked):\n",
     "                            True:\n"),
    ("unit-read-queues-non-finite-time", CONTEXT,
     "        if not switchback and exposed_at is not None and \\\n"
     "                self._non_finite(exposed_at):\n",
     "        if False:\n"),
    ("unit-slot-keeps-non-finite-time", CONTEXT,
     "            if exposed_at and not self._non_finite(exposed_at):\n",
     "            if exposed_at:\n"),
    ("unit-read-drops-finite-time", CONTEXT,
     "        if not switchback and exposed_at is not None and \\\n"
     "                self._non_finite(exposed_at):\n",
     "        if not switchback and exposed_at is not None:\n"),
    ("unit-non-finite-check-ignores-switchbacks", CONTEXT,
     "        if not switchback and exposed_at is not None and \\\n"
     "                self._non_finite(exposed_at):\n",
     "        if exposed_at is not None and \\\n"
     "                self._non_finite(exposed_at):\n"),
    ("handoff-exposes-ordinary-non-finite-read", CONTEXT,
     "            if self._ordinary_non_finite(assignment, exposed_at):\n"
     "                # The handoff resolved",
     "            if False:\n"
     "                # The handoff resolved"),
    ("retry-exposes-ordinary-non-finite-read", CONTEXT,
     "                if self._ordinary_non_finite(assignment, exposed_at):\n"
     "                    return assignment.variant\n",
     ""),
    ("non-finite-suppresses-switchback-slots", CONTEXT,
     "        return exposed_at is not None and self._non_finite(exposed_at) and \\\n"
     "            _switchback_slot(assignment) is None\n",
     "        return exposed_at is not None and self._non_finite(exposed_at)\n"),
    ("non-finite-ignores-copies-and-wrappers", CONTEXT,
     "        return exposed_at is not None and self._non_finite(exposed_at) and \\\n"
     "            _switchback_slot(assignment) is None\n",
     "        return exposed_at is not None and self._non_finite(exposed_at) and \\\n"
     "            type(assignment) is Assignment\n"),
    ("non-finite-trusts-any-slot-value", CONTEXT,
     "        return exposed_at is not None and self._non_finite(exposed_at) and \\\n"
     "            _switchback_slot(assignment) is None\n",
     "        return exposed_at is not None and self._non_finite(exposed_at) and \\\n"
     "            getattr(assignment, \"switchback_slot\", None) is None\n"),
    ("redirected-lookup-not-recorded", CONTEXT,
     "                    if scope is not None:\n"
     "                        # Keyed by the slot,",
     "                    if scope is not None and scope[0] == experiment_name:\n"
     "                        # Keyed by the slot,"),
    ("retry-serves-the-stale-arm", CONTEXT,
     "                if self._ordinary_non_finite(assignment, exposed_at):\n"
     "                    return assignment.variant\n",
     "                if self._ordinary_non_finite(assignment, exposed_at):\n"
     "                    return 1 - assignment.variant\n"),
    ("redirect-records-only-timed-lookups", CONTEXT,
     "                    if scope is not None:\n"
     "                        # Keyed by the slot,",
     "                    if scope is not None and (scope[0] == experiment_name\n"
     "                                              or exposed_at is not None):\n"
     "                        # Keyed by the slot,"),
    ("untimed-redirect-inherits-the-read-time", CONTEXT,
     "                (scope[0] == experiment_name or scope[4]):\n",
     "                True:\n"),
    ('treatment-override-unscoped', CONTEXT,
     '        scoped = self._had_switchbacks and (\n            type(self) is not Context and\n            type(self).get_assignment is not Context.get_assignment or\n            "get_assignment" in self.__dict__ and self._scoped_override())\n        if scoped:\n            # _scoped_lookup, inlined',
     '        scoped = False\n        if scoped:\n            # _scoped_lookup, inlined'),
    ('walk-override-unscoped', CONTEXT,
     '                scoped = self._had_switchbacks and (\n                    type(self) is not Context and\n                    type(self).get_assignment is not Context.get_assignment or\n                    "get_assignment" in self.__dict__ and self._scoped_override())\n',
     '                scoped = False\n'),
    ("scope-forgets-past-switchbacks", CONTEXT,
     "            if switchbacks:\n"
     "                self._had_switchbacks = True\n",
     ""),
    ("switched-route-drops-pending-holdouts", CONTEXT,
     "            done = assignment.exposed.value and not (\n"
     "                assignment.holdouts_pending and\n"
     "                _switchback_slot(assignment) is None)\n",
     "            done = assignment.exposed.value\n"),
    ('treatment-retry-unscoped', CONTEXT,
     '                if scoped:\n                    assignment, scoped_at, _ = self._scoped_lookup(\n',
     '                if False:\n                    assignment, scoped_at, _ = self._scoped_lookup(\n'),
    ('scoped-treatment-drops-the-keyword', CONTEXT,
     '            try:\n                assignment = self.get_assignment(experiment_name,\n                                                 exposed_at=exposed_at)\n                scopes.pop()\n                if scope[2] is None:',
     '            try:\n                assignment = self.get_assignment(experiment_name)\n                scopes.pop()\n                if scope[2] is None:'),
    ("scoping-cleared-on-refresh", CONTEXT,
     "            if switchbacks:\n"
     "                self._had_switchbacks = True\n",
     "            self._had_switchbacks = bool(switchbacks)\n"),
    ("set-unit-retires-any-linked-slot", CONTEXT,
     "                    elif assignment.unit_type == unit_type and \\\n"
     "                            self._retire(assignment):\n",
     "                    elif (assignment.unit_type == unit_type or\n"
     "                          (linked is not None and unit_type in linked)) and \\\n"
     "                            self._retire(assignment):\n"),
    ("walk-explicit-from-the-thread", CONTEXT,
     "                    elif scoped_explicit:\n",
     "                    elif self._switchback_read.explicit:\n"),
    ("copy-reads-the-outermost-scope", CONTEXT,
     "            scope = scopes[-1] if scopes else None\n            lookups = scope[2] if",
     "            scope = scopes[0] if scopes else None\n            lookups = scope[2] if"),
    ("instance-override-unscoped", CONTEXT,
     "        return getattr(method, \"__func__\", None) is not Context.get_assignment\n",
     "        return False\n"),
    ("scope-leaks-on-exception", CONTEXT,
     "            # A raising override (or nested read) keeps none of the slots\n"
     "            # its lookups installed.\n"
     "            if scopes and scopes[-1] is scope:\n"
     "                scopes.pop()\n",
     "            # A raising override (or nested read) keeps none of the slots\n"
     "            # its lookups installed.\n"),
    ("raising-read-keeps-its-installs", CONTEXT,
     "                scopes.pop()\n"
     "            self._settle_installs(scope, scopes, None)\n"
     "            raise\n"
     "        self._settle_installs(scope, scopes, assignment)\n"
     "        return assignment, at, explicit\n",
     "                scopes.pop()\n"
     "            raise\n"
     "        self._settle_installs(scope, scopes, assignment)\n"
     "        return assignment, at, explicit\n"),
    ("raising-treatment-keeps-its-installs", CONTEXT,
     "                self._settle_installs(scope, scopes, None)\n"
     "                raise\n"
     "            self._settle_installs(scope, scopes, assignment)\n"
     "        else:\n",
     "                raise\n"
     "            self._settle_installs(scope, scopes, assignment)\n"
     "        else:\n"),
    ("reresolve-outside-the-scope", CONTEXT,
     "        scopes = self._switchback_read.scopes\n"
     "        scopes.append(scope)\n"
     "        try:\n"
     "            resolved = self._get_switchback_assignment(slot.name, at, at)\n"
     "        finally:\n"
     "            scopes.pop()\n",
     "        resolved = self._get_switchback_assignment(slot.name, at, at)\n"),
    ("pending-period-counted-in-trim", CONTEXT,
     "        settled = [p for p in epoch.periods if p not in epoch.pending]\n",
     "        settled = list(epoch.periods)\n"),
    ("pending-period-not-marked", CONTEXT,
     "                    pending[period] = pending.get(period, 0) + 1\n",
     "                    pass\n"),
    ("pending-released-on-a-replaced-epoch", CONTEXT,
     "                if epoch is not None and slot._period is not None and \\\n"
     "                        epoch.generation == slot.switchback_generation:\n",
     "                if epoch is not None and slot._period is not None:\n"),
    ("pending-period-never-released", CONTEXT,
     "                    left = epoch.pending.get(slot._period, 0) - 1\n",
     "                    left = epoch.pending.get(slot._period, 0)\n"),
    ("native-reads-scoped", CONTEXT,
     "        scoped = self._had_switchbacks and (\n            type(self) is not Context and\n",
     "        scoped = self._had_switchbacks and (\n            True or\n"),
    ("nested-lookups-not-merged", CONTEXT,
     "    if scopes:\n        # A slot first looked up by a nested read",
     "    if False:\n        # A slot first looked up by a nested read"),
    ("nested-copy-scopes-not-matched", CONTEXT,
     "            copied[0] is scope or scope[3] is not None and\n",
     "            copied[0] is scope or False and\n"),
    ("copy-explicitness-dropped", CONTEXT,
     "        return copied[1], copied[2]\n    # A non-native",
     "        return copied[1], False\n    # A non-native"),
    ("untimed-lookup-recorded-explicit", CONTEXT,
     "                        scope[2][assignment] = (now, exposed_at is not None)\n",
     "                        scope[2][assignment] = (now, True)\n"),
    ("deep-nested-scopes-not-merged", CONTEXT,
     "        if scope[3] is not None:\n            parent[3].extend(scope[3])\n",
     ""),
    ("nested-explicitness-not-merged", CONTEXT,
     "                parent[2][slot] = lookup\n",
     "                parent[2][slot] = (lookup[0], False)\n"),
    ("nested-lookup-merged-explicit", CONTEXT,
     "                parent[2][slot] = lookup\n",
     "                parent[2][slot] = (lookup[0], True)\n"),
    ("copy-lookup-made-explicit", CONTEXT,
     "        return copied[1], copied[2]\n    # A non-native",
     "        return copied[1], True\n    # A non-native"),
    ("nested-lookup-overrides-own-explicitness", CONTEXT,
     "            if slot not in parent[2]:\n"
     "                parent[2][slot] = lookup\n",
     "            if slot not in parent[2]:\n"
     "                parent[2][slot] = lookup\n"
     "            else:\n"
     "                parent[2][slot] = (parent[2][slot][0], lookup[1])\n"),
    ("retry-drops-the-keyword-convention", CONTEXT,
     "experiment_name, exposed_at, None, treatment=True)\n",
     "experiment_name, exposed_at, None, treatment=False)\n"),
    ("walk-ignores-an-instance-override", CONTEXT,
     "                    \"get_assignment\" in self.__dict__ and self._scoped_override())\n"
     "                if scoped:\n"
     "                    assignment, scoped_at, scoped_explicit = \\\n",
     "                    False)\n"
     "                if scoped:\n"
     "                    assignment, scoped_at, scoped_explicit = \\\n"),
    ("walk-calls-a-unit-candidate-with-the-keyword", CONTEXT,
     "                        self._scoped_lookup(name, None, None, walk=True)\n",
     "                        self._scoped_lookup(name, None, None, treatment=True,\n"
     "                                            walk=True)\n"),
    ("unscoped-retry-passes-exposed-at-positionally", CONTEXT,
     "                    assignment = self.get_assignment(experiment_name,\n"
     "                                                     exposed_at=exposed_at)\n"
     "                resolved_at = None\n",
     "                    assignment = self.get_assignment(experiment_name,\n"
     "                                                     exposed_at)\n"
     "                resolved_at = None\n"),
    ("scoped-retry-drops-explicit-exposed-at", CONTEXT,
     "experiment_name, exposed_at, None, treatment=True)\n",
     "experiment_name, None, None, treatment=True)\n"),
    ("copy-snapshots-a-slot-outside-the-scope", CONTEXT,
     "            if lookups is not None and self in lookups:\n",
     "            if lookups is not None:\n"),
    ("first-attempt-keeps-a-stale-slot", CONTEXT,
     "            if resolved_at is None:\n"
     "                return self._switchback_treatment(experiment_name,\n"
     "                                                  exposed_at)\n"
     "        if not switchback",
     "            if False:\n"
     "                return self._switchback_treatment(experiment_name,\n"
     "                                                  exposed_at)\n"
     "        if not switchback"),
    ("retired-winner-retry-reads-the-clock", CONTEXT,
     "                # set_unit retired the winner in between: walk it again.\n"
     "                return self._variable_value(key, default_value, expose,\n"
     "                                            attempt + 1, offered, now)\n",
     "                # set_unit retired the winner in between: walk it again.\n"
     "                return self._variable_value(key, default_value, expose,\n"
     "                                            attempt + 1, offered, None)\n"),
    ("walk-redirect-reads-the-clock", CONTEXT,
     "                (scope[0] == experiment_name or scope[4]):\n",
     "                scope[0] == experiment_name:\n"),
    ("walk-first-reading-not-shared", CONTEXT,
     "                        scope[1] = now\n",
     "                        pass\n"),
    ("unscoped-copy-loses-its-reading", CONTEXT,
     "        if read.slot is not _switchback_slot(assignment):\n",
     "        if read.slot is not assignment:\n"),
    ("walk-side-lookup-reading-dropped", CONTEXT,
     "                    now = self._switchback_read.walk_now\n",
     "                    pass\n"),
    ("walk-shares-an-explicit-time", CONTEXT,
     "                    if scope is not None and scope[4] and \\\n"
     "                            exposed_at is None:\n",
     "                    if scope is not None and scope[4]:\n"),
    ("treatment-scope-is-walk", CONTEXT,
     "            scope = [experiment_name, None, None, None, False, None, None]\n",
     "            scope = [experiment_name, None, None, None, True, None, None]\n"),
    ("read-time-of-any-slot", CONTEXT,
     "        if read.slot is not _switchback_slot(assignment):\n",
     "        if read.slot is None:\n"),
    ("read-time-of-name-match", CONTEXT,
     "        if read.slot is not _switchback_slot(assignment):\n",
     "        if read.slot is None or _switchback_slot(assignment) is None or "
     "read.slot.name != _switchback_slot(assignment).name:\n"),
    ("nested-loser-starts-walk-clock", CONTEXT,
     "                        if now is None and not scoped:\n"
     "                            now = handed\n",
     "                        if now is None:\n"
     "                            now = handed\n"),
    ("walk-now-kept-when-scope-unread", CONTEXT,
     "            if walk:\n                read.walk_now = scope[1]\n",
     "            if walk and scope[1] is not None:\n"
     "                read.walk_now = scope[1]\n"),
    ("reresolve-rereads-clock", CONTEXT,
     "                        if now is None:\n"
     "                            now = self.clock.millis()\n"
     "                        assignment = self._assignment_at(name, None, now)\n",
     "                        now = self.clock.millis()\n"
     "                        assignment = self._assignment_at(name, None, now)\n"),
    ("explicit-candidate-rereads-clock", CONTEXT,
     "                        candidate_at = handed\n"
     "                        if now is None:\n"
     "                            now = self.clock.millis()\n",
     "                        candidate_at = handed\n"
     "                        now = self.clock.millis()\n"),
    ("handed-overrides-walk-reading", CONTEXT,
     "                        candidate_at = handed\n"
     "                        if now is None and not scoped:\n"
     "                            now = handed\n",
     "                        now = candidate_at = handed\n"),
    ("handed-candidate-at-walk", CONTEXT,
     "                        candidate_at = handed\n"
     "                        if now is None and not scoped:\n"
     "                            now = handed\n",
     "                        if now is None and not scoped:\n"
     "                            now = handed\n"
     "                        candidate_at = now if now is not None "
     "else handed\n"),
    ("discarded-lookup-seeds-the-period", CONTEXT,
     "        seeded_at = seeds.get(serving)\n",
     "        seeded_at = None\n"),
    ("discarded-seed-not-recorded", CONTEXT,
     "                    scope[5][cached_serving] = now\n",
     "                    pass\n"),
    ("treatment-keeps-a-discarded-seed", CONTEXT,
     "                    assignment = self._unseed_discarded(scope, assignment,\n"
     "                                                        scoped_at)\n",
     "                    pass\n"),
    ("discarded-seed-dropped-unretired", CONTEXT,
     "            if not self._retire(slot):\n"
     "                return assignment\n",
     "            if slot.exposed.value:\n"
     "                return assignment\n"),
    ("discarded-seed-ignores-the-cluster", CONTEXT,
     "            if (current.status, current.unit_type, current.cluster_key) == \\\n"
     "                    (serving.status, serving.unit_type, serving.cluster_key):\n"
     "                return assignment\n"
     "            # Retired first",
     "            # Retired first"),
    ("discarded-seed-drops-customisation", CONTEXT,
     "        if not changed_variant and not changed_variables:\n"
     "            return resolved\n",
     "        return resolved\n"),
    ("discarded-seed-variables-compared-by-identity", CONTEXT,
     "        changed_variables = not _same_typed(variables, slot.variables)\n",
     "        changed_variables = variables is not slot.variables\n"),
    ("discarded-seed-variables-compared-by-value", CONTEXT,
     "        changed_variables = not _same_typed(variables, slot.variables)\n",
     "        changed_variables = variables != slot.variables\n"),
    ("same-typed-ignores-type", CONTEXT,
     "    if type(a) is not type(b):\n        return False\n",
     ""),
    ("same-typed-shallow-dict", CONTEXT,
     "        return a.keys() == b.keys() and \\\n"
     "            all(_same_typed(a[k], b[k]) for k in a)\n",
     "        return a == b\n"),
    ("discarded-seed-keeps-an-unchanged-variant", CONTEXT,
     "        if changed_variant:\n"
     "            customised.variant = variant\n",
     "        customised.variant = variant\n"),
    ("nested-seeds-not-merged", CONTEXT,
     "            parent[5].update(scope[5])\n",
     "            pass\n"),
    ("degraded-definition-not-reported", CONTEXT,
     "                        _warn_degraded_switchback(\n"
     "                            experiment_variables.data, switchback)\n",
     "                        pass\n"),
    ("degraded-legacy-map-reported", CONTEXT,
     "            getattr(experiment, \"switchbackClusters\", None) is None:\n",
     "            False:\n"),
    ("degraded-diagnostic-error-escapes", CONTEXT,
     "                    except Exception:\n"
     "                        # A diagnostic never stops valid siblings\n",
     "                    except ZeroDivisionError:\n"
     "                        # A diagnostic never stops valid siblings\n"),
    ("discarded-install-kept", CONTEXT,
     "                if slot is kept or self.assignment_cache.get(key) is not slot \\\n"
     "                        or not self._retire(slot):\n",
     "                if True:\n"),
    ("discarded-install-not-restored", CONTEXT,
     "                if replaced is not None:\n"
     "                    self.assignment_cache[key] = replaced\n"
     "                else:\n",
     "                if False:\n"
     "                    pass\n"
     "                else:\n"),
    ("discarded-install-period-retained", CONTEXT,
     "                    if epoch is not None and slot._period is not None and \\\n"
     "                            slot._period not in epoch.pending:\n"
     "                        epoch.periods.discard(slot._period)\n",
     "                    pass\n"),
    ("scoped-install-trims-at-once", CONTEXT,
     "                                           period, bool(scopes))\n",
     "                                           period, False)\n"),
    ("nested-installs-settled-early", CONTEXT,
     "        if scopes:\n"
     "            parent = scopes[-1]\n"
     "            if parent[6] is None:\n",
     "        if False:\n"
     "            parent = scopes[-1]\n"
     "            if parent[6] is None:\n"),
    ("treatment-installs-never-settled", CONTEXT,
     "            self._settle_installs(scope, scopes, assignment)\n"
     "        else:\n",
     "        else:\n"),
    ("settled-reads-never-trim", CONTEXT,
     "            for name in {install[0] for install in installs}:\n"
     "                self._trim_switchback_periods(\n",
     "            for name in ():\n"
     "                self._trim_switchback_periods(\n"),
    ("discarded-explicit-relookup-time", CONTEXT,
     "            if resolved_at is None:\n"
     "                return self._switchback_treatment(experiment_name,\n"
     "                                                  exposed_at)\n"
     "        if not switchback",
     "            if resolved_at is None:\n"
     "                if not scoped and exposed_at is None and "
     "self._switchback_read.explicit:\n"
     "                    exposed_at = self._switchback_read.now\n"
     "                return self._switchback_treatment(experiment_name,\n"
     "                                                  exposed_at)\n"
     "        if not switchback"),
    ("assigner-step-unclamped", ASSIGNER,
     "        j = min(i, math.floor(prob * (i + 1)))",
     "        j = math.floor(prob * (i + 1))"),
    ("assigner-lone-surrogate-replaced", ASSIGNER,
     '            .encode("utf-8", "surrogatepass")',
     '            .encode("utf-8", "replace")'),
]


def main(selected):
    unknown = selected - {name for name, _, _, _ in MUTANTS}
    if unknown:
        print(f"unknown mutants: {sorted(unknown)}")
        return 2
    failures = []
    executed = 0
    with tempfile.TemporaryDirectory() as tmp:
        work = pathlib.Path(tmp) / "repo"
        shutil.copytree(REPO, work, ignore=shutil.ignore_patterns(
            ".git", "__pycache__", "venv*", ".venv", "build", "dist"))
        # The unmutated copy must pass first: a missing dependency or a hang
        # would otherwise report every mutant as killed.
        try:
            baseline = subprocess.run(
                [sys.executable, "-m", "unittest", *TESTS], cwd=work,
                capture_output=True, text=True, timeout=600)
        except subprocess.TimeoutExpired:
            print("baseline: the unmutated tests timed out")
            return 3
        if baseline.returncode != 0:
            print("baseline: the unmutated tests fail\n" +
                  baseline.stderr[-4000:])
            return 3
        for name, rel, old, new in MUTANTS:
            if selected and name not in selected:
                continue
            path = work / rel
            source = path.read_text()
            if source.count(old) != 1:
                print(f"{name}: pattern found {source.count(old)} times")
                failures.append(name)
                continue
            mutated = source.replace(old, new)
            try:
                compile(mutated, str(path), "exec")
            except SyntaxError as e:
                print(f"{name}: INVALID ({e})", flush=True)
                failures.append(name + " (invalid)")
                continue
            path.write_text(mutated)
            executed += 1
            try:
                result = subprocess.run(
                    [sys.executable, "-m", "unittest", *TESTS], cwd=work,
                    capture_output=True, text=True, timeout=600)
                killed = result.returncode != 0
            except subprocess.TimeoutExpired:
                killed = True
            finally:
                path.write_text(source)
            print(f"{name}: {'killed' if killed else 'SURVIVED'}", flush=True)
            if not killed:
                failures.append(name)
    print(f"{executed} of {len(MUTANTS)} mutants run, failures: "
          f"{failures or 'none'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(set(sys.argv[1:])))
