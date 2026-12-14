import json
import asyncio
import base64
import threading
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import main


@pytest.fixture
def isolated_stories(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "STORIES_DIR", str(tmp_path))
    monkeypatch.setattr(main, "db_conn_str", "")
    monkeypatch.setattr(main, "postgres_active", False)
    return tmp_path


def test_default_user_never_treats_a_user_namespace_as_a_legacy_story(isolated_stories):
    user_namespace = isolated_stories / "alice"
    user_namespace.mkdir()
    (user_namespace / "user_keys.json").write_text("{}", encoding="utf-8")

    resolved = Path(main.get_story_dir("alice", uid="default_user", create=False))

    assert resolved == isolated_stories / "default_user" / "alice"


def test_real_legacy_story_is_still_readable(isolated_stories):
    legacy_story = isolated_stories / "old-adventure"
    legacy_story.mkdir()
    (legacy_story / "story.md").write_text("Once upon a time", encoding="utf-8")

    resolved = Path(main.get_story_dir("old-adventure", uid="default_user", create=False))

    assert resolved == legacy_story


def test_snapshot_restores_all_reference_markdown_and_removes_new_files(isolated_stories):
    story_dir = Path(main.get_story_dir("snapshot-test", uid="user-1"))
    originals = {
        "summary.md": "old summary",
        "consistency.md": "old consistency",
        "relationships.md": "old relationships",
    }
    for name, content in originals.items():
        (story_dir / name).write_text(content, encoding="utf-8")

    main.save_snapshot("snapshot-test", uid="user-1")

    for name in originals:
        (story_dir / name).write_text("changed", encoding="utf-8")
    (story_dir / "new-category.md").write_text("created during analysis", encoding="utf-8")

    main.append_chat_entry("snapshot-test", "user", "Continue", uid="user-1")
    main.commit_ai_turn("snapshot-test", "A new scene.", uid="user-1")
    store = main.TurnCheckpoints(story_dir, main._atomic_write_text)
    entries = json.loads((story_dir / "chat_log.json").read_text(encoding="utf-8"))
    store.undo((story_dir / "story.md").read_text(encoding="utf-8"), entries)

    for name, content in originals.items():
        assert (story_dir / name).read_text(encoding="utf-8") == content
    assert not (story_dir / "new-category.md").exists()


def test_concurrent_chat_appends_do_not_drop_entries(isolated_stories):
    count = 40
    threads = [
        threading.Thread(
            target=main.append_chat_entry,
            args=("concurrent-story", "user", f"message-{index}"),
            kwargs={"uid": "user-1"},
        )
        for index in range(count)
    ]

    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    path = Path(main.get_chat_log_path("concurrent-story", uid="user-1"))
    entries = json.loads(path.read_text(encoding="utf-8"))
    assert len(entries) == count
    assert {entry["text"] for entry in entries} == {f"message-{index}" for index in range(count)}


def test_ai_turn_commit_rolls_story_back_if_chat_write_fails(isolated_stories, monkeypatch):
    story_path = Path(main.get_story_path("rollback-story", uid="user-1"))
    story_path.write_text("original story", encoding="utf-8")
    main.append_chat_entry("rollback-story", "user", "continue", uid="user-1")

    real_write = main._atomic_write_text
    failed = False

    def fail_chat_write(path, value, **kwargs):
        nonlocal failed
        if Path(path).name == "chat_log.json" and not failed:
            failed = True
            raise OSError("simulated chat write failure")
        return real_write(path, value, **kwargs)

    # TurnCheckpoints now writes story/chat through the transactional text writer.
    # Fail the chat write once, then allow the rollback writes to succeed.
    monkeypatch.setattr(main, "_atomic_write_text", fail_chat_write)

    with pytest.raises(OSError):
        main.commit_ai_turn("rollback-story", "new response", "test-model", uid="user-1")

    assert story_path.read_text(encoding="utf-8") == "original story"
    chat_path = Path(main.get_chat_log_path("rollback-story", uid="user-1"))
    entries = json.loads(chat_path.read_text(encoding="utf-8"))
    assert [entry["role"] for entry in entries] == ["user"]


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8080/v1",
        "https://localhost/v1",
        "https://10.0.0.5/v1",
        "https://169.254.169.254/latest/meta-data",
        "file:///etc/passwd",
        "https://user:password@example.com/v1",
    ],
)
def test_server_side_openai_base_url_blocks_private_or_unsafe_targets(url):
    with pytest.raises(ValueError):
        main.validate_openai_base_url(url)


def test_official_openai_base_url_is_allowed():
    assert main.validate_openai_base_url("https://api.openai.com/v1/") == "https://api.openai.com/v1"


def test_custom_openai_client_does_not_follow_redirects():
    client = main._clients_from_keys({
        "openai_api_key": "not-a-real-key",
        "openai_base_url": "https://api.openai.com/v1",
    })["openai_client"]

    assert client is not None
    assert client._client.follow_redirects is False


