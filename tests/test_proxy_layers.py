"""Config en couches (`mcp_proxy/layers.py`) et dossier `state/`."""
import json
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).parent.parent
_SERVERS = _ROOT / "servers"
for p in (_ROOT, _SERVERS):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from mcp_proxy import entry
from mcp_proxy import layers as layers_mod
from mcp_proxy.contract import is_disabled
from mcp_proxy.layers import (
    blank_comments,
    blank_trailing_commas,
    format_notes,
    has_comments,
    interpolate_env,
    load_layers,
    mask_secrets,
    merge_patch,
    migrate_local,
    migration_diff,
    needs_slimming,
    read_layer,
    resolve_chain,
    slim,
    strip_comments,
)
from mcp_proxy.state import (
    default_tokens_path,
    default_tools_cache_path,
    migrate_legacy_state,
    tools_cache_beside,
)
from tests.secret_mode import assert_secret_mode


def _write(path: Path, data) -> Path:
    path.write_text(json.dumps(data))
    return path


# ---------------------------------------------------------------------------
# merge_patch : les vecteurs de l'annexe A de la RFC 7386
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "target, patch, expected",
    [
        ({"a": "b"}, {"a": "c"}, {"a": "c"}),
        ({"a": "b"}, {"b": "c"}, {"a": "b", "b": "c"}),
        ({"a": "b"}, {"a": None}, {}),
        ({"a": "b", "b": "c"}, {"a": None}, {"b": "c"}),
        ({"a": ["b"]}, {"a": "c"}, {"a": "c"}),
        ({"a": "c"}, {"a": ["b"]}, {"a": ["b"]}),
        ({"a": {"b": "c"}}, {"a": {"b": "d", "c": None}}, {"a": {"b": "d"}}),
        ({"a": [{"b": "c"}]}, {"a": [1]}, {"a": [1]}),
        (["a", "b"], ["c", "d"], ["c", "d"]),
        ({"a": "b"}, ["c"], ["c"]),
        ({"a": "foo"}, None, None),
        ({"a": "foo"}, "bar", "bar"),
        ({"e": None}, {"a": 1}, {"e": None, "a": 1}),
        ([1, 2], {"a": "b", "c": None}, {"a": "b"}),
        ({}, {"a": {"bb": {"ccc": None}}}, {"a": {"bb": {}}}),
    ],
)
def test_merge_patch_rfc7386_vectors(target, patch, expected):
    assert merge_patch(target, patch) == expected


def test_merge_patch_does_not_mutate_its_inputs():
    target = {"a": {"b": 1}}
    patch = {"a": {"c": 2}}
    merge_patch(target, patch)
    assert target == {"a": {"b": 1}}
    assert patch == {"a": {"c": 2}}


# ---------------------------------------------------------------------------
# Chaîne
# ---------------------------------------------------------------------------

def test_default_chain_reads_present_layers_in_order(tmp_path):
    _write(tmp_path / "config.defaults.json", {"port": 1, "host": "a", "mcpServers": {
        "web": {"type": "inprocess", "module": "mcp_web", "config": {"fetch": True}}}})
    _write(tmp_path / "config.site.json", {"host": "b"})
    _write(tmp_path / "config.json", {"port": 2, "mcpServers": {
        "web": {"config": {"fetch": False}}}})
    paths, local = resolve_chain(None, tmp_path)
    assert [p.name for p in paths] == ["config.defaults.json", "config.site.json", "config.json"]
    cfg = load_layers(paths, local).cfg
    assert cfg["port"] == 2 and cfg["host"] == "b"
    assert cfg["mcpServers"]["web"] == {
        "type": "inprocess", "module": "mcp_web", "config": {"fetch": False}}


def test_default_chain_skips_absent_layers_but_keeps_config_jsonc_as_local(tmp_path):
    """Sans config locale, le maillon local est config.jsonc : c'est là que
    --migrate-config écrirait et que state/ se range."""
    _write(tmp_path / "config.defaults.json", {"port": 1})
    paths, local = resolve_chain(None, tmp_path)
    assert [p.name for p in paths] == ["config.defaults.json"]
    assert local == tmp_path / "config.jsonc"


def test_default_chain_without_any_layer_is_an_error(tmp_path):
    with pytest.raises(ValueError, match="aucune config"):
        resolve_chain(None, tmp_path)


def test_explicit_chain_replaces_the_default_and_requires_every_file(tmp_path):
    """`--config autre.json` seul lit ce seul fichier, comme avant les couches :
    une config complète d'un autre nom ne se voit rien ajouter."""
    _write(tmp_path / "config.defaults.json", {"port": 1, "host": "défaut"})
    other = _write(tmp_path / "autre.json", {"port": 9})
    paths, local = resolve_chain([str(other)])
    assert paths == [other] and local == other
    assert "host" not in load_layers(paths, local).cfg
    with pytest.raises(ValueError, match="introuvable"):
        resolve_chain([str(other), str(tmp_path / "absent.json")])


