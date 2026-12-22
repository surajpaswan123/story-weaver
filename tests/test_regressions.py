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


# ===== ROUND 2 BUGFIX REGRESSIONS =====


def test_round2_failover_stream_expired_marker_and_lazy_switch():
    import main
    from types import SimpleNamespace

    calls = []

    class _Stream1:
        def __iter__(self):
            return self

        def __next__(self):
            raise RuntimeError("API key expired. Please renew the API key.")

        def close(self):
            calls.append("close1")

    class _Client1:
        class models:
            @staticmethod
            def generate_content_stream(**kwargs):
                calls.append(("c1", kwargs))
                return _Stream1()

    class _Client2:
        class models:
            @staticmethod
            def generate_content_stream(**kwargs):
                calls.append(("c2", kwargs))
                return iter([SimpleNamespace(text="chunk-from-key-2")])

    fc = main.FailoverClient([_Client1(), _Client2()], "Gemini")
    stream = fc.models.generate_content_stream(model="gemini-3-flash")
    # Lazy open on generate_content_stream: second client is not invoked until iteration starts.
    assert [c[0] for c in calls if isinstance(c, tuple)] == ["c1"]
    chunks = list(stream)
    assert [c.text for c in chunks] == ["chunk-from-key-2"]
    assert "close1" in calls
    stream.close()


def test_round2_cache_provider_models_preserves_existing_on_empty_and_clears_custom(monkeypatch):
    import main

    with main._DYNAMIC_MODELS_LOCK:
        saved = {k: dict(v) for k, v in main.DYNAMIC_PROVIDER_MODELS.items()}
    try:
        with main._DYNAMIC_MODELS_LOCK:
            main.DYNAMIC_PROVIDER_MODELS["openrouter"] = {
                "name": "OpenRouter",
                "models": ["kept-model"],
                "created": {},
            }
            main.DYNAMIC_PROVIDER_MODELS["openai"] = {
                "name": "OpenAI",
                "models": ["custom-model"],
                "created": {},
            }

        main._cache_provider_models("openrouter", "OpenRouter", None)
        main._cache_provider_models("openrouter", "OpenRouter", ("openrouter", []))
        main._cache_provider_models("openai", "OpenAI", None)

        assert main.DYNAMIC_PROVIDER_MODELS["openrouter"]["models"] == ["kept-model"]
        assert "openai" not in main.DYNAMIC_PROVIDER_MODELS
    finally:
        with main._DYNAMIC_MODELS_LOCK:
            main.DYNAMIC_PROVIDER_MODELS.clear()
            main.DYNAMIC_PROVIDER_MODELS.update(saved)


def test_round2_multi_key_model_discovery_merges_and_filters(monkeypatch):
    import io
    import json
    import urllib.error
    import urllib.request
    import main

    assert main._google_fetch_keys("bad-key\nAIzaOne, AIzaTwo\nAIzaOne") == ["AIzaOne", "AIzaTwo"]

    def fake_urlopen(req, timeout=5):
        auth_header = req.headers.get("Authorization") or req.headers.get("authorization")
        if auth_header == "Bearer bad-key":
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b""))
        if auth_header == "Bearer key-one":
            payload = {"data": [{"id": "m-shared", "created": 10}, {"id": "m-one", "created": 20}]}
        else:
            payload = {"data": [{"id": "m-shared", "created": 10}, {"id": "m-two", "created": 30}]}

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps(payload).encode("utf-8")

        return _Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    res = main._fetch_bearer_live_models("openrouter", "OpenRouter", "https://example.invalid/models", "bad-key\nkey-one,key-two", "OPENROUTER_API_KEY")
    assert res[0] == "openrouter"
    assert [m["id"] for m in res[1]] == ["m-shared", "m-one", "m-two"]


def test_round2_stream_with_fallback_uses_openai_and_keyless_when_configured(tmp_path, monkeypatch):
    import main
    from types import SimpleNamespace
    from openai_compat import ReasoningChatClient

    monkeypatch.setattr(main, "STORIES_DIR", str(tmp_path / "stories"))
    monkeypatch.setattr(main, "db_conn_str", "")
    monkeypatch.setattr(main, "postgres_active", False)
    monkeypatch.setattr(main, "db_firestore", None)

    def make_temp_fallback_client(tag):
        class _Comp:
            @staticmethod
            def create(**kwargs):
                if kwargs.get("temperature", 1.0) != 1.0:
                    raise RuntimeError("Error code: 400 - Unsupported value: 'temperature' must be 1.")
                return iter([SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=f"hello-{tag}"), finish_reason="stop")])])

        raw = SimpleNamespace(chat=SimpleNamespace(completions=_Comp()))
        return ReasoningChatClient(raw)

    monkeypatch.setattr(main, "load_user_keys", lambda uid: {"openai_api_key": "sk-test", "openai_base_url": "https://example.com/v1"})
    monkeypatch.setattr(main, "_user_openai_models", lambda keys: ["m-primary"])
    monkeypatch.setattr(main, "_user_openai_models_for_keyless", lambda keys: ["m-keyless"])

    # Branch 2b: OpenAI client
    monkeypatch.setattr(
        main,
        "get_effective_ai_clients",
        lambda user_info: {"is_super_admin": False, "openai_client": make_temp_fallback_client("openai")},
    )
    stream, label, _ = main.stream_with_fallback("sys", "usr", user_info={"uid": "u1"})
    assert label == "OpenAI/m-primary"
    assert "hello-openai" in "".join(c.text for c in stream)

    # Also verify ReasoningChatCompletions retries without custom temperature on 400 temperature=1 errors
    temp_fallback_res = make_temp_fallback_client("temp-ok").chat.completions.create(
        model="m-primary", messages=[{"role": "user", "content": "hi"}], temperature=0.2, stream=True
    )
    assert "".join(c.choices[0].delta.content for c in temp_fallback_res) == "hello-temp-ok"

    # Branch 2c: Keyless OpenAI client when primary openai_client is unset
    monkeypatch.setattr(
        main,
        "get_effective_ai_clients",
        lambda user_info: {"is_super_admin": False, "keyless_openai_client": make_temp_fallback_client("keyless")},
    )
    stream2, label2, _ = main.stream_with_fallback("sys", "usr", user_info={"uid": "u1"})
    assert label2 == "Mercury (Keyless API)/m-keyless"
    assert "hello-keyless" in "".join(c.text for c in stream2)