def test_proxy_identity_uses_cloudflare_header_or_rightmost_forwarded_address(monkeypatch):
    class Client:
        host = "10.0.0.8"

    class Request:
        client = Client()

        def __init__(self, headers):
            self.headers = headers

    monkeypatch.setattr(main, "TRUST_PROXY_HEADERS", True)

    assert main._get_client_ip(Request({"x-forwarded-for": "1.2.3.4, 203.0.113.10"})) == "203.0.113.10"
    assert main._get_client_ip(Request({
        "x-forwarded-for": "1.2.3.4, 203.0.113.10",
        "cf-connecting-ip": "198.51.100.25",
    })) == "198.51.100.25"


def test_hosted_runtime_detection_fails_closed_for_local_auth_fallbacks(monkeypatch):
    assert main._is_public_deployment_environment({"RENDER_SERVICE_ID": "srv-example"}) is True
    assert main._is_public_deployment_environment({"PORT": "10000"}) is True
    assert main._is_public_deployment_environment({}) is False

    monkeypatch.setenv("ALLOW_LOCAL_SUPER_ADMIN", "true")
    monkeypatch.setattr(main, "IS_PUBLIC_DEPLOYMENT", True)
    hosted = main.get_current_user_info(authorization=None)
    assert hosted["is_guest"] is True
    assert hosted["is_super_admin"] is False

    monkeypatch.setattr(main, "IS_PUBLIC_DEPLOYMENT", False)
    local = main.get_current_user_info(authorization=None)
    assert local["is_guest"] is False
    assert local["is_super_admin"] is True


def test_forged_admin_jwt_is_treated_as_guest_when_firebase_is_active(monkeypatch):
    forged_payload = base64.urlsafe_b64encode(json.dumps({
        "sub": "attacker",
        "email": main.SUPER_ADMIN_EMAIL,
    }).encode()).decode().rstrip("=")
    forged_token = f"header.{forged_payload}.signature"

    class FirebaseAuth:
        @staticmethod
        def verify_id_token(_token):
            raise ValueError("invalid signature")

    monkeypatch.setattr(main, "firebase_initialized", True)
    monkeypatch.setattr(main, "ALLOW_UNVERIFIED_JWT", False)
    monkeypatch.setattr(main, "auth", FirebaseAuth())

    result = main.get_current_user_info(authorization=f"Bearer {forged_token}")

    assert result["is_guest"] is True
    assert result["is_super_admin"] is False
    assert result["email"] == ""


def test_provider_availability_uses_the_requesting_users_clients(monkeypatch):
    marker = object()
    monkeypatch.setattr(main, "get_effective_ai_clients", lambda _: {"openai_client": marker})

    assert main.has_any_generation_provider({"uid": "user-1", "is_super_admin": False})


def test_media_analysis_does_not_fall_back_to_global_admin_clients(monkeypatch):
    called = {"global": False}

    class ShouldNotRun:
        class Models:
            def generate_content(self, **_kwargs):
                called["global"] = True
                raise RuntimeError("global/admin client was used for a standard user")

        models = Models()

    monkeypatch.setattr(main, "clients", [ShouldNotRun()])
    monkeypatch.setattr(main, "nokey_client", ShouldNotRun())
    monkeypatch.setattr(main, "get_effective_ai_clients", lambda _: {"genai_clients": [], "nokey_client": None})

    result = main.analyze_media_only(
        b"not-real-audio",
        "audio/wav",
        "sample.wav",
        user_info={"uid": "standard-user", "is_super_admin": False},
    )

    assert result.startswith("[Media analysis unavailable")
    assert called["global"] is False


def test_rules_editor_discards_partial_output_before_fallback(monkeypatch):
    class Chunk:
        class Choice:
            class Delta:
                content = "partial-broken-output"

            delta = Delta()

        choices = [Choice()]

    class BrokenStream:
        def __iter__(self):
            yield Chunk()
            raise RuntimeError("provider disconnected")

    class Completions:
        @staticmethod
        def create(**_kwargs):
            return BrokenStream()

    class Chat:
        completions = Completions()

    class Client:
        chat = Chat()

    monkeypatch.setattr(
        main,
        "get_effective_ai_clients",
        lambda _: {
            "is_super_admin": False,
            "genai_clients": [],
            "nvidia_client": Client(),
            "nokey_client": None,
        },
    )
    monkeypatch.setattr(main, "load_user_keys", lambda _uid: {"rules_model": "configured-model"})
    monkeypatch.setattr(main, "run_user_task_completion", lambda **_kwargs: ("clean-fallback", "Fallback/model"))

    output = "".join(
        main.refine_with_rules_stream(
            "original story",
            "rule text",
            "style text",
            user_info={"uid": "standard-user", "is_super_admin": False},
        )
    )

    assert output == "clean-fallback"