def test_port_is_required_on_the_merged_result_not_per_layer(tmp_path):
    base = _write(tmp_path / "a.json", {"port": 1})
    top = _write(tmp_path / "b.json", {"host": "x"})
    assert load_layers([base, top]).cfg["port"] == 1
    with pytest.raises(ValueError, match="port"):
        load_layers([top])


def test_a_layer_must_be_a_json_object(tmp_path):
    with pytest.raises(ValueError, match="objet JSON"):
        load_layers([_write(tmp_path / "a.json", [1])])


def test_miaou_dist_resolves_against_the_layer_that_declares_it(tmp_path):
    """Un `miaou_dist` relatif se lit contre SON fichier : une couche placée
    ailleurs qui ne le redéclare pas ne déplace pas le chemin."""
    site = tmp_path / "site"
    site.mkdir()
    base = _write(site / "base.json", {"port": 1, "miaou_dist": "dist"})
    elsewhere = tmp_path / "ailleurs"
    elsewhere.mkdir()
    top = _write(elsewhere / "top.json", {"host": "x"})
    assert load_layers([base, top]).miaou_dist_base == base
    top2 = _write(elsewhere / "top2.json", {"miaou_dist": "autre"})
    assert load_layers([base, top2]).miaou_dist_base == top2


# ---------------------------------------------------------------------------
# Variables d'environnement
# ---------------------------------------------------------------------------

def test_interpolation_forms():
    env = {"SET": "v", "EMPTY": ""}
    unset: list = []
    out = interpolate_env({
        "a": "${SET}", "b": "x-${SET}-y", "c": "${EMPTY:-d}", "d": "${EMPTY-d}",
        "e": "${NOPE:-d}", "f": "$$SET", "g": "pa$word", "h": ["${SET}"], "i": 3,
    }, env, unset)
    assert out == {
        "a": "v", "b": "x-v-y", "c": "d", "d": "", "e": "d", "f": "$SET",
        "g": "pa$word", "h": ["v"], "i": 3,
    }
    assert unset == []


def test_unset_variable_becomes_empty_and_is_reported_with_its_key():
    unset: list = []
    out = interpolate_env({"mcpServers": {"web": {"config": {"k": "${MISSING}"}}}}, {}, unset)
    assert out["mcpServers"]["web"]["config"]["k"] == ""
    assert unset == [("MISSING", "mcpServers.web.config.k")]


def test_comment_keys_are_left_verbatim():
    """`_comment` cite la syntaxe sans l'employer (même périmètre que
    `strip_comments` : `_comment*`)."""
    unset: list = []
    data = {"_comment": "écrire ${VAR}", "_comment_auth": {"k": "${VAR}"}}
    assert interpolate_env(data, {}, unset) == data
    assert unset == []


def test_other_underscore_keys_are_interpolated():
    """Une variable d'environnement d'upstream peut commencer par `_`
    (`_JAVA_OPTIONS`) : seule la famille `_comment*` est exemptée."""
    unset: list = []
    out = interpolate_env(
        {"env": {"_JAVA_OPTIONS": "${X}"}, "_example": {"k": "${GONE}"}}, {"X": "-Xmx1g"}, unset
    )
    assert out["env"]["_JAVA_OPTIONS"] == "-Xmx1g"
    assert out["_example"]["k"] == ""
    assert unset == [("GONE", "_example.k")]


def test_dollar_escape_still_works_in_underscore_env_keys():
    out = interpolate_env({"env": {"_V": "$${X}"}}, {"X": "v"}, [])
    assert out["env"]["_V"] == "${X}"


def test_disabled_block_is_interpolated_but_its_missing_vars_stay_quiet():
    """`--auth` réveille un bloc `auth` neutralisé : il doit être prêt."""
    unset: list = []
    out = interpolate_env(
        {"auth": {"disabled": True, "issuer_url": "${ISS}", "x": "${GONE}"}},
        {"ISS": "http://as"}, unset,
    )
    assert out["auth"]["issuer_url"] == "http://as"
    assert unset == []


def test_interpolation_happens_after_merge(tmp_path, monkeypatch):
    """Une valeur littérale de config.json qui remplace un `${VAR}` de la
    couche du dessous n'exige rien de l'environnement."""
    monkeypatch.delenv("SITE_SECRET", raising=False)
    base = _write(tmp_path / "a.json", {"port": 1, "secret": "${SITE_SECRET}"})
    top = _write(tmp_path / "b.json", {"secret": "littéral"})
    loaded = load_layers([base, top])
    assert loaded.cfg["secret"] == "littéral"
    assert loaded.unset_vars == []