def test_round2_turn_checkpoints_crlf_and_case_insensitive_user_authored(tmp_path):
    import json
    import main
    from turn_checkpoints import TurnCheckpoints

    (tmp_path / "story.md").write_bytes(b"Turn 0 line 1\r\nTurn 0 line 2\r\n")
    (tmp_path / "Rules.md").write_bytes(b"Rule 1\r\n")
    (tmp_path / "characters.md").write_bytes(b"- Alice: Short brown hair.\r\n")
    (tmp_path / "chat_log.json").write_text("[]", encoding="utf-8")

    cp = TurnCheckpoints(tmp_path, main._atomic_write_text)
    cp.begin()

    orig_story = cp.read("story.md")
    new_story = orig_story + "Turn 1 AI\r\n"
    entries = [{"role": "user", "content": "Next"}, {"role": "assistant", "content": "Turn 1 AI"}]
    cp.commit(orig_story, new_story, entries)

    # User edits Rules.md (different casing) after commit, and legacy backup check must still protect it.
    (tmp_path / "Rules.md").write_bytes(b"Updated rule by user\r\n")
    (tmp_path / "characters.md").write_bytes(b"- Alice: Mutated during turn\r\n")

    restored = cp.undo(new_story, entries)
    assert restored >= 1
    assert cp.read("story.md") == orig_story
    assert cp.read("Rules.md") == "Updated rule by user\r\n"
    assert cp.read("characters.md") == "- Alice: Short brown hair.\r\n"
    assert json.loads((tmp_path / "chat_log.json").read_text(encoding="utf-8")) == []