def test_logs_redact_secrets_for_non_super_admins(monkeypatch):
    monkeypatch.setattr(main, "firebase_initialized", True)
    monkeypatch.setattr(main, "SERVER_LOGS", [
        "ok line",
        "key=AIzaSy1234567890123456789012345 sk=sk-ant-secret1234567890 dsn=postgresql://user:pass@host/db",
    ])
    non_admin = asyncio.run(main.get_server_logs({"uid": "user-1", "is_super_admin": False, "is_guest": False}))
    assert non_admin["is_super_admin"] is False
    assert non_admin["logs"][0] == "ok line"
    assert "AIzaSy" not in non_admin["logs"][1]
    assert "sk-ant-" not in non_admin["logs"][1]
    assert "user:pass@host" not in non_admin["logs"][1]
    assert "[REDACTED]" in non_admin["logs"][1]

    admin = asyncio.run(main.get_server_logs({"uid": "admin-1", "is_super_admin": True, "is_guest": False}))
    assert admin["is_super_admin"] is True
    assert "sk-ant-secret1234567890" in admin["logs"][1]


def test_main_entrypoint_is_after_all_route_definitions():
    source = Path(main.__file__).read_text(encoding="utf-8")
    assert source.rfind('if __name__ == "__main__":') > source.rfind('@app.get("/api/logs")')


def test_live_probe_failures_are_rejected_at_the_api_boundary(isolated_stories, monkeypatch):
    monkeypatch.setattr(main, "firebase_initialized", True)
    monkeypatch.setattr(main, "db_firestore", None)
    monkeypatch.setattr(main, "postgres_active", False)
    client = TestClient(main.app)

    logs_res = client.get("/api/logs")
    assert logs_res.status_code == 200
    assert logs_res.json()["is_super_admin"] is False
    assert client.post("/api/user/settings", json={"openai_base_url": "http://127.0.0.1/v1"}).status_code == 403
    assert client.post("/stories/create", json={"name": "guest-probe"}).status_code == 403
    assert client.delete("/story/guest-probe").status_code == 403
    assert client.post("/story/guest-probe/undo").status_code == 403
    assert client.post("/story/guest-probe/retry").status_code == 403
    assert client.put("/story/guest-probe/rules", json={"text": "guest write"}).status_code == 403

    signed_user = {"uid": "signed-user", "email": "user@example.com", "is_guest": False, "is_super_admin": False}
    main.app.dependency_overrides[main.require_authenticated_user] = lambda: signed_user
    try:
        created = client.post("/stories/create", json={"name": "codex-api-probe"})
        duplicate = client.post("/stories/create", json={"name": "codex-api-probe"})
        oversized = client.post("/stories/create", json={"name": "x" * 600})
        unsafe_settings = client.post("/api/user/settings", json={
            "openai_api_key": "not-a-real-key",
            "openai_base_url": "http://127.0.0.1/v1",
        })
        huge_key = client.post("/api/user/settings", json={"openai_api_key": "k" * 5000})
    finally:
        main.app.dependency_overrides.clear()

    assert created.status_code == 200
    assert duplicate.status_code == 409
    assert oversized.status_code == 422
    assert unsafe_settings.status_code == 422
    assert huge_key.status_code == 422


def test_guest_settings_never_return_saved_secrets(isolated_stories, monkeypatch):
    monkeypatch.setattr(main, "firebase_initialized", True)
    guest_uid = main._ip_to_guest_uid("testclient")
    key_file = Path(main.get_user_keys_file(guest_uid))
    key_file.write_text(json.dumps({"local_api_key": "should-never-leak"}), encoding="utf-8")
    client = TestClient(main.app)

    response = client.get("/api/user/settings")

    assert response.status_code == 200
    payload = response.json()
    assert payload["is_guest"] is True
    assert payload["masked_keys"] == {}
    assert payload["local_api_key_full"] == ""


def test_api_keys_are_preserved_on_blank_update_and_only_removed_explicitly(isolated_stories, monkeypatch):
    monkeypatch.setattr(main, "db_firestore", None)
    monkeypatch.setattr(main, "postgres_active", False)

    main.save_user_keys("user-1", {"openai_api_key": "secret-value"})
    preserved = main.save_user_keys("user-1", {"openai_api_key": ""})
    cleared = main.save_user_keys("user-1", {}, clear_keys=["openai_api_key"])

    assert preserved["openai_api_key"] == "secret-value"
    assert cleared["openai_api_key"] == ""


def test_local_audio_upload_has_size_and_media_type_limits(isolated_stories, monkeypatch):
    monkeypatch.setattr(main, "db_firestore", None)
    monkeypatch.setattr(main, "postgres_active", False)
    monkeypatch.setattr(main, "MAX_AUDIO_BYTES", 8)
    signed_user = {"uid": "signed-user", "email": "user@example.com", "is_guest": False, "is_super_admin": False}
    main.app.dependency_overrides[main.require_authenticated_user] = lambda: signed_user
    client = TestClient(main.app)
    try:
        too_large = client.post(
            "/story/audio-probe/local-audio-begin",
            files={"audio": ("sample.wav", b"123456789", "audio/wav")},
            data={"user_input": "listen"},
        )
        wrong_type = client.post(
            "/story/audio-probe/local-audio-begin",
            files={"audio": ("sample.txt", b"text", "text/plain")},
            data={"user_input": "listen"},
        )
    finally:
        main.app.dependency_overrides.clear()

    assert too_large.status_code == 413
    assert wrong_type.status_code == 415