def test_mask_secrets():
    cfg = {"api_key": "k", "client_secret": "s", "password": "", "headers": {
        "Authorization": "Bearer x", "X-API-Key": "k", "X-Auth": "a", "Accept": "j"},
        "url": "u", "nested": [{"token": "t"}], "LOGS_PASS": "p", "DB_PWD": "q",
        "passthrough": "visible", "username": "u"}
    assert mask_secrets(cfg) == {"api_key": "***", "client_secret": "***", "password": "",
                                 "headers": {"Authorization": "***", "X-API-Key": "***",
                                             "X-Auth": "***", "Accept": "j"},
                                 "url": "u", "nested": [{"token": "***"}],
                                 "LOGS_PASS": "***", "DB_PWD": "***",
                                 "passthrough": "visible", "username": "u"}


def test_mask_secrets_keeps_public_oauth_settings_readable():
    """Ce qu'on vient lire dans un diagnostic OAuth ne doit pas sortir masqué."""
    cfg = {"token_endpoint": "https://as/token", "authorization_endpoint": "https://as/auth",
           "token_endpoint_auth_method": "client_secret_post", "redirect_uri": "http://cb",
           "issuer_url": "https://as"}
    assert mask_secrets(cfg) == cfg


def test_mask_secrets_masks_every_env_value_and_url_passwords():
    cfg = {"env": {"HOME_DIR": "/x", "DB": "mysql://me:pw@h/db"},
           "url": "https://me:pw@h/mcp", "other": "https://h/mcp?a=b@c"}
    assert mask_secrets(cfg) == {"env": {"HOME_DIR": "***", "DB": "***"},
                                 "url": "https://me:***@h/mcp", "other": "https://h/mcp?a=b@c"}


# ---------------------------------------------------------------------------
# Allègement
# ---------------------------------------------------------------------------

def _effective(base, local):
    return strip_comments(merge_patch(base, local))


def test_slim_keeps_only_what_differs_and_drops_every_comment():
    base = {"port": 1, "_comment": "x", "mcpServers": {
        "web": {"type": "inprocess", "config": {"order": ["a", "b"]}, "_comment": "web"},
        "docs": {"disabled": True, "_comment": "docs"}}}
    local = {"port": 1, "_comment": "ancien texte", "mcpServers": {
        "web": {"type": "inprocess", "config": {"order": ["b"]}, "_comment": "vieux"},
        "docs": {"disabled": True, "_comment": "autre"},
        "mine": {"command": "x", "_comment": "à moi"}}}
    result = slim(base, local)
    assert result.content == {"mcpServers": {
        "web": {"config": {"order": ["b"]}}, "mine": {"command": "x"}}}
    assert _effective(base, result.content) == _effective(base, local)


def test_slim_lists_inherited_keys_without_writing_them():
    """Un serveur absent de la copie locale revient actif par la fusion,
    allègement ou non : il est signalé, pas neutralisé d'office — dans un
    config.json déjà léger, l'absence veut dire « hériter »."""
    base = {"port": 1, "mcpServers": {"bench": {"module": "b"}, "_example": {}}}
    local = {"port": 1, "mcpServers": {}}
    result = slim(base, local)
    assert result.content == {}
    assert result.inherited == ["mcpServers.bench"]


def test_slim_on_a_full_copy_of_the_real_defaults_is_empty():
    defaults = read_layer(_ROOT / "config.defaults.jsonc")
    result = slim(defaults, json.loads(json.dumps(defaults)))
    assert result.content == {}
    assert result.inherited == []


def test_slim_preserves_the_effective_config_of_a_legacy_copy():
    """Copie ancienne du sample, retouchée : clef, ordre, serveur ajouté,
    commentaires périmés, une clé du sample absente (ajoutée après la copie)."""
    defaults = read_layer(_ROOT / "config.defaults.jsonc")
    legacy = json.loads(json.dumps(defaults))
    legacy["mcpServers"]["web"]["config"]["search"]["brave"]["api_key"] = "ma-clef"
    legacy["mcpServers"]["web"]["config"]["search"]["order"] = ["ddg"]
    legacy["mcpServers"]["web"]["_comment"] = "texte d'une version précédente"
    legacy["mcpServers"]["perso"] = {"type": "http", "url": "http://x/mcp"}
    del legacy["mcpServers"]["web"]["config"]["fetch"]
    result = slim(defaults, legacy)
    assert result.content == {"mcpServers": {
        "web": {"config": {"search": {"order": ["ddg"], "brave": {"api_key": "ma-clef"}}}},
        "perso": {"type": "http", "url": "http://x/mcp"},
    }}
    assert result.inherited == ["mcpServers.web.config.fetch"]
    assert _effective(defaults, result.content) == _effective(defaults, legacy)


