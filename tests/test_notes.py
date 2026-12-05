from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from obsidian_vault_mcp.notes import (
    NoteError,
    Timestamp,
    atomic_write,
    build_note,
    format_tables,
    render,
    resolve_within,
    slugify,
    split_frontmatter,
    unique_path,
    utcnow,
)
from obsidian_vault_mcp.ulid import ulid
from obsidian_vault_mcp.webhook import WebhookError, parse_push, verify

# ---- path containment: the security boundary ---------------------------

@pytest.mark.parametrize(
    "evil",
    [
        "../../.obsidian/plugins/x.md",
        "/etc/passwd",
        "sub/../../outside.md",
        "a\x00b.md",
        "..",
    ],
)
def test_resolve_within_rejects_escapes(tmp_path: Path, evil: str) -> None:
    root = tmp_path / "ai-inbox"
    root.mkdir()
    with pytest.raises(NoteError):
        resolve_within(root, evil)


def test_resolve_within_rejects_symlink_escape(tmp_path: Path) -> None:
    root = tmp_path / "ai-inbox"
    root.mkdir()
    (tmp_path / "elsewhere").mkdir()
    (root / "link").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(NoteError):
        resolve_within(root, "link/note.md")


def test_resolve_within_allows_normal(tmp_path: Path) -> None:
    root = tmp_path / "ai-inbox"
    root.mkdir()
    assert resolve_within(root, "note.md") == (root / "note.md").resolve()


# ---- frontmatter -------------------------------------------------------

def test_build_note_roundtrip() -> None:
    text = build_note(
        note_id="01J",
        title="Traefik VLAN routing",
        body="Body text.",
        created="2026-09-01T00:00:00Z",
        tags=["#homelab", "networking"],
        source="chat",
    )
    meta, body = split_frontmatter(text)
    assert meta["id"] == "01J"
    assert meta["status"] == "active"
    assert meta["tags"] == ["homelab", "networking"]
    assert body.strip() == "Body text."


def test_build_note_rejects_reserved_and_bad_values() -> None:
    common = {"note_id": "x", "title": "T", "body": "B", "created": "c",
              "reserved": frozenset({"id"})}
    with pytest.raises(NoteError):
        build_note(**common, extra={"id": "spoofed"})
    with pytest.raises(NoteError):
        build_note(**common, extra={"nested": {"a": 1}})
    with pytest.raises(NoteError):
        build_note(**common, extra={"bad key!": 1})


def test_build_note_requires_content() -> None:
    with pytest.raises(NoteError):
        build_note(note_id="x", title="  ", body="B", created="c")
    with pytest.raises(NoteError):
        build_note(note_id="x", title="T", body="   ", created="c")


def test_yaml_injection_via_title_is_escaped() -> None:
    text = build_note(
        note_id="x",
        title='evil: "yes"\nstatus: superseded',
        body="B",
        created="c",
    )
    meta, _ = split_frontmatter(text)
    assert meta["status"] == "active"
    assert "evil" not in meta


def test_render_preserves_frontmatter() -> None:
    meta, body = split_frontmatter(render({"id": "x", "status": "active"}, "Hello"))
    assert meta == {"id": "x", "status": "active"}
    assert body.strip() == "Hello"


# ---- vault conventions: match what Obsidian and its Linter write --------

def test_utcnow_uses_the_linter_timestamp_format() -> None:
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}Z", utcnow())


def test_new_note_timestamps_are_written_unquoted() -> None:
    text = build_note(note_id="x", title="T", body="B", created=utcnow())
    line = next(ln for ln in text.splitlines() if ln.startswith("created:"))
    assert re.fullmatch(r"created: \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}Z", line)


def test_existing_frontmatter_roundtrips_byte_for_byte() -> None:
    original = (
        "---\n"
        "aliases: []\n"
        "tags:\n"
        "  - fireplace\n"
        "  - rf\n"
        "title: RF Bridge\n"
        "updated: 2026-12-05 18:29:27Z\n"
        "created: 2025-01-03 02:01:43Z\n"
        "published: 2026-06-17\n"
        "summary:\n"
        "description: " + ("a long line that PyYAML would otherwise fold " * 4).strip() + "\n"
        "---\n"
        "\n"
        "Body.\n"
    )
    meta, body = split_frontmatter(original)
    assert render(meta, body) == original


def test_updated_timestamp_replaces_cleanly() -> None:
    meta, body = split_frontmatter(
        "---\ntitle: T\nupdated: 2025-07-26 01:58:02Z\ncreated: 2024-10-02 22:56:35Z\n---\n\nB\n"
    )
    meta["updated"] = Timestamp("2026-12-05 19:19:53Z")
    assert render(meta, body) == (
        "---\ntitle: T\nupdated: 2026-12-05 19:19:53Z\ncreated: 2024-10-02 22:56:35Z\n---\n\nB\n"
    )