def test_round2_delete_story_file_blocks_case_variant_story_md(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import main

    monkeypatch.setattr(main, "STORIES_DIR", str(tmp_path / "stories"))
    monkeypatch.setattr(main, "db_conn_str", "")
    monkeypatch.setattr(main, "postgres_active", False)
    monkeypatch.setattr(main, "db_firestore", None)

    story_dir = main.get_story_dir("s1", uid="u_del")
    main._atomic_write_text(str(story_dir / "story.md") if hasattr(story_dir, "joinpath") else f"{story_dir}/story.md", "Text")

    main.app.dependency_overrides[main.require_authenticated_user] = lambda: {"uid": "u_del", "is_super_admin": False}
    try:
        client = TestClient(main.app)
        res = client.delete("/story/s1/file/Story.md")
        assert res.status_code == 400
        assert "cannot be deleted here" in res.json()["detail"].lower()
        assert (tmp_path / "stories" / "u_del" / "s1" / "story.md").exists()
    finally:
        main.app.dependency_overrides.clear()


def test_round2_safe_audio_upload_name_and_sanitize_trailing_dot():
    import main

    sanitized = main.sanitize_filename("story.md.")
    assert sanitized == "story.md"
    assert main._safe_audio_upload_name("story.md.") == "audio-story.md.bin"
    assert main._safe_audio_upload_name("CHAT_LOG.JSON . ") == "audio-CHAT_LOG.JSON.bin"
    assert main._safe_audio_upload_name("scene_note.mp3") == "scene_note.mp3"


def test_round2_background_analysis_exact_line_dedupe_and_parse_time(tmp_path, monkeypatch):
    import os
    import main

    monkeypatch.setattr(main, "STORIES_DIR", str(tmp_path / "stories"))
    monkeypatch.setattr(main, "db_conn_str", "")
    monkeypatch.setattr(main, "postgres_active", False)
    monkeypatch.setattr(main, "db_firestore", None)

    sdir = main.get_story_dir("s_time", uid="default_user")
    main._atomic_write_text(os.path.join(sdir, "story.md"), "Full story.")
    main._atomic_write_text(
        os.path.join(sdir, "time.md"),
        "## Time\n\n### Day 10\n- Time: Night\n- Event: Slept at the cabin.\n",
    )
    main._atomic_write_text(os.path.join(sdir, "items.md"), "## Items\n")

    fake_ai_output = "\n".join([
        "## Time",
        "### Day 1",
        "- Time: Night",
        "- Event: Flashback event on day one.",
        "### Day 11",
        "- Time: Morning",
        "- Event: Woke at dawn.",
        "## Items",
        "### Weapons",
        "- Iron Dagger: A chipped dagger. (Last: Hazel's belt)",
        "### Empty Trailing Group",
        "## Summary",
        "New day summary.",
        "## Consistency",
        "No issues found.",
    ])

    monkeypatch.setattr(main, "auto_spawn_categories", lambda *a, **kw: [])
    monkeypatch.setattr(main, "generate_with_fallback", lambda *a, **kw: (fake_ai_output, "MockBG"))
    monkeypatch.setattr(main, "update_inventory", lambda *a, **kw: None)
    monkeypatch.setattr(main, "verify_reference_files", lambda *a, **kw: None)

    main.background_analysis("s_time", "Full story.", "New text", user_id="default_user", sync_cloud=False)

    time_txt = open(os.path.join(sdir, "time.md"), encoding="utf-8").read()
    assert "### Day 1\n" in time_txt
    assert time_txt.count("- Time: Night") == 2
    assert "### Day 11\n- Time: Morning" in time_txt

    items_txt = open(os.path.join(sdir, "items.md"), encoding="utf-8").read()
    assert "### Weapons\n- Iron Dagger" in items_txt
    assert "Empty Trailing Group" not in items_txt

    # Bare ### Day 12 resets stale time/event from Day 11
    with open(os.path.join(sdir, "time.md"), "a", encoding="utf-8") as f:
        f.write("\n### Day 12\n")
    pos_str = main.parse_current_time_state("s_time", uid="default_user")
    assert pos_str == "Current story position: Day 12"


def test_round2_get_elements_includes_custom_categories(tmp_path, monkeypatch):
    import os
    from fastapi.testclient import TestClient
    import main

    monkeypatch.setattr(main, "STORIES_DIR", str(tmp_path / "stories"))
    monkeypatch.setattr(main, "db_conn_str", "")
    monkeypatch.setattr(main, "postgres_active", False)
    monkeypatch.setattr(main, "db_firestore", None)

    sdir = main.get_story_dir("s_cust", uid="u_elem")
    main._atomic_write_text(os.path.join(sdir, "story.md"), "Story text")
    main._atomic_write_text(os.path.join(sdir, "characters.md"), "- Mara: Tall.")
    main._atomic_write_text(os.path.join(sdir, "technology.md"), "- Skyhook: Lift system.")

    main.app.dependency_overrides[main.get_current_user_id] = lambda: "u_elem"
    try:
        client = TestClient(main.app)
        res = client.get("/story/s_cust/elements")
        assert res.status_code == 200
        data = res.json()
        assert "technology" in data
        assert "Skyhook" in data["technology"]
    finally:
        main.app.dependency_overrides.clear()


def test_round2_compact_character_keeps_user_entry_without_physical_keywords():
    import main

    src = "## Characters\n- Dr. Rumki: Keeps the archive locked.\n- Elena: Tall with bright green eyes.\n"
    out = main.compact_character_content(src)
    assert "- Dr. Rumki: Keeps the archive locked" in out
    assert "- Elena: Tall with bright green eyes" in out


def test_round2_update_inventory_null_fields_and_last_tag(tmp_path, monkeypatch):
    import os
    import main

    monkeypatch.setattr(main, "STORIES_DIR", str(tmp_path / "stories"))
    monkeypatch.setattr(main, "db_conn_str", "")
    monkeypatch.setattr(main, "postgres_active", False)
    monkeypatch.setattr(main, "db_firestore", None)

    sdir = main.get_story_dir("s_inv", uid="default_user")
    main._atomic_write_text(
        os.path.join(sdir, "items.md"),
        "## Items\n- Brass Key [ACTIVE]: Unlocks the cellar. (Last: Kitchen table)\n- Coin Pouch [qty: 10] [ACTIVE]: Leather pouch. (Last: Mark's pocket)\n",
    )

    mock_json = """[
      {"item_name": "Brass Key", "change_type": "STATUS", "new_status": null, "reason": null, "new_location": "Ivy's bag"},
      {"item_name": "Coin Pouch", "change_type": "QUANTITY", "qty_change": null, "new_qty_label": "[qty: 5]", "reason": null, "new_location": null}
    ]"""
    monkeypatch.setattr(main, "_call_with_full_fallback", lambda *a, **kw: (mock_json, "MockInv"))

    main.update_inventory("s_inv", "Ivy pocketed the brass key and Mark spent half his coins.", user_id="default_user")
    items_txt = open(os.path.join(sdir, "items.md"), encoding="utf-8").read()
    assert "(Last: Ivy's bag)" in items_txt
    assert "(Last: Kitchen table)" not in items_txt
    assert "(Last: Mark's pocket)" in items_txt
    assert "[qty: 5]" in items_txt


def test_round2_verify_reference_files_null_patch_and_rejects_json_rewrite(tmp_path, monkeypatch):
    import os
    import main

    monkeypatch.setattr(main, "STORIES_DIR", str(tmp_path / "stories"))
    monkeypatch.setattr(main, "db_conn_str", "")
    monkeypatch.setattr(main, "postgres_active", False)
    monkeypatch.setattr(main, "db_firestore", None)

    sdir = main.get_story_dir("s_ver", uid="default_user")
    orig_chars = "## Characters\n- Aria: Silver-haired scout who wears a faded blue cloak everywhere she goes."
    main._atomic_write_text(os.path.join(sdir, "story.md"), "Aria walked north.")
    main._atomic_write_text(os.path.join(sdir, "characters.md"), orig_chars)

    responses = iter([
        ('[{"action": "replace", "find": null, "replace": null}]', "MockVer1"),
        ('[{"action": "noop", "reason": "this JSON array must not overwrite characters.md even though it is over 50 chars"}]', "MockVer2"),
    ])
    monkeypatch.setattr(main, "_call_with_full_fallback", lambda *a, **kw: next(responses))

    main.verify_reference_files("s_ver", user_id="default_user")
    assert open(os.path.join(sdir, "characters.md"), encoding="utf-8").read() == orig_chars


def test_round2_resolve_openai_endpoint_bare_anthropic_and_normalizer_thoughts():
    import main
    from openai_compat import resolve_openai_endpoint

    assert resolve_openai_endpoint("https://api.anthropic.com") == ("https://api.anthropic.com/v1", "messages")
    assert resolve_openai_endpoint("https://api.anthropic.com/") == ("https://api.anthropic.com/v1", "messages")

    norm = main.StreamChunkNormalizer()
    assert norm.take("<thought>\n</thought>") == "<thought>\n</thought>"
    assert norm.take("<thought>\n</thought>") == "<thought>\n</thought>"
    assert norm.take("Real story text here.") == "Real story text here."


def test_round2_validate_openai_base_url_blocks_cgnat_and_nat64():
    import pytest
    import main

    for blocked in (
        "https://100.64.0.1/v1",
        "https://[64:ff9b::127.0.0.1]/v1",
        "https://[::ffff:10.0.0.1]/v1",
    ):
        with pytest.raises(ValueError):
            main.validate_openai_base_url(blocked)


def test_round2_save_user_keys_rolls_back_and_surfaces_503(tmp_path, monkeypatch):
    import json
    from fastapi.testclient import TestClient
    import main

    monkeypatch.setattr(main, "STORIES_DIR", str(tmp_path / "stories"))
    monkeypatch.setattr(main, "db_conn_str", "")
    monkeypatch.setattr(main, "postgres_active", False)
    monkeypatch.setattr(main.time, "sleep", lambda *_: None)

    initial_file = main.get_user_keys_file("u_keys")
    main._atomic_write_json(initial_file, {"gemini_api_key": "AIzaOriginalKey1234567890"}, indent=2)

    class _BadDoc:
        def set(self, *args, **kwargs):
            raise RuntimeError("Firestore unreachable")

    class _FakeFS:
        def collection(self, *_):
            return self

        def document(self, *_):
            return _BadDoc()

    monkeypatch.setattr(main, "db_firestore", _FakeFS())
    main.app.dependency_overrides[main.require_authenticated_user] = lambda: {"uid": "u_keys", "is_super_admin": False}
    try:
        client = TestClient(main.app)
        res = client.post("/api/user/settings", json={"gemini_api_key": "AIzaReplacementKey999999"})
        assert res.status_code == 503
        assert json.loads(open(initial_file, encoding="utf-8").read())["gemini_api_key"] == "AIzaOriginalKey1234567890"
    finally:
        main.app.dependency_overrides.clear()


def test_round2_list_stories_postgres_title_and_deleted_cache_drop(tmp_path, monkeypatch):
    import os
    import psycopg2
    from fastapi.testclient import TestClient
    import main

    monkeypatch.setattr(main, "STORIES_DIR", str(tmp_path / "stories"))
    monkeypatch.setattr(main, "db_conn_str", "postgresql://fake")
    monkeypatch.setattr(main, "postgres_active", True)
    monkeypatch.setattr(main, "db_firestore", None)

    d1 = main.get_story_dir("s_live", uid="u_pg")
    main._atomic_write_text(os.path.join(d1, "story.md"), "Live story")
    main._atomic_write_json(os.path.join(d1, main.SYNC_META_FILE), {"storage": "postgres", "pending_upload": False})

    d2 = main.get_story_dir("s_deleted_remotely", uid="u_pg")
    main._atomic_write_text(os.path.join(d2, "story.md"), "Stale deleted story")
    main._atomic_write_json(os.path.join(d2, main.SYNC_META_FILE), {"storage": "postgres", "pending_upload": False})

    class _FakeCur:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, *args, **kwargs):
            pass

        def fetchall(self):
            return [("s_live", "My Postgres Title", 1234.5, 42)]

    class _FakeConn:
        def cursor(self):
            return _FakeCur()

        def close(self):
            pass

    monkeypatch.setattr(psycopg2, "connect", lambda *a, **kw: _FakeConn())
    main.app.dependency_overrides[main.get_current_user_id] = lambda: "u_pg"
    try:
        client = TestClient(main.app)
        res = client.get("/stories")
        assert res.status_code == 200
        stories = res.json()["stories"]
        assert [s["id"] for s in stories] == ["s_live"]
        assert stories[0]["name"] == "My Postgres Title"
    finally:
        main.app.dependency_overrides.clear()