def test_migrate_local_writes_slim_file_and_backup_with_the_same_mode(tmp_path):
    base = _write(tmp_path / "config.defaults.json", {"port": 1, "host": "h"})
    local = _write(tmp_path / "config.json", {"port": 1, "host": "h", "k": "secret"})
    local.chmod(0o600)
    original = local.read_text()
    assert needs_slimming([base, local], local)

    migrate_local([base, local], local)

    assert json.loads(local.read_text()) == {"k": "secret"}
    backup = tmp_path / "config.json.bak"
    assert backup.read_text() == original
    assert_secret_mode(local)
    assert_secret_mode(backup)
    assert not needs_slimming([base, local], local)


def test_migrate_local_refuses_to_overwrite_a_backup(tmp_path):
    base = _write(tmp_path / "config.defaults.json", {"port": 1})
    local = _write(tmp_path / "config.json", {"port": 1})
    (tmp_path / "config.json.bak").write_text("original d'avant")
    with pytest.raises(ValueError, match="existe déjà"):
        migrate_local([base, local], local)
    assert (tmp_path / "config.json.bak").read_text() == "original d'avant"


def test_migrate_local_refuses_a_single_layer(tmp_path):
    local = _write(tmp_path / "config.json", {"port": 1})
    with pytest.raises(ValueError, match="seule couche"):
        migrate_local([local], local)
    assert not needs_slimming([local], local)


def test_migrate_local_only_subtracts_the_layers_before_it(tmp_path):
    """Une couche placée APRÈS le maillon local n'est pas une base."""
    a = _write(tmp_path / "a.json", {"port": 1})
    local = _write(tmp_path / "b.json", {"port": 1, "x": 1})
    c = _write(tmp_path / "c.json", {"x": 1})
    migrate_local([a, local, c], local)
    assert json.loads(local.read_text()) == {"x": 1}


def test_migration_diff_writes_nothing_and_masks_secrets(tmp_path):
    base = _write(tmp_path / "config.defaults.json", {"port": 1, "host": "h"})
    local = _write(tmp_path / "config.json", {"port": 1, "host": "x", "api_key": "vraie-clef"})
    original = local.read_text()
    (tmp_path / "config.json.bak").write_text("original d'avant")

    result, diff = migration_diff([base, local], local)

    assert result.removed == ["port"]
    assert local.read_text() == original
    assert (tmp_path / "config.json.bak").read_text() == "original d'avant"
    assert not (tmp_path / "config.json.tmp").exists()
    text = "".join(diff)
    assert '-  "port": 1,\n' in text
    assert "vraie-clef" not in text
    assert '"api_key": "***"' in text


def test_migration_diff_is_empty_when_nothing_to_slim(tmp_path):
    base = _write(tmp_path / "config.defaults.json", {"port": 1})
    local = _write(tmp_path / "config.json", {"port": 2})
    assert migration_diff([base, local], local)[1] == []


def test_migration_diff_refuses_a_single_layer(tmp_path):
    local = _write(tmp_path / "config.json", {"port": 1})
    with pytest.raises(ValueError, match="seule couche"):
        migration_diff([local], local)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def test_print_config_masks_and_exits_without_serving(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LAYER_TEST_KEY", "vraie-clef")
    _write(tmp_path / "config.defaults.json", {"port": 1, "mcpServers": {}})
    _write(tmp_path / "config.json", {"api_key": "${LAYER_TEST_KEY}", "host": "${LAYER_TEST_KEY}"})
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["mcp_proxy", "--print-config"])
    entry.main()
    out = json.loads(capsys.readouterr().out)
    assert out == {"port": 1, "mcpServers": {}, "api_key": "***", "host": "vraie-clef"}


def test_migrate_config_flag_rewrites_and_exits(tmp_path, monkeypatch, capsys):
    _write(tmp_path / "config.defaults.json", {"port": 1, "mcpServers": {"bench": {"module": "b"}}})
    _write(tmp_path / "config.json", {"port": 1, "_comment": "c", "mcpServers": {}})
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["mcp_proxy", "--migrate-config"])
    with pytest.raises(SystemExit) as exc:
        entry.main()
    assert exc.value.code == 0
    assert json.loads((tmp_path / "config.json").read_text()) == {}
    assert "mcpServers.bench" in capsys.readouterr().out


def test_migrate_config_diff_flag_prints_and_leaves_the_file(tmp_path, monkeypatch, capsys):
    _write(tmp_path / "config.defaults.json", {"port": 1})
    local = _write(tmp_path / "config.json", {"port": 1, "x": 2})
    original = local.read_text()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["mcp_proxy", "--migrate-config", "--diff"])
    with pytest.raises(SystemExit) as exc:
        entry.main()
    assert exc.value.code == 0
    assert local.read_text() == original
    assert not (tmp_path / "config.json.bak").exists()
    out = capsys.readouterr().out
    assert '-  "port": 1,' in out
    assert "n'est pas modifié" in out


def test_diff_flag_alone_is_refused(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["mcp_proxy", "--diff"])
    with pytest.raises(SystemExit) as exc:
        entry.main()
    assert exc.value.code == 1
    assert "--migrate-config" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# state/