def test_windows_reserved_upload_name_is_made_safe():
    assert main.sanitize_filename("CON.wav") == "upload-CON.wav"


def test_newer_cloud_revision_replaces_stale_cache_but_not_new_local_work(isolated_stories, monkeypatch):
    class DocumentSnapshot:
        exists = True

        @staticmethod
        def to_dict():
            return {"updated_at": 20.0, "files": {"story_md": "new cloud story"}}

    class FirestoreChain:
        def collection(self, _name):
            return self

        def document(self, _name):
            return self

        @staticmethod
        def get():
            return DocumentSnapshot()

    monkeypatch.setattr(main, "db_firestore", FirestoreChain())
    monkeypatch.setattr(main, "postgres_active", False)

    story_dir = Path(main.get_story_dir("cloud-story", uid="user-1"))
    (story_dir / "story.md").write_text("stale cache", encoding="utf-8")
    main._write_story_sync_timestamp(str(story_dir), 10.0)

    main.restore_story_directory_from_firestore("user-1", "cloud-story")
    assert (story_dir / "story.md").read_text(encoding="utf-8") == "new cloud story"

    (story_dir / "story.md").write_text("new unsynced local work", encoding="utf-8")
    main.restore_story_directory_from_firestore("user-1", "cloud-story")
    assert (story_dir / "story.md").read_text(encoding="utf-8") == "new unsynced local work"


def test_cloud_sync_replaces_file_map_so_undone_files_do_not_reappear(isolated_stories, monkeypatch):
    state = {
        "updated_at": 1.0,
        "files": {"story_md": "old", "created_during_analysis_md": "stale"},
    }

    class Snapshot:
        exists = True

    class FirestoreDocument:
        def collection(self, _name):
            return self

        def document(self, _name):
            return self

        @staticmethod
        def get():
            return Snapshot()

        @staticmethod
        def update(payload):
            state.update(payload)

        @staticmethod
        def set(payload):
            state.clear()
            state.update(payload)

    monkeypatch.setattr(main, "db_firestore", FirestoreDocument())
    monkeypatch.setattr(main, "postgres_active", False)
    story_dir = Path(main.get_story_dir("cloud-cleanup", uid="user-1"))
    (story_dir / "story.md").write_text("current story", encoding="utf-8")
    (story_dir / "summary.md").write_text("current summary", encoding="utf-8")

    main.sync_story_directory_to_firestore("user-1", "cloud-cleanup")

    assert set(state["files"]) == {"story_md", "summary_md"}


def test_manual_analysis_preserves_not_found_status(isolated_stories):
    with pytest.raises(HTTPException) as exc:
        asyncio.run(main.trigger_analysis(
            "missing-story",
            user_info={"uid": "signed-user", "is_guest": False, "is_super_admin": False},
        ))
    assert exc.value.status_code == 404


def test_story_turn_reservation_rejects_concurrent_generation():
    token = main.begin_story_turn("busy-story", "user-1")
    try:
        with pytest.raises(HTTPException) as exc:
            main.begin_story_turn("busy-story", "user-1")
        assert exc.value.status_code == 409
    finally:
        main.end_story_turn("busy-story", "user-1", token)


def test_story_turn_reservation_uses_canonical_story_id():
    token = main.begin_story_turn("same/story", "user-1")
    try:
        with pytest.raises(HTTPException) as exc:
            main.begin_story_turn("samestory", "user-1")
        assert exc.value.status_code == 409
    finally:
        main.end_story_turn("same/story", "user-1", token)


def test_local_turn_token_binds_finish_and_mutations_to_original_story(isolated_stories, monkeypatch):
    monkeypatch.setattr(main, "db_firestore", None)
    monkeypatch.setattr(main, "postgres_active", False)
    signed_user = {"uid": "signed-user", "email": "user@example.com", "is_guest": False, "is_super_admin": False}
    main.app.dependency_overrides[main.require_authenticated_user] = lambda: signed_user
    client = TestClient(main.app)
    try:
        begin = client.post("/story/original/local-begin", json={"user_input": "continue"})
        assert begin.status_code == 200
        token = begin.json()["turn_token"]

        assert client.post("/story/original/local-begin", json={"user_input": "second tab"}).status_code == 409
        wrong_story_finish = client.post("/story/different/local-finish", json={
            "text": "must not be saved",
            "user_input": "continue",
            "model": "local-test",
            "turn_token": token,
        })
        assert wrong_story_finish.status_code == 409
        assert client.delete("/story/original").status_code == 409
        assert client.put("/story/original/summary", json={"summary": "racing edit"}).status_code == 409

        finish = client.post("/story/original/local-finish", json={
            "text": "saved in the original story",
            "user_input": "continue",
            "model": "local-test",
            "turn_token": token,
        })
        assert finish.status_code == 200
        assert finish.json()["saved"] is True
        assert client.post("/story/original/local-turn-end", json={"turn_token": token}).status_code == 200
    finally:
        main.app.dependency_overrides.clear()
        main.end_story_turn("original", "signed-user", locals().get("token", ""))

    story_path = Path(main.get_story_path("original", uid="signed-user", create=False))
    assert "saved in the original story" in story_path.read_text(encoding="utf-8")
    wrong_path = Path(main.get_story_path("different", uid="signed-user", create=False))
    assert not wrong_path.exists()