def test_round2_jwt_urlsafe_b64decode_respects_allow_unverified(monkeypatch):
    import base64
    import json
    import main

    # Subject carefully chosen so its base64url encoding contains '-' and '_' characters.
    payload_bytes = json.dumps({"sub": "user?>?>_id_123"}).encode("utf-8")
    b64url = base64.urlsafe_b64encode(payload_bytes).decode("ascii").rstrip("=")
    assert "-" in b64url or "_" in b64url
    token = f"Bearer header.{b64url}.sig"

    monkeypatch.setattr(main, "firebase_initialized", False)
    monkeypatch.setattr(main, "IS_PUBLIC_DEPLOYMENT", False)
    monkeypatch.setattr(main, "ALLOW_UNVERIFIED_JWT", True)
    assert main.get_current_user_id(request=None, authorization=token) == "user?>?>_id_123"

    monkeypatch.setattr(main, "ALLOW_UNVERIFIED_JWT", False)
    assert main.get_current_user_id(request=None, authorization=token) == "default_user"


def test_round2_heartbeat_stream_closes_source_on_stop():
    from runtime_support import heartbeat_stream

    closed = []

    class _ClosingStream:
        def __iter__(self):
            yield "item-1"
            yield "item-2"

        def close(self):
            closed.append(True)

    it = heartbeat_stream(_ClosingStream(), "__hb__", interval=0.05, close_on_stop=True)
    assert next(it) == "item-1"
    it.close()
    assert closed == [True]


# ===== ROUND 3 BUGFIX REGRESSIONS =====


def test_round3_list_stories_does_not_resurrect_deleted_postgres_from_firestore(tmp_path, monkeypatch):
    import os
    import psycopg2
    from fastapi.testclient import TestClient
    import main

    monkeypatch.setattr(main, "STORIES_DIR", str(tmp_path / "stories"))
    monkeypatch.setattr(main, "db_conn_str", "postgresql://fake")
    monkeypatch.setattr(main, "postgres_active", True)

    d_del = main.get_story_dir("s_gone", uid="u_pgfs")
    main._atomic_write_text(os.path.join(d_del, "story.md"), "Cached deleted story")
    main._atomic_write_json(os.path.join(d_del, main.SYNC_META_FILE), {"storage": "postgres", "pending_upload": False})

    class _FakeCur:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def execute(self, *args, **kwargs): pass
        def fetchall(self): return []

    class _FakeConn:
        def cursor(self): return _FakeCur()
        def close(self): pass

    monkeypatch.setattr(psycopg2, "connect", lambda *a, **kw: _FakeConn())
    monkeypatch.setattr(main, "db_firestore", object())
    monkeypatch.setattr(main, "list_user_stories_firestore", lambda uid: [{"id": "s_gone", "title": "Zombie Firestore Story", "size": 20, "updated_at": 100.0}])
    main.app.dependency_overrides[main.get_current_user_id] = lambda: "u_pgfs"
    try:
        res = TestClient(main.app).get("/stories")
        assert res.status_code == 200
        assert res.json()["stories"] == []
    finally:
        main.app.dependency_overrides.clear()