# ---------------------------------------------------------------------------

def test_state_paths(tmp_path):
    assert default_tokens_path(tmp_path / "config.json") == tmp_path / "state" / "tokens.json"
    assert default_tools_cache_path(tmp_path / "config.json") == tmp_path / "state" / "tools-cache.json"
    # Un autre nom de config : son propre sous-dossier, deux instances lancées
    # du même dossier ne partagent pas leurs jetons.
    assert default_tokens_path(tmp_path / "autre.json") == tmp_path / "state" / "autre" / "tokens.json"
    # --tokens-file explicite : le cache reste où il était.
    assert tools_cache_beside(tmp_path / "x-tokens.json") == tmp_path / "x-tools.json"


def test_legacy_state_is_moved_not_rewritten(tmp_path):
    local = tmp_path / "config.json"
    tokens = tmp_path / "config-tokens.json"
    tokens.write_text('{"up": {}}')
    tokens.chmod(0o600)
    (tmp_path / "config-tools.json").write_text("{}")

    lines = migrate_legacy_state(local)

    assert len(lines) == 2
    moved = tmp_path / "state" / "tokens.json"
    assert moved.read_text() == '{"up": {}}'
    assert_secret_mode(moved)
    assert (tmp_path / "state" / "tools-cache.json").exists()
    assert not tokens.exists()
    assert migrate_legacy_state(local) == []


def test_legacy_state_never_overwrites_a_newer_one(tmp_path):
    local = tmp_path / "config.json"
    (tmp_path / "config-tokens.json").write_text("ancien")
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "tokens.json").write_text("récent")
    lines = migrate_legacy_state(local)
    assert (tmp_path / "state" / "tokens.json").read_text() == "récent"
    assert (tmp_path / "config-tokens.json").read_text() == "ancien"
    assert "ignoré" in lines[0]


# ---------------------------------------------------------------------------
# `disabled` : un booléen, rien d'autre (Z3-1)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value", ["true", "false", "0", "1", "", 0, 1, [], ["x"], {}, "${DIS:-false}"])
@pytest.mark.parametrize("key", ["disabled", "_disabled"])
def test_disabled_must_be_a_boolean(key, value):
    """`bool("false")` est vrai : une chaîne issue d'un `${VAR:-false}` neutralisait
    le bloc en silence."""
    with pytest.raises(ValueError, match=r"mcpServers\.x.*true ou false"):
        is_disabled({key: value}, "mcpServers.x")


def test_disabled_booleans_and_null_are_accepted():
    assert is_disabled({"disabled": True}, "x") is True
    assert is_disabled({"disabled": False}, "x") is False
    assert is_disabled({"disabled": None}, "x") is False
    assert is_disabled({"_disabled": True}, "x") is True
    assert is_disabled({}, "x") is False


def test_a_string_disabled_does_not_silence_the_unset_variables_of_its_block():
    """À l'interpolation, `"${DIS:-false}"` est encore une chaîne vraie : elle
    ne doit pas passer pour un bloc neutralisé."""
    unset: list = []
    interpolate_env({"b": {"disabled": "${DIS:-false}", "k": "${GONE}"}}, {}, unset)
    assert unset == [("GONE", "b.k")]


# ---------------------------------------------------------------------------
# Masquage de --print-config / --diff (Z3-3)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("key", [
    "private_key", "privateKey", "credentials", "key", "access_key", "X-Key", "passphrase",
    "bearer", "Cookie", "Set-Cookie", "session", "session_id", "signature", "sig", "jwt",
    "api_keys", "access_token", "client_secret", "apikey", "pass",
])
def test_mask_secrets_secret_key_families(key):
    assert mask_secrets({key: "valeur-secrete"}) == {key: "***"}


@pytest.mark.parametrize("key", ["monkey", "keys", "passthrough", "issuer_url", "username", "host"])
def test_mask_secrets_leaves_ordinary_keys(key):
    assert mask_secrets({key: "visible"}) == {key: "visible"}


def test_mask_secrets_masks_numbers_but_keeps_empty_and_booleans():
    assert mask_secrets({"password": 1234, "token": 1.5, "secret": "", "pass": None,
                         "api_key": True}) == {
        "password": "***", "token": "***", "secret": "", "pass": None, "api_key": True}


def test_mask_secrets_masks_whole_subtrees_under_a_secret_key():
    cfg = {"token": {"value": "t", "meta": ["a", 3]}, "api_keys": ["k1", "k2"],
           "credentials": {"user": "u", "nested": {"p": "x"}}}
    assert mask_secrets(cfg) == {
        "token": {"value": "***", "meta": ["***", "***"]}, "api_keys": ["***", "***"],
        "credentials": {"user": "***", "nested": {"p": "***"}}}