def test_two_signed_accounts_with_same_story_name_remain_isolated(isolated_stories, monkeypatch):
    monkeypatch.setattr(main, "db_firestore", None)
    monkeypatch.setattr(main, "postgres_active", False)
    client = TestClient(main.app)

    def use_account(uid):
        user = {"uid": uid, "email": f"{uid}@example.com", "is_guest": False, "is_super_admin": False}
        main.app.dependency_overrides[main.require_authenticated_user] = lambda: user
        main.app.dependency_overrides[main.get_current_user_id] = lambda: uid

    try:
        use_account("account-one")
        assert client.post("/stories/create", json={"name": "shared-title"}).status_code == 200
        assert client.put("/story/shared-title/rules", json={"text": "account one rules"}).status_code == 200

        use_account("account-two")
        assert client.post("/stories/create", json={"name": "shared-title"}).status_code == 200
        assert client.put("/story/shared-title/rules", json={"text": "account two rules"}).status_code == 200
        assert client.get("/story/shared-title/rules").json()["text"] == "account two rules"

        use_account("account-one")
        assert client.get("/story/shared-title/rules").json()["text"] == "account one rules"
    finally:
        main.app.dependency_overrides.clear()


def test_refresh_live_provider_models_preserves_other_providers(monkeypatch):
    original = dict(main.DYNAMIC_PROVIDER_MODELS)
    seeded = {
        "google": {"name": "Google Gemini", "models": ["gemini-2.5-flash"]},
        "groq": {"name": "Groq", "models": ["llama-3.3-70b-versatile"]},
        "openrouter": {"name": "OpenRouter", "models": ["openrouter/free"]},
        "nvidia": {"name": "NVIDIA NIM", "models": ["old/model"]},
    }
    monkeypatch.setattr(main, "DYNAMIC_PROVIDER_MODELS", seeded)
    monkeypatch.setattr(main, "fetch_nvidia_live_models", lambda: ("nvidia", [{"id": "new/nvidia-model", "created": 123}]))

    main.refresh_live_provider_models()

    assert seeded["nvidia"]["models"] == ["new/nvidia-model"]
    assert seeded["google"]["models"] == ["gemini-2.5-flash"]
    assert seeded["groq"]["models"] == ["llama-3.3-70b-versatile"]
    assert seeded["openrouter"]["models"] == ["openrouter/free"]
    monkeypatch.setattr(main, "DYNAMIC_PROVIDER_MODELS", original)


def test_stream_chunk_normalizer_preserves_whitespace_and_short_tokens():
    norm = main.StreamChunkNormalizer(seed_text="in")
    assert norm.take("into") == "into"
    assert norm.take("Hello") == "Hello"
    assert norm.take(" ") == " "
    assert norm.take("world") == "world"
    assert norm.take("\n\n") == "\n\n"
    assert norm.take(".") == "."
    assert norm.take(".") == "."
    assert norm.take(".") == "."
    assert norm.take("in") == "in"
    assert norm.take("into") == "into"
    assert norm.take("A substantial repeated phrase.") == "A substantial repeated phrase."
    assert norm.take("A substantial repeated phrase.") == ""


def test_save_user_keys_clears_keys_with_multiple_openai_urls(isolated_stories, monkeypatch):
    monkeypatch.setattr(main, "db_firestore", None)
    monkeypatch.setattr(main.socket, "getaddrinfo", lambda *a, **kw: [(2, 1, 6, "", ("8.8.8.8", 443))])

    saved = main.save_user_keys("multi-url-user", {
        "openai_api_key": "",
        "openai_base_url": "https://one.example.com/v1\nhttps://two.example.com/v1",
        "openai_base_url_auth": "key\nkey",
    }, clear_keys=["openai_api_key"])

    assert saved["openai_api_key"] == ""
    assert saved["openai_base_url"] == "https://one.example.com/v1\nhttps://two.example.com/v1"