def test_round3_restore_story_directory_purges_deleted_postgres_and_firestore_stale(tmp_path, monkeypatch):
    import os
    import main

    monkeypatch.setattr(main, "STORIES_DIR", str(tmp_path / "stories"))
    monkeypatch.setattr(main, "db_conn_str", "postgresql://fake")
    monkeypatch.setattr(main, "postgres_active", True)
    monkeypatch.setattr(main, "db_firestore", None)

    d_pg = main.get_story_dir("deleted_pg", uid="u_sync")
    main._atomic_write_text(os.path.join(d_pg, "story.md"), "Stale story")
    main._atomic_write_json(os.path.join(d_pg, main.SYNC_META_FILE), {"storage": "postgres", "pending_upload": False})
    monkeypatch.setattr(main, "_read_postgres_story", lambda *a, **kw: ({}, 0.0, None))
    main._restore_story_directory("u_sync", "deleted_pg")
    assert not os.path.exists(os.path.join(d_pg, "story.md"))

    # Firestore-only snapshot also deletes stale local files missing remotely
    d_fs = main.get_story_dir("fs_story", uid="u_sync")
    main._atomic_write_text(os.path.join(d_fs, "story.md"), "Old")
    main._atomic_write_text(os.path.join(d_fs, "factions.md"), "Removed remotely")
    main._atomic_write_json(os.path.join(d_fs, main.SYNC_META_FILE), {"storage": "firestore", "remote_updated_at": 1.0})
    main._restore_story_snapshot("u_sync", "fs_story", {"story.md": "New"}, 2.0, "firestore")
    assert not os.path.exists(os.path.join(d_fs, "factions.md"))
    assert open(os.path.join(d_fs, "story.md"), encoding="utf-8").read() == "New"

    # Case-mismatch safety on Windows NTFS
    d_case = main.get_story_dir("case_story", uid="u_sync")
    main._atomic_write_text(os.path.join(d_case, "Characters.md"), "Old")
    main._restore_story_snapshot("u_sync", "case_story", {"characters.md": "Updated"}, 5.0, "postgres")
    if os.name == "nt":
        assert os.path.exists(os.path.join(d_case, "Characters.md"))
        assert open(os.path.join(d_case, "Characters.md"), encoding="utf-8").read() == "Updated"


def test_round3_save_user_keys_strict_cloud_and_postgres_before_firestore(tmp_path, monkeypatch):
    import json
    import pytest
    import main

    monkeypatch.setattr(main, "STORIES_DIR", str(tmp_path / "stories"))
    monkeypatch.setattr(main, "db_conn_str", "postgresql://fake")
    monkeypatch.setattr(main, "postgres_active", True)
    monkeypatch.setattr(main.time, "sleep", lambda *_: None)

    fs_writes = []

    class _FakeDoc:
        exists = False
        def get(self): return self
        def to_dict(self): return {}
        def set(self, data, merge=True): fs_writes.append(data)

    class _FakeFS:
        def collection(self, *_): return self
        def document(self, *_): return _FakeDoc()

    monkeypatch.setattr(main, "db_firestore", _FakeFS())
    monkeypatch.setattr(main, "_pg_connect", lambda: (_ for _ in ()).throw(RuntimeError("PG down")))

    # Fail closed on strict cloud read inside save_user_keys so blank secrets cannot wipe PG
    with pytest.raises(RuntimeError, match="Postgres"):
        main.save_user_keys("u_strict", {"story_model": "openai::m1"})
    assert fs_writes == []

    # Succeed on read, fail on PG write -> must NOT write Firestore and must roll back local file
    key_file = main.get_user_keys_file("u_strict")
    main._atomic_write_json(key_file, {"gemini_api_key": "AIzaOld1234567890"}, indent=2)
    monkeypatch.setattr(main, "load_user_keys", lambda uid, strict_cloud=False: {"gemini_api_key": "AIzaOld1234567890", "story_model": ""})
    with pytest.raises(RuntimeError, match="Could not save user settings to Postgres"):
        main.save_user_keys("u_strict", {"gemini_api_key": "AIzaNew9999999999"})
    assert fs_writes == []
    assert json.loads(open(key_file, encoding="utf-8").read())["gemini_api_key"] == "AIzaOld1234567890"


def test_round3_super_admin_requires_email_verified_when_firebase_active(monkeypatch):
    import main

    class _FakeAuth:
        def __init__(self, verified):
            self.verified = verified
        def verify_id_token(self, _tok):
            return {"uid": "admin-1", "email": main.SUPER_ADMIN_EMAIL, "email_verified": self.verified}

    monkeypatch.setattr(main, "firebase_initialized", True)
    monkeypatch.setattr(main, "ALLOW_UNVERIFIED_JWT", False)
    monkeypatch.setattr(main, "auth", _FakeAuth(False))
    unverified = main.get_current_user_info(authorization="Bearer tok")
    assert unverified["is_super_admin"] is False
    assert unverified["is_guest"] is False

    monkeypatch.setattr(main, "auth", _FakeAuth(True))
    verified = main.get_current_user_info(authorization="Bearer tok")
    assert verified["is_super_admin"] is True


def test_round3_turn_checkpoints_zero_byte_json_files(tmp_path):
    import main
    from turn_checkpoints import TurnCheckpoints

    (tmp_path / "story.md").write_text("", encoding="utf-8")
    (tmp_path / "chat_log.json").write_bytes(b"")
    (tmp_path / "_turn_undo.json").write_bytes(b"")
    cp = TurnCheckpoints(tmp_path, main._atomic_write_text)
    assert cp.history() == []
    cp.begin()


def test_round3_undo_ends_idle_not_interrupted_and_track_preserves_stopping(tmp_path, monkeypatch):
    import json
    import os
    from fastapi.testclient import TestClient
    import main
    from runtime_support import TurnProgress
    from turn_checkpoints import TurnCheckpoints

    monkeypatch.setattr(main, "STORIES_DIR", str(tmp_path / "stories"))
    monkeypatch.setattr(main, "db_conn_str", "")
    monkeypatch.setattr(main, "postgres_active", False)
    monkeypatch.setattr(main, "db_firestore", None)

    sdir = main.get_story_dir("s_undo_state", uid="u_st")
    cp = TurnCheckpoints(sdir, main._atomic_write_text)
    main._atomic_write_text(os.path.join(sdir, "story.md"), "Intro.")
    main._atomic_write_text(os.path.join(sdir, "chat_log.json"), "[]")
    cp.begin()
    entries = [{"role": "user", "text": "Go"}, {"role": "ai", "text": "Went."}]
    cp.commit("Intro.", "Intro.\nWent.", entries)

    main.app.dependency_overrides[main.require_authenticated_user] = lambda: {"uid": "u_st", "is_super_admin": False}
    main.app.dependency_overrides[main.get_current_user_id] = lambda: "u_st"
    try:
        client = TestClient(main.app)
        res = client.post("/story/s_undo_state/undo")
        assert res.status_code == 200
        status = client.get("/story/s_undo_state/generation-status").json()
        assert status["active"] is False
        assert status["state"] != "interrupted"
    finally:
        main.app.dependency_overrides.clear()

    tp = TurnProgress()
    tp.start(("u", "s"), "tok-1")
    def src():
        tp.update(("u", "s"), "tok-1", state="stopping")
        yield 'data: {"type": "chunk", "text": "trailing"}\n\n'
        assert tp.status(("u", "s"), "tok-1")["state"] == "stopping"
    list(tp.track(("u", "s"), "tok-1", src()))