def test_tables_are_padded_like_obsidian() -> None:
    body = (
        "Intro\n"
        "\n"
        "| Part | Price |\n"
        "|:---|---:|\n"
        "| Chassis | \\$845.29 |\n"
        "| PM​1633 | x |\n"
    )
    assert format_tables(body) == (
        "Intro\n"
        "\n"
        "| Part    | Price    |\n"
        "| :------ | -------: |\n"
        "| Chassis | \\$845.29 |\n"
        "| PM​1633 | x        |\n"
    )


def test_table_padding_is_idempotent_and_skips_code_and_ragged_tables() -> None:
    padded = "| A   | B   |\n| --- | --- |\n| 1   | 2   |"
    assert format_tables(padded) == padded
    fenced = "```\n| a | b |\n|---|---|\n```"
    assert format_tables(fenced) == fenced
    ragged = "| a | b |\n|---|---|\n| 1 |"
    assert format_tables(ragged) == ragged


def test_written_notes_use_lf_line_endings(tmp_path: Path) -> None:
    text = build_note(note_id="x", title="T", body="line one\r\nline two\r\n", created="c")
    dest = tmp_path / "n.md"
    atomic_write(dest, text, tmp_path / ".ai-tmp")
    assert b"\r" not in dest.read_bytes()


# ---- filenames ---------------------------------------------------------

def test_slugify() -> None:
    assert slugify("Traefik: VLAN 35 routing!") == "traefik-vlan-35-routing"
    assert slugify("///") == "note"


def test_unique_path_avoids_clobber(tmp_path: Path) -> None:
    first = unique_path(tmp_path, "note", "01ABCDEFGH")
    first.write_text("x")
    second = unique_path(tmp_path, "note", "01ABCDEFGH")
    assert first != second


# ---- atomic write ------------------------------------------------------

def test_atomic_write_leaves_no_temp(tmp_path: Path) -> None:
    tmp_root = tmp_path / ".ai-tmp"
    dest = tmp_path / "ai-inbox" / "n.md"
    atomic_write(dest, "hello\n", tmp_root)
    assert dest.read_text() == "hello\n"
    assert list(tmp_root.iterdir()) == []


# ---- ulid --------------------------------------------------------------

def test_ulid_is_sortable_and_unique() -> None:
    a = ulid(now_ms=1_000_000_000_000)
    b = ulid(now_ms=1_000_000_000_001)
    assert len(a) == 26 and a < b
    assert len({ulid() for _ in range(500)}) == 500


# ---- webhook -----------------------------------------------------------

def test_verify_accepts_valid_and_rejects_tampered() -> None:
    body = b'{"ref":"refs/heads/main"}'
    import hmac
    from hashlib import sha256

    sig = hmac.new(b"s3cret", body, sha256).hexdigest()
    verify("s3cret", body, {"X-Gitea-Signature": sig})
    verify("s3cret", body, {"X-Hub-Signature-256": f"sha256={sig}"})
    with pytest.raises(WebhookError):
        verify("s3cret", body + b" ", {"X-Gitea-Signature": sig})
    with pytest.raises(WebhookError):
        verify("s3cret", body, {})


def test_parse_push_filters() -> None:
    ok = json.dumps({"ref": "refs/heads/main", "after": "abc"}).encode()
    assert parse_push(ok, "main")["relevant"] is True
    other = json.dumps({"ref": "refs/heads/dev", "after": "abc"}).encode()
    assert parse_push(other, "main")["relevant"] is False
    # an all-zero after-sha is reported, not judged: the caller confirms
    # against the remote, because Test Delivery and empty repos look the same
    zeros = json.dumps({"ref": "refs/heads/main", "after": "0" * 40}).encode()
    assert parse_push(zeros, "main")["zero_after"] is True
    assert parse_push(zeros, "main")["relevant"] is True
    assert parse_push(ok, "main")["zero_after"] is False
    assert parse_push(json.dumps({"action": "opened"}).encode(), "main")["relevant"] is False
    with pytest.raises(WebhookError):
        parse_push(b"not json", "main")


# ---- backend adapter ---------------------------------------------------