def test_local_audio_begin_sanitizes_reserved_filename_and_supports_browser_stop(isolated_stories, monkeypatch):
    monkeypatch.setattr(main, "db_firestore", None)
    user = {"uid": "audio-stop-user", "email": "u@example.com", "is_guest": False, "is_super_admin": False}
    main.app.dependency_overrides[main.require_authenticated_user] = lambda: user
    main.app.dependency_overrides[main.get_current_user_id] = lambda: user["uid"]
    try:
        client = TestClient(main.app)
        assert client.post("/stories/create", json={"name": "Audio Safe"}).status_code == 200
        story_path = Path(main.get_story_path("audio-safe", uid=user["uid"], create=False))
        story_path.write_text("# Audio Safe\nOriginal manuscript prose.\n", encoding="utf-8")

        begin = client.post(
            "/story/audio-safe/local-audio-begin",
            data={"user_input": "Use this track"},
            files={"audio": ("../story.md", b"ID3-audio-bytes", "audio/mpeg")},
        )
        assert begin.status_code == 200
        body = begin.json()
        assert body["run_id"]
        assert body["audio_name"] != "story.md"
        assert "Original manuscript prose." in story_path.read_text(encoding="utf-8")

        stop_res = client.post("/story/audio-safe/stop", json={"run_id": body["run_id"]})
        assert stop_res.status_code == 200
        assert stop_res.json()["stopped"] is True
        chat_log = json.loads((story_path.parent / "chat_log.json").read_text(encoding="utf-8"))
        assert chat_log == []
        assert all(m.get("text") != "Use this track" for m in client.get("/story/audio-safe/chat").json()["messages"])
    finally:
        main.app.dependency_overrides.clear()


def test_generate_audio_sanitizes_filename_and_completes_cleanly(isolated_stories, monkeypatch):
    monkeypatch.setattr(main, "db_firestore", None)
    monkeypatch.setattr(main, "analyze_media_only", lambda *a, **kw: "Rain on glass.")
    monkeypatch.setattr(main, "background_analysis", lambda *a, **kw: None)
    monkeypatch.setattr(main, "stream_with_fallback", lambda *a, **kw: (iter([main.GenericChunk("She listened to the rain.")]), "mock-model", False))
    user = {"uid": "audio-gen-user", "email": "u@example.com", "is_guest": False, "is_super_admin": True}
    main.app.dependency_overrides[main.require_authenticated_user] = lambda: user
    try:
        client = TestClient(main.app)
        assert client.post("/stories/create", json={"name": "Rain Story"}).status_code == 200
        story_dir = Path(main.get_story_dir("rain-story", uid=user["uid"], create=False))
        (story_dir / "story.md").write_text("# Rain Story\nExisting scene.\n", encoding="utf-8")

        res = client.post(
            "/generate-audio",
            data={"story_id": "Rain Story", "user_input": "Next beat", "skip_rules_check": "true"},
            files={"audio": ("story.md", b"mock-audio-bytes", "audio/mpeg")},
        )
        assert res.status_code == 200
        story_text = (story_dir / "story.md").read_text(encoding="utf-8")
        assert "Existing scene." in story_text
        assert "She listened to the rain." in story_text
    finally:
        main.app.dependency_overrides.clear()


def test_delete_dangling_prompts_rejects_while_analysis_is_running(isolated_stories, monkeypatch):
    monkeypatch.setattr(main, "db_firestore", None)
    user = {"uid": "dangling-user", "email": "u@example.com", "is_guest": False, "is_super_admin": False}
    main.app.dependency_overrides[main.require_authenticated_user] = lambda: user
    monkeypatch.setattr(main, "get_analysis_status", lambda sid, uid: {"state": "running"})
    try:
        client = TestClient(main.app)
        res = client.post("/story/any-story/delete-dangling")
        assert res.status_code == 409
    finally:
        main.app.dependency_overrides.clear()


def test_background_analysis_matches_mixed_case_custom_categories(isolated_stories, monkeypatch):
    monkeypatch.setattr(main, "db_firestore", None)
    uid = "cat-case-user"
    story_dir = Path(main.get_story_dir("case-story", uid=uid))
    (story_dir / "story.md").write_text("# Case Story\nOpening.\n", encoding="utf-8")
    (story_dir / "summary.md").write_text("", encoding="utf-8")
    (story_dir / "Main_Factions.md").write_text("## Main_Factions\n", encoding="utf-8")
    (story_dir / "WorldLore.md").write_text("## WorldLore\n", encoding="utf-8")
    monkeypatch.setattr(main, "auto_spawn_categories", lambda *a, **kw: [])
    monkeypatch.setattr(main, "run_user_task_completion", lambda *a, **kw: (
        "## main_factions\n- Silver Watch: patrols the docks.\n\n"
        "## WORLDLORE\n- Eclipse Tide: rises every autumn.\n\n"
        "## Summary\nThe watch gathers.\n\n"
        "## Consistency\nNo issues found.\n",
        "mock-model",
    ))

    main.background_analysis(
        "case-story",
        "Opening.",
        "The Silver Watch waited under the Eclipse Tide.",
        user_id=uid,
        user_info={"uid": uid, "is_super_admin": False},
    )

    assert "Silver Watch" in (story_dir / "Main_Factions.md").read_text(encoding="utf-8")
    assert "Eclipse Tide" in (story_dir / "WorldLore.md").read_text(encoding="utf-8")
    assert "The watch gathers." in (story_dir / "summary.md").read_text(encoding="utf-8")