def test_round3_run_user_task_completion_preserves_last_error(monkeypatch):
    import pytest
    import main
    from types import SimpleNamespace

    class _FailComp:
        @staticmethod
        def create(**kwargs):
            raise RuntimeError("Error code: 503 - upstream overloaded")

    monkeypatch.setattr(main, "load_user_keys", lambda uid: {"openai_api_key": "sk-x", "openai_base_url": "https://example.com/v1"})
    monkeypatch.setattr(main, "_user_openai_models", lambda keys: ["m1"])
    monkeypatch.setattr(main, "get_effective_ai_clients", lambda info: {
        "is_super_admin": False,
        "openai_client": SimpleNamespace(chat=SimpleNamespace(completions=_FailComp())),
    })
    with pytest.raises(RuntimeError, match="503"):
        main.run_user_task_completion("sys", "usr", user_info={"uid": "u_err", "is_super_admin": False}, label="BA/Test")


def test_round3_refine_with_rules_stream_ignores_thought_only_nonstream_fallback(monkeypatch):
    import main

    monkeypatch.setattr(main, "get_effective_ai_clients", lambda info: {"is_super_admin": False})
    monkeypatch.setattr(main, "load_user_keys", lambda uid: {})
    monkeypatch.setattr(main, "run_user_task_completion", lambda **kw: ("<thought>only thinking</thought>", "Mock"))
    pieces = list(main.refine_with_rules_stream("Original prose stays.", "Rule 1", "", user_info={"uid": "u_re", "is_super_admin": False}))
    assert "".join(pieces) == "Original prose stays."


def test_round3_generate_with_fallback_skips_empty_provider_output(monkeypatch):
    import main
    from types import SimpleNamespace

    class _EmptyGroq:
        class chat:
            class completions:
                @staticmethod
                def create(**kwargs):
                    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="   "))])

    class _GoodOR:
        class chat:
            class completions:
                @staticmethod
                def create(**kwargs):
                    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Good fallback"))])

    monkeypatch.setattr(main, "nvidia_client", None)
    monkeypatch.setattr(main, "nokey_client", None)
    monkeypatch.setattr(main, "groq_client", _EmptyGroq())
    monkeypatch.setattr(main, "GROQ_MODELS", ["g1"])
    monkeypatch.setattr(main, "openrouter_client", _GoodOR())
    monkeypatch.setattr(main, "OPENROUTER_FREE_MODELS", ["or1"])
    text, used = main.generate_with_fallback("prompt")
    assert text == "Good fallback"
    assert used == "OpenRouter/or1"


def test_round3_update_inventory_raw_decode_preserves_qty_and_verify_non_dict_array(tmp_path, monkeypatch):
    import os
    import main

    monkeypatch.setattr(main, "STORIES_DIR", str(tmp_path / "stories"))
    monkeypatch.setattr(main, "db_conn_str", "")
    monkeypatch.setattr(main, "postgres_active", False)
    monkeypatch.setattr(main, "db_firestore", None)

    sdir = main.get_story_dir("s_inv3", uid="default_user")
    main._atomic_write_text(os.path.join(sdir, "items.md"), "## Items\n- Arrows [qty: 12] [ACTIVE]: Quiver. (Last: Back)\n")
    raw = 'Sure! [{"item_name":"Arrows","change_type":"QUANTITY","new_qty_label":null,"new_location":"Camp","reason":"used {1}"}] Thanks!'
    monkeypatch.setattr(main, "_call_with_full_fallback", lambda *a, **kw: (raw, "MockInv"))
    assert main.update_inventory("s_inv3", "Shot arrows at camp.", user_id="default_user") is True
    txt = open(os.path.join(sdir, "items.md"), encoding="utf-8").read()
    assert "[qty: 12]" in txt
    assert "(Last: Camp)" in txt

    # Invalid JSON returns False so background_analysis records an error instead of 'ok'
    monkeypatch.setattr(main, "_call_with_full_fallback", lambda *a, **kw: ("not json at all", "MockInv"))
    assert main.update_inventory("s_inv3", "Bad output.", user_id="default_user") is False

    # verify_reference_files must not misclassify '[1]' inside a markdown rewrite as JSON patches
    main._atomic_write_text(os.path.join(sdir, "story.md"), "The gate [1] stayed shut.")
    orig = "## Locations\n- Gate [1]: Heavy iron gate bolted shut from inside the courtyard wall."
    main._atomic_write_text(os.path.join(sdir, "locations.md"), orig)
    calls = []
    def fake_verify(*a, **kw):
        calls.append(1)
        return ("## Locations\n- Gate [1]: Heavy iron gate bolted shut from inside the courtyard wall and guarded.", "MockVer")
    monkeypatch.setattr(main, "clients", [object()])
    monkeypatch.setattr(main, "_call_with_full_fallback", fake_verify)
    assert main.verify_reference_files("s_inv3", user_id="default_user") is True
    # Only 1 call per file (no spurious RETRY_AS_REWRITE from '[1]')
    loc_calls = len(calls)
    assert loc_calls == 2  # items.md + locations.md (1 call each, no retry!)


def test_round3_compact_character_group_headings_and_prompt_echo():
    import main

    src = "\n".join([
        "## Characters",
        "### Main Cast",
        "- Alice: Tall with green eyes.",
        "- Bob: Keeps the cellar locked.",
        "- Physical description only for genuinely new characters: hair, eyes, skin tone.",
        "- Eve ( Update ): Wears a scarf.",
    ])
    out = main.compact_character_content(src)
    assert "- Alice: Tall with green eyes" in out
    assert "- Bob: Keeps the cellar locked" in out
    assert "Main Cast" not in out
    assert "Eve ( Update )" not in out