def test_parse_handles_sse_and_bare_json() -> None:
    from obsidian_vault_mcp.backends import BackendError, _parse

    sse = 'event: message\ndata: {"jsonrpc":"2.0","id":1,"result":{"ok":1}}\n\n'
    assert _parse(sse) == {"ok": 1}
    assert _parse('{"jsonrpc":"2.0","id":1,"result":{"ok":2}}') == {"ok": 2}
    with pytest.raises(BackendError):
        _parse('{"jsonrpc":"2.0","id":1,"error":{"code":-32602,"message":"bad"}}')


def test_content_decodes_and_surfaces_tool_errors() -> None:
    from obsidian_vault_mcp.backends import BackendError, _content

    block = {"content": [{"type": "text", "text": '{"results":[{"path":"a.md"}]}'}]}
    assert _content(block)["results"][0]["path"] == "a.md"
    # a bare JSON array is normalized to the same shape
    assert _content({"content": [{"type": "text", "text": '[{"path":"b.md"}]'}]})["results"]
    # non-JSON text is passed through rather than crashing
    assert _content({"content": [{"type": "text", "text": "plain"}]}) == {"text": "plain"}
    with pytest.raises(BackendError):
        _content({"isError": True, "content": [{"type": "text", "text": "boom"}]})


@pytest.mark.asyncio
async def test_null_backend_refuses_cleanly() -> None:
    from obsidian_vault_mcp.backends import BackendError, NullBackend

    backend = NullBackend()
    await backend.start()
    with pytest.raises(BackendError):
        await backend.search(query="x")
    await backend.stop()


# ---- git provisioning --------------------------------------------------

def _sh(*args: str) -> None:
    import subprocess

    subprocess.run(args, check=True, capture_output=True)


def _bare(path: Path, populated: bool = False) -> Path:
    _sh("git", "init", "-q", "--bare", str(path))
    if populated:
        seed = path.parent / f"seed-{path.stem}"
        seed.mkdir()
        _sh("git", "init", "-q", "-b", "main", str(seed))
        _sh("git", "-C", str(seed), "config", "user.email", "t@t")
        _sh("git", "-C", str(seed), "config", "user.name", "t")
        (seed / "notes.md").write_text("existing")
        _sh("git", "-C", str(seed), "add", "-A")
        _sh("git", "-C", str(seed), "commit", "-qm", "seed")
        _sh("git", "-C", str(seed), "push", "-q", str(path), "main")
    return path


async def _provision(vault: Path, remote: Path, **kw: object):
    from obsidian_vault_mcp.vaultgit import VaultGit

    git = VaultGit(vault, branch="main", remote_url=str(remote), **kw)  # type: ignore[arg-type]
    await git.provision()
    return git