def test_openai_chat_completions_recovers_from_unsupported_temperature(isolated_stories, monkeypatch):
    import httpx
    from openai import OpenAI

    seen = []
    def handler(request):
        body = json.loads(request.content)
        seen.append(body)
        if body.get("temperature") not in (None, 1):
            return httpx.Response(400, json={"error": {"message": "Unsupported value: 'temperature' must be 1."}})
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "[]"}}]})

    sdk = OpenAI(
        api_key="subq-key",
        base_url="https://api.example.com/v1",
        max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    monkeypatch.setattr(main, "db_firestore", None)
    monkeypatch.setattr(main, "_USER_CLIENT_CACHE", {})
    monkeypatch.setattr(main.socket, "getaddrinfo", lambda *a, **kw: [(2, 1, 6, "", ("8.8.8.8", 443))])
    monkeypatch.setattr(main, "OpenAI", lambda **kwargs: sdk)

    uid = "subq-temp-user"
    main.save_user_keys(uid, {
        "openai_api_key": "subq-key",
        "openai_base_url": "https://api.example.com/v1",
        "nvidia_api_key": "nvapi-unused",
        "background_model": "openai::subq-savant-1.4",
    })
    clients = main.get_effective_ai_clients({"uid": uid, "is_super_admin": False})
    nv_calls = []
    class FakeNvidia:
        class Chat:
            class Completions:
                @staticmethod
                def create(**kwargs):
                    nv_calls.append(kwargs)
                    raise AssertionError("NVIDIA must not be called for OpenAI model")
            completions = Completions()
        chat = Chat()
    clients["nvidia_client"] = FakeNvidia()
    monkeypatch.setattr(main, "get_effective_ai_clients", lambda _u: clients)

    text, used = main.run_user_task_completion(
        "System", "User",
        user_info={"uid": uid, "is_super_admin": False},
        label="BA/Auto-Spawn",
        temperature=0.2,
    )
    assert text == "[]"
    assert used == "Configured/subq-savant-1.4"
    assert len(seen) == 2
    assert seen[0]["temperature"] == 0.2
    assert "temperature" not in seen[1]
    assert nv_calls == []


def test_tagged_openai_override_never_delegates_model_id_to_nvidia(isolated_stories, monkeypatch):
    seen_targets = []

    class FakeCompletions:
        def __init__(self, provider, succeed=False):
            self.provider = provider
            self.succeed = succeed
        def create(self, **kwargs):
            seen_targets.append((self.provider, kwargs.get("model")))
            if not self.succeed:
                err = RuntimeError("Error code: 400 - bad request")
                err.status_code = 400
                raise err
            from types import SimpleNamespace
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="fallback ok"))])

    class FakeClient:
        def __init__(self, provider, succeed=False):
            from types import SimpleNamespace
            self.chat = SimpleNamespace(completions=FakeCompletions(provider, succeed))

    monkeypatch.setattr(main, "db_firestore", None)
    monkeypatch.setattr(main, "NVIDIA_BACKGROUND_MODELS", ["nvidia/valid-fallback"])
    monkeypatch.setattr(main, "GROQ_MODELS", [])
    monkeypatch.setattr(main, "OPENROUTER_FREE_MODELS", [])
    uid = "tagged-isolation-user"
    main.save_user_keys(uid, {"background_model": "openai::subq-savant-1.4"})

    clients = {
        "genai_clients": [],
        "openai_client": FakeClient("openai", succeed=False),
        "keyless_openai_client": None,
        "nvidia_client": FakeClient("nvidia", succeed=True),
        "groq_client": FakeClient("groq", succeed=False),
        "openrouter_client": FakeClient("openrouter", succeed=False),
    }
    monkeypatch.setattr(main, "get_effective_ai_clients", lambda _u: clients)

    text, used = main.run_user_task_completion(
        "System", "User",
        user_info={"uid": uid, "is_super_admin": False},
        label="BA/Analysis",
        temperature=0.7,
    )
    assert text == "fallback ok"
    assert used == "UserNVIDIA/nvidia/valid-fallback"
    assert ("openai", "subq-savant-1.4") in seen_targets
    assert ("nvidia", "subq-savant-1.4") not in seen_targets
    assert ("groq", "subq-savant-1.4") not in seen_targets
    assert ("openrouter", "subq-savant-1.4") not in seen_targets


def test_openai_strict_temperature_1_fallback_retries_with_explicit_1():
    from types import SimpleNamespace
    from openai_compat import ReasoningChatClient

    seen_temps = []
    class MockCompletions:
        def create(self, *, model, messages, stream=False, **kwargs):
            seen_temps.append(kwargs.get("temperature", "<omitted>"))
            if kwargs.get("temperature") != 1:
                raise RuntimeError("Error code: 400 - Unsupported value: 'temperature' must be 1.")
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))])

    wrapped = ReasoningChatClient(SimpleNamespace(chat=SimpleNamespace(completions=MockCompletions())))
    resp = wrapped.chat.completions.create(model="subq-savant-1.4", messages=[{"role": "user", "content": "hi"}], temperature=0.1)
    assert resp.choices[0].message.content == "ok"
    assert seen_temps == [0.1, "<omitted>", 1]


