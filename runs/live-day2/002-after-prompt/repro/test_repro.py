from fastapi.testclient import TestClient

from app.calculator import sum_inclusive
from app.main import app

client = TestClient(app, raise_server_exceptions=False)


def test_sum_inclusive_start_1_end_5_is_15():
    assert sum_inclusive(1, 5) == 15, "sum_inclusive_1_to_5_expected_15"


def test_calc_sum_endpoint_start_1_end_5_is_15():
    response = client.get("/calc/sum", params={"start": 1, "end": 5})
    assert response.status_code == 200, "calc_sum_endpoint_status_200"
    assert response.json()["result"] == 15, "calc_sum_endpoint_1_to_5_expected_15"