@pytest.mark.asyncio
async def test_provision_inits_and_pushes_empty_vault(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    remote = _bare(tmp_path / "r.git")
    git = await _provision(vault, remote)
    assert git.enabled
    assert (vault / ".git").is_dir()
    assert (vault / ".gitignore").read_text().find(".obsidian-hybrid-search.db") >= 0


@pytest.mark.asyncio
async def test_provision_commits_existing_notes(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "note.md").write_text("hello")
    git = await _provision(vault, _bare(tmp_path / "r.git"))
    assert git.enabled
    assert (vault / "note.md").read_text() == "hello"


@pytest.mark.asyncio
async def test_provision_clones_into_empty_vault(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    git = await _provision(vault, _bare(tmp_path / "r.git", populated=True))
    assert git.enabled
    assert (vault / "notes.md").read_text() == "existing"


@pytest.mark.asyncio
async def test_provision_refuses_to_merge_unrelated_histories(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "mine.md").write_text("local work")
    git = await _provision(vault, _bare(tmp_path / "r.git", populated=True))
    assert not git.enabled
    assert "Refusing to guess" in (git.disabled_reason or "")
    # the user's file is untouched and nothing was initialized
    assert (vault / "mine.md").read_text() == "local work"
    assert not (vault / ".git").exists()


@pytest.mark.asyncio
async def test_provision_reports_unreachable_remote(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    git = await _provision(vault, tmp_path / "does-not-exist.git")
    assert not git.enabled
    assert "cannot reach" in (git.disabled_reason or "")


@pytest.mark.asyncio
async def test_provision_corrects_a_stale_remote_url(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    _sh("git", "init", "-q", "-b", "main", str(vault))
    _sh("git", "-C", str(vault), "remote", "add", "origin", "https://wrong.example/x.git")
    remote = _bare(tmp_path / "r.git")
    git = await _provision(vault, remote)
    assert git.enabled
    import subprocess

    url = subprocess.run(
        ["git", "-C", str(vault), "remote", "get-url", "origin"],
        capture_output=True, text=True,
    ).stdout.strip()
    assert url == str(remote)


# ---- writable scope ----------------------------------------------------

def _vault(tmp_path: Path) -> Path:
    from obsidian_vault_mcp.notes import DENIED_COMPONENTS

    for d in ["ai-inbox", "Networking/VLANs", *DENIED_COMPONENTS]:
        (tmp_path / d).mkdir(parents=True, exist_ok=True)
    (tmp_path / "Networking/VLANs/Home VLANs.md").write_text("x")
    (tmp_path / ".obsidian/plugins").mkdir(parents=True, exist_ok=True)
    return tmp_path


def test_writable_scope_defaults_to_inbox(tmp_path: Path) -> None:
    from obsidian_vault_mcp.notes import resolve_writable

    v = _vault(tmp_path)
    assert resolve_writable(v, ["ai-inbox"], "ai-inbox/n.md")
    with pytest.raises(NoteError, match="outside the writable scope"):
        resolve_writable(v, ["ai-inbox"], "Networking/VLANs/Home VLANs.md")


def test_writable_scope_can_be_widened(tmp_path: Path) -> None:
    from obsidian_vault_mcp.notes import resolve_writable

    v = _vault(tmp_path)
    got = resolve_writable(v, ["ai-inbox", "Networking"], "Networking/VLANs/Home VLANs.md")
    assert got == (v / "Networking/VLANs/Home VLANs.md").resolve()
    assert resolve_writable(v, ["."], "Networking/VLANs/Home VLANs.md")


@pytest.mark.parametrize(
    "protected",
    [".git/config", ".obsidian/plugins/x.js", ".ai-tmp/y.md", ".trash/z.md",
     "Networking/../.obsidian/app.json"],
)
def test_protected_dirs_refused_even_with_whole_vault_scope(
    tmp_path: Path, protected: str
) -> None:
    from obsidian_vault_mcp.notes import resolve_writable

    v = _vault(tmp_path)
    with pytest.raises(NoteError, match="protected directory"):
        resolve_writable(v, ["."], protected)


@pytest.mark.parametrize("evil", ["../outside.md", "/etc/passwd", "a\x00b.md"])
def test_writable_scope_still_refuses_escapes(tmp_path: Path, evil: str) -> None:
    from obsidian_vault_mcp.notes import resolve_writable

    with pytest.raises(NoteError):
        resolve_writable(_vault(tmp_path), ["."], evil)


# ---- suggestions on a path miss ----------------------------------------

def test_suggest_paths_matches_a_wrong_folder(tmp_path: Path) -> None:
    from obsidian_vault_mcp.notes import suggest_paths

    (tmp_path / "Networking/VLAN").mkdir(parents=True)
    (tmp_path / "Networking/VLAN/Home VLANs.md").write_text("x")
    got = suggest_paths(tmp_path, ["."], "Networking/VLANs/Home VLANs.md")
    assert got == ["Networking/VLAN/Home VLANs.md"]


def test_suggest_paths_skips_protected_and_returns_empty_on_no_match(
    tmp_path: Path,
) -> None:
    from obsidian_vault_mcp.notes import suggest_paths

    (tmp_path / ".obsidian").mkdir()
    (tmp_path / ".obsidian/Thing.md").write_text("x")
    assert suggest_paths(tmp_path, ["."], "Totally/Absent/Thing.md") == []


def test_suggest_paths_reveals_invisible_unicode_differences(tmp_path: Path) -> None:
    from obsidian_vault_mcp.notes import suggest_paths

    (tmp_path / "Networking/VLANs").mkdir(parents=True)
    # non-breaking space — visually identical to the ASCII space the agent sent
    (tmp_path / "Networking/VLANs/Home\u00a0VLANs.md").write_text("x")
    got = suggest_paths(tmp_path, ["."], "Networking/VLANs/Home VLANs.md")
    assert len(got) == 1
    assert "differs only in unicode" in got[0]
    assert "u00a0" in got[0]


def test_suggest_paths_reveals_nfd_filenames(tmp_path: Path) -> None:
    from obsidian_vault_mcp.notes import suggest_paths

    (tmp_path / "Cafe\u0301.md").write_text("y")  # NFD, as macOS writes it
    got = suggest_paths(tmp_path, ["."], "Caf\u00e9.md")
    assert got and "differs only in unicode" in got[0]


def test_diagnose_path_names_a_missing_directory(tmp_path: Path) -> None:
    from obsidian_vault_mcp.notes import diagnose_path

    (tmp_path / "Open").mkdir()
    assert diagnose_path(tmp_path, tmp_path / "Open" / "nope.md") is None
    problem = diagnose_path(tmp_path, tmp_path / "Absent" / "deep" / "nope.md")
    assert problem is not None and "directory does not exist: Absent" in problem
