"""The main class is Bricksentry; Sentry stays as an alias so older code keeps working."""
import bricksentry
from bricksentry import Bricksentry, Sentry
from bricksentry.assess import Bricksentry as AssessBricksentry
from bricksentry.assess import Sentry as AssessSentry


def test_sentry_is_an_alias_of_bricksentry():
    assert Sentry is Bricksentry
    assert AssessSentry is AssessBricksentry is Bricksentry


def test_both_names_are_exported():
    assert "Bricksentry" in bricksentry.__all__
    assert "Sentry" in bricksentry.__all__


def test_old_name_builds_the_same_object():
    from bricksentry.config import Config

    cfg = Config.from_dict({"backend": {"type": "duckdb"}})
    old, new = Sentry(cfg), Bricksentry(cfg)
    assert type(old) is type(new) is Bricksentry
    assert isinstance(old, Sentry) and isinstance(new, Sentry)