def test_mask_secrets_keeps_auth_blocks_readable_but_masks_their_secrets():
    """`auth` désigne ici un BLOC (inbound ou d'un upstream), pas un en-tête :
    ce qu'on lit dans un diagnostic OAuth reste lisible."""
    cfg = {"auth": {"issuer_url": "https://as", "authorization_servers": ["https://as"],
                    "client_secret": "s", "token_endpoint": "https://as/token"},
           "_auth_example": {"issuer_url": "https://as", "jwks_uri": "https://as/jwks"},
           "headers": {"X-Auth": "a", "Auth": "b"}}
    assert mask_secrets(cfg) == {
        "auth": {"issuer_url": "https://as", "authorization_servers": ["https://as"],
                 "client_secret": "***", "token_endpoint": "https://as/token"},
        "_auth_example": {"issuer_url": "https://as", "jwks_uri": "https://as/jwks"},
        "headers": {"X-Auth": "***", "Auth": "***"}}


def test_mask_secrets_does_not_judge_server_names_and_keeps_volatile_markers():
    cfg = {"mcpServers": {"token_vault": {"type": "http", "url": "https://h/mcp"},
                          "auth0": {"command": "c", "args": ["--x"]}},
           "config": {"password": {"volatile": "password"}}}
    assert mask_secrets(cfg) == cfg


@pytest.mark.parametrize("url, expected", [
    ("https://h/mcp?token=abc&x=1", "https://h/mcp?token=***&x=1"),
    ("https://h/mcp?x=1&api_key=zzz", "https://h/mcp?x=1&api_key=***"),
    ("https://h/mcp?apikey=a&access_token=b&sig=c&password=d&key=e",
     "https://h/mcp?apikey=***&access_token=***&sig=***&password=***&key=***"),
    ("https://h/mcp?token=abc#frag", "https://h/mcp?token=***#frag"),
    ("https://h/mcp?token=", "https://h/mcp?token="),
    ("https://h/mcp?page=2&q=token", "https://h/mcp?page=2&q=token"),
    ("https://me:pw@h/mcp?token=abc", "https://me:***@h/mcp?token=***"),
    ("pas une url ?token=abc", "pas une url ?token=abc"),
])
def test_mask_secrets_masks_secret_query_parameters_of_urls(url, expected):
    assert mask_secrets({"url": url}) == {"url": expected}
    assert mask_secrets({"urls": [url]}) == {"urls": [expected]}


def test_mask_secrets_never_masks_stdio_args():
    """Décision assumée : `args` n'est jamais masqué — un secret va dans `env`."""
    cfg = {"args": ["--password", "hunter2", "--token=abc"]}
    assert mask_secrets(cfg) == cfg


def test_migration_diff_masks_what_print_config_masks(tmp_path):
    base = _write(tmp_path / "config.defaults.json", {"port": 1})
    local = _write(tmp_path / "config.json", {"port": 2, "private_key": "PK", "cookie": "CK",
                                              "url": "https://h/mcp?token=TV"})
    text = "".join(migration_diff([base, local], local)[1])
    for leaked in ("PK", "CK", "TV"):
        assert leaked not in text


# ---------------------------------------------------------------------------
# --migrate-config : le contrat « config effective inchangée » est vérifié (Z3-6)
# ---------------------------------------------------------------------------

def _corrupt_slim(monkeypatch):
    real = layers_mod.slim

    def broken(base, local):
        out = real(base, local)
        out.content = {**out.content, "injecte": 1}
        return out

    monkeypatch.setattr(layers_mod, "slim", broken)


def test_migrate_local_refuses_when_the_effective_config_would_change(tmp_path, monkeypatch):
    base = _write(tmp_path / "config.defaults.json", {"port": 1})
    local = _write(tmp_path / "config.json", {"port": 1, "k": "v"})
    original = local.read_text()
    _corrupt_slim(monkeypatch)
    with pytest.raises(ValueError, match="config effective"):
        migrate_local([base, local], local)
    assert local.read_text() == original
    assert not (tmp_path / "config.json.bak").exists()
    assert not (tmp_path / "config.json.tmp").exists()


def test_migration_diff_refuses_the_same_way(tmp_path, monkeypatch):
    base = _write(tmp_path / "config.defaults.json", {"port": 1})
    local = _write(tmp_path / "config.json", {"port": 1, "k": "v"})
    _corrupt_slim(monkeypatch)
    with pytest.raises(ValueError, match="config effective"):
        migration_diff([base, local], local)


@pytest.mark.parametrize("kind", ["symlink", "hardlink"])
def test_migrate_local_does_not_write_through_a_stale_tmp_link(tmp_path, kind):
    """Un `.tmp` périmé qui est un lien vers un autre fichier : l'écriture ne
    doit pas l'atteindre. Le lien physique ne demande aucun privilège sous
    Windows ; le lien symbolique y exige le mode développeur (WinError 1314
    sans lui)."""
    base = _write(tmp_path / "config.defaults.json", {"port": 1})
    local = _write(tmp_path / "config.json", {"port": 1, "k": "v"})
    victim = tmp_path / "victime.txt"
    victim.write_text("intacte")
    stale = tmp_path / "config.json.tmp"
    if kind == "symlink":
        stale.symlink_to(victim)
    else:
        stale.hardlink_to(victim)
    migrate_local([base, local], local)
    assert victim.read_text() == "intacte"
    assert json.loads(local.read_text()) == {"k": "v"}
    assert not (tmp_path / "config.json.tmp").exists()


