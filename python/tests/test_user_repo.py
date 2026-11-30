from psycopg.conninfo import conninfo_to_dict

from agi_saber.user_repo import build_conninfo


def test_postgres_conninfo_preserves_special_password_characters():
    conninfo = build_conninfo({
        "host": "localhost", "port": 5432, "database": "aiagent",
        "user": "aiagent", "password": "space and'quote",
    })
    parsed = conninfo_to_dict(conninfo)
    assert parsed["password"] == "space and'quote"
    assert parsed["dbname"] == "aiagent"
