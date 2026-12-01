from app.crud.users import SQLiteUserRepository


def test_development_user_repository_persists_users(tmp_path):
    path = tmp_path / "users.sqlite3"
    first = SQLiteUserRepository(path)
    created = first.create("alice", "hash")

    second = SQLiteUserRepository(path)
    assert second.find_by_username("alice") == created