def test_migrate_local_failed_write_leaves_the_original_and_no_leftovers(tmp_path, monkeypatch):
    base = _write(tmp_path / "config.defaults.json", {"port": 1})
    local = _write(tmp_path / "config.json", {"port": 1, "k": "v"})
    original = local.read_text()

    def boom(src, dst):
        raise OSError("disque plein")

    monkeypatch.setattr(layers_mod.os, "replace", boom)
    # En `ValueError` : `main()` l'affiche en une ligne « Erreur : » au lieu
    # d'une trace Python (WinError 5 d'un antivirus, passe 3.12 sous Windows).
    with pytest.raises(ValueError, match="n'a pas pu être remplacé .disque plein.") as info:
        migrate_local([base, local], local)
    assert "Rien n'est modifié" in str(info.value)
    assert isinstance(info.value.__cause__, OSError)
    assert local.read_text() == original
    assert not (tmp_path / "config.json.tmp").exists()
    # Rien n'a été remplacé : la sauvegarde ne doit pas bloquer la reprise.
    assert not (tmp_path / "config.json.bak").exists()


def test_migrate_config_flag_reports_a_locked_file_in_one_line(tmp_path, monkeypatch, capsys):
    """Le vrai `main()` : fichier tenu ouvert (WinError 5 sous Windows) →
    « Erreur : … » et sortie en 1, pas de trace ; fichier et reprise intacts."""
    _write(tmp_path / "config.defaults.json", {"port": 1})
    local = _write(tmp_path / "config.json", {"port": 1, "x": 2})
    original = local.read_text()

    def locked(src, dst):
        raise PermissionError(13, "Accès refusé")

    monkeypatch.setattr(layers_mod.os, "replace", locked)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["mcp_proxy", "--migrate-config"])
    with pytest.raises(SystemExit) as exc:
        entry.main()
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert err.startswith("Erreur : ") and "(Accès refusé)" in err and "relancer --migrate-config" in err
    assert "Traceback" not in err
    assert local.read_text() == original
    assert not (tmp_path / "config.json.bak").exists()


# ---------------------------------------------------------------------------
# Petites frictions (Z3-8)
# ---------------------------------------------------------------------------

def test_tools_cache_beside_only_strips_the_trailing_tokens_marker():
    assert tools_cache_beside("a-tokens-x-tokens.json") == Path("a-tokens-x-tools.json")
    assert tools_cache_beside("/d/x-tokens.json") == Path("/d/x-tools.json")
    assert tools_cache_beside("/d/jetons.json") == Path("/d/jetons-tools.json")


def test_a_very_deeply_nested_layer_is_a_config_error(tmp_path):
    path = tmp_path / "deep.json"
    path.write_text("[" * 100000 + "]" * 100000)
    with pytest.raises(ValueError, match="deep.json"):
        read_layer(path)


# ---------------------------------------------------------------------------
# JSONC
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ('{"a": 1} // fin', {"a": 1}),
    ('/* tête\n * suite */ {"a": /* ici */ 1}', {"a": 1}),
    ('{"u": "https://x/y", "g": "/* pas un commentaire */"}',
     {"u": "https://x/y", "g": "/* pas un commentaire */"}),
    (r'{"q": "a\"// b", "r": "c\\"} // "d"', {"q": 'a"// b', "r": "c\\"}),
    ('{"a": [1, 2,], "b": {"c": 1,},}', {"a": [1, 2], "b": {"c": 1}}),
    ('{"a": 1, // "b": 2\n}', {"a": 1}),
    ('{"a": 1, /* "b": 2, */\r\n /* c */ }', {"a": 1}),
    ('{"a": ",}", "b": ["x,]", ",]",]}', {"a": ",}", "b": ["x,]", ",]"]}),
    ('{"a": 1 // l\'un "deux\n, "b": 2 /**/}', {"a": 1, "b": 2}),
])
def test_jsonc_comments(tmp_path, text, expected):
    path = tmp_path / "x.jsonc"
    path.write_text(text, encoding="utf-8")
    assert read_layer(path) == expected


