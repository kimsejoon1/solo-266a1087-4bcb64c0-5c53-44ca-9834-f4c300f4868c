import pytest

from preempt.app import create_app, seed_engine
from preempt.engine import DrillEngine



class FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def engine(clock):
    eng = DrillEngine(clock)
    return seed_engine(eng)


@pytest.fixture
def app(engine):
    app = create_app(engine)
    app.config["TESTING"] = True
    return app


@pytest.fixture
def client(app):
    return app.test_client()


def pod_by_name(state, name):
    return next(p for p in state["pods"] if p["name"] == name)


def drill_by_id(state, drill_id):
    return next(d for d in state["drills"] if d["drill_id"] == drill_id)
