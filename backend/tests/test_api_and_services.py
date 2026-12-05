import os
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.database import Base, get_db
from app.models.models import Farm, Pond, AnomalyEvent
from app.services.anomaly_detector import anomaly_detector
from app.services.co2_engine import co2_engine
from app.main import app


class TestAPIAndServices(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp_dir = tempfile.TemporaryDirectory()
        cls._db_path = Path(cls._tmp_dir.name) / "test_api.db"
        cls.engine = create_engine(
            f"sqlite:///{cls._db_path}",
            connect_args={"check_same_thread": False},
        )
        cls.TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=cls.engine)
        Base.metadata.create_all(bind=cls.engine)

        # Override seed_database globals temporarily by seeding directly into test DB
        import app.db.seed_data as seed_mod
        cls._orig_engine = seed_mod.engine
        cls._orig_session = seed_mod.SessionLocal
        seed_mod.engine = cls.engine
        seed_mod.SessionLocal = cls.TestingSessionLocal
        seed_mod.seed_database()

        # Add a second farm with its own anomaly to verify farm_id filtering
        db = cls.TestingSessionLocal()
        try:
            other_farm = Farm(
                farm_id="OTHER-002",
                name="Other Farm",
                location="Kutch, India",
                latitude=23.7,
                longitude=69.8,
                area=5.0,
                number_of_ponds=1,
                species="Chlorella vulgaris",
            )
            other_pond = Pond(
                pond_id="OTHER-P01",
                farm_id="OTHER-002",
                name="Other Pond 1",
                area=1.0,
                depth=0.35,
                species="Chlorella vulgaris",
                status="WARNING",
                baseline_biomass=1.2,
                current_biomass=1.4,
            )
            other_anom = AnomalyEvent(
                pond_id="OTHER-P01",
                severity="WARNING",
                title="Other Farm Anomaly",
                explanation="Should not appear in ALG-001 queries",
                estimated_capture_loss_kg=1.0,
                resolved=False,
            )
            db.add_all([other_farm, other_pond, other_anom])
            db.commit()
        finally:
            db.close()

        def override_get_db():
            db_sess = cls.TestingSessionLocal()
            try:
                yield db_sess
            finally:
                db_sess.close()

        app.dependency_overrides[get_db] = override_get_db
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        import app.db.seed_data as seed_mod
        app.dependency_overrides.clear()
        seed_mod.engine = cls._orig_engine
        seed_mod.SessionLocal = cls._orig_session
        cls.engine.dispose()
        cls._tmp_dir.cleanup()

    def test_p04_anomaly_is_critical_and_never_downgraded(self):
        resp = self.client.get("/api/v1/ponds/P04/anomalies")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["severity"], "CRITICAL")
        self.assertTrue(len(data["rule_flags"]) >= 2)

        # Direct unit check: low DO must not downgrade existing CRITICAL severity
        diag = anomaly_detector.analyze_pond_reading(
            "P04",
            {
                "temperature": 31.8,
                "ph": 9.3,
                "dissolved_oxygen": 3.5,
                "turbidity": 70.0,
                "co2_concentration": 390.0,
                "biomass_density": 1.42,
            },
            {"biomass_density": 2.4},
        )
        self.assertEqual(diag["severity"], "CRITICAL")

    def test_farm_anomalies_filtered_by_farm_id(self):
        resp = self.client.get("/api/v1/farms/ALG-001/anomalies")
        self.assertEqual(resp.status_code, 200)
        events = resp.json()
        pond_ids = {e["pond_id"] for e in events}
        self.assertNotIn("OTHER-P01", pond_ids)
        self.assertIn("P04", pond_ids)
        for e in events:
            self.assertTrue(e["timestamp"].endswith("Z") or "+" in e["timestamp"])

    def test_sensor_timestamps_have_utc_timezone(self):
        resp = self.client.get("/api/v1/ponds/P01/sensors/history?days=7")
        self.assertEqual(resp.status_code, 200)
        readings = resp.json()
        self.assertGreater(len(readings), 0)
        ts = readings[-1]["timestamp"]
        self.assertTrue(ts.endswith("Z") or "+" in ts, f"Expected timezone-aware timestamp, got {ts}")

    def test_carbon_verification_and_passport_include_efficiency_and_anchor(self):
        carbon = self.client.get("/api/v1/farms/ALG-001/carbon").json()
        self.assertIn("operational_efficiency_pct", carbon)
        self.assertGreater(carbon["operational_efficiency_pct"], 0.0)

        verif = self.client.get("/api/v1/farms/ALG-001/verification").json()
        self.assertIsNotNone(verif.get("crypto_anchor"))
        self.assertEqual(len(verif["crypto_anchor"]["sha256_hash"]), 64)

        passport = self.client.get("/api/v1/farms/ALG-001/passport").json()
        self.assertEqual(passport["anomalies_count"], 2)
        self.assertIsNotNone(passport.get("crypto_anchor"))

        html_resp = self.client.get("/api/v1/reports/html?farm_id=ALG-001")
        self.assertEqual(html_resp.status_code, 200)
        self.assertIn("NET CO", html_resp.text)

    def test_co2_monthly_projection_scales_with_days(self):
        res_10 = co2_engine.calculate_pond_co2(1.8, 0.35, 1.5, 2.45, days=10.0)
        self.assertAlmostEqual(
            res_10["monthly_co2_projection_tonnes"],
            round((res_10["daily_co2_rate_kg"] * 30.0) / 1000.0, 3),
            places=3,
        )

    def test_biomass_fate_endpoint(self):
        resp = self.client.get("/api/v1/biomass-fate?net_co2_kg=1000&pathway_key=concrete")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["permanent_credits_kg"], 950.0)
        self.assertEqual(data["permanent_credits_tonnes"], 0.95)


if __name__ == "__main__":
    unittest.main()
