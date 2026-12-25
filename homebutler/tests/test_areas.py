"""Areas: their state follows HA, history is sampled, and someone being there is recorded when it changes."""
from datetime import datetime, timedelta, timezone

from homebutler.domain import areas, devices, history, households
from homebutler.integrations.ha.link import STALE_SECONDS, Link
from homebutler.integrations.ha.messages import Snapshot
from homebutler.store.models import Area, AreaOccupancy, AreaReading
from homebutler.tests.helpers import StoreTest

NOW = datetime(2026, 12, 26, 12, tzinfo=timezone.utc)
ONE = {"id": "fang_jian_yi", "name": "房間一", "floor_id": "f-a",
       "readings": {"temperature": 25.4, "humidity": 60, "co2": 700, "occupied": True}}
TWO = {"id": "fang_jian_er", "name": "房間二", "floor_id": "f-b", "readings": {"temperature": 26.0, "humidity": None}}


class Socket:
    async def send_json(self, frame): pass


class AreaTests(StoreTest):
    def setUp(self):
        super().setUp()
        self.mono, self.now = [1000.0], [NOW]
        self.link, self.socket, self.sequence = Link(clock=lambda: self.mono[0]), Socket(), 0
        self.link.connect(self.socket, set())
        with self.store.transaction() as s:
            self.a, self.b = households.ensure(s, "A").id, households.ensure(s, "B").id
            households.ensure(s, "A").ha_floor_id, households.ensure(s, "B").ha_floor_id = "f-a", "f-b"
        self.log = self.new_log()

    def new_log(self):
        return areas.OccupancyLog(self.store, self.link, clock=lambda: self.now[0])

    def share(self, *found, **change):
        self.sequence += 1
        frame = {"type": "snapshot", "sequence": self.sequence, "observations": [], "areas": list(found), **change}
        self.link.receive(self.socket, Snapshot.model_validate(frame))

    def sync(self):
        with self.store.transaction() as s:
            devices.sync_registry(s, self.link.state(), "A")

    def recorded(self):
        with self.store.transaction() as s:
            return [r.occupied for r in s.query(AreaOccupancy).order_by(AreaOccupancy.id)]

    def test_a_malformed_area_is_refused(self):
        for bad in ({"id": "A-1"}, {"readings": {"occupied": 1}}, {"readings": {"temperature": True}}, {"readings": {"humidity": 101}},
                    {"readings": {"light_level": 5}}, {"readings": {"co2": float("nan")}}, {"extra": 1}):
            with self.assertRaises(ValueError, msg=str(bad)):
                self.share({**ONE, **bad})
        with self.assertRaises(ValueError):
            self.share(ONE, ONE)

    def test_values_are_unknown_while_ha_is_away_but_the_kinds_stay(self):
        self.share(ONE)
        self.assertEqual(self.link.state()["areas"][0]["readings"], ONE["readings"])
        self.mono[0] += STALE_SECONDS + 1
        self.assertEqual(self.link.state()["areas"][0]["readings"], dict.fromkeys(ONE["readings"]))

    def test_areas_follow_ha_and_a_rename_keeps_the_row(self):
        self.share(ONE, TWO)
        self.sync()
        with self.store.transaction() as s:
            self.assertEqual({x.name: (x.household_id, x.kinds) for x in s.query(Area)},
                             {"房間一": (self.a, ["co2", "humidity", "occupied", "temperature"]), "房間二": (self.b, ["humidity", "temperature"])})
        self.share({**ONE, "name": "新房間"})
        self.sync()
        with self.store.transaction() as s:
            self.assertEqual([(x.name, x.removed_at is None) for x in s.query(Area).order_by(Area.id)], [("新房間", True), ("房間二", False)])

    def test_an_older_integration_or_a_disconnect_removes_nothing(self):
        self.share(ONE)
        self.sync()
        self.share(areas=None)
        self.sync()
        self.link.disconnect(self.socket)
        self.sync()
        with self.store.transaction() as s:
            self.assertIsNone(s.query(Area).one().removed_at)
            self.assertEqual(areas.views(s, self.link.state(), self.a),
                             [{"name": "房間一", "temperature": None, "humidity": None, "co2": None, "occupied": None}])

    def test_only_areas_with_a_measurement_are_sampled(self):
        self.share(ONE, {**TWO, "readings": {"temperature": None, "humidity": None}})
        self.sync()
        with self.store.transaction() as s:
            self.assertEqual(devices.sample(s, self.link.state(), NOW), {"sensors": 0, "acs": 0, "areas": 1})
            row = s.query(AreaReading).one()
            self.assertEqual((row.temperature, row.humidity, row.co2), (25.4, 60, 700))

    def test_someone_being_there_is_recorded_when_it_changes(self):
        gone = {**ONE, "readings": {**ONE["readings"], "occupied": False}}
        self.share(ONE)
        self.assertEqual(self.log.run(), 0)          # not in the table yet: waits for the device sync
        self.sync()
        self.assertEqual([self.log.run(), self.log.run()], [1, 0])
        self.share(gone)
        self.log.run()
        self.mono[0] += STALE_SECONDS + 1            # HA goes quiet
        self.log.run()
        self.share(gone)
        self.log.run()
        self.assertEqual(self.recorded(), [True, False, None, False])
        self.assertEqual(self.new_log().run(), 0)    # a restart continues from the last recorded state
        self.share({**ONE, "readings": {"temperature": 25}})
        self.log.run()
        self.assertEqual(self.recorded()[-1], None)  # the sensor was taken away
        self.assertEqual(self.log.run(), 0)

    def test_a_period_opens_with_the_state_it_began_in(self):
        self.share(ONE)
        self.sync()
        with self.store.transaction() as s:
            area = s.query(Area).one()
            self.assertEqual(areas.occupancy_since(s, area, NOW), [])
            for hours, occupied in ((30, False), (25, True), (3, False)):
                s.add(AreaOccupancy(area_id=area.id, t=NOW - timedelta(hours=hours), occupied=occupied))
            s.flush()
            since = NOW - timedelta(hours=24)
            self.assertEqual(areas.occupancy_since(s, area, since),
                             [{"t": since, "occupied": True}, {"t": NOW - timedelta(hours=3), "occupied": False}])

    def test_occupancy_is_kept_for_seven_days_and_the_state_they_began_in(self):
        self.share(ONE, TWO)
        self.sync()
        with self.store.transaction() as s:
            one, two = s.query(Area).order_by(Area.id)
            for days, occupied in ((20, True), (9, False), (8, True), (2, False)):
                s.add(AreaOccupancy(area_id=one.id, t=NOW - timedelta(days=days), occupied=occupied))
            s.add(AreaOccupancy(area_id=two.id, t=NOW - timedelta(days=30), occupied=True))      # unchanged for a month
            s.add_all([AreaReading(area_id=one.id, t=NOW - timedelta(days=d), temperature=25) for d in (401, 399)])
        with self.store.transaction() as s:
            self.assertEqual(history.prune(s, NOW), 3)
        with self.store.transaction() as s:
            self.assertEqual([(NOW - r.t).days for r in s.query(AreaOccupancy).order_by(AreaOccupancy.t)], [30, 8, 2])
            self.assertEqual(s.query(AreaReading).count(), 1)
            self.assertEqual(history.prune(s, NOW), 0)
