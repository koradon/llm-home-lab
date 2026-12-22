from llm_home_lab.fleet.fleet import Fleet
from llm_home_lab.registry.store import SqliteNodeRepository


class HostRegistry(Fleet):
    """The fleet, with its registrations saved in the SQLite file at ``db_path``."""

    def __init__(self, db_path: str) -> None:
        super().__init__(SqliteNodeRepository(db_path))