@pytest.mark.parametrize("text, where", [
    ('[,]', "line 1"),
    ('{,}', "line 1"),
    ('{"a": [ /* vide */ , ]}', "line 1"),
    ('{"a": [1,,]}', "line 1"),
    ('{"a":,}', "line 1"),
    ('{"a": 1,},', "line 1"),
    ('/* un\ndeux */\n{"a": x}', "line 3 column 7"),
    ('{"a": 1 /* jamais refermé }', "line 1 column 9"),
    ('{"a": 1/**/2}', "line 1 column 12"),
])
def test_jsonc_errors_point_at_the_file_position(tmp_path, text, where):
    path = tmp_path / "x.jsonc"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match=where) as exc:
        read_layer(path)
    assert "n'est pas un JSONC valide" in str(exc.value)


def test_blank_comments_keeps_positions_and_tells_whether_there_were_any():
    text = '{"a": 1, // x\r\n "b": /* y\nz */ 2}'
    blanked, found = blank_comments(text)
    assert found and len(blanked) == len(text)
    assert [i for i, c in enumerate(blanked) if c in "\r\n"] == [
        i for i, c in enumerate(text) if c in "\r\n"]
    assert blank_comments('{"u": "http://x"}') == ('{"u": "http://x"}', False)


def test_json_stays_strict_and_points_to_jsonc(tmp_path):
    path = tmp_path / "x.json"
    path.write_text('{"a": 1} // non')
    with pytest.raises(ValueError, match=r"\.jsonc"):
        read_layer(path)
    path.write_text('{"a": 1,}')
    with pytest.raises(ValueError, match="n'est pas un JSON valide"):
        read_layer(path)
    path.write_text('{"a": }')
    with pytest.raises(ValueError) as exc:
        read_layer(path)
    assert "jsonc" not in str(exc.value)


def test_layers_are_read_as_utf8_with_or_without_bom(tmp_path, monkeypatch):
    path = tmp_path / "x.jsonc"
    path.write_bytes(b"\xef\xbb\xbf" + '{"a": "é"} // à'.encode())
    assert read_layer(path) == {"a": "é"}
    path.write_bytes('{"a": "é"}'.encode("cp1252"))
    with pytest.raises(ValueError, match="UTF-8"):
        read_layer(path)


def test_jsonc_wins_layer_by_layer(tmp_path):
    _write(tmp_path / "config.defaults.jsonc", {"port": 1})
    _write(tmp_path / "config.site.json", {"host": "site"})
    _write(tmp_path / "config.json", {"port": 2})
    _write(tmp_path / "config.jsonc", {"port": 3})
    paths, local = resolve_chain(None, tmp_path)
    assert [p.name for p in paths] == ["config.defaults.jsonc", "config.site.json", "config.jsonc"]
    assert local == tmp_path / "config.jsonc"
    assert load_layers(paths, local).cfg == {"port": 3, "host": "site"}
    infos, warnings = format_notes(paths)
    assert len(infos) == 1 and "config.site.json lu" in infos[0]
    assert len(warnings) == 1 and "config.json ignoré" in warnings[0]


def test_json_alone_is_the_local_layer(tmp_path):
    _write(tmp_path / "config.defaults.jsonc", {"port": 1})
    _write(tmp_path / "config.json", {})
    assert resolve_chain(None, tmp_path)[1] == tmp_path / "config.json"


@pytest.mark.parametrize("explicit", [False, True])
def test_ignored_json_is_reported_on_stderr_for_the_default_chain_only(
    tmp_path, monkeypatch, capsys, explicit
):
    _write(tmp_path / "config.json", {"port": 1})
    _write(tmp_path / "config.jsonc", {"port": 2})
    monkeypatch.chdir(tmp_path)
    argv = ["mcp_proxy", "--print-config"] + (["--config", "config.json"] if explicit else [])
    monkeypatch.setattr(sys, "argv", argv)
    entry.main()
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"port": 1 if explicit else 2}
    assert ("WARNING:" in captured.err) is not explicit


def test_migrate_refuses_a_commented_jsonc_but_diff_does_not(tmp_path):
    base = _write(tmp_path / "config.defaults.jsonc", {"port": 1})
    local = tmp_path / "config.jsonc"
    local.write_text('{"port": 1 /* note */}')
    assert has_comments(local)
    with pytest.raises(ValueError, match="commentaires"):
        migrate_local([base, local], local)
    assert local.read_text() == '{"port": 1 /* note */}'
    assert [p.name for p in tmp_path.glob("*.bak")] == []
    assert migration_diff([base, local], local)[0].removed == ["port"]
    local.write_text('{"port": 1}')
    migrate_local([base, local], local)
    assert read_layer(local) == {}


def test_shipped_defaults_use_comments_not_comment_keys():
    path = _ROOT / "config.defaults.jsonc"
    assert has_comments(path)
    data = read_layer(path)
    assert strip_comments(data) == data


def test_shipped_defaults_have_no_trailing_comma():
    """Lisibles d'un outil JSONC strict, qui refuse la virgule finale."""
    text, _ = blank_comments((_ROOT / "config.defaults.jsonc").read_text(encoding="utf-8"))
    assert blank_trailing_commas(text) == text