def test_undo_and_legacy_checkpoints_preserve_user_rules_and_style(isolated_stories, monkeypatch):
    import zlib
    import hashlib
    from turn_checkpoints import TurnCheckpoints, HISTORY, dumps, digest

    monkeypatch.setattr(main, "db_firestore", None)
    user = {"uid": "rules-preserve-user", "email": "u@example.com", "is_guest": False, "is_super_admin": False}
    main.app.dependency_overrides[main.require_authenticated_user] = lambda: user
    main.app.dependency_overrides[main.get_current_user_id] = lambda: user["uid"]
    try:
        client = TestClient(main.app)
        assert client.post("/stories/create", json={"name": "Preserve Rules"}).status_code == 200
        story_dir = Path(main.get_story_dir("preserve-rules", uid=user["uid"], create=False))
        (story_dir / "rules.md").write_text("Original rules", encoding="utf-8")
        (story_dir / "characters.md").write_text("Original character", encoding="utf-8")

        # Turn 1 using live checkpointing (rules.md/style.md excluded from snapshot)
        main.save_snapshot("preserve-rules", uid=user["uid"])
        main.append_chat_entry("preserve-rules", "user", "First prompt", uid=user["uid"])
        main.commit_ai_turn("preserve-rules", "First AI turn.", uid=user["uid"])
        (story_dir / "characters.md").write_text("AI updated character", encoding="utf-8")

        # User edits rules.md and creates style.md AFTER the turn committed
        assert client.put("/story/preserve-rules/rules", json={"text": "Updated world rule!"}).status_code == 200
        assert client.put("/story/preserve-rules/style", json={"text": "Present tense first person."}).status_code == 200

        # Undo must revert story/characters, NOT rules.md or style.md
        undo_res = client.post("/story/preserve-rules/undo", json={"feedback": "Keep rules intact"})
        assert undo_res.status_code == 200
        assert (story_dir / "rules.md").read_text(encoding="utf-8") == "Updated world rule!"
        assert (story_dir / "style.md").read_text(encoding="utf-8") == "Present tense first person."
        assert (story_dir / "characters.md").read_text(encoding="utf-8") == "Original character"

        # Legacy checkpoint compatibility: even if an older _turn_undo.json snapshot
        # recorded stale rules.md / style.md before this fix, undo must still keep current edits.
        main.append_chat_entry("preserve-rules", "user", "Legacy prompt", uid=user["uid"])
        main.commit_ai_turn("preserve-rules", "Legacy AI turn.", uid=user["uid"])
        story_text = (story_dir / "story.md").read_text(encoding="utf-8")
        entries = json.loads((story_dir / "chat_log.json").read_text(encoding="utf-8"))
        legacy_refs = {"rules.md": "STALE OLD RULE", "style.md": "STALE OLD STYLE", "characters.md": "Legacy character"}
        raw = dumps(legacy_refs).encode("utf-8")
        legacy_record = {
            "version": 1,
            "story_chars": 0,
            "story_before": digest(""),
            "story_after": digest(story_text),
            "chat_count": 0,
            "chat_before": digest(dumps([])),
            "chat_after": digest(dumps(entries)),
            "references": base64.b64encode(zlib.compress(raw, 3)).decode("ascii"),
            "references_hash": hashlib.sha256(raw).hexdigest(),
        }
        (story_dir / HISTORY).write_text(dumps({"version": 1, "turns": [legacy_record]}), encoding="utf-8")

        TurnCheckpoints(story_dir, main._atomic_write_text).undo(story_text, entries)
        assert (story_dir / "rules.md").read_text(encoding="utf-8") == "Updated world rule!"
        assert (story_dir / "style.md").read_text(encoding="utf-8") == "Present tense first person."
        assert (story_dir / "characters.md").read_text(encoding="utf-8") == "Legacy character"
    finally:
        main.app.dependency_overrides.clear()


def test_story_file_save_retries_and_surfaces_cloud_sync_failure(isolated_stories, monkeypatch):
    user = {"uid": "sync-fail-user", "email": "u@example.com", "is_guest": False, "is_super_admin": False}
    main.app.dependency_overrides[main.require_authenticated_user] = lambda: user
    main.app.dependency_overrides[main.get_current_user_id] = lambda: user["uid"]
    monkeypatch.setattr(main, "db_firestore", None)
    try:
        client = TestClient(main.app)
        assert client.post("/stories/create", json={"name": "Sync Check"}).status_code == 200
        calls = {"count": 0}
        monkeypatch.setattr(main.time, "sleep", lambda _s: None)

        def flaky_sync(uid, sid, title=None):
            calls["count"] += 1
            return calls["count"] >= 2

        monkeypatch.setattr(main, "sync_story_directory_to_firestore", flaky_sync)
        ok_res = client.put("/story/sync-check/rules", json={"text": "Retry recovered rule"})
        assert ok_res.status_code == 200
        assert calls["count"] == 2

        monkeypatch.setattr(main, "sync_story_directory_to_firestore", lambda *a, **kw: False)
        fail_res = client.put("/story/sync-check/style", json={"text": "Unsynced style"})
        assert fail_res.status_code == 503
        assert "cloud storage sync failed" in fail_res.json()["detail"].lower()
    finally:
        main.app.dependency_overrides.clear()