def test_round3_case_insensitive_rules_and_style_context_loader(tmp_path):
    import main

    (tmp_path / "Rules.md").write_text("Never fly.", encoding="utf-8")
    (tmp_path / "Style.md").write_text("Crisp sentences.", encoding="utf-8")
    (tmp_path / "Characters.md").write_text("## Characters\n- Lin: Short dark hair.", encoding="utf-8")
    parts, rules_txt, style_txt = main._read_story_context_parts(str(tmp_path), compact_characters=True)
    assert rules_txt == "Never fly."
    assert style_txt == "Crisp sentences."
    assert any("STYLE GUIDE" in p and "Crisp sentences." in p for p in parts)
    assert any("CHARACTERS" in p and "Lin: Short dark hair" in p for p in parts)
    assert not any("Never fly." in p for p in parts)


def test_round3_stream_with_fallback_no_zero_keys_error_and_skip_models(monkeypatch):
    import pytest
    import main
    from types import SimpleNamespace

    class _FailComp:
        @staticmethod
        def create(**kwargs):
            raise RuntimeError("Error code: 503 - NVIDIA overloaded")

    monkeypatch.setattr(main, "load_user_keys", lambda uid: {"nvidia_api_key": "nvapi-x"})
    monkeypatch.setattr(main, "get_effective_ai_clients", lambda info: {
        "is_super_admin": False,
        "nvidia_client": SimpleNamespace(chat=SimpleNamespace(completions=_FailComp())),
    })
    monkeypatch.setattr(main, "_resolve_provider_models", lambda *a, **kw: ["m-bad"])
    with pytest.raises(Exception) as exc_info:
        main.stream_with_fallback("sys", "usr", user_info={"uid": "u_nv", "is_super_admin": False})
    msg = str(exc_info.value)
    assert "0 key(s)" not in msg
    assert "503" in msg


def test_round3_ssrf_blocks_ipv4_compat_teredo_6to4_and_bad_port():
    import pytest
    import main

    for blocked in (
        "https://[::127.0.0.1]/v1",
        "https://[2001::1]/v1",
        "https://[2002:7f00:0001::]/v1",
        "https://api.openai.com:99999/v1",
    ):
        with pytest.raises(ValueError):
            main.validate_openai_base_url(blocked)




def test_round4_pg_connect_pool_reuse_stale_discard_and_monkeypatch_bypass(monkeypatch):
    import time
    import psycopg2
    import main

    # 1. Monkeypatching psycopg2.connect must bypass the pool entirely.
    direct_calls = []

    def fake_direct(dsn, **kwargs):
        direct_calls.append((dsn, kwargs))
        return object()

    monkeypatch.setattr(main, "db_conn_str", "postgresql://example/db")
    monkeypatch.setattr(psycopg2, "connect", fake_direct)
    monkeypatch.setattr(main, "_pg_pool", None)
    main._pg_connect()
    assert len(direct_calls) == 1
    assert main._pg_pool is None

    # 2. When psycopg2.connect matches _PG_INITIAL_CONNECT, pool is used:
    #    rollback uncommitted tx, health-check idle >60s, discard broken conn.
    class _FakeCursor:
        def execute(self, sql):
            self.sql = sql
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    class _FakeRawConn:
        def __init__(self, fail_ping=False):
            self.closed = 0
            self.status = 2  # TRANSACTION_STATUS_INTRANS
            self.rollbacks = 0
            self.fail_ping = fail_ping
        def rollback(self):
            self.rollbacks += 1
            self.status = 1
        def cursor(self):
            if self.fail_ping:
                raise RuntimeError("socket dead")
            return _FakeCursor()

    class _FakePool:
        def __init__(self, conns):
            self.conns = list(conns)
            self.returned = []
        def getconn(self):
            return self.conns.pop(0)
        def putconn(self, conn, close=False):
            self.returned.append((conn, close))

    good = _FakeRawConn()
    bad = _FakeRawConn(fail_ping=True)
    replacement = _FakeRawConn()
    pool = _FakePool([good, bad, replacement])
    monkeypatch.setattr(main, "_PG_INITIAL_CONNECT", psycopg2.connect)
    monkeypatch.setattr(main, "_pg_pool", pool)
    monkeypatch.setattr(main, "_pg_pool_dsn", "postgresql://example/db")
    monkeypatch.setattr(main, "_pg_conn_last_used", {})

    wrapped = main._pg_connect()
    wrapped.close()
    assert good.rollbacks == 1
    assert pool.returned[-1] == (good, False)

    # Simulate stale idle conn (>60s) failing SELECT 1 -> discarded and replaced
    main._pg_conn_last_used[id(bad)] = time.monotonic() - 120.0
    wrapped2 = main._pg_connect()
    assert pool.returned[-1] == (bad, True)
    assert wrapped2._conn is replacement
    wrapped2.close()


def test_round4_verify_reference_files_parallel_workers(tmp_path, monkeypatch):
    from pathlib import Path
    import threading
    import main

    monkeypatch.setattr(main, "STORIES_DIR", str(tmp_path))
    monkeypatch.setattr(main, "clients", [object()])
    monkeypatch.setattr(main, "_retry_transient", lambda fn, **kw: fn())
    monkeypatch.setenv("VERIFY_MAX_WORKERS", "2")
    story_dir = Path(main.get_story_dir("s_par", uid="default_user"))
    (story_dir / "story.md").write_text("Hero walked into the tower.", encoding="utf-8")
    for fn in ("characters.md", "locations.md", "items.md"):
        (story_dir / fn).write_text(f"## {fn[:-3].title()}\n- Entry: steady.", encoding="utf-8")

    barrier = threading.Barrier(2, timeout=5)
    hits = []
    lock = threading.Lock()

    def fake_verify(*args, **kwargs):
        with lock:
            hits.append(1)
            n = len(hits)
        if n <= 2:
            barrier.wait()  # proves at least 2 files run concurrently
        return ("OK", "MockVer")

    monkeypatch.setattr(main, "_call_with_full_fallback", fake_verify)
    assert main.verify_reference_files("s_par", user_id="default_user") is True
    assert len(hits) == 3

    def fake_fail(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(main, "_call_with_full_fallback", fake_fail)
    assert main.verify_reference_files("s_par", user_id="default_user") is False


def test_round4_windows_reserved_multi_ext_and_firestore_suffix(tmp_path, monkeypatch):
    from pathlib import Path
    import main
    import turn_checkpoints

    assert main._is_synced_story_file("CON.foo.md") is False
    assert turn_checkpoints.safe_name("CON.foo.md") is False

    monkeypatch.setattr(main, "STORIES_DIR", str(tmp_path))
    story_dir = Path(main.get_story_dir("s1", uid="u1"))
    (story_dir / "foo.md.json").write_text("{}", encoding="utf-8")
    (story_dir / "notes.md").write_text("hello", encoding="utf-8")
    captured = {}

    class _FakeSnap:
        exists = False
        def to_dict(self):
            return {}

    class _FakeDB:
        def collection(self, _):
            return self
        def document(self, _):
            return self
        def get(self):
            return _FakeSnap()
        def set(self, payload, merge=False):
            captured.update(payload)

    monkeypatch.setattr(main, "db_conn_str", "")
    monkeypatch.setattr(main, "db_firestore", _FakeDB())
    monkeypatch.setattr(main, "_is_synced_story_file", lambda name: True)
    main.sync_story_directory_to_firestore("u1", "s1")
    files = captured.get("files", {})
    assert "foo.md_json" in files
    assert "foo_md_json" not in files
    assert "notes_md" in files


def test_round4_live_stream_journal_finish_and_append_oserror(monkeypatch):
    import threading
    import time
    from live_stream import LiveStreams, StreamJournal

    j = StreamJournal("run-1", 0)
    j.finish()
    first_ts = j.finished_at
    assert first_ts is not None
    time.sleep(0.02)
    j.finish()
    assert j.finished_at == first_ts
    j.file.close()

    # Verify OSError during error-append inside LiveStreams.start doesn't escape
    ls = LiveStreams()
    done = threading.Event()

    def failing_append(self, event):
        raise OSError("disk full")

    monkeypatch.setattr(StreamJournal, "append", failing_append)

    class _ExplodingSource:
        def __iter__(self):
            raise RuntimeError("worker crash")
            yield  # pragma: no cover
        def close(self):
            done.set()

    journal = ls.start(("u1", "s1"), "run-err", 0, _ExplodingSource())
    assert done.wait(timeout=5)
    for _ in range(50):
        if journal.finished_at is not None:
            break
        time.sleep(0.01)
    assert journal.failed is True
    assert journal.finished_at is not None
    journal.file.close()


def test_round4_create_story_sanitized_and_list_files_case_insensitive(tmp_path, monkeypatch):
    import asyncio
    from pathlib import Path
    import main

    monkeypatch.setattr(main, "STORIES_DIR", str(tmp_path))
    monkeypatch.setattr(main, "db_conn_str", "")
    monkeypatch.setattr(main, "db_firestore", None)
    monkeypatch.setattr(main, "restore_story_directory_from_firestore", lambda *a, **kw: None)
    monkeypatch.setattr(main, "save_story_to_firestore", lambda *a, **kw: True)

    res = asyncio.run(main.create_story(
        main.CreateStoryInput(name="<b>Dragon</b> Tale"),
        user_info={"uid": "u_r4", "is_super_admin": False},
    ))
    assert res["name"] == "Dragon Tale"

    story_dir = Path(main.get_story_dir(res["id"], uid="u_r4"))
    (story_dir / "NOTES.MD").write_text("hi", encoding="utf-8")
    listed = main.list_story_files(res["id"], user_id="u_r4")
    names = [f["name"] for f in listed["files"]]
    assert "NOTES.MD" in names


def test_round4_google_live_models_continues_on_transient_error(monkeypatch):
    import io
    import json
    import main

    calls = []

    class _FakeResp:
        def __init__(self, payload):
            self._buf = io.BytesIO(json.dumps(payload).encode("utf-8"))
        def read(self):
            return self._buf.read()
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=8):
        calls.append(req.full_url)
        if "key=AIzaFirstBad" in req.full_url:
            raise TimeoutError("timed out")
        return _FakeResp({"models": [{"name": "models/gemini-2.5-flash", "supportedGenerationMethods": ["generateContent"]}]})

    monkeypatch.setattr(main.urllib.request, "urlopen", fake_urlopen)
    res = main.fetch_google_live_models("AIzaFirstBad\nAIzaSecondGood")
    assert res is not None
    assert res[0] == "google"
    assert [m["id"] for m in res[1]] == ["gemini-2.5-flash"]
    assert len(calls) == 2


def test_round4_providers_models_handles_invalid_openai_url_without_500(monkeypatch):
    import main

    monkeypatch.setattr(main, "load_user_keys", lambda uid: {
        "openai_api_key": "sk-test-key",
        "openai_base_url": "http://127.0.0.1:9999/v1",
        "gemini_api_key": "AIzaGoodKey1234567890",
    })
    monkeypatch.setattr(
        main,
        "fetch_google_live_models",
        lambda key: ("google", [{"id": "gemini-2.5-flash", "created": 1000}]),
    )
    out = main.get_providers_and_models({"uid": "u_bad_oa"})
    assert "openai" in out["errors"]
    assert out["providers"]["google"]["models"] == ["gemini-2.5-flash"]


def test_round4_list_user_stories_firestore_title_spacing(monkeypatch):
    import main

    class _FakeDoc:
        id = "my-cool-story"
        def to_dict(self):
            return {"files": {"story_md": "once"}, "updated_at": 42}

    class _FakeDB:
        def collection(self, _):
            return self
        def document(self, _):
            return self
        def stream(self):
            return [_FakeDoc()]

    monkeypatch.setattr(main, "db_firestore", _FakeDB())
    stories = main.list_user_stories_firestore("u_fs")
    assert stories == [{"id": "my-cool-story", "title": "My Cool Story", "updated_at": 42, "size": 4}]
